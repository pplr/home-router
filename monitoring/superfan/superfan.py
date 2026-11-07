#!/usr/bin/env python3
"""Superfan: a Claude agent that watches the home router and its AP fleet.

Usage:
    superfan.py serve                    # webhook for vmalert + health probes + daily review
    superfan.py review [--dry-run]       # run the daily review once
    superfan.py ask "QUESTION" [--dry-run]   # ad-hoc investigation

Two tiers. vmalert evaluates the rules from build.py continuously and posts
firing/resolved alerts to this process (Alertmanager-compatible
``POST /api/v2/alerts``). New alerts are debounced, then Claude investigates
them with read-only tools over the router's VictoriaMetrics and
VictoriaLogs and posts a diagnosis to Slack — one thread per incident,
with a deterministic "resolved" reply once every alert in it clears. Once a
day Claude also reviews the last 24 h unprompted and may propose new vmalert
rules; those are posted for a human to commit, never applied.

Liveness of the pipeline itself (VictoriaMetrics, VictoriaLogs, vmalert) is
probed here without the LLM, since a dead router means no alerts at all.

Before anything reaches the API, MAC addresses are replaced by the host name
from config.toml or by a salted pseudonym, and DHCP client hostnames are
dropped from metric labels.

Configuration is environment-only; see superfan.env.example.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import secrets
import signal
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anthropic

ENV = os.environ.get
MODEL = ENV("SUPERFAN_MODEL", "claude-sonnet-5-5")
EFFORT = ENV("SUPERFAN_EFFORT", "medium")
VM_URL = ENV("VM_URL", "http://10.0.0.1:8428").rstrip("/")
VL_URL = ENV("VL_URL", "http://10.0.0.1:9428").rstrip("/")
VMALERT_URLS = [u.rstrip("/") for u in ENV("VMALERT_URLS", "").split(",") if u]
GRAFANA_URL = ENV("GRAFANA_URL", "").rstrip("/")
SLACK_TOKEN = ENV("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL = ENV("SLACK_CHANNEL", "")
BUNDLE = Path(ENV("SUPERFAN_BUNDLE", Path(__file__).resolve().parent))
STATE_DIR = Path(ENV("SUPERFAN_STATE", "/var/lib/superfan"))
LISTEN = ENV("SUPERFAN_LISTEN", "0.0.0.0:8080")
DAILY_AT = ENV("SUPERFAN_DAILY_AT", "08:00")
MAX_RUNS_PER_DAY = int(ENV("SUPERFAN_MAX_RUNS_PER_DAY", "12"))
DEBOUNCE = int(ENV("SUPERFAN_DEBOUNCE_SECONDS", "120"))

MAX_STEPS = 15                # tool round-trips per investigation
INPUT_TOKEN_BUDGET = 400_000  # cumulative input tokens per investigation
TOOL_OUTPUT_CHARS = 12_000
STALE_AFTER = 15 * 60         # vmalert re-sends firing alerts every evaluation
HEALTH_EVERY = 60
HEALTH_FAILS = 3              # consecutive failed probes before posting

SEVERITY_EMOJI = {"critical": ":red_circle:", "warning": ":large_orange_circle:",
                  "info": ":large_blue_circle:", "ok": ":white_check_mark:"}


def log(msg: str) -> None:
    print(f"{datetime.now().isoformat(timespec='seconds')} {msg}", flush=True)


def http_json(url: str, *, data: dict | None = None, form: dict | None = None,
              headers: dict | None = None, timeout: int = 30):
    body = None
    hdrs = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        body = json.dumps(data).encode()
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    elif form is not None:
        body = urllib.parse.urlencode(form).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=hdrs),
                                timeout=timeout) as resp:
        return resp.read().decode()


def parse_time(s: str) -> float:
    """RFC 3339 with up to nanoseconds (Go's format) → epoch seconds."""
    s = re.sub(r"(\.\d{6})\d+", r"\1", s.replace("Z", "+00:00"))
    return datetime.fromisoformat(s).timestamp()


def parse_duration(s: str) -> int:
    m = re.fullmatch(r"(\d+)([smhdw])", s.strip())
    if not m:
        raise ValueError(f"bad duration {s!r} (use e.g. 30m, 6h, 7d)")
    return int(m[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[m[2]]


# --------------------------------------------------------------------------
# Persistent state
# --------------------------------------------------------------------------

class State:
    def __init__(self) -> None:
        self.path = STATE_DIR / "state.json"
        try:
            self.d = json.loads(self.path.read_text())
        except FileNotFoundError:
            self.d = {}
        self.d.setdefault("salt", secrets.token_hex(16))
        self.d.setdefault("alerts", {})      # fingerprint → alert record
        self.d.setdefault("incident", None)  # {"ts": thread_ts, "fps": [...], "notes": [...]}
        self.d.setdefault("runs", {"date": "", "count": 0})
        self.d.setdefault("daily", "")
        self.d.setdefault("health", {})

    def save(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        # 0600: the salt is what keeps the MAC pseudonyms from being reversed.
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(json.dumps(self.d, indent=1))
        tmp.replace(self.path)

    def take_run(self) -> bool:
        """Count one LLM run against the daily cap; False when exhausted."""
        today = datetime.now().date().isoformat()
        runs = self.d["runs"]
        if runs["date"] != today:
            runs.update(date=today, count=0)
        if runs["count"] >= MAX_RUNS_PER_DAY:
            return False
        runs["count"] += 1
        return True


# --------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------

MAC_RE = re.compile(r"\b[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}\b")


class Redactor:
    def __init__(self, salt: str) -> None:
        self.salt = salt
        try:
            self.known = json.loads((BUNDLE / "known-macs.json").read_text())
        except FileNotFoundError:
            self.known = {}

    def mac(self, m: re.Match) -> str:
        mac = m[0].lower().replace("-", ":")
        if mac in self.known:
            return f"<{self.known[mac]}>"
        return "mac-" + hashlib.sha256((self.salt + mac).encode()).hexdigest()[:6]

    def __call__(self, text: str) -> str:
        return MAC_RE.sub(self.mac, text)


# --------------------------------------------------------------------------
# Read-only tools
# --------------------------------------------------------------------------

def _labels(metric: dict) -> str:
    m = dict(metric)
    if "bridge" in m:  # DHCP lease series: the client-sent hostname is personal data
        m.pop("hostname", None)
    name = m.pop("__name__", "")
    return name + "{" + ", ".join(f'{k}="{v}"' for k, v in sorted(m.items())) + "}"


def query_metrics(query: str, range: str = "", step: str = "") -> str:
    if not range:
        res = json.loads(http_json(f"{VM_URL}/api/v1/query", form={"query": query}))
        rows = res["data"]["result"]
        if res["data"]["resultType"] == "scalar":
            return f"scalar {rows[1]}"
        return "\n".join(f"{_labels(r['metric'])} {r['value'][1]}" for r in rows) or "(no series)"
    span = parse_duration(range)
    step_s = parse_duration(step) if step else max(30, span // 60)
    now = time.time()
    res = json.loads(http_json(f"{VM_URL}/api/v1/query_range", form={
        "query": query, "start": now - span, "end": now, "step": step_s}))
    out = []
    for r in res["data"]["result"]:
        vals = [(float(t), float(v)) for t, v in r["values"]]
        nums = [v for _, v in vals]
        # Downsample to ≤ 40 points so long ranges stay readable.
        stride = max(1, len(vals) // 40)
        pts = " ".join(f"{datetime.fromtimestamp(t).strftime('%d %H:%M')}={v:.4g}"
                       for t, v in vals[::stride])
        out.append(f"{_labels(r['metric'])}: n={len(nums)} min={min(nums):.4g} "
                   f"max={max(nums):.4g} last={nums[-1]:.4g}\n  {pts}")
    return "\n".join(out) or "(no series)"


# journald fields that only add noise for diagnosis
_LOG_DROP = re.compile(r"^(_stream|_stream_id|_STREAM_ID|MESSAGE_ID|CODE_.*|_CAP_EFFECTIVE|_CMDLINE|_EXE|_GID|_UID|_PID|TID|"
                       r"_BOOT_ID|_MACHINE_ID|_SYSTEMD_CGROUP|_SYSTEMD_SLICE|_SYSTEMD_INVOCATION_ID|"
                       r"INVOCATION_ID|_RUNTIME_SCOPE|_SOURCE_REALTIME_TIMESTAMP|_TRANSPORT|SYSLOG_FACILITY|"
                       r"facility|facility_keyword|format|priority|severity|timestamp|PRIORITY|JOB_ID)$")


def query_logs(query: str, start: str = "1h", limit: int = 100) -> str:
    since = datetime.now(timezone.utc) - timedelta(seconds=parse_duration(start))
    text = http_json(f"{VL_URL}/select/logsql/query", form={
        "query": query, "start": since.isoformat(), "limit": min(int(limit), 500)}, timeout=60)
    rows = []
    for line in text.splitlines():
        if line.strip():
            rec = json.loads(line)
            rows.append(json.dumps({k: v for k, v in rec.items() if not _LOG_DROP.match(k)},
                                   ensure_ascii=False))
    return "\n".join(rows) or "(no matching logs)"


def list_alerts() -> str:
    out = []
    for url in VMALERT_URLS:
        res = json.loads(http_json(f"{url}/api/v1/alerts"))
        for a in res["data"]["alerts"]:
            out.append(f"{a['state']:8} {a['name']} {json.dumps(a['labels'])} "
                       f"value={a.get('value')} since={a.get('activeAt')}")
    return "\n".join(out) or "(nothing pending or firing)"


TOOLS = [
    {"name": "query_metrics", "strict": True,
     "description": "Run a PromQL/MetricsQL query on the router's VictoriaMetrics. Empty `range` = "
                    "instant query (current values). Non-empty `range` (e.g. 6h, 7d) = range query "
                    "ending now; `step` optional (e.g. 5m), empty for automatic.",
     "input_schema": {"type": "object", "additionalProperties": False,
                      "required": ["query", "range", "step"],
                      "properties": {"query": {"type": "string"}, "range": {"type": "string"},
                                     "step": {"type": "string"}}}},
    {"name": "query_logs", "strict": True,
     "description": "Run a LogsQL query on the router's VictoriaLogs over the last `start` "
                    "(e.g. 30m, 24h, 7d). Returns up to `limit` (≤ 500) JSON lines. Stats pipes "
                    "(`| stats by (...) count()`) work and are the cheap way to survey.",
     "input_schema": {"type": "object", "additionalProperties": False,
                      "required": ["query", "start", "limit"],
                      "properties": {"query": {"type": "string"}, "start": {"type": "string"},
                                     "limit": {"type": "integer"}}}},
    {"name": "list_alerts", "strict": True,
     "description": "List every alert vmalert currently holds as pending or firing.",
     "input_schema": {"type": "object", "additionalProperties": False, "properties": {}, "required": []}},
    {"name": "report", "strict": True,
     "description": "Finish the investigation. Call exactly once, as your last action.",
     "input_schema": {"type": "object", "additionalProperties": False,
                      "required": ["severity", "headline", "body", "proposed_rules"],
                      "properties": {
                          "severity": {"type": "string", "enum": ["critical", "warning", "info", "ok"]},
                          "headline": {"type": "string", "description": "One line, no markup."},
                          "body": {"type": "string", "description": "Slack mrkdwn: *bold*, `code`, • bullets."},
                          "proposed_rules": {"type": "string", "description":
                              "vmalert rule groups as YAML (a `groups:` document; `type: vlogs` for "
                              "LogsQL groups), or empty string when you have nothing to propose."}}}},
]

TOOL_FUNCS = {"query_metrics": query_metrics, "query_logs": query_logs, "list_alerts": list_alerts}


# --------------------------------------------------------------------------
# The agent
# --------------------------------------------------------------------------

SYSTEM = """You are the superfan of a small home network: you know it intimately and watch it on \
behalf of its single operator, who reads your reports on their phone in Slack.

You have read-only query tools over the network's metrics and logs. You cannot change anything; \
suggest commands or config changes for the operator instead (the router's configuration is built \
from a git repository, not edited on the device).

How to work:
- Start from the alert or question at hand, then widen: check the neighbouring signals that would \
confirm or refute each hypothesis (link state, errors, logs around the start time, other devices).
- Prefer `| stats` log queries and aggregated PromQL to survey; fetch raw lines only to read them.
- Compare against the recent baseline (yesterday, last week) before calling something abnormal.
- Distinguish facts you queried from inference. Say when the data cannot tell.
- MAC addresses are pseudonymised (`mac-xxxxxx`, or `<name>` for known hosts) and DHCP client \
hostnames are hidden; you cannot filter by them.
- Be economical: a handful of well-chosen queries beats dozens.

Finish by calling `report` exactly once. The body is for a phone screen: what happened, the \
evidence (key numbers and times), likely cause, and the concrete next step. A few short lines; \
no preamble. Use severity `ok` when nothing needs the operator.

"""


class Agent:
    def __init__(self, redact: Redactor) -> None:
        self.client = anthropic.Anthropic()
        self.redact = redact
        context = (BUNDLE / "context.md").read_text()
        # Stable prefix (tools + system) → cached across turns and runs.
        self.system = [{"type": "text", "text": SYSTEM + context, "cache_control": {"type": "ephemeral"}}]

    def run(self, task: str) -> dict:
        messages = [{"role": "user", "content": self.redact(task)}]
        used = 0
        for step in range(MAX_STEPS + 2):
            resp = self.client.beta.messages.create(
                model=MODEL, max_tokens=16000, system=self.system, tools=TOOLS, messages=messages,
                output_config={"effort": EFFORT},
                betas=["server-side-fallback-2026-07-01"], extra_body={"fallbacks": "default"})
            u = resp.usage
            used += u.input_tokens + (u.cache_read_input_tokens or 0) + (u.cache_creation_input_tokens or 0)
            log(f"agent step {step}: stop={resp.stop_reason} in={u.input_tokens} "
                f"cached={u.cache_read_input_tokens} out={u.output_tokens}")
            if resp.stop_reason == "refusal":
                return {"severity": "warning", "headline": "Investigation declined by the model",
                        "body": "The request was refused; check the alerts by hand.", "proposed_rules": ""}
            messages.append({"role": "assistant", "content": resp.content})
            calls = [b for b in resp.content if b.type == "tool_use"]
            for c in calls:
                if c.name == "report":
                    return c.input
            if not calls:
                text = "\n".join(b.text for b in resp.content if b.type == "text").strip()
                if resp.stop_reason == "end_turn" and step <= MAX_STEPS:
                    messages.append({"role": "user", "content": "Call `report` now with your findings."})
                    continue
                return {"severity": "info", "headline": "Superfan report",
                        "body": text or "(no findings)", "proposed_rules": ""}
            results = []
            for c in calls:
                try:
                    out = TOOL_FUNCS[c.name](**c.input)
                    err = False
                except (urllib.error.URLError, ValueError, KeyError, TimeoutError) as exc:
                    detail = exc.read().decode()[:2000] if isinstance(exc, urllib.error.HTTPError) else ""
                    out, err = f"error: {exc} {detail}".strip(), True
                out = self.redact(out)
                if len(out) > TOOL_OUTPUT_CHARS:
                    out = out[:TOOL_OUTPUT_CHARS] + f"\n… truncated ({len(out)} chars); narrow the query"
                log(f"  {c.name}({json.dumps(c.input, ensure_ascii=False)[:200]}) → {len(out)} chars")
                results.append({"type": "tool_result", "tool_use_id": c.id, "content": out, "is_error": err})
            if step >= MAX_STEPS - 1 or used > INPUT_TOKEN_BUDGET:
                results.append({"type": "text", "text": "Query budget reached: call `report` now."})
            messages.append({"role": "user", "content": results})
        return {"severity": "warning", "headline": "Investigation did not conclude",
                "body": "The agent ran out of steps without reporting.", "proposed_rules": ""}


# --------------------------------------------------------------------------
# Slack
# --------------------------------------------------------------------------

class Slack:
    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run or not SLACK_TOKEN
        if self.dry_run and not dry_run:
            log("SLACK_BOT_TOKEN unset: printing instead of posting")

    def post(self, text: str, thread_ts: str | None = None) -> str | None:
        text = text[:35_000]
        if self.dry_run:
            print(("  ↳ " if thread_ts else "") + text + "\n", flush=True)
            return thread_ts or "dry-run"
        payload = {"channel": SLACK_CHANNEL, "text": text, "unfurl_links": False}
        if thread_ts:
            payload["thread_ts"] = thread_ts
        res = json.loads(http_json("https://slack.com/api/chat.postMessage", data=payload,
                                   headers={"Authorization": f"Bearer {SLACK_TOKEN}"}))
        if not res.get("ok"):
            log(f"slack error: {res.get('error')}")
            return None
        return res["ts"]

    def report(self, rep: dict, thread_ts: str | None = None) -> str | None:
        head = f"{SEVERITY_EMOJI.get(rep['severity'], '')} *{rep['headline']}*"
        link = f"\n<{GRAFANA_URL}/dashboards|Grafana>" if GRAFANA_URL else ""
        ts = self.post(f"{head}\n{rep['body']}{link}", thread_ts)
        if rep.get("proposed_rules", "").strip():
            self.post("Proposed vmalert rules (review, then commit under "
                      "`monitoring/superfan/rules/`):\n```" + rep["proposed_rules"].strip() + "```",
                      thread_ts or ts)
        return ts


# --------------------------------------------------------------------------
# Tasks
# --------------------------------------------------------------------------

def describe(alerts: list[dict]) -> str:
    return "\n".join(
        f"- {a['labels'].get('alertname')} [{a['labels'].get('severity', '?')}] "
        f"{a['annotations'].get('summary', '')} — labels {json.dumps(a['labels'], ensure_ascii=False)}, "
        f"since {datetime.fromtimestamp(a['starts']).isoformat(timespec='minutes')}"
        for a in alerts)


def alert_task(new: list[dict], notes: list[str]) -> str:
    task = (f"It is {datetime.now().isoformat(timespec='minutes')}. vmalert raised:\n{describe(new)}\n\n"
            "Investigate: is it real, what caused it, does it need the operator, and what should they do?")
    if notes:
        task += "\n\nEarlier in this incident you reported:\n" + "\n".join(f"- {n}" for n in notes)
    return task


def review_task() -> str:
    return (f"It is {datetime.now().isoformat(timespec='minutes')}. Daily review: survey the last 24 h of "
            "metrics and logs for every device. Look for what the existing rules would not catch — new "
            "error sources, slow trends (disk, memory, temperature, signal), devices behaving unlike "
            "their peers, anything that changed since last week. Then propose vmalert rules for any "
            "recurring pattern worth catching automatically (only rules you have checked against the "
            "data; keep false positives low). Use severity `ok` if all is well; the body is then one line.")


# --------------------------------------------------------------------------
# Daemon
# --------------------------------------------------------------------------

class Daemon:
    def __init__(self) -> None:
        self.state = State()
        self.redact = Redactor(self.state.d["salt"])
        self.agent = Agent(self.redact)
        self.slack = Slack()
        self.inbox: queue.Queue[list[dict]] = queue.Queue()
        self.next_health = 0.0

    # -- vmalert webhook (runs on server threads, hands off to the worker) --

    def handler(self):
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                if self.path.rstrip("/") not in ("/api/v2/alerts", "/api/v1/alerts"):
                    self.send_error(404)
                    return
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                    daemon.inbox.put(body if isinstance(body, list) else body.get("alerts", []))
                except (ValueError, AttributeError):
                    self.send_error(400)
                    return
                self.send_response(200)
                self.end_headers()

            def do_GET(self) -> None:
                self.send_response(200 if self.path == "/health" else 404)
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        return Handler

    # -- alert bookkeeping --

    def ingest(self, batch: list[dict]) -> None:
        now = time.time()
        alerts = self.state.d["alerts"]
        for a in batch:
            labels = a.get("labels", {})
            fp = hashlib.sha1(json.dumps(labels, sort_keys=True).encode()).hexdigest()[:16]
            ends = parse_time(a["endsAt"]) if a.get("endsAt") else None
            resolved = ends is not None and ends <= now
            rec = alerts.get(fp)
            if resolved:
                if rec:
                    rec["resolved"] = True
                continue
            if rec is None or rec.get("resolved"):
                starts = parse_time(a["startsAt"]) if a.get("startsAt") else now
                rec = alerts[fp] = {"labels": labels, "annotations": a.get("annotations", {}),
                                    "starts": starts, "first": now, "incident": None}
                log(f"alert firing: {labels.get('alertname')} {fp}")
            rec.update(last=now, resolved=False, annotations=a.get("annotations", rec["annotations"]))

    def tick(self) -> None:
        now = time.time()
        d = self.state.d
        while True:
            try:
                self.ingest(self.inbox.get_nowait())
            except queue.Empty:
                break
        for rec in d["alerts"].values():
            if not rec["resolved"] and now - rec["last"] > STALE_AFTER:
                rec["resolved"] = True

        new = [r for r in d["alerts"].values() if not r["resolved"] and r["incident"] is None]
        if new and min(r["first"] for r in new) <= now - DEBOUNCE:
            self.investigate(new)

        inc = d["incident"]
        if inc and all(d["alerts"].get(fp, {}).get("resolved", True) for fp in inc["fps"]):
            self.slack.post(":white_check_mark: All alerts in this incident have cleared.", inc["ts"])
            d["incident"] = None
        d["alerts"] = {fp: r for fp, r in d["alerts"].items()
                       if not r["resolved"] or (d["incident"] and fp in d["incident"]["fps"])}

        if now >= self.next_health:
            self.next_health = now + HEALTH_EVERY
            self.check_health()
        self.maybe_review()
        self.state.save()

    def investigate(self, new: list[dict]) -> None:
        d = self.state.d
        inc = d["incident"]
        if self.state.take_run():
            try:
                rep = self.agent.run(alert_task(new, inc["notes"] if inc else []))
            except anthropic.APIError as exc:
                log(f"agent failed: {exc}")
                rep = None
        else:
            rep = None
        if rep is None:
            rep = {"severity": "warning", "headline": "New alerts (not investigated)",
                   "body": self.redact(describe(new)) + "\n_Daily investigation budget exhausted or API error._",
                   "proposed_rules": ""}
        ts = self.slack.report(rep, inc["ts"] if inc else None)
        if inc is None:
            inc = d["incident"] = {"ts": ts, "fps": [], "notes": []}
        for fp, rec in d["alerts"].items():
            if any(rec is r for r in new):
                # Even when Slack failed, so a broken token can't re-run the agent every tick.
                rec["incident"] = inc["ts"] or "unposted"
                inc["fps"].append(fp)
        inc["notes"].append(f"{rep['headline']}: {rep['body'][:500]}")

    # -- pipeline liveness, without the LLM --

    def check_health(self) -> None:
        targets = {"VictoriaMetrics": f"{VM_URL}/health", "VictoriaLogs": f"{VL_URL}/health",
                   **{f"vmalert {u}": f"{u}/health" for u in VMALERT_URLS}}
        health = self.state.d["health"]
        for name, url in targets.items():
            h = health.setdefault(name, {"fails": 0, "down": False})
            try:
                urllib.request.urlopen(url, timeout=10).read()
                ok = True
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                ok = False
            if ok:
                if h["down"]:
                    self.slack.post(f":white_check_mark: *{name} is reachable again.*")
                h.update(fails=0, down=False)
            else:
                h["fails"] += 1
                if h["fails"] == HEALTH_FAILS and not h["down"]:
                    h["down"] = True
                    hint = (" The router itself may be down: no alerts can fire until it is back."
                            if name.startswith("Victoria") else "")
                    self.slack.post(f":red_circle: *{name} unreachable* ({url}) for "
                                    f"{HEALTH_FAILS} minutes.{hint}")

    def maybe_review(self) -> None:
        now = datetime.now()
        hh, mm = map(int, DAILY_AT.split(":"))
        today = now.date().isoformat()
        if self.state.d["daily"] == today or (now.hour, now.minute) < (hh, mm):
            return
        self.state.d["daily"] = today
        if not self.state.take_run():
            return
        try:
            self.slack.report(self.agent.run(review_task()))
        except anthropic.APIError as exc:
            log(f"daily review failed: {exc}")

    def serve(self) -> None:
        # As a container's PID 1 the default SIGTERM disposition is "ignore";
        # exit cleanly instead (state is saved after every tick).
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        host, port = LISTEN.rsplit(":", 1)
        server = ThreadingHTTPServer((host, int(port)), self.handler())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log(f"listening on {LISTEN}; model {MODEL}; vmalert {VMALERT_URLS}")
        while True:
            try:
                self.tick()
            except Exception:  # keep the watcher alive whatever one tick does
                traceback.print_exc()
            time.sleep(10)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    p = sub.add_parser("review")
    p.add_argument("--dry-run", action="store_true", help="print the report instead of posting it")
    p = sub.add_parser("ask")
    p.add_argument("question")
    p.add_argument("--dry-run", action="store_true", help="print the report instead of posting it")
    args = parser.parse_args()

    if args.cmd == "serve":
        Daemon().serve()
        return 0
    state = State()
    agent = Agent(Redactor(state.d["salt"]))
    state.save()  # persist the salt so pseudonyms stay stable across runs
    task = review_task() if args.cmd == "review" else (
        f"It is {datetime.now().isoformat(timespec='minutes')}. The operator asks: {args.question}")
    Slack(dry_run=args.dry_run).report(agent.run(task))
    return 0


if __name__ == "__main__":
    sys.exit(main())
