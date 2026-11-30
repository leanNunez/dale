#!/usr/bin/env bash
# The owner's deploy of one released version (design §9; G8 S8.1, S8.2 report side; log
# D178-D182). Run from the owner's machine, with gh signed in and an SSH key for the server:
#   DALE_DEPLOY_SSH=<user@host or host alias> DALE_DOMAIN=<demo hostname> deploy/deploy.sh <version>
# The domain is an owner gate (log D14): it is never written in a tracked file.
#
# In order: check the version and both settings (nothing runs on a bad one); read the release
# body with `gh release view`, which must hold exactly one sha256 digest (the release workflow
# writes one, log D169); run the server half, the only remote commands being
#   ssh -- "$DALE_DEPLOY_SSH" sudo /opt/dale/dale-deploy <version> <digest>
#   ssh -- "$DALE_DEPLOY_SSH" sudo /opt/dale/dale-deploy resume <version> <digest>
# (a server path, root-owned, that checks its arguments again; `--` keeps the destination from
# ever being an ssh option); run deploy/smoke.sh against the domain; and only when the smoke
# passes, resume the deploy pause, once: exit 5 means a pending reset now holds the pause and
# lifts it when it ends (log D172), and a retry would find that reset pause and exit 3 (D177).
# A first deploy (the server says so) is not resumed: it stays paused (initial) until the owner
# resumes it by hand after a look (17.15). A failing smoke resumes nothing: the demo stays paused
# (deploy) and the runbook's rollback is printed (S8.2; the restart is manual, log D109).
# Exit 0 when deployed, 2 on a bad argument or setting, 1 otherwise.
set -euo pipefail

repository=leanNunez/dale
server=/opt/dale/dale-deploy
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
first='first deploy: the demo stays paused (initial) until the owner resumes it by hand'

fail() { echo "error: $1" >&2; exit "${2:-1}"; }

# Every argument and setting is checked before gh or ssh runs; a bad value is never printed.
[ "$#" -eq 1 ] || fail "usage: deploy.sh <version>" 2
version="$1"
[[ "$version" =~ ^v[0-9]+(\.[0-9]+){1,2}$ ]] || fail "the version must look like v0.3 or v0.3.1" 2
destination="${DALE_DEPLOY_SSH:-}"
host='[A-Za-z0-9]([A-Za-z0-9-]{0,62})(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}))*'
[[ "$destination" =~ ^([a-z_][a-z0-9_-]{0,31}@)?${host}$ ]] && [ "${#destination}" -le 253 ] \
  || fail "DALE_DEPLOY_SSH must be user@host or a host alias" 2
domain="${DALE_DOMAIN:-}"
label='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
[[ "$domain" =~ ^(${label}\.)+[a-z]{2,63}$ ]] && [ "${#domain}" -le 253 ] \
  || fail "DALE_DOMAIN must be the demo's lowercase hostname" 2

body="$(gh release view "$version" --repo "$repository" --json body --jq .body)" \
  || fail "cannot read the release $version"
found="$(grep -oE 'sha256:[0-9A-Za-z_-]*' <<< "$body" || true)"
# One match and nothing else: a second line, a short, long or uppercase value all fail.
[[ "$found" =~ ^sha256:[0-9a-f]{64}$ ]] \
  || fail "the release body of $version must hold exactly one sha256: digest"
digest="$found"

echo "deploying $version ($digest) to $destination"
said="$(ssh -- "$destination" sudo "$server" "$version" "$digest" | tee /dev/stderr)" \
  || fail "the server deploy of $version failed: see its lines above and the runbook"

reason=deploy
if grep -qxF -- "$first" <<< "$said"; then reason=initial; fi
if ! bash "$here/smoke.sh" "$domain"; then
  echo "error: the smoke check failed: nothing was resumed and the demo stays paused ($reason)" >&2
  fail "roll back by the runbook: deploy the recorded previous version and digest, smoke again, \
and resume only if that smoke passes; with no previous version, stop the app"
fi
if [ "$reason" = initial ]; then
  echo "deployed $version; first deploy: the demo stays paused (initial) until you resume it by \
hand after a look"
  exit 0
fi

resumed=0
ssh -- "$destination" sudo "$server" resume "$version" "$digest" || resumed=$?
case "$resumed" in
  0) echo "deployed $version; the demo is open" ;;
  5) echo "deployed $version; a pending reset holds the pause and lifts it when it ends" ;;
  3) fail "another pause holds; nothing resumed (resume --if-reason deploy answered 3): do not \
retry it; check status by the runbook, which says how to resume by hand" ;;
  *) fail "resume --if-reason deploy answered $resumed: do not retry it; check status by the \
runbook, which says how to resume by hand" ;;
esac
