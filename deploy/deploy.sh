#!/usr/bin/env bash
# The owner's deploy of one released version to Render (design §9; G8 S8.1-S8.3, S8.5; log
# D198, D202, D211, D218-D220, D222, D223). Run from the owner's machine, with gh signed in and
# Docker:
#   DALE_OWNER_ENV_FILE=<file> DALE_RENDER_DEPLOY_HOOK=<hook> DALE_DOMAIN=<service>.onrender.com \
#     deploy/deploy.sh [--first] <version>
#   DALE_OWNER_ENV_FILE=<file> DALE_DOMAIN=<service>.onrender.com \
#     deploy/deploy.sh finish [--first] <version>
# The env file (outside the repository, mode 600, the owner's) holds DALE_OWNER_DATABASE_URL for
# the migration and DALE_APP_DATABASE_URL for the CLI (log D200, D210). The hook URL holds a key:
# it is read once, removed from the environment, and reaches curl only on stdin (--config -), so
# it is in no argv, no output, no error and no trace.
#
# In order: check the version and every setting (nothing runs on a bad one); read the release
# body with `gh release view`, which must hold exactly one sha256 digest (log D182); pull the image
# by digest and by version and require the version to name that digest (S8.5: nothing is paused
# otherwise); pause the demo (`pause --reason deploy`) with that image, except with --first (no
# control row exists before the first migration, which seeds it `paused, initial`); migrate as
# dale_owner in that image, and on a failure resume only a pause this run took (log D174) and
# exit 1, so the running version keeps serving (S8.3); POST the deploy hook once with imgURL set
# to the image by digest. Render then deploys it; once the dashboard shows it live, the owner runs
# `deploy/deploy.sh finish [--first] <version>` (slice H4b): the smoke and the resume. With --first
# and no hook set (the service does not exist yet), it prints the image reference to create the
# service from and stops after the migration. A failed hook resumes nothing (log D220).
#
# `finish` never reads the hook (log D222). It checks the version, the domain and the env file;
# reads the digest and checks the image again as above, then runs deploy/smoke.sh against the
# domain and, only when the smoke passes, `resume --if-reason deploy` once in that image: exit 5
# means a pending reset now holds the pause and lifts it when it ends (log D172), and a retry
# would find that reset pause and exit 3 (D177). `finish --first` runs the smoke only (no gh, no
# docker): a first deploy stays paused (initial) until the owner resumes it by hand after a look
# (S8.1). A failing smoke resumes nothing, leaves the demo paused and prints the rollback (S8.2;
# the restart is manual, log D109, D223).
# Exit 0 when the deploy started (or, with --first and no hook, migrated) or finished, 2 on a bad
# argument or setting, 1 otherwise.
set +xa # never trace or export: the hook holds a key
set -euo pipefail
IFS=$' \t\n'
export LC_ALL=C

repository=leanNunez/dale
registry=ghcr.io/leannunez/dale
here="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
top="$(cd -P -- "$here/.." && pwd)"

fail() { echo "error: $1" >&2; exit "${2:-1}"; }

unset hook # an inherited, exported `hook` would pass its export flag on to the key
hook="${DALE_RENDER_DEPLOY_HOOK:-}"
unset DALE_RENDER_DEPLOY_HOOK # no child process inherits it

# Every argument and setting is checked before gh or docker runs; a bad value is never printed.
mode=deploy first=no
if [ "$#" -ge 1 ] && [ "$1" = finish ]; then mode=finish; shift; fi
if [ "$#" -eq 2 ] && [ "$1" = --first ]; then first=yes; shift; fi
[ "$#" -eq 1 ] || fail "usage: deploy.sh [finish] [--first] <version>" 2
version="$1"
[[ "$version" =~ ^v[0-9]+(\.[0-9]+){1,2}$ ]] || fail "the version must look like v0.3 or v0.3.1" 2
hook_pattern='^https://api\.render\.com/deploy/srv-[a-z0-9]{1,64}\?key=[A-Za-z0-9_-]{1,128}$'
if [ "$mode" = finish ]; then
  hook= # finish never POSTs the hook: its value is dropped unread (D222)
elif [ -n "$hook" ] || [ "$first" = no ]; then # only a first deploy may run without it (D218)
  [[ "$hook" =~ $hook_pattern ]] || fail "DALE_RENDER_DEPLOY_HOOK must be the service's deploy \
hook URL as Render's dashboard shows it (https://api.render.com/deploy/srv-...)" 2
fi
domain="${DALE_DOMAIN:-}"
label='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
if [ "$mode" = finish ] || [ -n "$domain" ] || [ -n "$hook" ]; then # finish smokes it
  [[ "$domain" =~ ^(${label}\.)+[a-z]{2,63}$ ]] && [ "${#domain}" -le 253 ] \
    || fail "DALE_DOMAIN must be the demo's lowercase hostname" 2
