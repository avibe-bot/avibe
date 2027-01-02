#!/bin/bash
# The walk runs beside the steps of the workflow, in a process group of its own. This file alone starts, watches and ends it.
#   start COMMAND...  writes down that it will start and under which mark, then starts it and waits for its group.
#   until NAME        ends well when the walk is ready for NAME, badly when it has ended without that.
#   result            waits for its end, lets its rows through, and is green only for status 0 and a right, whole log.
#   end               ends it, deletes the key, and is red unless both are known to be gone.
# A process is the walk's only if it stands in the noted group AND carries the mark in its environment.
D="$RUNNER_TEMP"; S="$D/signals"; HERE=$(cd "$(dirname "$0")" && pwd); PROC="${WORKER_PROC:-/proc}"
# ours: 0 it lives; 1 nobody is in the group; 2 not known: no group noted, no list of processes, or a stranger in the group.
ours() {
  local g m all p none=1
  g=$(cat "$D/walk.group" 2>/dev/null); m=$(cat "$D/walk.mark" 2>/dev/null)
  [[ "$g" =~ ^[0-9]+$ && "$m" =~ ^[0-9a-f]{32}$ ]] || return 2
  all=$(ps -eo pid=,pgid=,stat=) && [ -n "$all" ] || return 2
  for p in $(awk -v g="$g" '$2==g && $3 !~ /^Z/ {print $1}' <<< "$all"); do
    if grep -qzx "WALK_MARK=$m" "$PROC/$p/environ" 2>/dev/null; then none=0
    elif [ -d "$PROC/$p" ]; then return 2; fi  # Gone in the meantime is no stranger.
  done
  return $none
}
case "$1" in
  start)
    shift; [ ! -e "$D/walk.mark" ] || { echo "a walk was started here before"; exit 1; }
    mkdir -p "$S"; WALK_MARK=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n'); export WALK_MARK; echo "$WALK_MARK" > "$D/walk.mark"
    setsid bash -c 'echo $$ > "$0/walk.group"; "$@" > "$0/walk.log" 2>/dev/null; echo $? > "$0/walk.exit"' "$D" "$@" < /dev/null > /dev/null 2>&1 &
    for _ in $(seq 1 50); do [ -s "$D/walk.group" ] && exit 0; sleep 0.1; done; echo "the walk did not start"; exit 1 ;;
  until)
    until [ -e "$S/$2" ]; do
      if ! ours; then sleep 1; [ -e "$S/$2" ] && break; echo "the walk ended before $2"; exit 1; fi
      sleep 2
    done; echo "ready: $2" ;;
  result)
    for _ in $(seq 1 "${WORKER_WAIT:-3600}"); do [ -s "$D/walk.exit" ] && break; ours || { sleep 1; break; }; sleep 1; done
    python3 "${WORKER_ROWS:-$HERE/rows.py}" "$D/walk.log"; rows=$?
    status=$(cat "$D/walk.exit" 2>/dev/null); [[ "$status" =~ ^[0-9]+$ ]] || status=unknown
    echo "the walk ended with status $status"; [ "$status" = 0 ] && [ $rows = 0 ] ;;
  end)
    rm -f "$D/walk.pem"; how="nothing was started"; l=1
    if [ -e "$D/walk.mark" ]; then
      for _ in $(seq 1 50); do [ -s "$D/walk.group" ] && break; sleep 0.1; done  # A start may still be on its way.
      how="it had ended by itself"; ours; l=$?
      for signal in TERM KILL; do
        [ $l = 0 ] || break
        how="ended with $signal"; kill "-$signal" -- "-$(cat "$D/walk.group")" 2>/dev/null
        for _ in $(seq 1 10); do sleep 1; ours; l=$?; [ $l = 0 ] || break; done
      done
    fi
    [ ! -e "$D/walk.pem" ] || { echo "the key is still there"; exit 1; }
    [ $l = 1 ] || { echo "it is not known that the walk has ended; the key is gone"; exit 1; }
    echo "the walk has ended and its key is gone: $how" ;;
  *) exit 64 ;;
esac
