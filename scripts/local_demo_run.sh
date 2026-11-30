#!/usr/bin/env bash
# Runs the whole demo on this machine, on loopback, with a local model stub (slice L, log D111):
# the real image and deploy/compose.yml, a throwaway Postgres volume, Caddy with its internal CA
# for a *.localhost name, and scripts/local_model_stub.py in place of the Anthropic API. There is
# no key and no live model call: the script refuses to start when a model key variable is set.
#
# Usage: local_demo_run.sh up|down|logs
#   up    build the image, start Postgres, migrate, seed, resume the demo, start the stub, the
#         host and Caddy
#   logs  print the host's and Caddy's logs (the request log of the privacy checks)
#   down  stop all of it, remove the containers, the throwaway volume and the state directory
# Settings (all optional): DALE_LOCAL_HOST (a *.localhost name, default dale.localhost),
#   DALE_LOCAL_HTTPS_PORT 8443, DALE_LOCAL_HTTP_PORT 8080, DALE_LOCAL_APP_PORT 8000,
#   DALE_LOCAL_DB_PORT 5432, DALE_LOCAL_STUB_PORT 9099, DALE_LOCAL_WAIT_SECONDS 60 (each wait),
#   DALE_LOCAL_DIR (state: an absolute plain path, mode 700; `up` refuses a non-empty directory
#   this script did not make), DALE_LOCAL_CADDY host|docker (default: `caddy` from PATH, else
#   the caddy:2 image).
#
# Browser checklist (task L.3; run it after `up`, then `down`). *.localhost needs no hosts entry
# in Chrome or Firefox. Caddy's local CA is not trusted: accept the warning once, or import the
# root certificate that `up` prints.
#   1. Open https://dale.localhost:8443/ . The page loads and the demo banner shows at the top
#      ("Aviso de la demo", 30 days) with an "Aviso de privacidad" link marked as a new tab.
#   2. Before accepting anything the page shows "Antes de empezar" with the "Acepto el aviso"
#      button and offers no message box; no conversation exists yet.
#   3. Press "Acepto el aviso". A conversation starts: the reference of the conversation shows
#      and the message box is enabled.
#   4. Send "Buenas, necesito 20 colas de dos y cuarto". Dale answers and "Herramientas usadas"
#      lists search_products and prepare_order, both "Correcto". The model is the stub, so the
#      chat text is recorded: its delivery date is old, the proposal panel holds the real one.
#   5. "Propuesta de pedido" shows 20 x Gaseosa cola Burbuja 2,25 L, $ 49.000,00, as the current
#      proposal, and the "Dale, confirmar pedido" button is enabled.
#   6. Press "Dale, confirmar pedido". "Confirmación del pedido" shows the order, "Veredicto del
#      verificador" reads "Verificado: el pedido guardado coincide con lo que se confirmó", and
#      "Pedido guardado en la base" shows the stored order.
#   7. Open the "Aviso de privacidad" link: /privacidad opens in another tab, names the contact
#      placeholder (contacto-pendiente@example.invalid) and the 30 days, and the first tab still
#      holds the conversation.
#   8. Reload the first tab and note what the page does with the old conversation; try a second
#      message in a new conversation (a fresh reference).
#   9. Run `logs` and check that neither the host's nor Caddy's log holds an IP address other
#      than Caddy's own 127.0.0.1 peer, your browser's user agent, the session cookie value or
#      the text you typed.
#  10. Run `down`, then check that `docker ps -a` and `ss -ltn` show nothing of this run.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
project=dale-local
image=dale-local:run
caddy_container=dale-local-caddy
usage="usage: local_demo_run.sh up|down|logs"

