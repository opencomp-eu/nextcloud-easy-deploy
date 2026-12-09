# nextcloud-easy-deploy

Production-oriented Nextcloud for a VPS: Nextcloud with PostgreSQL and Valkey,
the Euro-Office Document Server for documents, and the Talk high-performance backend for
calls. Caddy provides HTTPS certificates.

On its own it is a complete Nextcloud server. Together with
[easydeploy-engine](https://github.com/opencomp-eu/easydeploy-engine) it is the
groupware half of the **Nextcloud deployment path** (Kanidm, Stalwart,
Nextcloud). In that setup the engine wires everything for you:

- **Sign-in:** people sign in with their Kanidm account (`user_oidc`).
  Members of the Kanidm group `nextcloud-admins` are Nextcloud
  administrators. The person who ran the wizard is in that group.
- **Mail:** every user whose email address is on the Stalwart domain gets a
  ready-to-use mailbox in Nextcloud Mail. Mail signs in to Stalwart as
  `mailbox%admin` with the recovery admin password, so users never type a mail
  password. Kanidm sign-in has no Nextcloud password. Apply stores the master
  password for accounts that already exist, and a small app stores it again at
  each sign-in and tells Mail that a password is available, so the mailbox
  syncs. Apply also makes Mail ignore QRESYNC and load its scripts with
  Nextcloud's content-security nonce, so the mailbox is drawn.
- **Calendar and contacts:** Nextcloud owns them (CalDAV/CardDAV at
  `https://<domain>/remote.php/dav/`).
- **Audit:** Nextcloud's `admin_audit` log goes into the engine's audit trail.

## Quick start

```bash
git clone --recurse-submodules https://github.com/opencomp-eu/nextcloud-easy-deploy.git
cd nextcloud-easy-deploy
bash wizard.sh
```

The wizard asks for the Nextcloud domain (for example `cloud.example.com`), the
office domain (`office.example.com`), the data directory, whether to run
Euro-Office and the Talk backend, and whether to allow call recording. Then it
deploys. Point DNS for both domains at the server first.

On a multi-service VPS, run `bash wizard.sh` in easydeploy-engine instead and
choose the Nextcloud path. The engine runs this wizard with `--from-engine`.

Without the wizard:

```bash
cp deploy.yaml.example deploy.yaml   # edit domains and data_dir
bash apply.sh --ensure-dependencies
```

## What apply does

`apply.sh` is idempotent. Re-run it after editing `deploy.yaml`.

1. It generates secrets once, into `.nextcloud-easy-deploy/secrets.yaml` (mode 0600).
2. It renders the Caddy site blocks: a standalone `caddy/Caddyfile`, or the
   integrate fragment `.nextcloud-easy-deploy/integration/caddy.caddy` that
   easydeploy-engine includes.
3. It starts the containers. The Nextcloud image installs Nextcloud on first
   start and upgrades it when `nextcloud.tag` changes. If the site still says
   "Update needed" after that (an enabled app version changed), apply runs
   `occ upgrade` itself.
4. It configures Nextcloud through `occ`:
   - trusted domain, proxy settings, and cron background jobs
   - the apps from `nextcloud.apps`
   - Kanidm sign-in
   - the Euro-Office connector (`eurooffice` app: Document Server URL and JWT secret)
   - Talk: the signaling server, this server's TURN and STUN (in place of
     Nextcloud's public STUN server), and the recording server when it is on
   - Mail provisioning
   - the audit log

   Commands that carry a secret pass their arguments to PHP on stdin
   (`php/occ-stdin.php`), so secrets never show in a process list.

| Container | Role |
|---|---|
| `nextcloud` | Nextcloud (Apache) |
| `nextcloud_cron` | Background jobs every 5 minutes |
| `nextcloud_postgres` | PostgreSQL 16. Nextcloud uses its own `nextcloud` role, which has no superuser rights |
| `nextcloud_valkey` | File locking and cache (Valkey, the open-source Redis fork) |
| `nextcloud_eurooffice` | Euro-Office Document Server at `office.domain` (if `office.enabled`). Needs about 4 GB of RAM; the first start takes several minutes |
| `nextcloud_talk_signaling` | Talk signaling server (if `talk.enabled`) |
| `nextcloud_talk_janus` | Janus WebRTC gateway: carries call media (host network) |
| `nextcloud_talk_turn` | eturnal TURN and STUN server (host network) |
| `nextcloud_talk_recording` | Call recording (if `talk.recording.enabled`) |
| `nextcloud_caddy` | HTTPS (standalone mode only) |

## Talk high-performance backend

Group calls go through the high-performance backend (HPB) instead of every
browser sending its video to every other browser:

```
browser ──wss──► Caddy ──► signaling ──ws (nextcloud-net gateway)──► Janus
browser ══UDP 20000-29999 (media)═════════════════════════════════► Janus
browser ══TCP/UDP 3478 (TURN)══► eturnal ══relay 49152-49400══════► Janus
```

- **Signaling** (`strukturag/nextcloud-spreed-signaling`) is served at
  `https://<nextcloud.domain>/standalone-signaling/`. It runs NATS in-process,
  which is all a single signaling server needs.
- **Janus** runs on the host network, so media reaches it without Docker's
  port proxy (which starts two processes for every published port) and
  without NAT. Its API listens only on the `nextcloud-net` gateway address. The
  Janus binary comes from Nextcloud's `aio-talk` image, a minimal build kept
  current with Talk.
- **eturnal** answers STUN and TURN on port 3478 (UDP and TCP). People on
  networks that block UDP or the Janus range relay through it. It never relays
  to loopback, private, link-local or Docker addresses. Talk uses this server for
  STUN too, so no call metadata goes to `stun.nextcloud.com`.
- **Recording** (`talk.recording.enabled`, off by default) records calls in a
  headless Firefox with ffmpeg. While a call is recorded it needs about 1 GB of
  RAM and a CPU core. The recording lands in the moderator's files.

Apply works out the addresses to announce from this server's default route. If
the server sits behind 1:1 NAT (the public address is not on the server
itself), set `talk.public_ipv4` (and `talk.public_ipv6`).

**Open these ports in the firewall:**

| Port | Protocol | For |
|---|---|---|
| `talk.turn.port` (3478) | TCP and UDP | TURN and STUN |
| `talk.janus.port_range` (20000-29999) | UDP | Media straight to Janus |
| `talk.turn.relay_port_range` (49152-49400) | UDP | TURN relays |

With only the TURN ports open, calls still work: media then relays through
eturnal, which costs a little latency. The Janus range sits below Linux's
ephemeral ports (32768-60999), so it never collides with outgoing connections.

If the server runs a host firewall such as ufw, the signaling container must
also reach Janus's API on the gateway. Apply prints the exact rules when ufw
is active, and explains it when the signaling server cannot reach Janus:

```bash
sudo ufw allow 3478/tcp
sudo ufw allow 3478/udp
sudo ufw allow 20000:29999/udp
sudo ufw allow 49152:49400/udp
sudo ufw allow in on <nextcloud-net bridge> to <gateway> port 8188 proto tcp
```

Upgrading from the all-in-one `nextcloud_talk` container needs nothing:
apply removes it and starts the separate services. `talk.turn_port` still
works in place of `talk.turn.port`.

## Signing in

- **With Kanidm (engine):** the login page sends people straight to Kanidm.
- **Local administrator:** user `nextcloud.admin_user` (default `admin`). The
  password is `NEXTCLOUD_ADMIN_PASSWORD` in `.nextcloud-easy-deploy/secrets.yaml`.
  When Kanidm sign-in is on, use `https://<domain>/login?direct=1`. Keep this
  account for break-glass access.

To keep local accounts only, set `auth.oidc.managed: false`. To configure Mail
accounts by hand, set `mail.managed: false`.

## Operations

```bash
bash start.sh | bash stop.sh           # containers, with the files apply rendered
bash update.sh                         # git pull; apply only when something changed
bash scripts/compose.sh logs -f nextcloud
bash scripts/maintenance.sh on|off     # Nextcloud maintenance mode
docker exec -u www-data nextcloud php occ <command>
```

A shared address such as `info@example.com` is a mailbox of its own, shown in
each named person's Mail next to their personal inbox. The mail-users sync
does not remove it. Re-running the command leaves an existing mailbox and
Mail account in place.

```bash
uv run python -m scripts.shared_inbox info@example.com thomas ada
uv run python -m scripts.shared_inbox info@example.com thomas --name "Company inbox"
```

## Backups

Backups use the shared easydeploy-lib Borg pipeline. Configure them in the
`backup:` block of `deploy.yaml`. A backup holds:

- `deploy.yaml` and `.nextcloud-easy-deploy/` (including the secrets)
- `<data_dir>/html` (code, `config.php`, and apps)
- `<data_dir>/data` (user files)
- a `pg_dump` of the database

```bash
bash backup.sh                 # hot backup (the database dump is consistent)
bash backup.sh --cold          # maintenance mode while staging: files and database match exactly
bash backup.sh --export /root/nextcloud.tar.gz --encrypt
bash restore.sh --latest       # or --archive NAME, or --file PATH
bash bootstrap-from-backup.sh /root/nextcloud.tar.gz   # fresh VPS
```

Restore puts files back first. Then it starts only PostgreSQL
(`scripts/start-postgres.sh`), loads the dump, and re-applies.

## Development

```bash
uv sync --dev
uv run pytest
```

The tests include `docker compose config` checks of the merged compose model.
They are skipped when Docker is not installed.

## Licence

Copyright (C) 2026 OpenComp ApS.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU Affero General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. See [LICENSE](LICENSE).

SPDX-License-Identifier: AGPL-3.0-or-later

This repository contains deployment tooling only. The software it installs (container images) is licensed by its own authors under their own terms.
