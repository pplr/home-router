# HTTPS names for the NAS and its apps

| Address | Serves | Name |
|---|---|---|
| `10.0.0.10` | TrueNAS console, SMB, app ports | `nas.verson.lplr.eu` |
| `10.0.0.11` | Traefik (official TrueNAS app, routes in `dynamic.yml`) | `grafana.verson.lplr.eu` |

Both names are local-only, served by the router from `[[hosts]].fqdns` in
`config.toml`. Rebuild and RAUC-update the router after changing them.

## Setup, in order

1. **Static addresses.** TrueNAS → Network. In *Global Configuration*, set the
   default gateway and nameserver to `10.0.0.1`. Edit the interface: static,
   `10.0.0.10/24` first, then `10.0.0.11/24`. *Test Changes*, check that
   `https://10.0.0.10` still answers, then save; otherwise it rolls back.
2. **Console on `.10` only.** System → General Settings → GUI: replace
   `0.0.0.0` with `10.0.0.10`, keep ports 80/443. Traefik can't bind them on
   `.11` until this is done.
3. **OVH key.** Create a separate application and consumer key for the NAS, with
   the zone-only rights listed in
   `layers/meta-futro-s920/files/secrets/README.md`, so it can be revoked
   without touching the router.
4. **Traefik.** Create a dataset `apps/traefik`, then from the repo root:
   ```bash
   ssh root@nas.lan install -d -o 568 -g 568 /mnt/apps/traefik/config /mnt/apps/traefik/acme
   scp monitoring/traefik/dynamic.yml root@nas.lan:/mnt/apps/traefik/config/
   ```
   (or create the directories and copy the file from a root shell on the NAS).
   Install **Traefik** from Apps → Discover Apps with the settings below.
5. **Grafana.** Set `GF_SERVER_ROOT_URL=https://grafana.verson.lplr.eu/` in the
   app's environment. Port 30037 keeps working for `build.py --push` and superfan.
6. **Console certificate.** Credentials → Certificates: add an OVH ACME
   DNS-Authenticator, create a CSR for `nas.verson.lplr.eu`, issue an ACME
   certificate from it, then select it in the GUI settings.

## Traefik app settings

**Entry points** (Network Configuration). Declare these first: the app rejects
any `--entrypoints.<name>` flag whose name isn't in this list.

| Name | Port | Protocol | Host IP |
|---|---|---|---|
| `web` | 80 | TCP | `10.0.0.11` |
| `websecure` | 443 | TCP | `10.0.0.11` |

**Additional arguments**, flag and value in their separate fields:

| Flag | Value |
|---|---|
| `--providers.docker.exposedbydefault` | `false` |
| `--entrypoints.web.http.redirections.entrypoint.to` | `websecure` |
| `--entrypoints.websecure.http.tls.certresolver` | `ovh` |
| `--entrypoints.websecure.http.tls.domains[0].main` | `*.verson.lplr.eu` |
| `--certificatesresolvers.ovh.acme.dnschallenge.provider` | `ovh` |

The app always enables Traefik's Docker provider (and mounts the Docker
socket); without `exposedbydefault=false` every other container gets a route.
Entry point addresses and the ACME storage path are set by the app, which
rejects flags for them.

**Additional environment variables:** `OVH_ENDPOINT` (`ovh-eu`),
`OVH_APPLICATION_KEY`, `OVH_APPLICATION_SECRET`, `OVH_CONSUMER_KEY`.

**Storage**, both as host paths: config → `/mnt/apps/traefik/config`,
ACME → `/mnt/apps/traefik/acme` (holds the issued certificate).

Leave *API Insecure* off and the user/group at 568.

## Test before the router is updated

```bash
curl -I --resolve grafana.verson.lplr.eu:443:10.0.0.11 https://grafana.verson.lplr.eu/
```
