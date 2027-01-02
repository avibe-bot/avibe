#!/bin/bash
# worker.sh with made-up workers, on Linux. Green when every case does what its name says. What a log may show: test_rows.py.
H=$(cd "$(dirname "$0")" && pwd); bad=0
fresh() { RUNNER_TEMP=$(mktemp -d); export RUNNER_TEMP; echo key > "$RUNNER_TEMP/walk.pem"; mkdir "$RUNNER_TEMP/bin"; printf '#!/bin/sh\nexit 1\n' > "$RUNNER_TEMP/bin/ps"; chmod +x "$RUNNER_TEMP/bin/ps"; }
w() { bash "$H/worker.sh" "$@" > "$RUNNER_TEMP/said" 2>&1; }
is() { if [ "$1" = "$2" ]; then echo "ok   $3"; else echo "BAD  $3"; bad=1; fi; }
says() { grep -q "$1" "$RUNNER_TEMP/said"; is $? 0 "$2"; }
ended() { w end; is $? 0 "$1: the end is known"; says "$2" "$1: $2"; [ -e "$RUNNER_TEMP/walk.pem" ]; is $? 1 "$1: the key is gone"; }
alive() { kill -0 "$1" 2>/dev/null; }
GOOD="echo '{\"at\":\"08:00:00\",\"kind\":\"ok\",\"say\":\"signed in with code {count}\",\"about\":\"\",\"n\":[1]}'; echo '{\"at\":\"08:00:00\",\"kind\":\"sum\",\"say\":\"=== {count} good, {count} bad ===\",\"about\":\"\",\"n\":[1,0]}'"
fresh; w start bash -c "$GOOD"; w result; is $? 0 "a good walk is green"; ended "a good walk" "ended by itself"
fresh; w start bash -c "$GOOD; exit 3"; w result; is $? 1 "a good log and a bad status are red"; ended "a bad status" "ended by itself"
fresh; w start bash -c "touch '$RUNNER_TEMP/signals/one'; sleep 600 & sleep 600"; w until one; is $? 0 "a signal is seen"; ended "a walk that hangs, with a child" "ended with TERM"
fresh; w start bash -c "trap '' TERM; while :; do sleep 1; done"; sleep 1; ended "a walk that does not listen" "ended with KILL"
fresh; w start bash -c "exit 1"; w until two; is $? 1 "no signal and no walk is red"
fresh; w start sleep 600; g=$(cat "$RUNNER_TEMP/walk.group")
PATH="$RUNNER_TEMP/bin:$PATH" w end; is $? 1 "a failed look at the processes is red"; says "not known" "a failed look: it says so"; alive "$g"; is $? 0 "a failed look: nothing is signalled"
[ -e "$RUNNER_TEMP/walk.pem" ]; is $? 1 "a failed look: the key is gone all the same"; ended "the same walk, looked at again" "ended with TERM"
fresh; ended "a walk that never started" "nothing was started"
fresh; echo 0123456789abcdef0123456789abcdef > "$RUNNER_TEMP/walk.mark"; w end; is $? 1 "a start broken off before its group is known is red"; says "not known" "a broken start: it says so"
fresh; setsid sleep 600 & sleep 0.5; stranger=$(pgrep -n -x sleep)
echo 0123456789abcdef0123456789abcdef > "$RUNNER_TEMP/walk.mark"; ps -o pgid= -p "$stranger" | tr -d ' ' > "$RUNNER_TEMP/walk.group"
w end; is $? 1 "a stranger under the old number is red"; alive "$stranger"; is $? 0 "a stranger is not signalled"; kill "$stranger"
fresh; w start sleep 600; w start sleep 600; is $? 1 "no second walk beside the first"; ended "the first" "ended with TERM"
exit $bad
