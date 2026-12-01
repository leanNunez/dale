# Dale v0.3 runbook

How to run the public demo on one server. Everything here was checked against the scripts and the
CLI in this repository. Values the owner still has to choose are marked **PLACEHOLDER**; nothing
below invents them.

| Placeholder | Decided by |
|---|---|
| `<domain>`: the demo's hostname | Gate 17.6, log D14 |
| Privacy contact address (`DALE_DEMO_PRIVACY_CONTACT`) | Gate 13c.3 |
| `<owner>`: the owner's user on the server, and `<server>`: its SSH name | Gate 17.5 |
| `<alert command>`: how the owner is told | Gate 17.14a |

This file is Markdown, which the key-name scan does not read, so it may name the variables. A key
or a password never goes in a tracked file or in CI.

## 1. Layout

| Path | What | Owner and mode |
|---|---|---|
| `/opt/dale/dale-deploy` | `deploy/server/dale-deploy.sh` | root, 755 |
| `/opt/dale/deploy/compose.yml`, `/opt/dale/deploy/db/init.sh` | Compose file, database first-start script | root, 644 and 755 |
| `/opt/dale/db/roles.sql` | the database roles | root, 644 |
| `/opt/dale/state/current`, `previous` | `<version> <digest>`, written by the script | root, state is 700 |
| `/etc/dale/app.env`, `owner.env`, `db.env` | every password and the demo key | root, 600 |
| `/etc/caddy/Caddyfile` | `deploy/Caddyfile` | root |

`/opt/dale`, `deploy/` and `db/` must be root-owned and not group- or world-writable; the script
refuses to run otherwise. The deploy script does not update these files: when a release changes
`deploy/` or `db/roles.sql`, its notes say so, and you copy them again from the tag.

## 2. Server setup (once)

1. A Linux server with **Docker Engine 28 or later** (the script refuses older ones: before 28 the
   local network can reach ports published on `127.0.0.1`), Caddy from its official package, `curl`,
   `python3`, `openssl` and `sudo`. Inbound: only 22, 80 and 443.
2. Copy `deploy/compose.yml`, `deploy/Caddyfile`, `deploy/db/init.sh`, `db/roles.sql` and
   `deploy/server/dale-deploy.sh` from a checkout of the release tag to the server, then:

   ```bash
   sudo install -d -m 755 -o root -g root /opt/dale /opt/dale/deploy /opt/dale/deploy/db /opt/dale/db
   sudo install -m 644 -o root -g root compose.yml /opt/dale/deploy/compose.yml
   sudo install -m 755 -o root -g root init.sh /opt/dale/deploy/db/init.sh
   sudo install -m 644 -o root -g root roles.sql /opt/dale/db/roles.sql
   sudo install -m 755 -o root -g root dale-deploy.sh /opt/dale/dale-deploy
   sudo install -m 644 -o root -g root Caddyfile /etc/caddy/Caddyfile
   ```
3. `dale-deploy` for the owner, in `/etc/sudoers.d/dale` (mode 440, check it with `visudo -cf`),
   exactly this and nothing more (no `SETENV`, no `env_keep`). The `Defaults!` line is scoped to
   this command: a global `secure_path` would replace the system one for every sudo user. As root
   the script also fixes its own `PATH` (log D177):

   ```
   Defaults!/opt/dale/dale-deploy secure_path="/usr/sbin:/usr/bin:/sbin:/bin"
   <owner> ALL=(root) NOPASSWD: /opt/dale/dale-deploy
   ```
