#!/usr/bin/env bash
# Deploys one released version of Dale on this server (design §9; G8 S8.1 server half, S8.3,
# S8.5; log D172-D176). Installed root-owned as /opt/dale/dale-deploy; the owner's deploy.sh runs
#   sudo /opt/dale/dale-deploy <version> <digest>
# and, once its public smoke check passes, `sudo /opt/dale/dale-deploy resume <version> <digest>`
# (log D178, D183), which runs `resume --if-reason deploy` with the image of the `current` record,
# only when that record is this version and digest and it answers /health, and exits with its
# status (0, or 5 when a pending reset now holds the pause, log D172). A deploy never resumes the
# demo after a start.
#
# In order: check both arguments (nothing runs on a bad one); refuse Docker before 28, which
# lets the local network reach ports published on 127.0.0.1; pull the image by digest and by
# version and require the version to name that digest (S8.5: nothing starts otherwise); start
# the database; pause the demo with the running image (`pause --reason deploy`), except on a
# first deploy (no `current` record): there is no app yet, and the migration seeds the control
# row `paused, initial`, where it stays until the owner resumes it by hand; migrate with the new
# image, and on a failure resume the deploy pause with the old image (only a pause this run
# took) and exit 1, so the old version keeps serving (S8.3); record `current` and `previous`
# (the runbook's manual rollback reads `previous`); start the new version and check its local
# /health. A failed start or check exits 1 and leaves the demo paused (deploy).
#
# Exit 0 when the new version answers /health, 2 on bad arguments or settings, 1 otherwise.
# Layout under DALE_DEPLOY_ROOT (default /opt/dale): deploy/compose.yml (and deploy/.env if any),
# db/ beside it (log D131), and state/ (mode 700, owned by the user running this, root) with the
# records `current` and `previous`, each "<version> <digest>". DALE_DEPLOY_WAIT_SECONDS (default
# 60) bounds the /health tries, one a second. A failed Docker or Compose call exits 1, and a first
# deploy that finds the app running stops before any change (the state was lost). As root the
# script trusts nothing it inherits (log D177): a fixed PATH, no root or wait setting
# (DALE_DEPLOY_AS_ROOT=1 makes a user's run, the tests' seam, do the same); always LC_ALL=C and
# no DOCKER_* or COMPOSE_* variable.
set -euo pipefail
umask 077
IFS=$' \t\n'
export LC_ALL=C
for name in $(compgen -e); do
  if [[ "$name" == DOCKER_* || "$name" == COMPOSE_* ]]; then unset "$name"; fi
done
if [ "$EUID" -eq 0 ] || [ -n "${DALE_DEPLOY_AS_ROOT:-}" ]; then
  export PATH=/usr/sbin:/usr/bin:/sbin:/bin
  unset DALE_DEPLOY_ROOT DALE_DEPLOY_WAIT_SECONDS
fi

repository=ghcr.io/leannunez/dale
root="${DALE_DEPLOY_ROOT:-/opt/dale}"
state="$root/state"
wait_seconds="${DALE_DEPLOY_WAIT_SECONDS:-60}"
version_pattern='v[0-9]+(\.[0-9]+){1,2}'
digest_pattern='sha256:[0-9a-f]{64}'

fail() { echo "error: $1" >&2; exit "${2:-1}"; }

