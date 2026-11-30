#!/usr/bin/env bash
# The public smoke check of a deploy (design §9; G9 S9.1-S9.3, G6 S6.3 public side; log D179,
# D181). Run from the owner's machine, never on the server:
#   deploy/smoke.sh <domain>
# It calls only GET https://<domain>/health, GET https://<domain>/, GET http://<domain>/health and
# POST https://<domain>/v1/conversations with the page's own Origin and the body {}, which a demo
# host refuses with notice_not_accepted before any visitor, conversation or model call (O7 S7.2).
# It never follows a redirect, skips TLS verification, reads ~/.curlrc or uses a proxy. It checks:
# /health answers 200; every HTTPS answer carries HSTS with a positive max-age (the first header,
# directive names in any case, log D183); the page answers 200 with a CSP that has a default-src;
# HTTP answers 301 or 308 to https://<domain>/; the create is a 403 with notice_not_accepted (a
# host in local mode would create the conversation: S9.2); and ports 8000 and 5432 are not
# connectable from here, once nc reached port 443 of the same name (S9.1, D183). Exit 0 when every
# check passes, 1 when one fails, 2 on a bad domain, when nc or curl is missing or when nc reaches
# nothing (a port check that cannot run must never read as a closed port).
set -euo pipefail

usage() { echo "smoke: $1" >&2; exit 2; }
fail() { echo "smoke: FAIL: $1" >&2; exit 1; }

[ "$#" -eq 1 ] || usage "usage: smoke.sh <domain>"
domain="$1"
label='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
[[ "$domain" =~ ^(${label}\.)+[a-z]{2,63}$ ]] && [ "${#domain}" -le 253 ] \
  || usage "the domain must be a lowercase hostname such as demo.example.com"
command -v curl > /dev/null || usage "curl is required"
command -v nc > /dev/null || usage "nc is required for the port check"
site="https://$domain"

response=""
fetch() { # fetch <url> [curl options]: the status line, headers and body into $response
  local url="$1"
  shift
  response="$(curl -q -sS -i --noproxy '*' --max-time 10 "$@" "$url")" || fail "no answer from $url"
  response="${response//$'\r'/}"
}
status() { local code; read -r _ code _ <<< "$response"; echo "${code:-}"; }
header() { # header <lowercase name>: its first value in $response, or nothing
  local line name
  while IFS= read -r line && [ -n "$line" ]; do
    name="${line%%:*}"
    if [ "$name" != "$line" ] && [ "${name,,}" = "$1" ]; then
      line="${line#*:}"
      echo "${line#"${line%%[![:space:]]*}"}"
      return 0
    fi
  done <<< "$response"
}
hsts() { # every HTTPS answer carries HSTS (S9.3)
  local value
  value="$(header strict-transport-security)"
  [[ "${value,,}" =~ ^max-age=0*[1-9] ]] || fail "$1 answers without HSTS"
}

fetch "$site/health"
[ "$(status)" = 200 ] || fail "/health does not answer 200 over HTTPS"
hsts /health

fetch "$site/"
[ "$(status)" = 200 ] || fail "/ does not answer 200 over HTTPS"
hsts /
[[ "$(header content-security-policy)" == *default-src* ]] || fail "/ answers without its CSP"

fetch "http://$domain/health"
case "$(status)" in 301 | 308) ;; *) fail "HTTP does not answer 301 or 308 to HTTPS" ;; esac
[[ "$(header location)" == "$site/"* ]] || fail "HTTP does not redirect to HTTPS on $domain"

fetch "$site/v1/conversations" -X POST -H "Origin: $site" -H "Content-Type: application/json" \
  --data-raw '{}'
hsts /v1/conversations
[ "$(status)" = 403 ] && [[ "${response#*$'\n\n'}" =~ \"code\":\ *\"notice_not_accepted\" ]] \
  || fail "a create with {} does not answer notice_not_accepted: is the host in demo mode?"

# A positive control first: nc exits 1 on a DNS failure, an unknown -z or no route as well as on
# a closed port, so this machine must reach the HTTPS port of the same name before "closed" counts.
nc -z -w 5 "$domain" 443 || usage "nc cannot reach $domain:443 from here: the port check cannot run"
for port in 8000 5432; do # refused or timed out is the pass (S9.1)
  if nc -z -w 5 "$domain" "$port"; then fail "port $port is connectable from outside"; fi
done
echo "smoke: passed on $domain"
