#!/usr/bin/env bash
# Scan an exported image filesystem for what must never ship (release-gate G6 S6.2; design §9):
# an Anthropic key value, any `.env*` file and any `dale-export-*` file. It matches the key
# value, not key names, because the SDK's own source names `api_key`. Binary files are read too.
# Prints paths only, never a matching line. Exit: 0 clean, 1 found, 2 could not scan.
# Usage: scan_image.sh <rootfs directory>   (release.yml: `docker export | tar -x` into it)
set -uo pipefail

if [ "$#" -ne 1 ] || [ ! -d "$1" ]; then
  echo "usage: scan_image.sh <rootfs directory>" >&2
  exit 2
fi
root=$1
status=0

names=$(find "$root" \( -name '.env*' -o -name 'dale-export-*' \) -print) || {
  echo "error: find could not read the whole tree" >&2
  exit 2
}
[ -n "$names" ] && { printf '%s\n' "$names"; status=1; }

# -a reads binary files as text (a .pyc holds its strings raw); -D skip passes FIFOs and devices.
keys=$(grep -rlaE -D skip -e 'sk-ant-[A-Za-z0-9_-]{20,}' -- "$root")
case $? in
  0) printf '%s\n' "$keys"; status=1 ;;
  1) ;;
  *) echo "error: grep could not read every file" >&2; exit 2 ;;
esac

[ "$status" -eq 1 ] && echo "error: the image holds a key value, an env file or an export" >&2
exit "$status"
