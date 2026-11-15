"""Flash a built sysupgrade image onto a running AP and check it came back.

The image is the one ``build_one`` left in ``aps/build/<ap>/out/`` for the
version in config.toml (``out/`` keeps older builds, so it is named
exactly, never globbed). Each step refuses to go on if the previous one
looks wrong — flashing the wrong board or a truncated file is the one
mistake that needs a serial console to undo:

1. local: the image exists and matches the build's ``sha256sums``;
2. device: the board name matches the build profile
   (``xiaomi,ax3600`` ↔ ``xiaomi_ax3600``) and the hostname matches;
3. upload over SSH (dropbear has no SFTP), re-hash on the device, and
   ``sysupgrade -T -n`` to let OpenWrt validate the image for this board;
4. ``sysupgrade -n`` — the overlay is wiped, the image carries the
   whole configuration;
5. wait for the AP to drop off and come back, then check the OpenWrt
   version, hostname, and that every enabled radio is up. 5 GHz radios on
   DFS channels sit out a 60 s CAC first, hence the generous timeout.

Connectivity to the AP being flashed is lost on purpose, and if this
machine is on Wi-Fi through that AP it roams elsewhere meanwhile; every
wait is a poll that tolerates SSH failing.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path

from .config import APSpec, FleetConfig

REMOTE_IMAGE = "/tmp/sysupgrade.bin"

SSH_OPTS = (
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=5",
    "-o", "ServerAliveInterval=5",
    "-o", "ServerAliveCountMax=3",
)

DOWN_TIMEOUT = 180    # sysupgrade -n takes a while to unmount and reboot
UP_TIMEOUT = 420      # flash + boot, slowest on the R3G's NAND
RADIO_TIMEOUT = 240   # covers the 60 s DFS CAC with margin
POLL = 5


class DeployError(Exception):
    pass


def image_path(spec: APSpec) -> Path:
    return spec.out_dir / (
        f"openwrt-{spec.version}-{spec.target.replace('/', '-')}-"
        f"{spec.profile}-squashfs-sysupgrade.bin"
    )


def preflight(spec: APSpec) -> dict:
    """Check the image locally and the device remotely; return the plan line."""

    image = image_path(spec)
    if not image.is_file():
        raise DeployError(f"{spec.name}: no image at {image} — run ./aps/build.py {spec.name}")
    digest = _sha256(image)
    sums = spec.out_dir / "sha256sums"
    if sums.is_file():
        listed = {
            line.split()[1].lstrip("*"): line.split()[0]
            for line in sums.read_text().splitlines() if len(line.split()) == 2
        }
        if listed.get(image.name) not in (None, digest):
            raise DeployError(f"{spec.name}: {image.name} doesn't match {sums}")

    board = _board(spec)
    want_board = spec.profile
    if board["board_name"].replace(",", "_") != want_board:
        raise DeployError(
            f"{spec.name}: {spec.management_ip} is a {board['board_name']!r}, "
            f"not the {want_board!r} this image is for"
        )
    if board["hostname"] != spec.hostname:
        raise DeployError(
            f"{spec.name}: {spec.management_ip} calls itself {board['hostname']!r}, "
            f"expected {spec.hostname!r}"
        )
    return {
        "spec": spec,
        "image": image,
        "digest": digest,
        "from": board["release"]["version"],
        "age_h": (time.time() - image.stat().st_mtime) / 3600,
    }


def flash(plan: dict) -> None:
    spec: APSpec = plan["spec"]
    tag = f"[deploy] {spec.name}"

    print(f"{tag}: uploading {plan['image'].name}")
    with plan["image"].open("rb") as f:
        _ssh(spec, f"cat > {REMOTE_IMAGE}", stdin=f)
    remote = _ssh(spec, f"sha256sum {REMOTE_IMAGE}").split()[0]
    if remote != plan["digest"]:
        _ssh(spec, f"rm -f {REMOTE_IMAGE}", check=False)
        raise DeployError(f"{spec.name}: upload corrupted (sha256 {remote} on the device)")

    # -n here too: without it the test assumes the config is kept and fails
    # on a config-format change (swconfig→DSA, compat_version 1.0→1.1)
    # that sysupgrade -n doesn't care about.
    test = _ssh(spec, f"sysupgrade -T -n {REMOTE_IMAGE} 2>&1", check=False, rc=True)
    if test[0] != 0:
        _ssh(spec, f"rm -f {REMOTE_IMAGE}", check=False)
        raise DeployError(f"{spec.name}: sysupgrade -T rejected the image:\n{test[1].strip()}")

    print(f"{tag}: sysupgrade -n (configuration comes from the image)")
    # The connection dies as the AP goes down; any exit status is fine as
    # long as it then actually reboots, which the next wait checks.
    _ssh(spec, f"sysupgrade -n {REMOTE_IMAGE}", check=False, timeout=60)

    _wait(lambda: not _reachable(spec), DOWN_TIMEOUT, f"{tag}: waiting for it to go down")
    _wait(lambda: _reachable(spec), UP_TIMEOUT, f"{tag}: waiting for it to come back")

    board = _board(spec)
    if board["release"]["version"] != spec.version or board["hostname"] != spec.hostname:
        raise DeployError(
            f"{spec.name}: came back as {board['hostname']} on OpenWrt "
            f"{board['release']['version']}, expected {spec.hostname} on {spec.version}"
        )
    _wait(lambda: _radios_up(spec), RADIO_TIMEOUT, f"{tag}: waiting for the radios")
    channels = _ssh(
        spec,
        "for d in $(iw dev | awk '/Interface/{print $2}' | grep -- '-ap0$'); do "
        "iw dev $d info | awk -v d=$d '/channel/{print d\": ch \"$2\", \"$6\" \"$7}'; done",
        check=False,
    )
    print(f"{tag}: OK — OpenWrt {spec.version}, {spec.hostname}")
    for line in channels.strip().splitlines():
        print(f"{tag}:   {line}")


# ---- helpers ------------------------------------------------------------


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _ssh(spec: APSpec, cmd: str, *, stdin=None, check: bool = True,
         rc: bool = False, timeout: int = 120):
    try:
        p = subprocess.run(
            ["ssh", *SSH_OPTS, f"root@{spec.management_ip}", cmd],
            stdin=stdin if stdin is not None else subprocess.DEVNULL,
            capture_output=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        if check:
            raise DeployError(f"{spec.name}: ssh timed out running {cmd!r}") from None
        return (255, "") if rc else ""
    out = p.stdout.decode(errors="replace") + (p.stderr.decode(errors="replace") if rc else "")
    if check and p.returncode != 0:
        raise DeployError(
            f"{spec.name}: ssh {cmd!r} failed ({p.returncode}): "
            f"{p.stderr.decode(errors='replace').strip()}"
        )
    return (p.returncode, out) if rc else out


def _board(spec: APSpec) -> dict:
    return json.loads(_ssh(spec, "ubus call system board"))


def _reachable(spec: APSpec) -> bool:
    return _ssh(spec, "true", check=False, rc=True, timeout=15)[0] == 0


def _radios_up(spec: APSpec) -> bool:
    out = _ssh(spec, "ubus call network.wireless status", check=False)
    try:
        status = json.loads(out)
    except json.JSONDecodeError:
        return False
    return all(r.get("up") for r in status.values() if not r.get("disabled"))


def _wait(cond, timeout: int, what: str) -> None:
    print(f"{what} …", flush=True)
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise DeployError(f"{what}: gave up after {timeout} s")
        time.sleep(POLL)


def targets(fleet: FleetConfig, which: str) -> list[APSpec]:
    """``all`` = config.toml order, so the order in the file is the rollout order."""

    return list(fleet.aps.values()) if which == "all" else [fleet.aps[which]]
