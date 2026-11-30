#!/usr/bin/env bash
# Scan an exported image filesystem, or an image's config, for what must never ship (release-gate
# G6 S6.2; design §9): an Anthropic key value, any `.env*` or `*.env` file and any `dale-export-*`
# file. It matches the key value, not key names, because the SDK's own source names `api_key`.
# Binary files are read too. Prints paths only, never a matching line. Known gap: a key inside a
# compressed archive is not seen. Exit: 0 clean, 1 found, 2 could not scan.
# Usage: scan_image.sh <rootfs directory>   (release.yml: `docker export | tar -x` into it)
#        scan_image.sh --config <image>     (`docker image inspect` and `docker history
#                                            --no-trunc`: ENV, ARG defaults, LABEL, RUN lines)
set -uo pipefail

keypattern='sk-ant-[A-Za-z0-9_-]{20,}'

if [ "$#" -eq 2 ] && [ "$1" = --config ] && [ -n "$2" ]; then
  status=0
  for command in "image inspect" "history --no-trunc"; do
    # The command words are fixed, so the unquoted expansion only splits them.
    # shellcheck disable=SC2086
    text=$(docker $command "$2") || { echo "error: docker $command failed" >&2; exit 2; }
    [ -n "$text" ] || { echo "error: docker $command gave no output" >&2; exit 2; }
    if printf '%s\n' "$text" | grep -qaE -e "$keypattern"; then
      echo "docker $command"
      status=1
    fi
  done
  [ "$status" -eq 1 ] && echo "error: the image config holds a key value" >&2
  exit "$status"
fi

if [ "$#" -ne 1 ] || [ ! -d "$1" ]; then
  echo "usage: scan_image.sh <rootfs directory> | --config <image>" >&2
  exit 2
fi
root=$1
status=0

names=$(find "$root" \( -name '.env*' -o -name '*.env' -o -name 'dale-export-*' \) -print) || {
  echo "error: find could not read the whole tree" >&2
  exit 2
}
[ -n "$names" ] && { printf '%s\n' "$names"; status=1; }

# -a reads binary files as text (a .pyc holds its strings raw); -D skip passes FIFOs and devices.
keys=$(grep -rlaE -D skip -e "$keypattern" -- "$root")
case $? in
  0) printf '%s\n' "$keys"; status=1 ;;
  1) ;;
  *) echo "error: grep could not read every file" >&2; exit 2 ;;
esac

[ "$status" -eq 1 ] && echo "error: the image holds a key value, an env file or an export" >&2
exit "$status"