4. The three env files, root-only (`sudo -i`, then `umask 077; install -d -m 700 /etc/dale`). The
   passwords are random hex, so they are safe inside a URL:

   ```bash
   pg=$(openssl rand -hex 16); own=$(openssl rand -hex 16)
   app=$(openssl rand -hex 16); ver=$(openssl rand -hex 16)
   printf 'POSTGRES_USER=postgres\nPOSTGRES_PASSWORD=%s\nDALE_OWNER_PASSWORD=%s\nDALE_APP_PASSWORD=%s\nDALE_VERIFIER_PASSWORD=%s\n' \
     "$pg" "$own" "$app" "$ver" > /etc/dale/db.env
   printf 'DALE_OWNER_DATABASE_URL=postgresql+psycopg://dale_owner:%s@127.0.0.1:5432/dale\n' "$own" > /etc/dale/owner.env
   ```

   `/etc/dale/app.env` (the host runs on the host network, so the database is `127.0.0.1`):

   ```
   DALE_WEB_MODE=demo
   DALE_WEB_COMPANY=el-hornero
   DALE_APP_DATABASE_URL=postgresql+psycopg://dale_app:<app>@127.0.0.1:5432/dale
   DALE_VERIFIER_DATABASE_URL=postgresql+psycopg://dale_verifier:<ver>@127.0.0.1:5432/dale
   DALE_WEB_ALLOWED_HOSTS=<domain>
   DALE_WEB_ALLOWED_ORIGINS=https://<domain>
   DALE_DEMO_SESSION_SECRET=<openssl rand -hex 24>
   DALE_DEMO_TEMPLATE_CUSTOMER=C-001
   DALE_DEMO_PRIVACY_CONTACT=<PLACEHOLDER: the alias of gate 13c.3>
   ANTHROPIC_API_KEY=<PLACEHOLDER: the demo workspace key of gate 17.7>
   ```

   Do not set `ANTHROPIC_BASE_URL` or a proxy variable: the host refuses a base URL that is not
   loopback, because the SDK would send the key to it. The session secret needs 32 or more
   characters. Optional settings, all with a default and a maximum (a bad value stops the host with
   exit 2, naming the variable):

   | Variable | Default | Meaning |
   |---|---|---|
   | `DALE_DEMO_DAILY_CAP_USD` | 0.50 | model spend per Buenos Aires day (at most 5.00) |
   | `DALE_DEMO_RESET_AT` | 04:00 | nightly reset, `HH:MM` Buenos Aires time; the privacy page and the READMEs say 04:00, so change them with it |
   | `DALE_DEMO_DRAIN_SECONDS` | 240 | how long the reset waits for requests in flight (no maximum; see below) |
   | `DALE_DEMO_CONCURRENT_TURNS` | 4 | turns at once |
   | `DALE_DEMO_LIVE_CONVERSATIONS` | 10 | open conversations |
   | `DALE_DEMO_SESSION_CONVERSATIONS_PER_DAY` | 3 | per session |
   | `DALE_DEMO_IP_CONVERSATIONS_PER_DAY` | 4 | per address (the IP default is 4, log D111) |
   | `DALE_DEMO_IP_TURNS_PER_DAY` | 60 | per address |
   | `DALE_DEMO_CONVERSATION_TURNS` | 20 | customer turns per conversation |
   | `DALE_DEMO_CONVERSATION_PRESSES` | 20 | button presses per conversation |
   | `DALE_DEMO_TRANSCRIPT_EVENTS` | 500 | stored events per conversation; past it, writes stop |
   | `DALE_DEMO_IDLE_TTL_MINUTES` | 30 | idle conversation |
   | `DALE_DEMO_CONVERSATION_LIFETIME_MINUTES` | 120 | any conversation |
   | `DALE_DEMO_RETENTION_DAYS` | 30 | must stay 30, the notice's period, or the host stops |
   | `DALE_TURN_DEADLINE_SECONDS` | 90 | one turn's limit (above 30; no maximum) |

   The real constraint on those two: the drain must be above `max(deadline + 5 + 30, 60 + 30) + 30`
   seconds (the host stops with exit 2 otherwise), and the app's `stop_grace_period` is 270 s in
   `compose.yml`, so a drain or deadline that raises the drain past it also needs that file changed.

   After editing `app.env`, recreate the app while the demo is paused:
   `DALE_IMAGE=ghcr.io/leannunez/dale@<digest in current> docker compose -f
   /opt/dale/deploy/compose.yml up -d --no-deps --force-recreate app` (live conversations end).
5. Caddy: `DALE_DOMAIN=<domain>` in its environment (`systemctl edit caddy`, then
   `[Service]` / `Environment=DALE_DOMAIN=<domain>`), validate with
   `DALE_DOMAIN=<domain> caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile`. The
   Caddyfile sets `admin off`, so **`systemctl reload caddy` fails: use `systemctl restart caddy`**
   after any change to it.
6. DNS: the `<domain>` A record to the server (gate 17.6). Caddy fetches its certificate on the
   first request.
7. If the GHCR package is private, root's Docker needs a read-only token, because `sudo` runs
   `docker pull` as root: `docker login ghcr.io` as root with a token that has only
   `read:packages` (it lands in `/root/.docker/config.json`).
