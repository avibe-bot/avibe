#!/bin/bash
# worker.sh with made-up workers, on Linux. Green when every case does what its name says. What a log may show: test_rows.py.
H=$(cd "$(dirname "$0")" && pwd); bad=0
fresh() { RUNNER_TEMP=$(mktemp -d); export RUNNER_TEMP; echo key > "$RUNNER_TEMP/walk.pem"; }
broken() { mkdir -p "$RUNNER_TEMP/$1"; printf '#!/bin/sh\nexit 1\n' > "$RUNNER_TEMP/$1/$1"; chmod +x "$RUNNER_TEMP/$1/$1"; }  # A program that fails.
w() { bash "$H/worker.sh" "$@" > "$RUNNER_TEMP/said" 2>&1; }
is() { if [ "$1" = "$2" ]; then echo "ok   $3"; else echo "BAD  $3"; bad=1; fi; }
says() { grep -q "$1" "$RUNNER_TEMP/said"; is $? 0 "$2"; }
ended() { w end; is $? 0 "$1: the end is known"; says "$2" "$1: $2"; [ -e "$RUNNER_TEMP/walk.pem" ]; is $? 1 "$1: the key is gone"; }
alive() { kill -0 -- "$1" 2>/dev/null; }  # A process, or with a minus before it somebody of its group.
GOOD="echo '{\"at\":\"08:00:00\",\"kind\":\"ok\",\"say\":\"signed in with code {count}\",\"about\":\"\",\"n\":[1]}'; echo '{\"at\":\"08:00:00\",\"kind\":\"sum\",\"say\":\"=== {count} good, {count} bad ===\",\"about\":\"\",\"n\":[1,0]}'"
fresh; w start bash -c "$GOOD"; w result; is $? 0 "a good walk is green"; ended "a good walk" "ended by itself"
fresh; w start bash -c "$GOOD; exit 3"; w result; is $? 1 "a good log and a bad status are red"; ended "a bad status" "ended by itself"
fresh; w start bash -c "touch '$RUNNER_TEMP/signals/one'; sleep 600 & sleep 600"; w until one; is $? 0 "a signal is seen"; ended "a walk that hangs, with a child" "ended with TERM"
fresh; w start bash -c "trap '' TERM; while :; do sleep 1; done"; sleep 1; ended "a walk that does not listen" "ended with KILL"
fresh; w start bash -c "exit 1"; w until two; is $? 1 "no signal and no walk is red"
for tool in ps awk tr; do
  fresh; broken $tool; w start sleep 600; g=$(cat "$RUNNER_TEMP/walk.group")
  PATH="$RUNNER_TEMP/$tool:$PATH" w end; is $? 1 "$tool fails: red"; says "not known" "$tool fails: it says so"; alive "$g"; is $? 0 "$tool fails: nothing is signalled"
  [ -e "$RUNNER_TEMP/walk.pem" ]; is $? 1 "$tool fails: the key is gone all the same"; ended "the same walk, looked at again" "ended with TERM"
done
fresh; w start sleep 600; g=$(cat "$RUNNER_TEMP/walk.group"); mkdir "$RUNNER_TEMP/proc"
WORKER_PROC="$RUNNER_TEMP/proc" w end; is $? 1 "a living member that cannot be read: red"; says "not known" "a member not read: it says so"; alive "$g"; is $? 0 "a member not read: nothing is signalled"; ended "the same walk, read again" "ended with TERM"
fresh; w start bash -c "trap '' TERM; while :; do sleep 1; done"; sleep 1; g=$(cat "$RUNNER_TEMP/walk.group"); setsid sleep 600 & stranger=$!; sleep 0.5
w end & ending=$!; sleep 2.5; echo "$stranger" > "$RUNNER_TEMP/walk.group"; wait $ending; is $? 1 "the noted group changes on the way: red"; says "not known" "a changed group: it says so"
alive "$stranger"; is $? 0 "a changed group: the other one is not signalled"; alive "-$g"; is $? 0 "a changed group: no KILL on a guess"
echo "$g" > "$RUNNER_TEMP/walk.group"; ended "the same walk, its group noted again" "ended with KILL"; kill "$stranger"
fresh; ln -s "$RUNNER_TEMP/nowhere/mark" "$RUNNER_TEMP/walk.mark"; w start touch "$RUNNER_TEMP/ran"; is $? 1 "a mark that is a dead link: no start"; [ -e "$RUNNER_TEMP/ran" ]; is $? 1 "a dead link: nothing ran"
fresh; broken sync; PATH="$RUNNER_TEMP/sync:$PATH" w start touch "$RUNNER_TEMP/ran"; is $? 1 "a mark that is not safely written: no start"; sleep 0.5; [ -e "$RUNNER_TEMP/ran" ]; is $? 1 "a mark not written: nothing ran"
fresh; broken od; PATH="$RUNNER_TEMP/od:$PATH" w start touch "$RUNNER_TEMP/ran"; is $? 1 "no mark at all: no start"; sleep 0.5; [ -e "$RUNNER_TEMP/ran" ]; is $? 1 "no mark: nothing ran"
fresh; ended "a walk that never started" "nothing was started"
fresh; echo 0123456789abcdef0123456789abcdef > "$RUNNER_TEMP/walk.mark"; w end; is $? 1 "a start broken off before its group is known is red"; says "not known" "a broken start: it says so"
fresh; setsid sleep 600 & stranger=$!; sleep 0.5
echo 0123456789abcdef0123456789abcdef > "$RUNNER_TEMP/walk.mark"; ps -o pgid= -p "$stranger" | tr -d ' ' > "$RUNNER_TEMP/walk.group"
w end; is $? 1 "a stranger under the old number is red"; alive "$stranger"; is $? 0 "a stranger is not signalled"; kill "$stranger"
fresh; w start bash -c "env -i setsid sleep 600 & sleep 5; touch '$RUNNER_TEMP/signals/one'; sleep 600"; w until one; is $? 0 "a program of the walk without its mark, in a group of its own, is let through"; ended "such a walk" "ended with TERM"
fresh; w start bash -c "env -i sleep 600 & sleep 600"; g=$(cat "$RUNNER_TEMP/walk.group"); sleep 1; w until one; is $? 1 "a stranger that was started in the walk's group is still caught"; says "ended before one" "the stranger in the group: it says so"
w end; is $? 1 "the stranger in the group: the end is red"; alive "-$g"; is $? 0 "the stranger in the group: nothing is signalled"; kill -KILL -- "-$g"
fresh; w start sleep 600; w start sleep 600; is $? 1 "no second walk beside the first"; ended "the first" "ended with TERM"
exit $bad