fi
owner_file() { # an absolute path to a regular file of this user's, mode 600 or tighter, outside
  local directory # the repository (log D219)
  [[ "$1" == /* && "$1" != *[[:cntrl:]]* ]] || return 1
  [ -n "$(find "$1" -maxdepth 0 -type f -uid "$EUID" ! -perm /077 2> /dev/null)" ] || return 1
  directory="$(cd -P -- "$(dirname -- "$1")" 2> /dev/null && pwd)" || return 1
  [[ "$directory/" != "$top/"* ]]
}
env_file="${DALE_OWNER_ENV_FILE:-}"
owner_file "$env_file" || fail "DALE_OWNER_ENV_FILE must be the absolute path of your env file: \
a file of yours, mode 600, outside the repository" 2

smoke() { bash "$here/smoke.sh" "$domain"; } # exit 0 only when every check passed
if [ "$mode" = finish ] && [ "$first" = yes ]; then # nothing to resume or roll back to
  smoke || fail "the smoke check of $version failed: nothing was resumed and the demo stays \
paused (initial), so it serves no visitor; with no previous version, stopping the new one is \
the runbook's step (S8.4, log D109)"
  echo "finished $version; first deploy: the demo stays paused (initial) until you resume it by \
hand after a look"
  exit 0
fi

body="$(gh release view "$version" --repo "$repository" --json body --jq .body)" \
  || fail "cannot read the release $version"
found="$(grep -oE 'sha256:[0-9A-Za-z_-]*' <<< "$body" || true)"
# One match and nothing else: a second line, a short, long or uppercase value all fail.
[[ "$found" =~ ^sha256:[0-9a-f]{64}$ ]] \
  || fail "the release body of $version must hold exactly one sha256: digest"
digest="$found"
image="$registry@$digest"
tagged="$registry:$version"

docker pull --quiet "$image" > /dev/null || fail "cannot pull $image: nothing changed"
docker pull --quiet "$tagged" > /dev/null || fail "cannot pull $tagged: nothing changed"
named="$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$tagged")" \
  || fail "cannot read the digests of $tagged: nothing changed"
grep -qxF -- "$image" <<< "$named" \
  || fail "$tagged is not the released digest: nothing was paused or started (S8.5)"

# Every step runs the checked image as pulled, with the owner's env file (log D202, D210).
run() { docker run --rm --pull never --env-file "$env_file" "$image" "$@"; }
demo() { run python -m dale.apps.demo "$@"; }

if [ "$mode" = finish ]; then
  if ! smoke; then # the rollback names the hook by its variable only, never its value (D223)
    echo "error: the smoke check of $version failed: nothing was resumed and the demo stays \
paused (deploy)" >&2
    cat >&2 << 'EOF'
roll back by the runbook (S8.2, log D109): find the previous release's digest with
  gh release view <previous version> --repo leanNunez/dale --json body --jq .body
start it with the deploy hook from your environment, its key on stdin only:
  printf 'url = "%s&imgURL=%s"\n' "$DALE_RENDER_DEPLOY_HOOK" \
    'ghcr.io%2Fleannunez%2Fdale%40sha256%3A<its 64 hex digits>' \
    | curl -q -s -X POST --noproxy '*' --proto =https --max-time 30 --config -
then, once the dashboard shows it live: deploy/deploy.sh finish <previous version>
EOF
    exit 1
  fi
  resumed=0
  demo resume --if-reason deploy || resumed=$?
  case "$resumed" in
    0) echo "finished $version; the demo is open" ;;
    5) echo "finished $version; a pending reset holds the pause and lifts it when it ends" ;;
    3) fail "another pause holds; nothing resumed (resume --if-reason deploy answered 3): do not \
retry it; check status by the runbook, which says how to resume by hand" ;;
    *) fail "resume --if-reason deploy answered $resumed: do not retry it; check status by the \
runbook, which says how to resume by hand" ;;
  esac
  exit 0
fi

took=no
if [ "$first" = no ]; then
  said="$(demo pause --reason deploy)" || fail "the deploy pause failed: nothing changed"
  echo "$said"
  # Only a pause this run took is resumed: one a failed smoke or the operator left stays (D174).
  if [[ "$said" == *"pause: done;"* ]]; then took=yes; fi
fi
if ! run alembic upgrade head; then
  if [ "$took" = yes ]; then
    resumed=0
    demo resume --if-reason deploy || resumed=$?
    [ "$resumed" -eq 0 ] || [ "$resumed" -eq 5 ] \
      || echo "warning: the resume failed: run resume --if-reason deploy by hand" >&2
  elif [ "$first" = no ]; then
    echo "the demo stays paused: this run did not take its pause" >&2
  fi
  fail "the migration failed: the running version keeps serving and $version was not started"
fi

next="deploy/deploy.sh finish $version"
if [ "$first" = yes ]; then next="deploy/deploy.sh finish --first $version"; fi
if [ -z "$hook" ]; then
  echo "migrated; create the Render service from this image reference:"
  echo "$image"
  echo "then set DALE_RENDER_DEPLOY_HOOK and DALE_DOMAIN, and once it is live run: $next"
  exit 0
fi

# imgURL is the image by digest, URL-encoded: the registry is fixed and the digest hex only.
encoded="ghcr.io%2Fleannunez%2Fdale%40${digest/:/%3A}"
sent=0
code="$(printf 'url = "%s&imgURL=%s"\n' "$hook" "$encoded" \
  | curl -q -s -X POST --noproxy '*' --proto =https --max-time 30 -o /dev/null \
    -w '%{http_code}' --config -)" || sent=$?
if [ "$sent" -ne 0 ] || ! [[ "$code" =~ ^2[0-9]{2}$ ]]; then
  [[ "$code" =~ ^[0-9]{3}$ ]] || code=none
  held="the demo stays paused (deploy)"
  if [ "$first" = yes ]; then held="the demo stays paused (initial)"; fi
  fail "the deploy hook failed (curl exit $sent, HTTP $code): nothing was resumed and $held. \
Check Render's dashboard for a deploy of $version before running this again"
fi
echo "deploy of $version ($digest) started on Render"
echo "once the dashboard shows it live, run: $next"
