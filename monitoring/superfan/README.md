# Superfan

A Claude agent that watches the router and the AP fleet, after Anthropic's
"superfan" idea: a dedicated watcher that knows the system intimately and
catches what fixed thresholds miss. It runs on the NAS next to Grafana and
reports to Slack.

```
router VictoriaMetrics :8428 ─┬─> vmalert-metrics ─┐
router VictoriaLogs    :9428 ─┼─> vmalert-logs ────┼─> superfan.py ──> Slack #home-router
                              └─────── read-only queries ─┘     └──> Anthropic API
```

**Tier 1, deterministic and free.** vmalert evaluates the rules from
`build.py` (PromQL every 1 min, LogsQL every 5 min).
**Tier 2, the LLM.** New alerts are held for 2 minutes so related ones are
batched together. Claude then investigates them with read-only tools
(`query_metrics`, `query_logs`, `list_alerts`) and posts a diagnosis. Each
incident gets one Slack thread, and a deterministic "cleared" reply is posted
when every alert in it resolves. A daily review (08:00) surveys the last 24 h
and may propose new rules. Those are posted for you to commit under
`rules/metrics/` or `rules/logs/`, never applied.

What the agent can't do is deliberate. It has no SSH, no write access, and no
way to change its own rules. Reachability of VictoriaMetrics, VictoriaLogs
and both vmalerts is probed without the LLM, because if the router is down,
nothing can fire.

## Deploy (TrueNAS SCALE custom app)

It runs as a custom app built from stock images (`vmalert`, `python:slim`),
so there's no image to build or publish. The app YAML only wires those
images to host paths on a dataset, and everything that changes lives there.

**Once:**

1. Create a dataset on a data pool, e.g. `apps/superfan` (Datasets → pool →
   Add Dataset, preset *Apps*). Below, `POOL` stands for that pool's name.
   It must be a real dataset: a plain directory under `/mnt` sits on the
   boot pool, which is mounted `noexec` (the SDK's compiled modules then fail
   with `failed to map segment from shared object`) and is left behind on the
   next TrueNAS update. Check with
   `findmnt -T /mnt/POOL/superfan`, whose `SOURCE` must not be `boot-pool/…`.
   Inside it make `bundle/` and `state/`, owned by the `apps` user (568):
   `install -d -o 568 -g 568 /mnt/POOL/superfan/{bundle,state}`
2. Build the bundle and copy it over, by SSH as below or onto an SMB share:
   ```bash
   ./monitoring/superfan/build.py --out /tmp/superfan --nas-dir /mnt/POOL/superfan
   rsync -a --delete /tmp/superfan/ root@nas.lan:/mnt/POOL/superfan/bundle/
   ```
3. Create `/mnt/POOL/superfan/superfan.env` from
   `bundle/superfan.env.example`: `ANTHROPIC_API_KEY`, `SLACK_BOT_TOKEN`,
   `SLACK_CHANNEL`. Then `chown 568:568` it and `chmod 600` it. It sits next
   to `bundle/`, so `rsync --delete` never touches it.
4. In TrueNAS, go to **Apps → Discover Apps → ⋮ → Install via YAML**, name
   the app `superfan`, and paste `bundle/compose.yml`. The `--nas-dir` paths
   are already in it.

The first start pip-installs the `anthropic` SDK into `state/deps/`, which
takes a few seconds. Later starts reuse it. The install comes from
`deploy/requirements.txt`, where every package is pinned by version and
sha256 (`pip --require-hashes`), so a tampered or swapped wheel on PyPI
fails the install instead of running. To bump the SDK, regenerate that file
with the command in its header. The new file's hash names a new
`state/deps/` directory, so the next start installs it.

**Updating:**

| You changed | Then |
|---|---|
| `rules/` or `config.toml` rules | `build.py` + `rsync`. vmalert reloads its rules within a minute. |
| `superfan.py`, `deploy/requirements.txt`, or `config.toml` context | `build.py` + `rsync`, then restart the app (Apps → superfan → Restart). |
| `deploy/compose.yml` | `build.py`, then Apps → superfan → Edit and paste the new `compose.yml`. |

**Slack:** use a free workspace. Create an app at api.slack.com/apps, add the
`chat:write` bot scope, install it, `/invite` the bot to the channel, and use
the bot token (`xoxb-…`) and the channel ID.

## Try it by hand

Open a shell on the `superfan` container (Apps → superfan → Workloads →
Shell, or `sudo docker exec -it ix-superfan-superfan-1 sh` over SSH), then:

```bash
export PYTHONPATH=/state/deps/current
python /bundle/superfan.py ask "Why did ap-r3g log 42 warnings this week?" --dry-run
python /bundle/superfan.py review --dry-run
```

`--dry-run` prints the report instead of posting it. A run still calls the
API, so it still costs money. The agent's queries and token counts show in
the container log (Apps → superfan → Logs).

## Cost and privacy

- Only LLM runs cost money. vmalert, the health probes and the "cleared"
  replies are free. Runs are capped at `SUPERFAN_MAX_RUNS_PER_DAY` (default
  12, which includes the daily review). Beyond the cap, alerts are still
  posted, just without a diagnosis. Each run is limited to 15 tool round
  trips, and the system prompt and tools are prompt-cached.
- Defaults: `claude-sonnet-5-5` at `medium` effort. Override with
  `SUPERFAN_MODEL` / `SUPERFAN_EFFORT`.
- Before anything leaves the NAS, MAC addresses are replaced by the
  `[[hosts]]` name (`<printer>`) or a salted pseudonym (`mac-ed3410`), stable
  across runs. DHCP client hostnames are dropped from metric labels. IP
  addresses, AP names and log text are sent as-is.
