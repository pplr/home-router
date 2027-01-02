# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Minimal Yocto Wrynose (6.0) image for a Fujitsu Futro S920 home router.

**Target hardware:** Fujitsu Futro S920 — AMD GX-222GC (x86-64), 4GB RAM, 8GB mSATA SSD, 3 NICs.

## Build Commands

On NixOS, first enter the dev shell: `nix develop` (or `nix run . -- -c '<cmd>'` for one-shot commands). `flake.nix` builds a `buildFHSEnv` (bubblewrap) sandbox rather than a plain `mkShell`, because bitbake's HOSTTOOLS/uninative and the OpenWrt Image Builder assume a conventional `/usr/bin` + `/lib` layout. It also sets a UTF-8 `LOCALE_ARCHIVE` (bitbake refuses to start without one) and `OVMF_FW` for `scripts/run-qemu.sh`. Since it's a sandboxed sub-shell, it can't be loaded by direnv's `use flake`. If bitbake reports a missing HOSTTOOLS binary or Python module, add it to `targetPkgs`.

Dev-shell constraints (several fixes ported from [OSSystems/yocto-env.nix](https://github.com/OSSystems/yocto-env.nix)):

- **nixpkgs pin vs uninative:** the shell's glibc must not exceed `UNINATIVE_MAXGLIBCVERSION` (`meta/conf/distro/include/yocto-uninative.inc`, 2.43 for Wrynose), or bitbake disables uninative and native sstate stops matching the Yocto mirror. Hence `nixos-26.05` (glibc 2.42), not unstable. Re-check on every nixpkgs bump.
- **`NIX_DONT_SET_RPATH_<salt>` via `BBPOSTCONF`:** Nix's ld wrapper adds a RUNPATH to its own glibc; native tools linked against uninative's `ld.so` then load Nix's `libc.so.6` and die (`undefined symbol: __nptl_change_stack_perm`, i.e. configure's "cannot run C compiled programs"). The flake hands bitbake a generated conf that exports the opt-out and lists it in `BB_BASEHASH_IGNORE_VARS`. A plain shell export isn't enough: `BB_ENV_PASSTHROUGH_ADDITIONS` copies a variable into the datastore but does not export it to tasks. Keeping this out of `local.conf` keeps that file host-neutral.
- **`/etc/{passwd,group,shadow}`:** buildFHSEnv symlinks them to the host's, which breaks `groupadd --root` (ELOOP) and lacks the standard accounts. The flake binds writable copies (Debian system accounts + the invoking user) and mounts a tmpfs over `/run/nscd`, since glibc otherwise asks the host's nscd and never reads the files.
- **`glibc.dev` + `linuxHeaders`:** perl-native's `Errno_pm.PL` needs a real `/usr/include/errno.h`.
- **`gcc-ar`/`gcc-nm`/`gcc-ranlib`:** Nix's gcc wrapper omits them; the flake links them from the unwrapped gcc. `gcc-ar` is in `HOSTTOOLS_NONFATAL`, so its absence is silent until u-boot-tools-native fails with `gcc-ar: command not found`.
- **`~/.ssh/config` from home-manager:** it is a symlink into the root-owned `/nix/store`, and inside the sandbox root is unmapped (shows as `nobody`), so ssh refuses it with `Bad owner or permissions on ~/.ssh/config`. The flake copies it (mode 600, yours) next to the `passwd` copy and `--ro-bind-try`s the copy over the link's final target — bwrap won't mount on a symlink. No copy, no bind when the config is already yours.
- **`FAKEROOTDONTTRYCHOWN=1`:** the OpenWrt Image Builder runs `apk add` under fakeroot, which still tries the real `chown` and swallows only `EPERM`. In the bwrap user namespace only the invoking uid is mapped, so chown to root returns `EINVAL` instead, and `./aps/build.py` dies with `failed to preserve …: owner` on every file (`Error 99` from `package_install`).

```bash
# Initialize build environment (must be run in each new shell)
source ./layers/openembedded-core/oe-init-build-env build

# Build the image
bitbake core-image-minimal
```

Note: `oe-init-build-env` changes the working directory to `build/`. Requires ~50-100 GB disk space.

## Architecture

- **layers/** — Yocto/OE layers:
  - `openembedded-core` — core metadata and `oe-init-build-env` script (git submodule, `wrynose` branch)
  - `meta-yocto` — Poky distro policy (`meta-poky`) and BSP (`meta-yocto-bsp`) (git submodule, `wrynose` branch)
  - `bitbake` — build engine (git submodule, `wrynose` branch)
  - `meta-rauc` — RAUC update framework layer (git submodule, `master` branch)
  - `meta-futro-s920` — custom BSP layer for the Fujitsu Futro S920 (checked in, not a submodule)
- **build/conf/** — build configuration (checked in):
  - `local.conf` — machine (`futro-s920` default), distro (`poky`), paths, sstate mirrors
  - `bblayers.conf` — active layers: `meta`, `meta-poky`, `meta-yocto-bsp`, `meta-rauc`, `meta-futro-s920`
- **downloads/**, **sstate-cache/** — gitignored build caches

## Key Configuration

- `MACHINE` is set to `futro-s920` — custom machine config using `corei7-64` tune (SSE4.2, no AVX2) with EFI boot.
- `INIT_MANAGER` is set to `systemd` — provides dependency-based boot ordering and native service management.
- `DL_DIR` and `SSTATE_DIR` are configured to `../downloads` and `../sstate-cache` (repo-relative, outside `build/`).
- Yocto Project sstate mirror and hash equivalence server are enabled for faster builds.
- `DISTRO_FEATURES` includes `rauc` for A/B update support.

## A/B Update System (RAUC)

The image uses RAUC for safe, atomic A/B partition updates with automatic rollback.

**Only the rootfs slots are in the A/B scheme.** A RAUC bundle (`RAUC_BUNDLE_SLOTS = "rootfs"`; `system.conf` defines only `slot.rootfs.0`/`.1`) writes the new kernel+rootfs to the inactive slot and swaps — nothing else. The **bootloader (`barebox.efi`) and `state.dtb` live on the ESP (partition 1), and the bootchooser state lives on partition 2; neither is touched by RAUC.** There is no `[slot.bootloader.*]` and no install hook. Consequence: a Yocto upgrade that bumps barebox (e.g. Whinlatter `2025.09` → Wrynose `2026.04`) rebuilds barebox into `tmp/deploy/` but that binary **never reaches a device via `rauc install`** — the device keeps running the barebox already on its ESP. The new barebox only lands on a full `.wic` flash (fresh SSD / disaster recovery), via the `bootimg-barebox-efi` wic plugin. This is deliberate: keeping the bootloader out of the rollback path means an OS update can't brick the bootloader. To intentionally update barebox on a running device you must reflash the ESP by hand (no automatic rollback — keep a SystemRescue USB handy).

### Partition Layout (8GB SSD)

| # | Label | Size | Type | Purpose |
|---|-------|------|------|---------|
| 1 | boot | 64 MiB | vfat | EFI System Partition (barebox.efi + state.dtb) |
| 2 | state | 1 MiB | raw | Barebox state backend (bootchooser persistent state) |
| 3 | rootfs-a | 1024 MiB | ext4 | Root filesystem slot A |
| 4 | rootfs-b | 1024 MiB | ext4 | Root filesystem slot B |
| 5 | data | 5100 MiB | ext4 | Persistent data (logs, config, certs) |

### Build Commands

```bash
source ./layers/openembedded-core/oe-init-build-env build
bitbake core-image-minimal        # image with A/B layout
bitbake futro-s920-bundle         # RAUC update bundle (.raucb)
```

### Initial Flash (from USB boot)

Boot the Futro S920 from a [SystemRescue](https://www.system-rescue.org/) USB stick, then:

```bash
# Decompress and write the image to the mSATA SSD
zstdcat core-image-minimal-futro-s920.wic.zst | dd of=/dev/sda bs=4M status=progress

# Fix GPT backup header (required after dd to a larger disk)
gdisk /dev/sda    # type 'w' then 'Y' to rewrite the partition table
```

### Update Workflow

**1. Build the RAUC bundle on the host:**

```bash
source ./layers/openembedded-core/oe-init-build-env build
bitbake futro-s920-bundle
```

The bundle is output to `build/tmp/deploy/images/futro-s920/futro-s920-bundle-futro-s920.raucb`.

**2. Transfer the bundle to the device:**

```bash
scp tmp/deploy/images/futro-s920/futro-s920-bundle-futro-s920.raucb root@<device-ip>:/tmp/update.raucb
```

**3. Install and reboot on the device:**

```bash
rauc status                       # check current slot status
rauc install /tmp/update.raucb    # install to inactive slot
reboot                            # boot into updated slot
rauc status mark-good             # confirm slot is good
```

### Certificates

Development CA and signing keys are in `layers/meta-futro-s920/files/rauc-keys/`. The CA cert (`ca.cert.pem`) is installed on the target as the keyring. The signing key (`development-1.key.pem`) stays on the build host.

### RAUC Pitfalls

**Slot `bootname` must match bootchooser target names:** In `system.conf`, each slot's `bootname` must exactly match the corresponding barebox bootchooser target name (e.g. `system0`, `system1` — as defined in `nv/bootchooser.targets`). Do NOT use arbitrary names like `A`/`B`. When RAUC queries barebox state, `last_chosen` returns the bootchooser target name; if no slot's `bootname` matches, RAUC fails with: `Failed to determine slot states: Did not find booted slot (matching 'system0')`.

**ESP must be mounted for `barebox-state` on x86:** The `barebox-state` userspace tool (dt-utils) reads the state DTB from the filesystem. On x86 EFI (no `/proc/device-tree`), it relies on `state.dtb` being accessible at `/boot/EFI/barebox/state.dtb`. The ESP must be mounted at `/boot` in fstab, otherwise `barebox-state` fails with: `Unable to read devicetree. No such file or directory`. RAUC depends on `barebox-state` to determine slot states.

**`state.dts` is the bootchooser-state ABI — keep it frozen across upgrades:** The on-disk format of the bootchooser state (partition 2) is defined *entirely* by `recipes-bsp/barebox/barebox/state.dts`, **not** by the version of barebox or `barebox-state`. Both the on-ESP barebox and the userland `barebox-state` (dt-utils) read the *same* `state.dtb` and derive the magic (`0x4d433230`), `backend-type`/`backend-storage-type`/`backend-stridesize`, and every variable's byte offset and type from it. This is what makes upgrades safe: a Yocto bump that moves barebox (e.g. Whinlatter's `2025.09` → Wrynose's `2026.04`) or `dt-utils` cannot write an incompatible state on its own, because neither tool carries an independent layout — and a RAUC update doesn't even reflash the ESP barebox (see the note at the top of "A/B Update System" — only the rootfs slots are in the A/B scheme). The format is magic- + CRC-guarded with redundant copies, so a mismatch fails *closed* (reader rejects on bad magic/CRC → bootchooser falls back to the compiled defaults and boots the default slot), never silent corruption.

Consequences for maintenance:

- **Treat any edit to `state.dts` as an ABI break.** Reordering/adding/removing variables, changing a `reg` offset, the `magic`, `backend-storage-type` (`direct`↔`circular`), or `backend-stridesize` changes the on-disk layout. An ESP barebox compiled against the old DTS and a new `state.dtb` (or vice versa) will disagree.
- **`state.dtb` only reaches the device on a full `.wic` flash**, via the `bootimg-barebox-efi` wic plugin — *not* via RAUC. So if you must change `state.dts`, you have to reflash the ESP (full flash, or a deliberate manual ESP update) and accept a one-time state reset; you cannot ship a state-layout change through a normal RAUC bundle.
- **`barebox-state` (dt-utils, from `meta-rauc`) only ever reads `state.dtb` and writes the raw backend partition** — it never rewrites `state.dtb`, so the layout source-of-truth cannot drift at runtime.
- **If you ever bump `dt-utils` in `meta-rauc`,** the only theoretical risk is a barebox state *format-version* bump while an old barebox stays on the ESP. These are rare and backward-compatible, and the magic/CRC guard keeps them fail-closed — but keep barebox, `barebox-state`, and `state.dtb` in the same era when you do a full reflash. Keep the offsets stable (the comment header in `state.dts` already says so).

### Notes

- Device paths in `system.conf` use `PARTUUID`/`by-partuuid` references, so the image works on both real hardware (`/dev/sda`) and QEMU with virtio (`/dev/vda`) without changes.
- `rauc-mark-good.service` systemd unit auto-marks the booted slot as good after successful boot.
- The `meta-rauc` warning about `meta-filesystems` can be ignored (only needed for casync/FUSE).

## Static Configuration & Persistent State

All device configuration is managed statically in this repo and baked into the image at build time — there is no on-device configuration. Anything mutable in the rootfs would be wiped on the next RAUC slot swap, so the model is: configuration is static-from-recipe; operational state lives on `/data`.

### The declarative network config: repo-root `config.toml`

One file describes the whole home network — router, wired devices, and the OpenWrt
AP fleet. It replaced the earlier split of `hosts.toml` + `aps/config.toml`, which
declared each AP twice (identity in one, build spec in the other) joined by a `host =`
cross-reference, and overloaded `ap_cert = true` as the only marker for "this is an AP".

| Section | Owns |
|---|---|
| `[router]` | subnets, DHCP pools, `dns_search_domain`, `lan_v6_prefix` |
| `[acme]` | `domain` + `email` for the APs' LuCI certificates |
| `[[hosts]]` | **non-AP** devices only (NAS, …); `mac` is what earns a DHCP reservation, `fqdns` adds local-only full names (no wildcards) |
| `[aps]` | fleet-wide AP settings (imagebuilder, timezone, packages, `[[aps.ssids]]`) |
| `[aps.<label>]` | one AP: identity **and** build spec, declared exactly once |

**Two rules make the `[aps]` split unambiguous.** First, *any key under `[aps]` whose
value is a table is an access point*; scalars and arrays are fleet settings. That is
why the fleet settings are flat (`syslog_port`, `trunk_port_alias`, `packages_add`, …)
and SSIDs are an **array**-of-tables — a nested `[aps.syslog]` would be
indistinguishable from an AP labelled `syslog`. Second, *the table key is the AP's
`label`*: it is the short `/etc/hosts` alias, the leftmost label of the certificate
FQDN, the secrets directory (`aps/secrets/{tls,ssh}/<label>/`), and the
`./aps/build.py <label>` argument.

**Two consumers, one file.** `routerbuild/` (imported by three recipes) parses
`[router]`, `[acme]`, `[[hosts]]` and the AP *identity* slice; `aps/apbuild/` parses
the AP *build* slice. The split runs that way because `apbuild` imports `routerbuild`,
so `routerbuild` must not import back. `routerbuild`'s per-AP key check still
allow-lists the build-spec keys, so a typo like `profil =` fails there too rather than
being silently ignored. Neither consumer could ever load a subset of the config — the
router needs the AP list for DNS and certificates, and the AP build needs `[router]`
to validate addresses — which is why merging cost nothing.

**Derived, not repeated.** The APs' gateway, DNS, NTP server and syslog target are all
the router's LAN address, so they are taken from `[router].lan_ipv4` instead of being
re-declared under `[aps]`. Uniqueness (names, aliases, addresses) is enforced across
`[[hosts]]` **and** `[aps.*]` together, since both land in the same `/etc/hosts`.

The bitbake variable is `CONFIG_TOML` (see `conf/layer.conf`); every consuming recipe
lists it in `do_install[file-checksums]` so an edit retriggers `do_install`.

### Out-of-tree secrets

Secrets baked into the image (password hash, SSH host keys, machine-id) live under `layers/meta-futro-s920/files/secrets/` which is **gitignored** (only `README.md` is tracked). Recipes read these at parse / `do_install` time via the `SECRETS_DIR` variable defined in `meta-futro-s920/conf/layer.conf`. Missing files trigger `bb.fatal` with the expected path — see `files/secrets/README.md` for generation commands.

| Secret | Consumer | Generated with |
|---|---|---|
| `pplr.hash` | `core-image-minimal.bbappend` (extrausers) | `mkpasswd -m sha512crypt -R 500000` |
| `machine-id` | `base-files_%.bbappend` | `python3 -c "import uuid; print(uuid.uuid4().hex)"` |
| `ssh/ssh_host_{ed25519,rsa}_key{,.pub}` | `openssh_%.bbappend` | `ssh-keygen -t {ed25519,rsa} -N '' -f ...` |
| `ovh.env` | `futro-ap-certs` | Hand-written; OVH API app + zone-scoped consumer key |
| `ssh/ap-push-key` | `futro-ap-certs` | `ssh-keygen -t ed25519 -N '' -f ...` (public half → `aps/secrets/`) |

To rotate any secret: regenerate the file, rebuild, deploy via RAUC. Hostname (`home-router`) is *not* a secret and is committed at `recipes-core/base-files/base-files/hostname`.

### Persistent operational state on /data

Operational state is bind-mounted from `/data` so it survives A/B updates. They are *not* configuration — they're state generated at runtime that we want to keep across slot swaps.

| Bind mount | Purpose |
|---|---|
| `/data/var/log/journal` → `/var/log/journal` | Persistent systemd journal (`Storage=persistent` via journald drop-in) |
| `/data/var/lib/systemd/network` → `/var/lib/systemd/network` | DHCP server leases for connected LAN clients |
| `/data/var/lib/systemd/journal-upload` → `/var/lib/systemd/journal-upload` | `systemd-journal-upload` cursor, so an A/B swap resumes shipping to VictoriaLogs instead of re-uploading the retained journal (needs `DynamicUser=no` on the unit — see Monitoring) |
| `/data/var/lib/victoria-metrics` → `/var/lib/victoria-metrics` | VictoriaMetrics time-series database |
| `/data/var/lib/victoria-logs` → `/var/lib/victoria-logs` | VictoriaLogs log database |
| `/data/var/lib/lego` → `/var/lib/lego` | ACME account key + issued AP certificates (see TLS Certificates for the APs) |
| `/data/home/pplr` → `/home/pplr` | `pplr` user's home (shell history, dotfiles); seeded from the rootfs skeleton on first boot |

Source dirs on `/data` are created on first mount by `futro-data-prep.service` (oneshot, ordered between `data.mount` and the bind mounts via `x-systemd.requires=` in fstab). Provided by the `futro-persistent-state` recipe in `recipes-core/futro-persistent-state/`.

### Configuration Pitfalls

**`passwd-expire` is poison with A/B updates:** the `extrausers` directive `passwd-expire <user>;` forces a password change on first login. With a static-rootfs A/B model the new hash lives only in the active slot's `/etc/shadow` and is wiped on the next RAUC swap, so the user gets prompted to change password on every update. Solution: bake a real hash via the secrets mechanism and **do not** use `passwd-expire`.

**Don't mask a systemd unit with a `/dev/null` symlink at do_install — drop it from the build instead:** chrony is the sole NTP daemon, so `systemd-timesyncd` must not also run (two clients racing for the clock causes spurious time jumps). The tempting fix — `ln -sf /dev/null ${D}${sysconfdir}/systemd/system/systemd-timesyncd.service` in a bbappend — *works at runtime but breaks the image build*: at `do_rootfs`, `systemctl preset-all` enumerates the masked symlink and prints `Failed to preset all unit: Unit …/systemd-timesyncd.service is masked`. preset-all ignores it and continues, but OE's `log_check` greps the rootfs log for failure patterns, matches `Failed`, and fails `do_rootfs`. Fix: remove the unit from the systemd build entirely with `PACKAGECONFIG:remove = "timesyncd"` in `recipes-core/systemd/systemd_%.bbappend` — no binary, no unit, nothing for preset-all to trip on. (General rule: prefer omitting an unwanted systemd service from its recipe over masking it in the rootfs.)

**fstab bind mounts need ordering:** `data.mount` and any `/data/...` bind mount in fstab both target `local-fs.target`. Without explicit ordering the bind mount can fire before the source directory exists. Use `x-systemd.requires=futro-data-prep.service` on the bind mount entry — that pulls in the oneshot which creates source dirs after `data.mount` and before journald starts.

**`useradd -p` hash dollars get eaten by shell expansion:** `extrausers.bbclass` opens its task function with `user_group_settings="${EXTRA_USERS_PARAMS}"` — a *double-quoted* shell assignment. Inside that, the single quotes around `'${PPLR_PASSWD_HASH}'` in the recipe are inert: bash sees the SHA-512 crypt hash (`$6$rounds=…$<salt>$<hash>`) as a sequence of `$NAME` references and substitutes empty strings, mangling the hash before `useradd` ever runs. Symptom: SSH refuses the (correct) password and `/etc/shadow` contains a truncated hash like `pplr:=500000.…`. Fix: pre-escape `$` in Python before bitbake substitution — `read_secret(...).replace('$', r'\$')` — so the literal `\$` in the generated shell line survives the assignment as a bare `$`.

**`set -u` breaks `oe-init-build-env`:** sourcing the init script under bash `set -u` (nounset) dies on `BBSERVER: unbound variable` (line 29) before bitbake reaches the PATH. Use `set -eo pipefail` (no `u`) when scripting bitbake invocations.

**Files added to `/etc/ssh/` via the openssh bbappend land in `openssh`, not `openssh-sshd`:** OE-core's `openssh.inc` defines `FILES:${PN}-sshd` as an *explicit* list (`${sbindir}/sshd`, `${sysconfdir}/ssh/sshd_config`, `moduli`, `sshd_check_keys`, …) — not a `${sysconfdir}/ssh/*` glob. So any extra files we install under `/etc/ssh/` in `openssh_%.bbappend`'s `do_install:append()` fall through to the `openssh` meta-package's catch-all. We install only `openssh-sshd` in `core-image-minimal.bbappend`, so without an explicit `FILES:${PN}-sshd +=` reclaim those files are silently dropped from the rootfs. Symptom: SSH host keys baked from `SECRETS_DIR/ssh/` go missing, `sshdgenkeys.service` regenerates fresh random keys on the first boot of every new RAUC slot, and the device's SSH fingerprint flips on every update; same trap for any `sshd_config.d/*.conf` drop-in. Fix: add `FILES:${PN}-sshd += "${sysconfdir}/ssh/ssh_host_* ${sysconfdir}/ssh/sshd_config.d/<your>.conf"` in the bbappend so the explicit ordering of `PACKAGES =+ "… ${PN}-sshd …"` claims them before the catch-all.

**Bake *all* host key types `sshdgenkeys` knows about, not just the ones you like:** `sshd_check_keys` (shipped by OE-core's openssh) unconditionally generates `ed25519`, `rsa`, **and `ecdsa`** keys at first boot if any are missing — it doesn't care which algorithms `sshd_config` actually serves. If the bbappend only bakes ed25519 + rsa, the ecdsa key gets freshly generated on every new RAUC slot and the device's ECDSA fingerprint flips on every update. Whether the user *sees* the flip depends on which `HostKeyAlgorithms` their ssh client prefers (OpenSSH order varies by distro). Symptom: ed25519/rsa fingerprints match `secrets/ssh/` across flashes (`Apr 5 2011` timestamps from SOURCE_DATE_EPOCH), but `ssh` still warns `REMOTE HOST IDENTIFICATION HAS CHANGED` because the negotiated key is ECDSA — and `ls -la /etc/ssh/` shows only the ecdsa pair with a fresh boot-time mtime. Fix: bake ecdsa alongside ed25519 + rsa in `secrets/ssh/` and add it to `SRC_URI`, `do_install:append`, and `FILES:${PN}-sshd +=` so `sshdgenkeys` becomes a true no-op.

**`core-image-minimal` ships *no* locale, and nothing sets `LANG` — both halves must be fixed:** OE-core's `core-image-minimal.bb` hard-assigns `IMAGE_LINGUAS = " "`, overriding the `c en-us en-gb` default from `default-distrovars.inc`, so `image.bbclass` computes an empty `LINGUAS_INSTALL` and not a single `locale-base-*` package reaches the rootfs — `/usr/lib/locale` is empty and `setlocale()` can only ever land on glibc's built-in ASCII `C`. Separately, OE's `/etc/profile` exports only `PATH PS1 … EDITOR TERM` (never `LANG`), there is no `/etc/locale.conf`, and OE's `sshd_config` carries no `AcceptEnv`, so the client's locale isn't forwarded either. Symptom: `btop` exits with `ERROR: No UTF-8 locale detected!` (it requires `setlocale(LC_ALL, "")` to return a name ending in `UTF8`, or `LANG`/`LC_ALL`/`LC_CTYPE` to hold one); more generally anything multibyte-aware sees an ASCII codeset. Fix, all four pieces:

- `IMAGE_LINGUAS = "c"` in `core-image-minimal.bbappend` — **not** `local.conf`, since conf files are parsed *before* recipes and a recipe's plain `=` always wins.
- `/etc/locale.conf` (`LANG=C.UTF-8`) — read by systemd PID1 and folded into every unit's default environment.
- `/etc/profile.d/locale.sh` — sshd builds a fresh environment for user sessions (`do_setup_env()` forwards `TZ` and nothing else), so a login shell needs its own export.
- `SetEnv LANG=C.UTF-8` in the `sshd_config.d` drop-in — a *non*-login shell (`ssh -t home-router btop`) sources neither of the above.

All three files are shipped by `futro-console-conf` / the openssh bbappend. Unlike the openssh trap above, no `FILES` reclaim is needed for `futro-console-conf`: the default `FILES:${PN}` already covers `${sysconfdir}`. Do **not** use `/etc/environment` for this — `pam-plugin-env` already owns that path and the duplicate would fail packaging.

**`locale-base-c` *is* `C.UTF-8`, and the on-disk name is plain `C`:** `LOCALE_UTF8_IS_DEFAULT = "1"` (oe-core default) makes `libc-package.bbclass` strip the `.UTF-8` suffix from every UTF-8 locale, so glibc's `C.UTF-8` is packaged as `locale-base-c` and installed as `/usr/lib/locale/C` — 375 KB, versus 2.96 MB for `en_US`/`fr_FR` (the difference is the full `LC_COLLATE` table). It really is UTF-8: its `LC_CTYPE` is 369120 bytes, byte-for-byte the size of `en_US`'s, against 315184 for `en_US.ISO-8859-1`. `LANG=C.UTF-8` still resolves to it for two reasons worth knowing before changing the locale: glibc's `C`/`POSIX` short-circuit in `_nl_find_locale` fires only on the *exact* string `C`, so `"C.UTF-8"` goes through the normal file lookup (whose `_nl_make_l10nflist` candidate list includes bare `C`); and `IMAGE_LOCALES_ARCHIVE ?= '1'` makes the rootfs postprocess fold the directory into `/usr/lib/locale/locale-archive` under its *normalized* name — the codeset from `LC_CTYPE` is appended, giving `C.utf8`, exactly what `C.UTF-8` normalizes to. Note `locale(1)` is not in the image (`glibc-utils` isn't installed), so verify with `echo $LANG` + `ls /usr/lib/locale/` rather than `locale -a`. `GLIBC_GENERATE_LOCALES` in `conf/distro/home-router.conf` pins generation to that one locale; left unset, glibc builds every entry in its `SUPPORTED` file (~1900) for the image to discard.

## Networking

systemd-networkd-managed three-NIC setup: `wan0` (PCI `04:00.0`) faces the Freebox, `lan0` (`03:00.0`) and `lan1` (`05:00.0`) are bridged into `br-lan` (10.0.0.1/24). DHCPv4 server runs on `br-lan`; DNS is systemd-resolved with DoT to Cloudflare. Config files live in `recipes-core/network/files/` and are installed by `futro-network-conf`.

### Freebox IPTV (VLAN 100)

A Freebox Revolution tags **player↔server traffic with VLAN 100** on the same Ethernet wire it uses for WAN data. The router acts as a transparent L2 switch for that VLAN between the WAN port and both LAN ports, so a Freebox Player plugged into either `lan0` or `lan1` reaches the Freebox Server upstream.

- `wan0.100`, `lan0.100`, `lan1.100` — VLAN sub-interfaces (`Kind=vlan`, `Id=100`), declared via `VLAN=` on each parent's `.network`.
- `br-iptv` — dedicated **L2-only** bridge (`LinkLocalAddressing=no`, `IPv6AcceptRA=no`) with the three sub-interfaces as members. No IP stack on the router for this VLAN.

The kernel demuxes tagged frames at the parent NIC: tag 100 is stolen into the `.100` sub-interface (and from there into `br-iptv`); untagged frames stay on the parent and continue through `br-lan`. So `lan0` / `lan1` carry untagged LAN data **and** tagged IPTV on the same wire — no dedicated port required.

Why a separate `br-iptv` instead of enabling bridge-VLAN-filtering on `br-lan`: making `wan0` a trunk member of `br-lan` would force migrating its DHCP/RA L3 stack onto a VLAN sub-interface and entangle the WAN with the LAN bridge. Keeping IPTV in its own bridge keeps the two concerns orthogonal and the WAN config untouched.

### IoT VLAN (VLAN 30)

A third, untrusted broadcast domain for IoT devices on VLAN 30. Unlike IPTV (L2 ferry between WAN and LAN), IoT is an **L3-routed** downstream-only VLAN — it never touches wan0 as L2; egress is via routing/NAT.

- `lan0.30`, `lan1.30` — VLAN sub-interfaces, declared via `VLAN=` on each parent's `.network`. Same kernel-level demux as IPTV: tag 30 is stolen into the `.30` sub-interface at parent ingress, untagged frames still flow into `br-lan`. So lan0/lan1 carry untagged LAN data **and** tagged IPTV (VLAN 100) **and** tagged IoT (VLAN 30) on the same wire.
- `br-iot` — full L3 bridge, mirror of br-lan: `10.0.30.1/24` + `2a01:e0a:97f:5433::1/64`, `IPMasquerade=ipv4` (NAT44 to WAN), `IPv6SendRA=yes` + `[IPv6Prefix]` (native v6 to WAN), `DHCPServer=yes` (pool `10.0.30.100`–`10.0.30.254`), advertises itself as RDNSS.
- **No wan0.30 sub-interface and no trunk to wan0** — IoT traffic egresses via routing and SNAT on wan0, not via L2 bridging like IPTV.

**Trust model (firewall):** asymmetric. LAN can freely initiate to IoT (so a LAN laptop can reach a smart-home hub); IoT cannot initiate to LAN — implicitly denied by the `forward` chain's default-drop, with conntrack `established,related` carrying return traffic for LAN-initiated sessions. The single exception is DLNA media (IoT → the NAS on tcp/8200 — see *UPnP/DLNA from the IoT VLAN* below). IoT → router-local services is narrowed to **DHCPv4 (udp/67) + DNS (udp/53 + tcp/53)** only; SSH, VictoriaMetrics/VictoriaLogs, and any future admin port fall through to the input chain's default-drop. IoT → WAN is allowed for both IPv4 (NATted) and IPv6 (native, via the second delegated /64).

**Hardware prerequisite:** downstream must be VLAN-aware — a managed switch tagging IoT-port frames with VLAN 30, or a VLAN-capable AP with an IoT SSID bound to VLAN 30. A dumb switch delivers IoT frames untagged on lan0/lan1, defeating the isolation.

**LAN switch:** HP ProCurve 1810G-24 (J9450A), a web-managed gigabit switch with 802.1Q VLAN support, declared as `switch` (10.0.0.5) in `config.toml`. Its VLAN and port configuration lives on the switch itself, not in this repo.

**Service discovery across the boundary.** Link-local discovery protocols don't cross an L3 boundary on their own, so exactly one of them is bridged, selectively:

- **mDNS — reflected.** `avahi-daemon` runs as a pure reflector (`enable-reflector=yes`, `allow-interfaces=br-lan,br-iot`; see `recipes-connectivity/avahi/files/avahi-daemon.conf`). It publishes nothing of the router's own (`publish-hinfo=no`, `publish-workstation=no`), and `wan0` / `br-iptv` are excluded so mDNS never leaks upstream. resolved is pinned off 5353 (`MulticastDNS=no`) so the two never race for the port. The bbappend also pins `PACKAGECONFIG = "dbus"`: the shipped unit is `Type=dbus`, so without D-Bus the daemon runs but never acquires its bus name, readiness never fires, and systemd kills it at the start timeout. This reflector is what lets a LAN-side phone discover an IoT-side speaker; the follow-up unicast is already permitted by `br-lan → br-iot`.
- **SSDP/UPnP — not relayed.** Nothing in the image bridges `239.255.255.250:1900`. See below for when that matters.

**UPnP/DLNA from the IoT VLAN.** The music collection is served by MiniDLNA on the NAS (`nas`, 10.0.0.10, `br-lan`) and played by a speaker on the IoT SSID. Only the media path is opened, in the `forward` chain: `iifname "br-iot" oifname "br-lan" ip daddr 10.0.0.10 tcp dport 8200`. That one port carries `rootDesc.xml`, the SOAP ContentDirectory **and** the media stream, so a single rule covers both browse and playback. It is keyed to the destination pair rather than to one client — MiniDLNA is read-only media and the speaker has no DHCP reservation — and carries a `counter`, which is the cheapest way to tell "nothing on IoT ever tried" from "it tried and the NAS refused". The NAS address is inlined here because `futro-firewall` doesn't parse `config.toml`; keep it in sync with `[[hosts]]`, as with `scrape.yml`'s AP targets.

Discovery is deliberately left unbridged. That is sufficient whenever the controller app on the LAN acts as the UPnP **control point**: it browses the NAS on its own subnet and hands the renderer a media URL, so no multicast has to cross. If a renderer insists on searching for itself, an nftables redirect cannot fix it (see the MiniDLNA pitfall below) and the remedy is a userspace relay — `multicast-relay --noMDNS --ssdpUnicastAddr 10.0.0.1` — plus an `iifname "br-iot" udp dport 1900 accept` on `input`. To find out which case applies: `tcpdump -ni br-iot udp port 1900` on the router while opening the music-server view in the app.

### IPv6

The router is behind a Freebox that **statically delegates two `/64` prefixes** to it: `2a01:e0a:97f:5432::/64` for the trusted LAN and `2a01:e0a:97f:5433::/64` for the untrusted IoT VLAN. Configure on the Freebox side via *Paramètres de la Freebox → Configuration IPv6 → Délégation de préfixe*. Each row takes a **Préfixe IPv6 délégué** (the `/64`) and a **Prochaine route (Next Hop)** — the IPv6 address of the device receiving the delegation, which is the router's `wan0` SLAAC GUA (learned from the Freebox RA; check with `ip -6 addr show wan0 scope global`). Both delegation rows must use the same Next Hop. The router-side IPv6 model is fully static — matches the project's static-config philosophy:

| Interface | IPv6 |
|---|---|
| `wan0` | SLAAC (Freebox RA) — `IPv6AcceptRA=yes`, `UseDNS=false` so resolved keeps its DoT setup |
| `br-lan` | Static `2a01:e0a:97f:5432::1/64`, RA emission via `IPv6SendRA=yes` + `[IPv6Prefix]`, advertises itself as RDNSS |
| `br-iot` | Static `2a01:e0a:97f:5433::1/64`, same RA emission pattern as br-lan, advertises itself as RDNSS |
| Forwarding | `IPv4Forwarding=yes` + `IPv6Forwarding=yes` per-interface on wan0, br-lan, and br-iot |
| NAT | IPv4 only (`IPMasquerade=ipv4` on **br-lan** and **br-iot** — see Networking Pitfalls for why it's on the LAN side, not wan0). IPv6 is end-to-end — clients carry public GUAs from their respective delegated /64. |

systemd-resolved listens for DNS on `10.0.0.1`, `2a01:e0a:97f:5432::1`, `10.0.30.1`, and `2a01:e0a:97f:5433::1` (see `resolved-router.conf`).

### Firewall (nftables)

Stateful inet-family firewall shipped by the `futro-firewall` recipe (`recipes-extended/firewall/`). The systemd unit runs `Before=network-pre.target`, so the policy is in effect before any interface comes up.

**Trust model:** LAN is trusted, WAN is hostile, IoT is untrusted.
- `input`: drop default; accept lo, ICMP, ICMPv6, anything from `br-lan`, DHCPv4/DNS only from `br-iot`, and DHCPv4 client replies on `wan0`.
- `forward`: drop default; accept established/related (return path for both v4 and v6), `br-lan → wan0` (LAN egress), `br-lan → br-iot` (LAN-initiated to IoT — asymmetric trust), and `br-iot → wan0` (IoT egress). `br-iot → br-lan` is otherwise implicitly dropped — the lone exception is DLNA media to the NAS on tcp/8200 (see *UPnP/DLNA from the IoT VLAN*).
- `output`: accept default.

### Networking Pitfalls

**`IPv6AcceptRA=` defaults flip with forwarding:** systemd-networkd defaults `IPv6AcceptRA=` to `no` whenever IPv6 forwarding is enabled on an interface — the assumption is that routers are usually not also CPE clients. Our `wan0` is both: it forwards LAN traffic out and learns its default IPv6 route from the Freebox's RA. So `IPv6AcceptRA=yes` must be set **explicitly** on `wan0`; relying on the default silently kills outbound IPv6.

**Don't `flush ruleset` in the firewall config:** systemd-networkd installs its own `ip nat` table for `IPMasquerade=ipv4`. A blanket `flush ruleset` in `nftables.conf` would wipe NAT, breaking IPv4 internet access until networkd is restarted. Use the atomic `table inet filter` / `delete table inet filter` idiom to replace only our own table, so the firewall can be reloaded at runtime without touching networkd's NAT.

**Allow ICMPv6 unconditionally on input:** ICMPv6 carries Neighbor Discovery, Router Advertisements, and PMTUD — drop it and IPv6 reachability silently dies (no neighbor cache, no PMTUD, RA from Freebox doesn't update default route). A single `ip6 nexthdr icmpv6 accept` covers it.

**`meta-networking` must be in LAYERDEPENDS:** the `futro-firewall` recipe RDEPENDS on `nftables` which comes from `meta-openembedded/meta-networking`. The collection name is `networking-layer` (see its `layer.conf`). Without the LAYERDEPENDS entry, bitbake parses fine but the layer-compat check warns; with it, the dependency is explicit.

**`IPMasquerade=ipv4` masquerades the interface's *own* subnet, not its egress:** unlike the iptables idiom `-t nat -A POSTROUTING -o wan0 -j MASQUERADE`, systemd-networkd's `IPMasquerade=ipv4` adds *this interface's* network prefix (the address masked by `prefixlen`) into the `masq_saddr` set inside its private `io.systemd.nat` table — see `src/network/networkd-address.c:668-688` in the systemd source. The postrouting rule (`ip saddr @masq_saddr masquerade`) then SNATs any packet whose **source** matches the set. So for home-router NAT (LAN→WAN), the directive belongs on **`br-lan`** (the LAN subnet we want masqueraded), not on `wan0`. If put on `wan0`, the set ends up containing the Freebox-side DHCP subnet (e.g. `192.168.0.0/24`) and LAN clients (`10.0.0.0/24`) never match the rule — packets leave `wan0` with their original private source and the internet drops them. Symptom: laptop on LAN gets a lease, can ping the router, can't reach `8.8.8.8`; on the router, `nft list table ip io.systemd.nat` shows `masq_saddr` containing the WAN's subnet instead of the LAN's.

**systemd-networkd's DHCPv4 server receive path traverses netfilter; the send path does not:** `sd-dhcp-server` opens a regular UDP socket bound to the interface for inbound DHCPDISCOVER/REQUEST (`src/libsystemd-network/sd-dhcp-server.c:1325`) but sends replies via an `AF_PACKET` raw socket that bypasses netfilter. Consequence: any **untrusted** bridge with the DHCP server enabled needs an explicit `iifname "br-xxx" udp dport 67 accept` rule on `input`, or clients never get leases (silent drop, no log line beyond the chain's drop counter). `br-lan` doesn't need it because the catch-all `iifname "br-lan" accept` already covers DHCP; `br-iot` does because the trust model there is default-drop + narrow allow. No `output` rule is ever needed for DHCP replies.

**IPv6 forwarding requires the *global* sysctl, IPv4 doesn't:** the two address families are not symmetric in the kernel. `ip_route_input_slow()` (`net/ipv4/route.c`) checks `IN_DEV_FORWARD(in_dev)` — i.e. *per-interface only* — so per-interface `IPv4Forwarding=yes` on `wan0` + `br-lan` is sufficient for IPv4. But `ip6_forward()` (`net/ipv6/ip6_output.c:513`) checks `net->ipv6.devconf_all->forwarding` *first* and drops the packet immediately if it's 0 — per-interface flags are not consulted at all when the global is 0. Setting `IPv6Forwarding=yes` in a `.network` file only writes `/proc/sys/net/ipv6/conf/<iface>/forwarding`; the global is written by `manager_set_ip_forwarding()` (`src/network/networkd-sysctl.c:200`), which is only invoked when the global setting is present in **`networkd.conf`**'s `[Network] IPv6Forwarding=`. We ship that as a `networkd.conf.d/router.conf` drop-in via `futro-network-conf`. Symptom if missing: LAN clients get GUAs and a default route, but every forwarded IPv6 packet is silently dropped by the router; the router itself can still `ping -6` the internet because locally-generated packets bypass `ip6_forward()`.

**`br_netfilter` makes the firewall eat traffic *switched within* a bridge — pin `bridge-nf-call-*` off:** two hosts on the same bridge (e.g. a wired laptop on `lan0` and an AP on `lan1`, both members of `br-lan`, same `10.0.0.0/24`) talk via pure L2 switching — the router does **not** route between them, so the nftables `forward` chain has no business seeing that traffic. But when the `br_netfilter` module is active (its `bridge-nf-call-iptables` sysctl defaults to **1**), the kernel diverts bridged **IPv4/IPv6** frames into the `inet … forward` hook. Our `forward` chain is policy-drop and only permits *routed* paths (`br-lan→wan0`, `br-lan→br-iot`, `br-iot→wan0`) — there is no `iifname "br-lan" oifname "br-lan"` rule — so same-bridge LAN-to-LAN IP traffic is silently dropped. The diagnostic tell: **ARP is not IP, so it bypasses netfilter** — `arping <peer>` succeeds and `ip neigh` shows the peer `REACHABLE`, while `ping <peer>` times out 100%; meanwhile the router itself reaches both hosts fine (that's `input`/`output`, not `forward`). Fix: ship a `sysctl.d` drop-in setting `net.bridge.bridge-nf-call-{ip,ip6,arp}tables = 0` plus a `modules-load.d/br_netfilter` entry (so the module is loaded before `systemd-sysctl.service` runs and the keys actually exist to be written — otherwise a late auto-load re-applies the `=1` default). Both are shipped by `futro-firewall` (`disable-bridge-nf.conf`, `br_netfilter.conf`). Routed traffic (LAN↔WAN, LAN↔IoT, NAT) is unaffected — it goes through `ip_forward()`/`ip6_forward()` and still hits the `forward` chain regardless. The APs already pin these off (`aps/common/files/etc/sysctl.d/99-ap.conf`).

**MiniDLNA can't be reached by unicast at all, so cross-VLAN DLNA needs a relay, not an nftables redirect:** the obvious trick for getting an SSDP `M-SEARCH` out of an isolated VLAN and into a server on another one is to DNAT the multicast destination onto the server's unicast address. It cannot work with MiniDLNA on Linux: `OpenAndConfSSDPReceiveSocket()` (`minissdp.c`) binds the receive socket to `239.255.255.250:1900` *itself* — not `INADDR_ANY` — under `#ifdef __linux__` ("we just want to receive datagrams sent to this multicast address"), so a unicast packet to `<nas>:1900` is never delivered to the process. Diagnostic tell: a **multicast** `M-SEARCH` gets a `200 OK` with a `LOCATION:` header while a **unicast** one to the same host and port gets nothing at all — even when sent from the server's own subnet, which rules out any firewall in between. There is a second, independent guard behind it: `ProcessSSDPRequest()` walks the configured `lan_addr[]` and drops any `M-SEARCH` whose source falls outside those subnets (`Ignoring SSDP M-SEARCH on other interface`), so even a relay that preserved the multicast destination would be ignored if it also preserved the IoT source. Together they mean a working cross-VLAN discovery path must **keep the multicast destination and rewrite the source into the server's own subnet** — a combination nftables cannot express, since a packet that keeps a multicast destination cannot be routed across subnets without multicast routing. `multicast-relay --ssdpUnicastAddr 10.0.0.1` is built for exactly this: the relayed search leaves on `br-lan` as `10.0.0.1:1901 → 239.255.255.250:1900`, and the unicast reply arriving back at `:1901` is returned to the original searcher. Note this only arises when the *renderer* does its own discovery; when the controller app is the UPnP control point, no multicast crosses the boundary and the tcp/8200 media rule is the whole fix.

**Every wired port on an AP is trusted LAN (unless `lan_ports = "iot"`), with STP on `br-lan`:** the generated
`/etc/config/network` lists only the trunk in `br-lan`; `aps/common/files/etc/uci-defaults/90-lan-ports`
appends the board's other LAN ports (from `board.json`, which only exists at runtime — so
`apbuild` can't render them) on the first boot after every flash. They carry **untagged
`br-lan` only** — VLAN 30 stays on the trunk — so a wired IoT device on an AP port lands on
the trusted LAN; untrusted kit must use the IoT SSID. The exception is an AP whose
`[aps.<label>]` sets `lan_ports = "iot"` (the AX59U); see the next pitfall for its
different layout. Because every spare port can now be
cabled back into the LAN, `br-lan` runs STP (`stp '1'`), with `forward_delay '2'`: netifd's
default 8 s would hold each new port — and each Wi-Fi VAP at boot — ~16 s before
forwarding. The router's `br-lan` has STP off, and a Linux bridge with STP off *floods*
BPDUs (`br_handle_frame()`), so the APs see each other's BPDUs through the router and elect
one root among themselves; with no loop, every port forwards.

**Wired IoT ports on an AP need a VLAN-filtering bridge, not a port in `br-iot`:** the
default AP layout (`br-lan` = trunk untagged; `br-iot` = the trunk's `wan.30` VLAN upper)
breaks as soon as a DSA switch port joins `br-iot` next to `wan.30`. On the AX59U's MT753x
switch the chip learns the wired client's MAC on `lan1` in hardware; a *unicast* frame for it
arriving tagged on `wan` hits that entry and is forwarded in hardware toward `lan1` — but `wan`
and `lan1` are in different hardware bridges, so the chip drops it and the CPU (where `wan.30`
lives) never sees it. Broadcasts still flow, so the symptom is a client whose DHCP Discovers
reach the router and get an Offer (visible with `tcpdump -ni br-iot` on the router) that never
arrives at the AP's `wan`. It looks intermittent: a frame gets through whenever the hardware
entry has aged out (STP topology changes cut ageing to `forward_delay`). Disabling learning on
the port (`brport/learning=0`) confirms the diagnosis but floods all unicast to the IoT VAPs.
The fix, generated for `lan_ports = "iot"` by `render._network_vlan_filtering()`: a single
VLAN-filtering `br-lan` with `bridge-vlan` sections — VID 1 = `wan:u*` (interface `lan` on
`br-lan.1`), VID 30 = `wan:t` (interface `iot` on `br-lan.30`) — and `90-lan-ports`, told by
the generated `/etc/config/apbuild` (`lan_ports.bridge_vlan = vlan_iot`), adds each board port
to `br-lan` *and* as `<port>:u*` to `vlan_iot` only. netifd places the VAPs into their VID via
the interface's `br-lan.<vid>` device. The switch then forwards trunk VID 30 ↔ access ports
natively. Those ports are untagged IoT sockets, so that AP is **not** reachable for management
over them — only via the trunk or the trusted SSID. The other APs keep the two-bridge layout,
which is fine while all their spare ports are in `br-lan`.

## Monitoring

The router is a **collect-and-store** hub, not a dashboard. It runs **VictoriaMetrics** (VM,
metrics) and **VictoriaLogs** (VL, logs); **Grafana runs on a separate LAN host** (out of
tree) and queries VM on `:8428` and VL on `:9428`. There is no dashboard served by the router.
Both stores keep their data on `/data` so it survives A/B swaps. All three router-side pieces
are prebuilt upstream Go binaries pinned by `sha256`, packaged under
`recipes-monitoring/{node-exporter,victoria-metrics,victoria-logs}/`.

**Metrics (pull).** VictoriaMetrics scrapes via its built-in vmagent
(`-promscrape.config=/etc/victoria-metrics/scrape.yml`):
- the **router's own** host metrics from a local `node_exporter` bound to `127.0.0.1:9100`
  (`node-exporter` recipe; loopback-only, since it's for the local scrape);
- each **OpenWrt AP's** `prometheus-node-exporter-lua` on `:9100` (added fleet-wide via
  the root `config.toml` `[aps].packages_add`; the `-wifi_stations` collector adds
  per-associated-client signal; binds the AP's `br-lan` address via `listen_interface 'lan'`
  in the generated `/etc/config/prometheus-node-exporter-lua`, written by `apbuild.render`).
  A repo-local collector, `aps/common/files/usr/lib/lua/prometheus-collectors/wifi_survey.lua`,
  adds `wifi_survey_*{radio,band,channel}`: each radio's in-use-channel survey from
  `iw survey dump` (busy/active time, noise). OpenWrt ships nothing for channel occupancy,
  and the `channel` label is how superfan notices a radio a DFS radar hit has moved off
  the `config.toml` channel plan (hostapd never moves back by itself).

**DHCP leases** reach VictoriaMetrics through node_exporter's textfile collector
(`--collector.textfile.directory=/run/node-exporter/textfile`, directory from a tmpfiles.d entry in
the `node-exporter` recipe). networkd keeps leases only as JSON in
`/var/lib/systemd/network/dhcp-server-lease/<bridge>`; the `dhcp-lease-metrics` recipe's `.path`
unit watches that directory and re-renders it with `jq` into
`router_dhcp_lease_expiry_timestamp_seconds{bridge,address,mac,hostname}` (value = absolute
expiry, so no timer is needed — dashboards filter `> time()`). Both units carry
`RequiresMountsFor=/var/lib/systemd/network`: that directory is a `/data` bind mount, and an
inotify watch set up before the mount would keep watching the hidden rootfs directory and never
fire.

**SSD wear** goes the same way: the `ssd-wear-metrics` recipe's hourly timer runs `smartctl --json`
on `/dev/sda` and writes `router_ssd_*` into the textfile directory (health, power-on hours, every raw
attribute, and the decoded `router_ssd_erase_count{stat="average"|"max"}` against
`router_ssd_rated_erase_cycles`). The drive is an 8 GB Innodisk mSATA 3ME (MLC, 3,000 P/E, **no TRIM**);
its model string doesn't match smartmontools' Innodisk drivedb entry, so `smartctl` labels the useful
attributes `Unknown_*` — decode them by id (173 erase count: low 16-bit word = average, middle = max;
235 grown bad blocks; 176 uncorrectable). Baseline 2026-11: average 752 / max 907 erases after 33,119
power-on hours. Its writes are dominated by **flush overhead, not data**: VictoriaMetrics' default
`-inmemoryDataFlushInterval=5s` turned ~145 MB/day of samples into ~4.4 GB/day at the block layer (tiny
part files + fsyncs + ext4 journal commits), so both VM and VL units pin `1m`. Compare
`vm_filestream_real_written_bytes_total` (what VM writes) with `node_disk_written_bytes_total{device="sda"}`
(what the SSD takes) before blaming any single writer; superfan's `SsdHeavyWrites` fires above 2 GB/day.

The AP scrape target IPs mirror the addresses in repo-root `config.toml` but are
**inlined in `scrape.yml`** (that recipe doesn't parse `config.toml`) — keep them in sync when
adding an AP, and give each target an `instance` label (e.g. `ap-ax3600`) so series are
attributable per node. (This label replaces netdata's old vnode/GUID scheme — VM keys series
by label set, so there are no GUIDs to mint or preserve.)

**Logs (push).** VictoriaLogs is the central log store:
- **APs → VL directly.** OpenWrt `logd` sends RFC3164 syslog over UDP to `10.0.0.1:514`
  (`config.toml` `[aps].syslog_*` + the router's own LAN address), received by VL's **native syslog listener**
  (`-syslog.listenAddr.udp=:514`, `-syslog.useLocalTimestamp.udp`). The old rsyslog
  `syslog-collector` is gone — APs no longer transit the router's journald, so AP logs live in
  VL only, not in the router's local `journalctl`.
- **Router → VL** via `systemd-journal-upload` (enabled here through the systemd
  `journal-upload` PACKAGECONFIG), pointed at VL's native journald endpoint
  `http://127.0.0.1:9428/insert/journald` by a service drop-in
  (`journal-upload-router.conf`) shipped from the `victoria-logs` recipe, which also ships the
  preset that enables the uploader. That same drop-in pins the unit to `DynamicUser=no` so its
  `StateDirectory` (the upload cursor) sits at the real `/var/lib/systemd/journal-upload` — a
  `/data` bind mount — instead of DynamicUser's per-boot `/var/lib/private` path; an A/B swap
  then resumes from the cursor rather than re-uploading the retained journal window. The router
  keeps a **local persistent journald** on `/data`
  for on-device `journalctl`, but capped small (`SystemMaxUse=200M`, `MaxRetentionSec=7d` in
  `journald-persistent.conf`) — VL is the authoritative long-term store. Upload is
  near-real-time, so the cap never vacuums an entry before it reaches VL.

**Grafana dashboards are generated, not hand-edited.** `monitoring/grafana/build.py` (stdlib
Python) defines four dashboards — *Router Overview*, *Router Network*, *Access Points*, *Logs* —
in a "Home Router" folder, and `--push` creates/overwrites them over the HTTP API
(`GRAFANA_URL`, default `http://nas.lan:30037`; Editor service-account token in
`GRAFANA_TOKEN` or `~/.config/grafana-token`). Edits made in the Grafana UI are lost on the next
push. AP hostnames, radio bands, SSID names, the trunk port alias and host MACs come from
`config.toml` via the `apbuild`/`routerbuild` parsers, so adding an AP or renaming an SSID only
needs a re-push. Wi-Fi VAP labels assume OpenWrt's `phy<radio index>-ap<ssid index>` naming.
Datasources are bound through `${ds_metrics}`/`${ds_logs}` variables (by plugin type), never by
UID. Router logs (journald: `_HOSTNAME`, `SYSLOG_IDENTIFIER`) and AP logs (syslog: `hostname`,
`app_name`) are folded into common `host`/`source` fields with LogsQL `format` pipes.

**Alerting is a Claude "superfan" on the NAS, also out of tree.** `monitoring/superfan/build.py
--out DIR --nas-dir /mnt/…` writes a bundle whose `compose.yml` is a TrueNAS SCALE custom app
("Install via YAML": stock images only, host paths on a dataset, uid 568): two vmalert instances (vmalert takes one datasource, so
one for VM PromQL rules, one for VL `type: vlogs` rules) that notify `superfan.py`, which debounces
alerts, has Claude investigate them with read-only VM/VL query tools, and posts to Slack (one thread
per incident). Generated rules take per-AP VAP counts and DHCP pool sizes from `config.toml`;
reviewed extras live in `monitoring/superfan/rules/{metrics,logs}/*.yml`. Rule files are emitted as
JSON (valid YAML) to stay stdlib-only. The agent also gets a generated `context.md` network model —
update `context_md()` when the topology or metric names change. See `monitoring/superfan/README.md`.

**Firewall: no change needed.** Every consumer is on the fully-trusted `br-lan`, already
covered by `iifname "br-lan" accept`: APs → VL `:514`, Grafana host → VM `:8428` + VL `:9428`,
and VM → node_exporter is `127.0.0.1`. IoT stays default-drop (no VM/VL access). Retention is a
tunable (`-retentionPeriod=12` months on both VM and VL units).

**Why prebuilt binaries:** VM/VL/node_exporter are large Go trees; the official static
linux-amd64 releases are pinned by `sha256` and install via a trivial recipe, avoiding
multi-minute in-image Go compiles. **Why not netdata:** it coupled collection, storage, and
dashboard in one agent; splitting into VM+VL with an external Grafana gives one queryable store
for the whole fleet and keeps the router headless. **Why not the netdata agent on the APs:**
node-exporter-lua is current, needs no shared secret, is the canonical OpenWrt exporter, and
the pull model keeps one pane of glass.

## HTTPS names for the NAS and its apps

The NAS has two static addresses on one interface: `10.0.0.10` (`nas`) keeps the TrueNAS console
on 80/443 as `nas.verson.lplr.eu`, with a certificate TrueNAS issues itself; `10.0.0.11` (`apps`)
belongs to the TrueNAS catalog's Traefik app holding a `*.verson.lplr.eu` wildcard certificate and serving
`grafana.verson.lplr.eu`. Names come from `[[hosts]].fqdns` through the router's `/etc/hosts`, so
each app must be listed there *and* routed in `monitoring/traefik/dynamic.yml`. The NAS's OVH key is
separate from the router's. Setup steps: `monitoring/traefik/README.md`.

## TLS Certificates for the APs (ACME / DNS-01)

Each OpenWrt AP serves LuCI over HTTPS on `https://<label>.ap.verson.lplr.eu`
(e.g. `ax59u.ap.verson.lplr.eu`) with a real Let's Encrypt certificate. Issuance
is **centralised on the router**; the **private key never leaves the AP**.

**Why centralised:** the APs are on RFC1918 addresses with no inbound path from
the internet, so HTTP-01 and TLS-ALPN-01 are impossible — only **DNS-01** works.
DNS-01 needs credentials that can write the whole `lplr.eu` zone, and those
should exist in exactly one place, so the router is the only device holding
them. Per-AP certificates (not one wildcard) keep the blast radius of any single
device to itself.

**How the key stays on the AP:** `aps/gen-ap-tls.py` generates a P-256 key + CSR
+ self-signed bootstrap cert per AP into `aps/secrets/tls/<label>/` (gitignored).
The key is baked into that AP's squashfs only. The router's image bakes just the
**CSR**, and lego is driven in `--csr` mode — so the router signs an identity it
can never impersonate. Certificates and CSRs are public; nothing secret crosses
the wire in either direction.

| Piece | Where | Purpose |
|---|---|---|
| `aps/gen-ap-tls.py` | build host | Generates key + CSR + bootstrap cert per AP |
| `aps/secrets/tls/<label>/key.pem` | baked → AP `/etc/uhttpd/ap.key` | Private key, one AP only |
| `aps/secrets/tls/<label>/csr.pem` | baked → router `/etc/futro-ap-certs/csr/<host>.csr` | What lego signs |
| `recipes-support/lego` | router | Prebuilt lego 5.3.1, pinned by sha256 |
| `recipes-extended/futro-ap-certs` | router | Issue-and-push script + daily timer; also generates `/etc/ssh/ssh_known_hosts` |
| `aps/common/files/usr/libexec/accept-ap-cert.sh` | AP | Forced command that receives a cert |

**Flow (daily, `futro-ap-certs.timer`):** for each line of the generated
`/etc/futro-ap-certs/aps.list`, run
`lego run --accept-tos --email … --path … --dns ovh --csr <ap>.csr` (v5's
`run` is unified — it obtains when no resource exists and renews when one does,
using a dynamic ~1/3-of-lifetime window), then pipe the resulting `.crt` over
SSH to the AP. State lives in `/var/lib/lego`, a `/data` bind mount, so an A/B
swap doesn't re-issue everything.

**Push channel:** the router's `ap-push-key` appears in every AP's
`authorized_keys` behind
`command="/usr/libexec/accept-ap-cert.sh",no-pty,no-port-forwarding,…` — dropbear
discards whatever the client asks to run, so that key cannot get a shell. The
router pins each AP's host key with `StrictHostKeyChecking=yes` against the
**system-wide** `/etc/ssh/ssh_known_hosts` (see below); the whole fleet shares
one baked dropbear host key pair, so every AP is pinned to the same key material.

**Host-key pinning uses the global known_hosts, not a private file.**
`futro-ap-certs` generates `/etc/ssh/ssh_known_hosts`, which is openssh's default
`GlobalKnownHostsFile` — so no `ssh_config` change is needed, and interactive
`ssh ax59u` from the router gets host-key verification for free instead of a TOFU
prompt. Each entry lists every name the AP answers to (bare name, `.lan` FQDN,
aliases, certificate FQDN, address), since a known_hosts lookup keys on whatever
string was typed. The push additionally passes `UserKnownHostsFile=/dev/null` so
the system-wide database is the *only* source of truth: no TOFU accumulation, and
no dependence on root's `~/.ssh`, which the unit's `ProtectHome=yes` hides anyway.

Note this is a *different recipe* from openssh, so the "files added to `/etc/ssh/`
land in the wrong package" trap documented under Configuration Pitfalls does
**not** apply — `FILES` splitting is per-recipe, and `futro-ap-certs` claims
`${sysconfdir}/ssh/ssh_known_hosts` in its own `FILES:${PN}`. OE-core's openssh
ships no `ssh_known_hosts` and has no mechanism for adding one.

**DNS:** the `A` records are **local-only** — `write_etc_hosts` appends the cert
FQDN to each flagged host's `/etc/hosts` line, and resolved serves it to LAN
clients. The public OVH zone only ever holds the ephemeral `_acme-challenge` TXT
records lego creates and deletes. The `10.0.0.0/24` topology is never published.

**Firewall: no change needed.** lego (router→OVH/LE) and the push (router→AP:22
on the trusted `br-lan`) are both router-originated, and `output` is
default-accept. Nothing new listens on the router.

### AP Certificate Pitfalls

**In lego v5 every issuance flag belongs to `run`, not to `lego`:** `lego --help`
lists exactly five global options — `--help`, `--version`, `--log.format`,
`--log.level`, `--config`. `--accept-tos`, `--email`, `--path`, `--dns` and
`--csr` are *all* `run` flags (`lego run --help`). This differs from the shape
most v4-era examples use, where the first four sit before the subcommand. A
misplaced flag is **not** silently ignored: urfave/cli rejects it during argument
parsing, so `futro-ap-certs.service` fails on every AP before touching the CA and
no certificate is ever issued or renewed. Verify a change to the invocation
against the pinned binary rather than from memory — `lego run --help` on the
tarball in `downloads/` is authoritative and needs no device.

**`/etc/dropbear` on the APs must be 0700, and a bare `mkdir()` won't give you
that:** `apbuild.render` stages the directory on the build host, so a plain
`Path.mkdir()` inherits the *builder's* umask (0002 → 0775), and Image Builder's
`cp -fpR` propagates that mode onto the target rootfs — including onto the
directory OpenWrt already ships, since `cp -p` applies the source mode to an
existing destination too. Dropbear's `checkfileperm()` then refuses an
`authorized_keys` whose directory is group- or other-writable, and the failure is
silent: pubkey auth is simply rejected, which kills the router's certificate push
and every other key-based SSH into the AP. `render._dropbear_dir()` centralises
the `mkdir` + explicit `chmod 0o700` for both the host keys and
`authorized_keys`; use it rather than re-creating the path inline. Note that the
other staged directories are still umask-dependent — only `/etc/dropbear` is
pinned, because it's the only one whose mode is load-bearing.

**The push is unconditional, and that's deliberate:** `sysupgrade -n` wipes the
overlay and reverts the AP to its baked *bootstrap* (self-signed) cert. If the
router only pushed after a renewal, a freshly-reflashed AP would sit on the
self-signed cert until the next renewal window — up to ~60 days. So the script
pushes on every tick and the AP-side receiver is idempotent (`cmp` first, restart
uhttpd only on an actual change). Cost is one cheap SSH round-trip per AP per
day; benefit is that a reflash self-heals within 24h.

**Baked key ⇒ the key is reused across renewals.** Rotating on every renewal
(the modern ACME default) is impossible here without on-device key generation,
which `sysupgrade -n` would defeat. The key rotates when you regenerate +
rebuild + reflash instead. Acceptable for a LAN-only admin surface with no
certificate pinning; if you do rotate, you must **delete lego's stored
certificate** (`/var/lib/lego/certificates/<fqdn>.*`) or it will try to *renew*
the old cert — which no longer matches the new key — instead of issuing fresh.

**LuCI must be added explicitly, and `uhttpd` must be bound, not firewalled:**
LuCI is in no device's default package set, so `luci-ssl` is added in
`config.toml` `[aps].packages_add` (it pulls `luci-light` + the mbedtls TLS backend,
matching the fleet's existing mbedtls choice). Critically, **the APs run no firewall**
— `firewall4` is in `packages_remove` — so the *listen address* is the
only isolation mechanism. The generated `/etc/config/uhttpd` binds
`listen_http`/`listen_https` to the AP's management IP, never `0.0.0.0`, which is
what keeps LuCI off the untrusted IoT bridge. Same posture as
`prometheus-node-exporter-lua`'s `listen_interface 'lan'`. Binding `0.0.0.0`
would silently expose LuCI to every IoT device.

**`accept-ap-cert.sh` validates structurally, not cryptographically:** there is
no `openssl` on the AP (luci-ssl uses mbedtls), so the receiver checks for a
well-formed PEM rather than verifying the cert against the key. That's
sufficient — the cert is signed for a CSR generated from *that AP's* public key,
so a mismatch is a build-time impossibility, not a runtime risk. The receiver
does guard the genuinely dangerous case: it keeps the old cert and **rolls back**
if uhttpd fails to come up, since a bad cert would otherwise leave LuCI
unreachable exactly when you need it to fix things.

**`cert` is opt-in and degrades cleanly:** an AP whose `[aps.<label>]` table
omits `cert = true` builds with no TLS material, no push key in
`authorized_keys`, and a plain-HTTP uhttpd. Nothing fails.

## Barebox Bootloader

Barebox runs as an EFI payload, managing A/B slot selection via the bootchooser framework.

### Key Files

- `recipes-bsp/barebox/barebox.bbappend` — builds barebox with `efi_defconfig`, compiles `state.dtb`, deploys both
- `recipes-bsp/barebox/barebox/bootchooser.cfg` — kconfig fragment enabling bootchooser + state
- `recipes-bsp/barebox/barebox/state.dts` — state description (compiled to DTB, placed on ESP)
- `recipes-bsp/barebox/barebox/env/boot/system0` / `system1` — boot scripts for each slot
- `recipes-bsp/barebox/barebox/env/nv/bootchooser.*` — bootchooser nv variables

### Barebox Pitfalls

**Global variable syntax in boot scripts:** Use `global foo="value"` (command with space), NOT `global.foo="value"` (dot assignment). The dot syntax is a direct variable assignment that silently fails if the parameter doesn't exist yet — causing arguments like `console=` to be missing from the kernel command line with no error.

**State backend wiring (state.dts):** Use a `fixed-partitions` node with a `partuuid` property pointing at the state partition's GPT partition entry UUID. Do NOT use `barebox,storage-by-uuid` (`CONFIG_STORAGE_BY_ALIAS`) — it creates link cdevs that trigger `BUG_ON(cdev->link)` in `cdev_readlink()` (fs/devfs-core.c:62) when a link-to-link chain forms. The `fixed-partitions` + `partuuid` approach makes `__of_cdev_find()` (drivers/of/of_path.c:65-71) call `cdev_by_partuuid()` directly, bypassing the link mechanism entirely. The `partuuid` must match the `--uuid=` of the state partition in the wks file.

**bootchooser.state_prefix format:** Must be `<state_device>.<inner_prefix>` (e.g. `state.bootstate`). Barebox splits on the first `.` at `common/bootchooser.c:371` — left side is passed to `state_by_name()`, right side is the variable prefix within the state. If the state DTS node is named `state` and the container is `bootstate`, the prefix must be `state.bootstate`.

**Kconfig fragments:** Symbols are merged via `merge_config.sh` on top of `BAREBOX_CONFIG` (e.g. `efi_defconfig`). Always verify symbols exist in the barebox source Kconfig before adding — non-existent symbols (e.g. `CONFIG_EFI_DEVICETREE`) are silently ignored. Check the built config: `grep SYMBOL tmp/work/.../barebox/.../build/.config`.

### Hardware

Onboard ethernet device: 0000:05:00.0
PCI ethernet board port 1: 0000:03:00.0
PCI ethernet board port 2: 0000:04:00.0