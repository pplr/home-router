#!/usr/bin/env python3
"""Flash the built sysupgrade image onto one (or all) running APs.

Usage:
    ./aps/deploy.py ax3600              # flash the AX3600 with its built image
    ./aps/deploy.py all                 # every AP, one at a time, in config.toml order
    ./aps/deploy.py all --build         # build each image first, then flash it
    ./aps/deploy.py r3g --dry-run       # run every check, flash nothing
    ./aps/deploy.py ax59u --yes         # skip the confirmation prompt

Every AP is preflighted (image checksum, board name, hostname) before
anything is flashed, and a rollout stops at the first AP that fails or
doesn't come back healthy. The flash is ``sysupgrade -n``: the AP's
configuration is whatever the image carries, so a hand edit on the
device is lost unless it was backported to config.toml first.

Stdlib only. The work lives in ``apbuild/deploy.py``.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Sequence

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from apbuild.config import ConfigError, FleetConfig
from apbuild.deploy import DeployError, flash, preflight, targets
from apbuild.invoke import BuildError, build_one
from apbuild.secrets import MissingSecretError


def main(argv: Sequence[str] | None = None) -> int:
    try:
        fleet = FleetConfig.load()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3

    parser = argparse.ArgumentParser(
        description="Flash built OpenWrt sysupgrade images onto the home APs.",
        epilog=f"APs (config.toml order = rollout order): {', '.join(fleet.aps)}",
    )
    parser.add_argument("ap", choices=[*fleet.aps, "all"],
                        help="Which AP to flash (or 'all', one after another).")
    parser.add_argument("--build", action="store_true",
                        help="Build each image first (same as ./aps/build.py <ap>).")
    parser.add_argument("--dry-run", action="store_true",
                        help="Run all preflight checks, flash nothing.")
    parser.add_argument("--yes", action="store_true",
                        help="Don't ask for confirmation.")
    args = parser.parse_args(argv)

    specs = targets(fleet, args.ap)
    try:
        if args.build:
            for spec in specs:
                build_one(spec.name, fleet)
        # Preflight everything before flashing anything: a rollout that
        # stops halfway because the third AP has no image is worse than
        # one that never starts.
        plans = [preflight(spec) for spec in specs]
    except MissingSecretError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (ConfigError, BuildError, DeployError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 4

    print("Plan:")
    for p in plans:
        s = p["spec"]
        print(f"  {s.name:8} {s.hostname:10} {s.management_ip:10}  OpenWrt {p['from']} → {s.version}"
              f"  ({p['image'].name}, built {p['age_h']:.0f} h ago)")
    if args.dry_run:
        print("Dry run: every check passed, nothing flashed.")
        return 0
    if not args.yes:
        try:
            answer = input("Flash with sysupgrade -n (wipes on-device config)? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return 1

    for i, p in enumerate(plans):
        try:
            flash(p)
        except DeployError as exc:
            left = [q["spec"].name for q in plans[i + 1:]]
            print(f"error: {exc}", file=sys.stderr)
            if left:
                print(f"Stopped; not flashed: {', '.join(left)}", file=sys.stderr)
            return 5
    return 0


if __name__ == "__main__":
    sys.exit(main())