8. The three helper scripts (`dale-demo`, section 3; `dale-backup`, section 6; `dale-deadman`,
   section 7), then the cron lines of sections 6 and 7.

## 3. The operator commands

The commands run in a throwaway container of the running image. Install this as
`/usr/local/sbin/dale-demo` (root, 750):

```bash
#!/usr/bin/env bash
set -euo pipefail
read -r _ digest < /opt/dale/state/current
DALE_IMAGE="ghcr.io/leannunez/dale@$digest" exec docker compose -f /opt/dale/deploy/compose.yml \
  run -T --rm --no-deps app python -m dale.apps.demo "$@"
```

| Command | What it does |
|---|---|
| `dale-demo status` | prints one line per field (below) |
| `dale-demo pause [--reason operator\|deploy]` | pauses; idempotent |
| `dale-demo resume [--if-reason operator\|deploy]` | resumes; with `--if-reason`, only a pause with that reason |
| `dale-demo reset` | asks the host for the nightly reset at its next tick (30 s) |
| `dale-demo purge --expired` | deletes transcripts older than the retention, and old counters |
| `dale-demo purge --conversation <reference>` | deletes one conversation (see below) |

Exit codes: **0** done, or `status` read every field and none alerts; **1** the control row cannot
be read or written, a `reset` write fails, a `purge` store fails, or a `status` field is unknown; **2** bad arguments, a missing or unusable
database URL, a bad setting, or a malformed reference; **3** `resume --if-reason` found a pause
with another reason and left it; **4** `status` read every field and the demo is paused (any reason,
`initial` included) or the host is not reporting (no heartbeat for 2 minutes); **5** `resume
--if-reason deploy` handed its pause to a pending reset, which lifts it when it ends. 1 wins over 4.
Output holds states, numbers and error classes only.

`status` fields: `control`, `daily cap (this command's settings)`, `spend today`, `spend this month`, `reservations today`,
`last reset`, `heartbeat`, `host`, `conversations today`, `turns today`, `errors in the last 24 h`,
`counters today`. `last reset` is `ok`, `drain_timeout` or `reseed_failed` with its time; anything
but `ok` leaves the demo paused (`reset`): read it, fix the cause, then `reset` or `resume`.

**A deletion request**: ask for the conversation reference the page shows, run
`dale-demo purge --conversation <reference>` (exit 0 also when nothing matched), and reply to the
sender. The purge removes the transcript and its events; the backups hold no conversations
(section 6).

**Uptime check**: an external free monitor on `https://<domain>/health` every 1 to 5 minutes
(`/health` answers 200 also while the demo is paused). The owner chooses the service.

## 4. First deploy and every deploy

From the owner's machine, with `gh` signed in and an SSH key for the server:

```bash
DALE_DOMAIN=<domain> DALE_DEPLOY_SSH=<owner>@<server> deploy/deploy.sh v0.3
```

It reads the one digest from the GitHub release, runs
`sudo /opt/dale/dale-deploy <version> <digest>` on the server, then `deploy/smoke.sh <domain>` from
your machine, then (not on a first deploy) `sudo /opt/dale/dale-deploy resume <version> <digest>`.
The smoke needs `curl` and an `nc` that takes `-z` (OpenBSD or ncat) and must reach port 443 of
the domain; if your network filters outbound 5432 or 8000, a closed and a filtered port look the
same, so run it from a network that does not. The script's exit: 0 deployed, 1 failed, 2 bad
argument or setting. A resume answering 5 means a reset now holds the pause; answering 3 means
another pause holds: do not retry either, read `status`.

On the server, the script checks Docker 28 and the first-deploy condition, pulls by digest and
checks that the version names that digest (a wrong digest stops here, before anything is paused),
starts the database, pauses the demo (`deploy`), migrates with the new image (a failed migration
resumes only its own pause and the old version keeps serving), records `current` and `previous`,
starts the app and checks `/health`. A deploy or a restart ends live conversations.

**First deploy.** There is no app yet: the migration seeds the control row `paused (initial)` and
the demo stays paused until you resume it. The host's first tick reseeds the catalog. Before
resuming, run `dale-demo status` and check `last reset: ok`, a fresh heartbeat and
`control: paused (initial)`; then `dale-demo resume`. A lost `state/` with the app running stops
the script: write `current` by hand from `docker compose ps` and the release notes.

## 5. Failed smoke and manual rollback

