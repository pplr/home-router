# HTTPS names for the NAS and its apps

| Address | Serves | Name |
|---|---|---|
| `10.0.0.10` | TrueNAS console, SMB, app ports | `nas.verson.lplr.eu` |
| `10.0.0.11` | Traefik (`compose.yml`) | `grafana.verson.lplr.eu` |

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
4. **Traefik.** Create a dataset `apps/traefik`, then in a root shell:
   ```bash
   install -d -o 568 -g 568 -m 700 /mnt/apps/traefik/state
   install -m 600 /dev/null /mnt/apps/traefik/ovh.env
   ```
   Fill `ovh.env` with `OVH_ENDPOINT=ovh-eu`, `OVH_APPLICATION_KEY=…`,
   `OVH_APPLICATION_SECRET=…` and `OVH_CONSUMER_KEY=…`. Then Apps → Discover
   Apps → ⋮ → Install via YAML, name it `traefik`, paste `compose.yml`.
5. **Grafana.** Set `GF_SERVER_ROOT_URL=https://grafana.verson.lplr.eu/` in the
   app's environment. Port 30037 keeps working for `build.py --push` and superfan.
6. **Console certificate.** Credentials → Certificates: add an OVH ACME
   DNS-Authenticator, create a CSR for `nas.verson.lplr.eu`, issue an ACME
   certificate from it, then select it in the GUI settings.

## Test before the router is updated

```bash
curl -I --resolve grafana.verson.lplr.eu:443:10.0.0.11 https://grafana.verson.lplr.eu/
```
