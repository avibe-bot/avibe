#!/bin/bash
# The walk runs beside the steps of the workflow, in a process group of its own. This file alone starts, watches and ends it.
#   start COMMAND...  starts it and notes its group and, when it has ended, its status.
#   until NAME        ends well when the walk is ready for NAME, badly when it has ended without that.
#   result            waits for its end, lets its rows through, and is green only for status 0, "0 bad" and no strange row.
#   end               ends it, deletes the key, and is red unless both are known to be gone.
D="$RUNNER_TEMP"; S="$D/signals"; HERE=$(cd "$(dirname "$0")" && pwd)
group() { cat "$D/walk.group" 2>/dev/null; }
# 0: somebody of the group lives. 1: nobody. 2: not known, which is never taken for "gone".
lives() {
  local g all; g=$(group); [[ "$g" =~ ^[0-9]+$ ]] || return 2
  all=$(ps -eo pgid=,stat=) && [ -n "$all" ] || return 2
  awk -v g="$g" '$1==g && $2 !~ /^Z/ {found=1} END {exit !found}' <<< "$all"
}
case "$1" in
  start)
    shift; mkdir -p "$S"; rm -f "$D/walk.exit" "$D/walk.group"
    setsid bash -c 'echo $$ > "$0/walk.group"; "$@" > "$0/walk.log" 2>/dev/null; echo $? > "$0/walk.exit"' "$D" "$@" < /dev/null > /dev/null 2>&1 &
    for _ in $(seq 1 50); do [ -s "$D/walk.group" ] && exit 0; sleep 0.1; done; echo "the walk did not start"; exit 1 ;;
  until)
    until [ -e "$S/$2" ]; do
      lives; l=$?
      if [ $l != 0 ]; then sleep 1; [ -e "$S/$2" ] && break; echo "the walk ended before $2"; exit 1; fi
      sleep 2
    done; echo "ready: $2" ;;
  result)
    for _ in $(seq 1 "${WORKER_WAIT:-3600}"); do [ -s "$D/walk.exit" ] && break; lives; [ $? = 0 ] || { sleep 1; break; }; sleep 1; done
    python3 "$HERE/rows.py" "$D/walk.log"; rows=$?
    status=$(cat "$D/walk.exit" 2>/dev/null); [[ "$status" =~ ^[0-9]+$ ]] || status=unknown
    echo "the walk ended with status $status"; [ "$status" = 0 ] && [ $rows = 0 ] ;;
  end)
    g=$(group); rm -f "$D/walk.pem"
    if [[ "$g" =~ ^[0-9]+$ ]]; then
      kill -TERM -- "-$g" 2>/dev/null; for _ in $(seq 1 10); do lives || break; sleep 1; done
      kill -KILL -- "-$g" 2>/dev/null; sleep 1; lives; l=$?
    elif [ -e "$D/walk.log" ]; then l=2; else l=1; fi  # Never started: there is no log either.
    [ ! -e "$D/walk.pem" ] || { echo "the key is still there"; exit 1; }
    [ $l = 1 ] || { echo "it is not known that the walk has ended"; exit 1; }
    echo "the walk has ended and its key is gone" ;;
  *) exit 64 ;;
esac
