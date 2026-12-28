#!/usr/bin/env python3
"""Generate the superfan deploy bundle: vmalert rules + the agent's network context.

Usage:
    ./monitoring/superfan/build.py --out DIR --nas-dir /mnt/POOL/superfan

The bundle is what runs on the NAS as a TrueNAS SCALE custom app (see
README.md): ``compose.yml`` (the app YAML, with ``--nas-dir`` filled in as
its host paths), ``superfan.py``, the vmalert rule files under
``rules/{metrics,logs}/``, ``context.md`` (the network model the agent's
system prompt is built from) and ``known-macs.json`` (which MACs the redactor
may name instead of hash). It is rsynced to ``<nas-dir>/bundle/``.

Rules come from two places. The generated ones below take their per-AP,
per-SSID and DHCP-pool facts from repo-root ``config.toml`` through the same
parsers the AP and router builds use, so adding an AP only needs a rebuild.
Hand-reviewed rules — typically the agent's own proposals from its daily
review — live in ``rules/metrics/*.yml`` and ``rules/logs/*.yml`` next to this
script and are copied verbatim.

Rule files are written as JSON, which is valid YAML, so this stays stdlib-only.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
sys.path.insert(0, str(REPO_ROOT / "aps"))

from apbuild.config import CONFIG_PATH, ConfigError, FleetConfig  # noqa: E402
from routerbuild.config import NetworkConfig  # noqa: E402

ROUTER = 'instance="home-router"'

BAND_NAMES = {"2g": "2.4 GHz", "5g": "5 GHz", "6g": "6 GHz", "60g": "60 GHz"}

# Router entries come from journald (_HOSTNAME, SYSLOG_IDENTIFIER), AP entries
# from RFC3164 syslog (hostname, app_name) — fold both into `host`/`source`,
# exactly as the Grafana Logs dashboard does.
HOST_SOURCE = ('format "<_HOSTNAME><hostname>" as host'
               ' | format "<SYSLOG_IDENTIFIER><app_name>" as source')


def rule(name: str, expr: str, summary: str, *, severity: str = "warning",
         for_: str | None = None, **labels: str) -> dict:
    r = {"alert": name, "expr": expr,
         "labels": {"severity": severity, **labels},
         "annotations": {"summary": summary}}
    if for_:
        r["for"] = for_
    return r


# --------------------------------------------------------------------------
# Metric rules (vmalert → router VictoriaMetrics)
# --------------------------------------------------------------------------

def metric_groups(fleet: FleetConfig, net: NetworkConfig) -> list[dict]:
    R = ROUTER
    fs = lambda mp: f'{R},mountpoint="{mp}"'  # noqa: E731
    router = [
        rule("TargetDown", "up == 0", "{{ $labels.instance }} is not answering scrapes",
             severity="critical", for_="5m"),
        rule("WanLinkDown", f'node_network_up{{{R},device="wan0"}} == 0',
             "wan0 (Freebox uplink) has no carrier", severity="critical", for_="1m"),
        # A faulty link is up, drops and recovers within seconds; a sleeping
        # device (the Switch 2 on ap-ax59u) is down and blips up for 10-20 s,
        # ~150 changes/day. So count only the changes in minutes that start and
        # end with carrier up. Blind spot: outages longer than a minute.
        rule("LinkFlapping",
             'sum_over_time((increase(node_network_carrier_changes_total{device!~"lo|br-.*|.*[.].*"}[1m])'
             " and on (instance, device) node_network_carrier == 1"
             " and on (instance, device) (node_network_carrier offset 1m) == 1)[1h:1m]) > 8",
             "{{ $labels.instance }} {{ $labels.device }} keeps dropping and recovering within a minute:"
             " {{ $value }} carrier changes in 1h"),
        rule("InterfaceErrors",
             'sum by (instance, device) (increase({__name__=~"node_network_(receive|transmit)_errs_total"}[15m])) > 10',
             "{{ $labels.instance }} {{ $labels.device }}: {{ $value }} rx/tx errors in 15m"),
        rule("FilesystemAlmostFull",
             f'100 * (1 - node_filesystem_avail_bytes{{{R},mountpoint=~"/|/data"}}'
             f' / node_filesystem_size_bytes{{{R},mountpoint=~"/|/data"}}) > 90',
             "router {{ $labels.mountpoint }} is {{ $value | printf \"%.0f\" }}% full", for_="15m"),
        rule("DataFillsInTwoWeeks",
             f'predict_linear(node_filesystem_avail_bytes{{{fs("/data")}}}[1d], 14 * 86400) < 0',
             "router /data will be full within two weeks at the current growth rate", for_="1h"),
        # The 8 GB Innodisk mSATA (MLC, no TRIM) behind ssd-wear-metrics.
        # 2026-11: average erase count 752 of 3,000 rated after 3.8 years
        # powered on; writes cut from ~4.4 GB/day by a 1 min VM/VL flush.
        rule("SsdSmartFailed", f"router_ssd_smart_passed{{{R}}} == 0",
             "router SSD fails its SMART overall-health self-assessment", severity="critical"),
        rule("SsdMediaErrors",
             f'router_ssd_smart_attribute_raw{{{R},id=~"5|176|197|235"}} > 0',
             "router SSD attribute {{ $labels.id }} is {{ $value }} (reallocated / uncorrectable /"
             " pending / grown bad blocks): flash is starting to fail"),
        rule("SsdWearHigh",
             f'router_ssd_erase_count{{{R},stat="average"}}'
             f" / on (instance, device) router_ssd_rated_erase_cycles{{{R}}} > 0.8",
             "router SSD has used {{ $value | humanizePercentage }} of its rated erase cycles"),
        rule("SsdWearMetricsStale",
             f'(time() - node_textfile_mtime_seconds{{{R},file=~".*/ssd-wear[.]prom"}} > 3 * 3600)'
             f' or absent(node_textfile_mtime_seconds{{{R},file=~".*/ssd-wear[.]prom"}})',
             "router SSD SMART export (ssd-wear-metrics.timer) has not run for 3 h", for_="30m"),
        rule("SsdHeavyWrites",
             f'increase(node_disk_written_bytes_total{{{R},device="sda"}}[1d]) > 2e9',
             "router SSD took {{ $value | humanize1024 }}B in the last 24 h — a write-amplification"
             " regression (VictoriaMetrics/VictoriaLogs flush interval?)", severity="info", for_="1h"),
        rule("MemoryLow", "node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes < 0.1",
             "{{ $labels.instance }} has under 10% memory available", for_="15m"),
        rule("OomKill", "increase(node_vmstat_oom_kill[15m]) > 0",
             "{{ $labels.instance }}: the kernel OOM-killed a process"),
        rule("ConntrackNearlyFull",
             f"node_nf_conntrack_entries{{{R}}} / node_nf_conntrack_entries_limit{{{R}}} > 0.85",
             "router conntrack table is {{ $value | humanizePercentage }} full", severity="critical",
             for_="5m"),
        rule("ApuHot", f"max by (instance) (node_hwmon_temp_celsius{{{R}}}) > 85",
             "router APU at {{ $value }} °C", for_="10m"),
        rule("ClockUnsynced", f"node_timex_sync_status{{{R}}} == 0",
             "router clock is not synchronised (chrony)", for_="30m"),
        rule("SoftnetDrops", f"sum by (instance) (rate(node_softnet_dropped_total{{{R}}}[5m])) > 0",
             "router is dropping packets in softnet (CPU can't keep up)", for_="15m"),
        rule("Rebooted", "time() - node_boot_time_seconds < 900",
             "{{ $labels.instance }} booted less than 15 minutes ago", severity="info"),
    ]
    for bridge, pool in (("br-lan", net.router.dhcp_lan.pool_size),
                         ("br-iot", net.router.dhcp_iot.pool_size)):
        router.append(rule(
            "DhcpPoolNearlyFull",
            f'count(router_dhcp_lease_expiry_timestamp_seconds{{{R},bridge="{bridge}"}} > time())'
            f" > {int(0.9 * pool)}",
            f"{bridge}: {{{{ $value }}}} active leases for a {pool}-address pool",
            bridge=bridge))

    aps = [
        rule("WeakClientSignal", 'wifi_station_signal_dbm{job="aps"} < -80',
             "a client on {{ $labels.instance }} {{ $labels.ifname }} has sat below −80 dBm for 30m",
             severity="info", for_="30m"),
    ]
    # Every SSID is broadcast on every enabled radio, so each AP should
    # expose (enabled radios × SSIDs) phy<r>-ap<n> VAPs. A missing one means
    # a radio failed to come up. TargetDown covers the AP being gone.
    n_ssids = len(fleet.common.ssids)
    for ap in sorted(fleet.aps.values(), key=lambda a: a.hostname):
        radios = [r for r in ap.radios if not r.disabled]
        want = len(radios) * n_ssids
        bands = ", ".join(BAND_NAMES.get(r.band or "", r.band or "?") for r in radios)
        aps.append(rule(
            "ApVapMissing",
            f'count(node_network_transmit_bytes_total{{job="aps",instance="{ap.hostname}",'
            f'device=~"phy[0-9]+-ap[0-9]+"}}) < {want}',
            f"{ap.hostname} exposes {{{{ $value }}}} of {want} Wi-Fi VAPs ({bands} × {n_ssids} SSIDs)",
            for_="10m", instance=ap.hostname))
        # A DFS radar hit moves the radio to another channel, and hostapd
        # never moves back by itself, so a radio that stays off the plan
        # in config.toml needs a `wifi reload` (or a channel-plan change
        # if radar keeps recurring). The wifi_survey collector labels the
        # radio by its UCI name, radio<index in config.toml>.
        for r in ap.radios:
            if r.disabled:
                continue
            aps.append(rule(
                "ApOffPlannedChannel",
                f'max by (instance, radio, channel) (wifi_survey_active_milliseconds_total'
                f'{{job="aps",instance="{ap.hostname}",radio="radio{r.index}",channel!="{r.channel}"}})',
                f"{ap.hostname} {BAND_NAMES.get(r.band or '', r.band)} is on channel"
                f" {{{{ $labels.channel }}}} instead of the planned {r.channel}",
                for_="1h", instance=ap.hostname))
    aps.append(rule(
        "ApChannelBusy",
        '100 * sum by (instance, radio, channel) (rate(wifi_survey_busy_milliseconds_total{job="aps"}[15m]))'
        ' / sum by (instance, radio, channel) (rate(wifi_survey_active_milliseconds_total{job="aps"}[15m])) > 60',
        "{{ $labels.instance }} channel {{ $labels.channel }} has been {{ $value | printf \"%.0f\" }}% busy for 30m",
        severity="info", for_="30m"))

    return [{"name": "router", "interval": "1m", "rules": router},
            {"name": "aps", "interval": "1m", "rules": aps}]


# --------------------------------------------------------------------------
# Log rules (vmalert type=vlogs → router VictoriaLogs)
# --------------------------------------------------------------------------

def log_groups() -> list[dict]:
    # vmalert restricts each query to the group interval (`_time:5m`), so the
    # thresholds below are per 5 minutes.
    hs = HOST_SOURCE
    return [{"name": "logs", "type": "vlogs", "interval": "5m", "rules": [
        rule("SevereLogs",
             f'level:in("emerg","alert","crit") | {hs} | stats by (host, source) count() as lines',
             "{{ $labels.host }} {{ $labels.source }} logged {{ $value }} crit/alert/emerg lines",
             severity="critical"),
        rule("ErrorBurst",
             f"level:error | {hs} | stats by (host, source) count() as lines | filter lines:>20",
             "{{ $labels.host }} {{ $labels.source }} logged {{ $value }} errors in 5m"),
        rule("UnitFailed",
             '_HOSTNAME:home-router SYSLOG_IDENTIFIER:systemd "Failed with result"'
             " | stats by (UNIT) count() as failures",
             "router unit {{ $labels.UNIT }} failed"),
        rule("SshAuthFailures",
             '(SYSLOG_IDENTIFIER:~"^sshd" OR app_name:dropbear)'
             ' ("Failed password" OR "Invalid user" OR "Bad password" OR "nonexistent user")'
             f" | {hs} | stats by (host) count() as failures | filter failures:>10",
             "{{ $labels.host }}: {{ $value }} failed SSH logins in 5m"),
        rule("KernelTrouble",
             '(SYSLOG_IDENTIFIER:kernel OR app_name:kernel)'
             ' _msg:~"(?i)(oom-killer|segfault|hung task|i/o error|ext4-fs error|call trace|watchdog)"'
             f" | {hs} | stats by (host) count() as lines",
             "{{ $labels.host }} kernel reported {{ $value }} worrying lines"),
        # Covers radar during CAC too: hostapd logs DFS-RADAR-DETECTED
        # before picking a new channel either way.
        rule("ApRadarDetected",
             'app_name:hostapd "DFS-RADAR-DETECTED"'
             " | extract 'freq=<freq> ' | stats by (hostname, freq) count() as hits",
             "{{ $labels.hostname }} detected radar on {{ $labels.freq }} MHz and left the channel"),
    ]}]


# --------------------------------------------------------------------------
# The agent's network model
# --------------------------------------------------------------------------

def context_md(fleet: FleetConfig, net: NetworkConfig, groups: list[dict]) -> str:
    r = net.router
    ssids = ", ".join(
        f"`{s.name}` ({s.network}{', 802.11r/k/v + usteer' if s.roaming else ''})"
        for s in fleet.common.ssids
    )
    lines = [
        "# Home network",
        "",
        "## Topology",
        "",
        "- **home-router** (Fujitsu Futro S920, Yocto, systemd): `wan0` → Freebox (DHCPv4 + SLAAC),"
        " `lan0`/`lan1` bridged into `br-lan`; VLAN 30 sub-interfaces into `br-iot`; VLAN 100"
        " (`wan0.100`, `lan[01].100`) ferried at L2 through `br-iptv` for the Freebox Player.",
        f"- `br-lan` {r.lan_ipv4}/{r.lan_subnet.prefixlen} (trusted), `br-iot` {r.iot_ipv4}/{r.iot_subnet.prefixlen}"
        " (untrusted: may reach WAN, router DHCP/DNS and the NAS's DLNA on tcp/8200 only).",
        f"- DHCP pools: br-lan {r.dhcp_lan.pool_size} addresses, br-iot {r.dhcp_iot.pool_size}.",
        "- IPv6: two static /64s delegated by the Freebox, router sends RAs; IPv4 NAT via networkd.",
        "- DNS: systemd-resolved with DoT upstream; NTP: chrony; firewall: nftables (drop by default).",
        "- A/B rootfs updates with RAUC; persistent state on `/data` (journal, leases, VM/VL databases).",
        "",
        "## Access points (OpenWrt, no firewall, no DHCP — pure bridges)",
        "",
    ]
    for ap in sorted(fleet.aps.values(), key=lambda a: a.hostname):
        radios = ", ".join(f"phy{x.index} {BAND_NAMES.get(x.band or '', x.band)} ch{x.channel}"
                           for x in ap.radios if not x.disabled)
        lines.append(f"- **{ap.hostname}** {ap.management_ip} — {ap.profile}, OpenWrt {ap.version}; {radios}")
    lines += [
        "",
        f"SSIDs on every enabled radio: {ssids}. VAP `phy<radio>-ap<n>`: n is the SSID index in that order. "
        "In hostapd logs `auth_alg=ft` is a fast (802.11r) roam, `open` a PMKSA-cache reconnect, `sae` a full handshake."
        " `nl80211: kernel reports: key addition failed` a few ms before an `auth_alg=ft` connect is expected:"
        " ~90% of FT roams log it (none before 802.11r went live on 2026-11-15) and the STA connects anyway.",
        "Placement: ap-ax3600 1st floor (home office), ap-ax59u ground floor, ap-r3g basement."
        " The house is in Verson, near Caen-Carpiquet airport. 5 GHz channels 52-144 are DFS: hostapd logs"
        " `DFS-CAC-START`/`DFS-CAC-COMPLETED` (60 s listen at radio start) and `DFS-RADAR-DETECTED` /"
        " `DFS-NEW-CHANNEL` when radar forces a move; it does not return to the planned channel by itself."
        " Channels 149-165 are capped at 25 mW in France, which is why they are not used.",
        f"Uplink port to the router on each AP: `{fleet.common.uplink.trunk_port_alias}`.",
        "",
        "## Other hosts",
        "",
    ]
    for h in net.hosts:
        lines.append(f"- **{h.name}** {h.ipv4} on {h.vlan}" + (" (DHCP reservation)" if h.mac else ""))
    lines += [
        "",
        "Grafana (dashboards Router Overview, Router Network, Access Points, Logs) runs on the NAS.",
        "",
        "## Data you can query",
        "",
        "**Metrics** (VictoriaMetrics, PromQL/MetricsQL, 30 s scrape, 12-month retention):",
        "",
        '- `instance="home-router"` (job `router`): full node_exporter — `node_network_*{device=...}`,'
        " `node_filesystem_*{mountpoint=\"/\"|\"/data\"}`, `node_nf_conntrack_*`, `node_timex_*`,"
        " `node_hwmon_temp_celsius`, `node_softnet_*`, `node_arp_entries{device=\"br-…\"}`.",
        "- `router_dhcp_lease_expiry_timestamp_seconds{bridge,address,mac}`: one series per lease,"
        " value = absolute expiry (active when `> time()`).",
        "- Router SSD (8 GB Innodisk mSATA 3ME, MLC, no TRIM; hourly SMART export): `router_ssd_info`,"
        " `router_ssd_smart_passed`, `router_ssd_power_on_hours`, `router_ssd_erase_count{stat=\"average\"|\"max\"}`"
        " vs `router_ssd_rated_erase_cycles` (3000), `router_ssd_smart_attribute_raw{id,name}` (Innodisk ids:"
        " 170 bad blocks, 173 erase count, 176 uncorrectable, 235 grown bad blocks). Write volume:"
        " `node_disk_written_bytes_total{device=\"sda\"}`: ~1 GB/day since the 1 min VM/VL flush went in on"
        " 2026-11-15 (~4.2 GB/day before). That is ext4 journal commits and fsyncs (~0.4 flushes/s), not data:"
        " VM itself writes ~65 MB/day and VL ~1 MB/day. Wear runs at ~1.3 erase cycles/day"
        " (`router_ssd_erase_count` average 754 → 766 over 16–25 Nov 2026).",
        '- `job="aps"`, `instance=<AP hostname>`: prometheus-node-exporter-lua — `node_*` basics,'
        " `node_network_*{device=...}`, `wifi_stations{ifname}`, `wifi_station_signal_dbm{ifname,mac}`,"
        " `wifi_station_expected_throughput_kilobits_per_second`, `wifi_station_inactive_milliseconds`.",
        "- `wifi_survey_{active,busy,receive,transmit}_milliseconds_total{radio,band,channel,frequency}`"
        " and `wifi_survey_noise_dbm`: the in-use channel's survey per radio (`radio` = `radio<config index>`)."
        " Busy % = rate(busy) / rate(active); counters restart on a channel change. The `channel` label"
        " shows where a radio really is — compare it with the planned channel above.",
        "",
        "**Logs** (VictoriaLogs, LogsQL):",
        "",
        "- Router journald: `_HOSTNAME:home-router`, `SYSLOG_IDENTIFIER`, `_SYSTEMD_UNIT`, `UNIT`"
        " (on systemd job messages), `level`, `_msg`.",
        "- AP syslog: `hostname:<AP hostname>`, `app_name` (hostapd, dropbear, kernel, netifd, …), `level`, `_msg`.",
        f"- Fold both with `| {HOST_SOURCE}` and then use `host`/`source`.",
        "- `level` is normalised for both: emerg, alert, crit, error, warning, notice, info, debug.",
        "",
        "## Existing vmalert rules",
        "",
    ]
    for g in groups:
        kind = "LogsQL" if g.get("type") == "vlogs" else "PromQL"
        names = sorted({x["alert"] for x in g["rules"]})
        lines.append(f"- `{g['name']}` ({kind}, every {g['interval']}): {', '.join(names)}")
    lines += [
        "",
        "## Known quirks (not incidents)",
        "",
        "- Small rx drop rates on bridges are frames for protocols nobody listens to.",
        "- `wan0` counters include IPTV (VLAN 100); `br-iptv` has no IP on purpose.",
        "- APs bake one shared dropbear host key; the router pushes LuCI certs daily (futro-ap-certs).",
        "- hostapd logs every (re)association; clients roaming between APs are normal.",
        "- A wired port that is mostly down and comes up for 10-20 s several times an hour is a sleeping device"
        " (e.g. the Nintendo Switch 2 on ap-ax59u `lan1`), not a bad cable. A bad cable is the reverse:"
        " mostly up, with drops of a few seconds. Compare `avg_over_time(node_network_carrier[1h])`"
        " and the kernel's `Link is Up`/`Link is Down` timestamps.",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------

def write_rules(path: Path, groups: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Generated by monitoring/superfan/build.py — do not edit.\n"
                    + json.dumps({"groups": groups}, indent=2, ensure_ascii=False) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True, help="write the deploy bundle into this directory")
    parser.add_argument("--nas-dir", required=True,
                        help="dataset directory on the NAS holding bundle/, state/ and superfan.env")
    args = parser.parse_args()
    nas_dir = args.nas_dir.rstrip("/")
    if not nas_dir.startswith("/mnt/"):
        parser.error("--nas-dir must be a host path under /mnt/ (a TrueNAS dataset)")

    try:
        fleet = FleetConfig.load()
        net = NetworkConfig.load(CONFIG_PATH)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3

    metrics, logs = metric_groups(fleet, net), log_groups()
    out = args.out
    for kind in ("metrics", "logs"):
        d = out / "rules" / kind
        if d.is_dir():
            shutil.rmtree(d)
    write_rules(out / "rules" / "metrics" / "generated.yml", metrics)
    write_rules(out / "rules" / "logs" / "generated.yml", logs)
    for kind in ("metrics", "logs"):
        for src in sorted((HERE / "rules" / kind).glob("*.yml")):
            shutil.copy2(src, out / "rules" / kind / src.name)

    (out / "context.md").write_text(context_md(fleet, net, metrics + logs))
    macs = {h.mac.lower(): h.name for h in net.hosts if h.mac}
    (out / "known-macs.json").write_text(json.dumps(macs, indent=2) + "\n")
    for name in ("superfan.py", "deploy/superfan.env.example", "deploy/requirements.txt"):
        shutil.copy2(HERE / name, out / Path(name).name)
    compose = (HERE / "deploy" / "compose.yml").read_text().replace("@NAS_DIR@", nas_dir)
    (out / "compose.yml").write_text(compose)
    print(f"bundle written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