# Every argument is checked before anything runs; a bad value is never printed back.
mode=deploy
if [ "$#" -eq 3 ] && [ "$1" = resume ]; then mode=resume; shift; fi
[ "$#" -eq 2 ] || fail "usage: dale-deploy [resume] <version> <digest>" 2
version="$1" digest="$2"
[[ "$version" =~ ^${version_pattern}$ ]] || fail "the version must look like v0.3 or v0.3.1" 2
[[ "$digest" =~ ^${digest_pattern}$ ]] || fail "the digest must be sha256: and 64 hex digits" 2
[[ "$wait_seconds" =~ ^[0-9]{1,4}$ ]] || fail "DALE_DEPLOY_WAIT_SECONDS must be a number" 2
wait_seconds=$((10#$wait_seconds))  # base 10: 0099 is 99 tries
image="$repository@$digest"
new="$version $digest"

private() { # private <d|f> <mode bits> <path>: that kind (a link is not), this user's, no such bit
  [ -n "$(find "$3" -maxdepth 0 -type "$1" -uid "$EUID" ! -perm "/$2" 2> /dev/null)" ]
}
# Compose runs what these name as root, so no one else may change them (log D177).
for path in "$root" "$root/deploy" "$root/db"; do
  private d 022 "$path" || fail "$path must be a directory of this user's, writable by no other"
done
files=("$root/deploy/compose.yml")
if [ -e "$root/deploy/.env" ] || [ -L "$root/deploy/.env" ]; then files+=("$root/deploy/.env"); fi
for path in "${files[@]}"; do
  private f 022 "$path" || fail "$path must be a file of this user's, writable by no other"
done
[ -e "$state" ] || [ -L "$state" ] || mkdir -m 700 -- "$state"
private d 077 "$state" || fail "$state must be a directory of this user's with mode 700"
exec 9> "$state/.lock"
flock -n 9 || fail "another deploy is running"

record_of() { # record_of <name>: its "<version> <digest>" line, or nothing when there is none
  local line
  [ -e "$state/$1" ] || return 0
  line="$(cat -- "$state/$1")"
  [[ "$line" =~ ^${version_pattern}\ ${digest_pattern}$ ]] \
    || fail "$state/$1 holds no valid record: fix it by hand"
  echo "$line"
}

write_record() { # write_record <name> <line>: a temporary file renamed over the record
  local temporary
  temporary="$(mktemp -- "$state/.$1.XXXXXX")"
  printf '%s\n' "$2" > "$temporary"
  mv -fT -- "$temporary" "$state/$1"
}

# Every Compose call names its image: the file requires DALE_IMAGE (log D131).
compose() { DALE_IMAGE="$1" docker compose -f "$root/deploy/compose.yml" "${@:2}"; }
demo() { compose "$1" run -T --rm --no-deps app python -m dale.apps.demo "${@:2}"; }

healthy() { # the demo host refuses a request with no X-Forwarded-For, so the probe sends one
  local tries
  for ((tries = 0; tries < wait_seconds; tries++)); do
    if curl -fsS -o /dev/null --max-time 3 --noproxy '*' -H "Host: 127.0.0.1:8000" \
      -H "X-Forwarded-For: 127.0.0.1" http://127.0.0.1:8000/health; then
      return 0
    fi
    sleep 1
  done
  return 1
}

running="$(record_of current)"
if [ "$mode" = resume ]; then # after the owner's passing smoke, for the deployed record only
  [ "$running" = "$new" ] || fail "$version ($digest) is not the current record: nothing resumed"
  healthy || fail "$version does not answer /health: nothing resumed" # a failed start (D183)
  resumed=0
  demo "$image" resume --if-reason deploy || resumed=$?
  exit "$resumed"
fi
server="$(docker version --format '{{.Server.Version}}' || true)"
if ! [[ "$server" =~ ^([0-9]+)\. ]] || (( 10#${BASH_REMATCH[1]} < 28 )); then
  fail "Docker 28 or later is required: before 28 the local network reaches 127.0.0.1 ports"
fi
if [ -z "$running" ]; then # a first deploy by the records: no app may be running (log D177)
  apps="$(compose "$image" ps -q app)" || fail "cannot list the running app: nothing changed"
  [ -z "$apps" ] || fail "the app runs but $state/current is missing: restore it by the runbook"
fi

docker pull --quiet "$image" > /dev/null || fail "cannot pull $image: nothing changed"
docker pull --quiet "$repository:$version" > /dev/null \
  || fail "cannot pull $repository:$version: nothing changed"
named="$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' \
  "$repository:$version")" || fail "cannot read the digests of $repository:$version"
grep -qxF -- "$image" <<< "$named" \
  || fail "$repository:$version is not the released digest: nothing was started (S8.5)"

compose "$image" up -d --wait db || fail "the database did not start: nothing changed"
took=no
if [ -n "$running" ]; then
  old="$repository@${running#* }"
  said="$(demo "$old" pause --reason deploy)" || fail "the deploy pause failed: nothing changed"
  echo "$said"
  # Only a pause this run took is resumed: one a failed smoke or the operator left stays (D174).
  if [[ "$said" == *"pause: done;"* ]]; then took=yes; fi
fi
if ! compose "$image" --profile ops run -T --rm migrate; then
  if [ "$took" = no ]; then
    echo "the demo stays paused: this run did not take its pause" >&2
  else
    resumed=0
    demo "$old" resume --if-reason deploy || resumed=$?
    [ "$resumed" -eq 0 ] || [ "$resumed" -eq 5 ] \
      || echo "warning: the resume failed: run resume --if-reason deploy by hand" >&2
  fi
  fail "the migration failed: ${running:-no version} keeps serving and $version was not started"
fi
# Recorded before the start, so a failed start or check leaves `previous` to roll back to.
if [ -n "$running" ] && [ "$running" != "$new" ]; then write_record previous "$running"; fi
write_record current "$new"
compose "$image" up -d app || fail "$version did not start; the demo stays paused. Roll back by \
the runbook to: $(record_of previous || true)"
if ! healthy; then
  fail "$version does not answer /health; the demo stays paused. Roll back by the runbook to: \
$(record_of previous || true)"
fi
echo "deployed $version ($digest)"
if [ -z "$running" ]; then
  echo "first deploy: the demo stays paused (initial) until the owner resumes it by hand"
fi
