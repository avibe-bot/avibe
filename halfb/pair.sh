#!/bin/bash
# pair.sh A B N: the long chat on two wheels, on this one machine, in turn (A B, B A, ...), N times each, seven rounds a run; then once more each with every pause between two statements written down
set -uo pipefail
A=$1; B=$2; N=$3
one() {
  local v=$1 k=$2 w="$RUNNER_TEMP/work-$1-$2"
  echo "PAIR $k $v begins $(date +%H:%M:%S), load $(cut -d' ' -f1 /proc/loadavg)"
  COLD=1 ROUNDS=7 ENTRIES=60000 CHARS=4000 PYTHONDONTWRITEBYTECODE=1 "$RUNNER_TEMP/$v/bin/python" halfb/rows.py long "$w" "$RUNNER_TEMP/$v" 2>&1 | grep -E "^(READ|ok|BAD|==)|not within|calm|errors in|      SQL|^        [+-]" | sed "s/^/PAIR $k $v | /"
  pgrep -f "$RUNNER_TEMP/$v/" | xargs -r kill -9 2>/dev/null
  rm -rf "$w"; sleep 5
}
for k in $(seq 1 "$N"); do if [ $((k % 2)) = 1 ]; then one "$A" "$k"; one "$B" "$k"; else one "$B" "$k"; one "$A" "$k"; fi; done
export SQLLOG=1; one "$A" sql; one "$B" sql