A failing smoke exits 1 and resumes nothing: the demo stays `paused (deploy)`. So does a
`dale-deploy` that fails at `up -d app` or at `/health` (`current` already names the new release).
There is no automatic rollback. With a previous version, from the server:

1. `cat /opt/dale/state/previous` gives `<version> <digest>`; `current` is the failed release.
2. **The failed release added no migration** (its notes say so): `sudo /opt/dale/dale-deploy
   <previous version> <previous digest>`. It records the failed release as `previous`. If it stops
   at "the deploy pause failed: nothing changed" (the failed image cannot run its CLI), go to
   step 3.
3. **It added a migration** (v0.3 itself is 0006 and 0007): the old image's migration would fail
   and leave the demo paused, so start the old image without migrating:

   ```bash
   DALE_IMAGE=ghcr.io/leannunez/dale@<previous digest> docker compose -f /opt/dale/deploy/compose.yml up -d app
   ```

   Check `/health` as the script does (`curl -fsS -H "Host: 127.0.0.1:8000" -H "X-Forwarded-For:
   127.0.0.1" http://127.0.0.1:8000/health`), then rewrite the records, or the next deploy pauses
   with the wrong image: `cd /opt/dale/state; failed=$(cat current); prev=$(cat previous);
   umask 077; printf '%s\n' "$prev" > current; printf '%s\n' "$failed" > previous`.
4. From the owner's machine run `deploy/smoke.sh <domain>`. Only if it passes:
   `ssh <owner>@<server> sudo /opt/dale/dale-deploy resume <version> <digest>`, with the
   rolled-back record, which is now `current` (it resumes only the `current` record, and only when
   it answers `/health`).
5. **No previous version** (a first deploy failed): `DALE_IMAGE=... docker compose -f
   /opt/dale/deploy/compose.yml stop app` and stay paused.

## 6. Backups and the nightly wipe

**The nightly wipe** (04:00 Buenos Aires, `DALE_DEMO_RESET_AT`). The host pauses (`reset`), waits
up to 240 s for requests in flight, ends every conversation (visitors get `demo_reset`) and reseeds
inside one transaction, then resumes. It **deletes**: every visitor customer and their orders and
all `brain` rows of El Hornero (conversations, proposals, hand-off notes), and puts the catalog
back. It **keeps** the whole `demo` schema: control state, the spend ledger, the daily counters and
the transcripts. Under an operator pause the reset still runs and does not resume. Under a deploy
pause it waits and runs after the deploy resumes. Transcripts older than 30 days and counters
of a day more than 2 days back (up to three days are kept) are purged separately, once per Buenos Aires day, at the first tick after midnight, by the scheduler, not in the 04:00 reset.

**Backups** (log D188). What is worth keeping is the spend ledger (`demo.spend_day`,
`demo.spend_request`): it holds no personal data and the monthly figure needs it. The `erp` and
`brain` data is rebuilt by the reseed, the schema by the migrations, and conversations are
deliberately **not** copied, so a deletion request leaves nothing in a backup and the 30-day
promise holds. Daily dump to `/var/backups/dale`, mode 600, kept 14 days, on the same server.
Install as `/usr/local/sbin/dale-backup` (root, 750) and run it from root's cron
(`30 5 * * * /usr/local/sbin/dale-backup`):

```bash
#!/usr/bin/env bash
set -euo pipefail
umask 077
dir=/var/backups/dale
install -d -m 700 "$dir"
file="$dir/spend-$(date +%F).dump"
docker exec dale-db-1 pg_dump -U postgres -d dale --format=custom \
  -t demo.spend_day -t demo.spend_request > "$file.tmp"
mv "$file.tmp" "$file"
find "$dir" -name 'spend-*.dump' -mtime +13 -delete
```

Do **not** enable the provider's whole-disk snapshots without telling the owner of the privacy
page: they would copy the transcripts for as long as the provider keeps them.

**Restore.** After a lost database volume, with `image=ghcr.io/leannunez/dale@<digest in current>`
and `c="docker compose -f /opt/dale/deploy/compose.yml"`:
`DALE_IMAGE=$image $c stop app`; `DALE_IMAGE=$image $c up -d --wait db` (a new volume runs
`init.sh`: roles and an empty database); `DALE_IMAGE=$image $c --profile ops run -T --rm migrate`
(the schema, and the control row `paused (initial)`);
`docker exec -i dale-db-1 pg_restore -U postgres -d dale --data-only --exit-on-error < /var/backups/dale/spend-<date>.dump`;
`DALE_IMAGE=$image $c up -d app`. Check `dale-demo status` (the first tick reseeds) and resume by
hand.

