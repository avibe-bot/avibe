#!/bin/bash
# worker.sh and rows.py with made-up workers, on Linux. Green when every case does what its name says.
H=$(cd "$(dirname "$0")" && pwd); bad=0
fresh() { RUNNER_TEMP=$(mktemp -d); export RUNNER_TEMP; echo key > "$RUNNER_TEMP/walk.pem"; }
w() { bash "$H/worker.sh" "$@" > "$RUNNER_TEMP/said" 2>&1; }
is() { if [ "$1" = "$2" ]; then echo "ok   $3"; else echo "BAD  $3"; bad=1; fi; }
GOOD='echo "08:00:00 ok   it is good"; echo "08:00:00 === 1 good, 0 bad ==="'
ended() { w end; is $? 0 "$1: the end is known"; [ -e "$RUNNER_TEMP/walk.pem" ]; is $? 1 "$1: the key is gone"; }
fresh; w start bash -c "$GOOD"; w result; is $? 0 "a good walk is green"; ended "a good walk"
fresh; w start bash -c "$GOOD; exit 3"; w result; is $? 1 "good words and a bad status are red"; ended "a bad status"
fresh; w start bash -c "echo '08:00:00 a stranger 123456 a@b.c'; $GOOD"; w result; is $? 1 "a strange row is red"
grep -q 'stranger\|123456' "$RUNNER_TEMP/said"; is $? 1 "a strange row is not shown"
fresh; w start bash -c "echo '08:00:00 ok   the code 123456'; $GOOD"; w result; is $? 1 "six digits in a known form are red"
grep -q 123456 "$RUNNER_TEMP/said"; is $? 1 "six digits are not shown"
fresh; w start bash -c "touch '$RUNNER_TEMP/signals/one'; sleep 600 & sleep 600"; w until one; is $? 0 "a signal is seen"; ended "a walk that hangs, with a child"
fresh; w start bash -c "exit 1"; w until two; is $? 1 "no signal and no walk is red"
fresh; w start sleep 600; g=$(cat "$RUNNER_TEMP/walk.group"); mkdir "$RUNNER_TEMP/bin"; printf '#!/bin/sh\nexit 1\n' > "$RUNNER_TEMP/bin/ps"; chmod +x "$RUNNER_TEMP/bin/ps"
PATH="$RUNNER_TEMP/bin:$PATH" w end; is $? 1 "a failed look at the processes is not taken for gone"; kill -KILL -- "-$g" 2>/dev/null
fresh; w end; is $? 0 "a walk that never started leaves nothing"
exit $bad