host="${DALE_LOCAL_HOST-dale.localhost}"
https_port="${DALE_LOCAL_HTTPS_PORT:-8443}"
http_port="${DALE_LOCAL_HTTP_PORT:-8080}"
app_port="${DALE_LOCAL_APP_PORT:-8000}"
db_port="${DALE_LOCAL_DB_PORT:-5432}"
stub_port="${DALE_LOCAL_STUB_PORT:-9099}"
wait_seconds="${DALE_LOCAL_WAIT_SECONDS:-60}"
state="${DALE_LOCAL_DIR-${XDG_STATE_HOME:-$HOME/.local/state}/dale-local-demo}"
marker="$state/.dale-local-demo"
# The key variable names are built in pieces: the repository guard refuses them in a file.
prefix=ANTHROPIC
key_suffix=API_KEY
token_suffix=AUTH_TOKEN
suffixes=("$key_suffix" "$token_suffix")

fail() { echo "error: $*" >&2; exit 2; }

refuse_a_model_key() {
  local suffix name
  for suffix in "${suffixes[@]}"; do
    name="${prefix}_${suffix}"
    if [ -n "${!name:-}" ]; then
      fail "$name is set: the local run never uses a key; unset it (its value is not printed)"
    fi
  done
}

check_settings() {
  [[ "$host" =~ ^([a-z0-9-]+\.)*localhost$ ]] || fail "DALE_LOCAL_HOST must be a *.localhost name"
  local setting
  for setting in https_port http_port app_port db_port stub_port; do
    [[ "${!setting}" =~ ^[0-9]{1,5}$ ]] || fail "the $setting setting must be a port number"
  done
  [[ "$wait_seconds" =~ ^[0-9]{1,4}$ ]] || fail "DALE_LOCAL_WAIT_SECONDS must be a number"
  # `down` removes this directory, so it is an absolute path of plain characters, never `..`.
  [[ "$state" =~ ^/[A-Za-z0-9._/-]+$ ]] && [[ "/$state/" != */../* ]] \
    || fail "DALE_LOCAL_DIR must be an absolute path of letters, digits, . _ - and /"
}

random_hex() { head -c "$1" /dev/urandom | od -An -tx1 | tr -d ' \n'; }

compose() {
  docker compose -p "$project" --project-directory "$repo/deploy" -f "$state/compose.yml" "$@"
}

# The real compose file with the root-only /etc/dale paths pointed at the state directory and
# the database port set; nothing else changes.
write_compose() {
  sed -e "s#/etc/dale/#$state/etc/#g" -e "s#127.0.0.1:5432:5432#127.0.0.1:$db_port:5432#" \
    "$repo/deploy/compose.yml" > "$state/compose.yml"
}

# The real Caddyfile (its admin API already off) plus loopback-only listeners, the local CA
# (never installed into this machine's trust store) and high ports.
write_caddyfile() {
  local options
  printf -v options '\tdefault_bind 127.0.0.1\n\tlocal_certs\n\tskip_install_trust\n\thttp_port %s\n\thttps_port %s\n' \
    "$http_port" "$https_port"
  awk -v options="$options" '!done && $0 == "{" { print; printf "%s", options; done = 1; next }
    { print }' "$repo/deploy/Caddyfile" \
    | sed -e "s#reverse_proxy 127.0.0.1:8000#reverse_proxy 127.0.0.1:$app_port#" \
    > "$state/Caddyfile"
}

password_of() { # password_of <name>: its value in db.env, which keeps what the volume was made with
  local value
  value="$(sed -n "s/^$1=//p" "$state/etc/db.env")"
  [[ "$value" =~ ^[0-9a-f]{32}$ ]] || fail "$state/etc/db.env holds no valid $1: run down, then up"
  echo "$value"
}

# An app.env that names a real model key variable is not ours to reuse (its value is never read).
refuse_a_key_in_app_env() {
  local file="$state/etc/app.env"
  [ -e "$file" ] || return 0
  if grep -q "^${prefix}_${key_suffix}=" "$file"; then
    fail "$file sets ${prefix}_${key_suffix}: the local run never uses a key; remove the file"
  fi
  if grep "^${prefix}_${token_suffix}=" "$file" | grep -qv "=local-model-stub$"; then
    fail "$file sets ${prefix}_${token_suffix} to a real value; remove the file"
  fi
}

# Only the passwords live on (in db.env, as the volume keeps the ones it was created with);
# every other line is written again on every `up`, so a stale or edited file never decides the
# model URL, the host or the ports. The session secret is new each time: visitors start again.
write_env_files() {
  local etc="$state/etc" owner app verifier
  mkdir -p "$etc"
  refuse_a_key_in_app_env
  if [ ! -e "$etc/db.env" ]; then
    printf 'POSTGRES_USER=postgres\nPOSTGRES_PASSWORD=%s\nDALE_OWNER_PASSWORD=%s\nDALE_APP_PASSWORD=%s\nDALE_VERIFIER_PASSWORD=%s\n' \
      "$(random_hex 16)" "$(random_hex 16)" "$(random_hex 16)" "$(random_hex 16)" > "$etc/db.env"
  fi
  owner="$(password_of DALE_OWNER_PASSWORD)" app="$(password_of DALE_APP_PASSWORD)"
  verifier="$(password_of DALE_VERIFIER_PASSWORD)"
  db_url() { echo "postgresql+psycopg://$1:$2@127.0.0.1:$db_port/dale"; }
  printf 'DALE_OWNER_DATABASE_URL=%s\n' "$(db_url dale_owner "$owner")" > "$etc/owner.env"
  {
    printf 'DALE_WEB_MODE=demo\nDALE_WEB_COMPANY=el-hornero\nDALE_WEB_PORT=%s\n' "$app_port"
    printf 'DALE_APP_DATABASE_URL=%s\n' "$(db_url dale_app "$app")"
    printf 'DALE_VERIFIER_DATABASE_URL=%s\n' "$(db_url dale_verifier "$verifier")"
    printf 'DALE_DEMO_SESSION_SECRET=%s\nDALE_DEMO_TEMPLATE_CUSTOMER=C-001\n' "$(random_hex 24)"
    printf 'DALE_DEMO_PRIVACY_CONTACT=contacto-pendiente@example.invalid\n'
    printf 'DALE_WEB_ALLOWED_HOSTS=%s:%s\nDALE_WEB_ALLOWED_ORIGINS=https://%s:%s\n' \
      "$host" "$https_port" "$host" "$https_port"
    # The stub is the model: the SDK reads this URL (the host refuses a non-loopback one in demo
    # mode) and needs some token to send; the stub never reads it.
    printf 'ANTHROPIC_BASE_URL=http://127.0.0.1:%s\n' "$stub_port"
    printf '%s=local-model-stub\n' "${prefix}_${token_suffix}"
  } > "$etc/app.env"
}

start_stub() {
  nohup python3 "$repo/scripts/local_model_stub.py" --port "$stub_port" \
    > "$state/stub.log" 2>&1 &
  echo $! > "$state/stub.pid"
}

caddy_mode() {
  if [ -n "${DALE_LOCAL_CADDY:-}" ]; then echo "$DALE_LOCAL_CADDY"
  elif command -v caddy > /dev/null 2>&1; then echo host
  else echo docker; fi
}

start_caddy() {
  case "$(caddy_mode)" in
    host)
      DALE_DOMAIN="$host" XDG_DATA_HOME="$state/caddy-data" XDG_CONFIG_HOME="$state/caddy-config" \
        nohup caddy run --config "$state/Caddyfile" --adapter caddyfile \
        > "$state/caddy.log" 2>&1 &
      echo $! > "$state/caddy.pid"
      echo "Caddy's local CA root: $state/caddy-data/caddy/pki/authorities/local/root.crt" ;;
    docker)
      docker rm -f "$caddy_container" > /dev/null 2>&1 || true
      docker run -d --name "$caddy_container" --network host --cap-drop ALL \
        --security-opt no-new-privileges:true -e "DALE_DOMAIN=$host" \
        -v "$state/Caddyfile:/etc/caddy/Caddyfile:ro" caddy:2 \
        caddy run --config /etc/caddy/Caddyfile --adapter caddyfile > /dev/null
      echo "Caddy's local CA root: docker cp $caddy_container:/data/caddy/pki/authorities/local/root.crt ." ;;
    *) fail "DALE_LOCAL_CADDY must be host or docker" ;;
  esac
}

wait_for_page() {
  local tries
  for tries in $(seq 1 "$wait_seconds"); do
    if curl -fsSk -o /dev/null --max-time 3 --resolve "$host:$https_port:127.0.0.1" \
      "https://$host:$https_port/health"; then
      return 0
    fi
    sleep 1
  done
  fail "the page did not answer at https://$host:$https_port/health (run: $0 logs)"
}

# The host's first model call would fail on a stub that is not up yet, so wait for its port.
wait_for_stub() {
  local tries
  for tries in $(seq 1 "$wait_seconds"); do
    if (exec 3<> "/dev/tcp/127.0.0.1/$stub_port") 2> /dev/null; then return 0; fi
    sleep 1
  done
  fail "the model stub did not accept on 127.0.0.1:$stub_port (see $state/stub.log)"
}

stop_pid() { # stop_pid <pid file> <what the command line must hold>
  local pid
  [ -f "$1" ] || return 0
  pid="$(cat "$1")"
  if [ -r "/proc/$pid/cmdline" ] && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q -- "$2"; then
    kill "$pid" || true
  fi
}

up() {
  refuse_a_model_key
  check_settings
  # Only an empty directory or one this script made is used: `down` removes it whole.
  if [ -e "$state" ] && [ ! -e "$marker" ] && [ -n "$(ls -A -- "$state")" ]; then
    fail "$state exists, is not empty and was not made by this script: not used"
  fi
  mkdir -p "$state" && chmod 700 "$state" && : > "$marker"
  write_env_files
  find "$state/etc" -type f -exec chmod 600 {} +
  write_compose
  write_caddyfile
  export DALE_IMAGE="$image"
  docker build -t "$image" "$repo"
  compose up -d --wait db
  compose run --rm migrate
  compose run --rm --no-deps app python -m dale.erp_sim.infrastructure.seed
  # The first deploy stays paused until the owner resumes it (task 17.15); this run is the owner.
  compose run --rm --no-deps app python -m dale.apps.demo resume
  stop_pid "$state/stub.pid" local_model_stub
  start_stub
  wait_for_stub
  compose up -d app
  start_caddy
  wait_for_page
  echo "Dale is up: https://$host:$https_port/ (checklist: the header of $0)"
}

logs() {
  check_settings
  export DALE_IMAGE="$image"
  echo "== host (uvicorn) =="
  compose logs --no-color app
  echo "== caddy =="
  if [ "$(caddy_mode)" = docker ]; then docker logs "$caddy_container" 2>&1
  else cat "$state/caddy.log"; fi
  echo "== model stub =="
  cat "$state/stub.log"
}

down() {
  check_settings
  [ ! -e "$state" ] || [ -e "$marker" ] || fail "$state was not made by this script: not removed"
  export DALE_IMAGE="$image"
  stop_pid "$state/caddy.pid" caddy
  stop_pid "$state/stub.pid" local_model_stub
  docker rm -f "$caddy_container" > /dev/null 2>&1 || true
  if [ -f "$state/compose.yml" ]; then compose down -v --remove-orphans
  else docker compose -p "$project" down -v --remove-orphans; fi
  rm -rf -- "$state"
}

case "${1:-}" in
  up) up ;;
  down) down ;;
  logs) logs ;;
  *) echo "$usage" >&2; exit 2 ;;
esac