**Restore drill** (monthly, and before trusting a new server):

```bash
docker run -d --rm --name dale-drill -e POSTGRES_PASSWORD=drill <the postgres image in compose.yml>
until docker exec dale-drill pg_isready -U postgres; do sleep 1; done
docker exec dale-drill psql -U postgres -c 'create schema demo'
docker exec -i dale-drill pg_restore -U postgres -d postgres --no-owner --no-privileges --exit-on-error < /var/backups/dale/spend-<date>.dump
docker exec dale-drill psql -U postgres -tc 'select count(*) from demo.spend_request'
docker stop dale-drill
```

The count must be above 0 once the demo has had traffic.

## 7. Dead-man alert

A cron entry on the server (`*/5 * * * * /usr/local/sbin/dale-deadman`) runs `status` and tells the
owner on any exit other than 0: exit 4 (paused, or the host is not reporting) or exit 1 (a field
cannot be read). It alerts once, on the second failing run in a row, so a deploy or a nightly
reset does not wake anyone, and again only after a good run. Exit 4 also fires on the first
deploy's `paused (initial)`, which is how gate 17.14a proves it works.

```bash
#!/usr/bin/env bash
state=/var/lib/dale-deadman
mkdir -p "$state"
out=$(/usr/local/sbin/dale-demo status 2>&1) && { rm -f "$state/bad"; exit 0; }
code=$?
n=$(( $(cat "$state/bad" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$state/bad"
if [ "$n" -eq 2 ]; then
  printf 'dale: status exit %s\n%s\n' "$code" "$out" | <alert command: PLACEHOLDER, gate 17.14a>
fi
```

## 8. Incident order

1. `dale-demo pause`: no new conversation, turn or model call.
2. Disable the demo workspace key in the Anthropic Console. The USD 15 monthly limit on that
   workspace is the backstop; the code cap is USD 0.50 a day.
3. Stop Compose: `DALE_IMAGE=... docker compose -f /opt/dale/deploy/compose.yml stop`.
4. Remove the DNS record of `<domain>`.

Then read `status` and the app log (`docker logs dale-app-1`) before anything comes back.

## 9. Release procedure (owner)

Every paid run (`uv run pytest evals --live --record --report v0.3 --model claude-haiku-5-5`, with
your own `ant` profile, on a clean `dev` commit after ADR 0013's commit) is committed **as
written**, a failing one too, and never renamed, moved or edited: a run that was never committed
cannot be seen by `scripts/check_release.py`. The next paid run refuses while a report of its
version and model is uncommitted, so commit or remove it first; a replay with `--report v0.3`
refuses once `v0.3-<model>.json` is committed. A rerun is written as `-2`, `-3`. Then
`uv run python scripts/check_release.py v0.3 --before-tag`, the merge of `dev` to `main` with a
merge commit, and the tag `v0.3`, whose workflow publishes the image and the release.

**Secret scan on the tag** (log D191): the `report` job runs gitleaks over every commit of every
ref the checkout fetched (`--all`: every branch and tag of the repository, not only the tag's
history), then over the checked-out tree. If it stops on an old secret, first confirm that the key
was rotated, then either commit the finding's `Fingerprint` line to `.gitleaksignore` at the
repository root (each scan prints its own) or delete the stale branch that holds it, and push the
tag again. Never ignore a key that is still live.

**Latency** (log D10): after at least 24 hours or 50 turns, copy `scripts/latency_report.py` to
the server and run `docker logs dale-app-1 2>&1 | python3 latency_report.py`. It prints count,
p50 and p95 for `message` and `confirm`, and nothing else; hand over only that output. The log
starts at the last recreate of the app, and the `json-file` cap (5 files of 10 MB) is a size bound,
not an age bound. Request lines hold the conversation id and 8 hex digits of the session hash, so
at low traffic they could outlive the 30 days: recreate the app at least monthly (a deploy does;
otherwise `up -d --no-deps --force-recreate app` while paused), which removes the old log.

## 10. Routine

Patch the server monthly (`apt upgrade`); after a reboot Docker restarts `db` and `app`
(`unless-stopped`) and Caddy starts as a service, and the demo keeps the control state it had.
Single server, one instance, no high availability: the demo is down while it reboots.
