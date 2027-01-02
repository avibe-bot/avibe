#!/bin/bash
# until.sh NAME: ends well when the walk is ready for NAME, badly when the walk has ended without it.
S="$RUNNER_TEMP/signals"
until [ -e "$S/$1" ]; do
  if [ -e "$S/end" ] || ! pgrep -f pushwalk.py > /dev/null; then sleep 1; [ -e "$S/$1" ] && break; echo "the walk ended before $1"; exit 1; fi
  sleep 2
done
echo "ready: $1, $(date -u +%T)"
