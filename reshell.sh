#!/bin/bash
# reshell.sh PRINT-ONLY-STEP... : replace only the desktop shell; the service keeps running. Used on the hosted Mac first, then on the real one.
# Exit 0 = all four looks good. Exit 1 = something is off, stop.
A="$HOME/Library/Application Support/bot.avibe.desktop"; HERE=$(cd "$(dirname "$0")" && pwd)
say(){ echo "$(date +%T) $*"; }
shell(){ pgrep -f '^/Applications/Avibe\.app/Contents/MacOS/avibe-desktop'; }
svc(){ ps -axo pid=,command= | awk '/runtime\/trees/ && (/service_main\.py/ || /vibe\.ui_server/) && !/awk/ {print $1}' | sort -n | xargs; }
port(){ local u; u=$(ps -axo pid=,command= | awk '/runtime\/trees/ && /vibe\.ui_server/ && !/awk/ {print $1}' | head -1); lsof -nP -a -p "$u" -iTCP -sTCP:LISTEN -Fn 2>/dev/null | sed -n 's/^n.*:\([0-9]*\)$/\1/p' | sort -un | while read -r q; do curl -s -m 5 "http://127.0.0.1:$q/ready" | grep -q '"product":"avibe"' && { echo "$q"; break; }; done; }
ready(){ curl -s -m 5 "http://127.0.0.1:$PORT/ready" | grep -q '"ready":true' && echo true; }
PORT=$(port); echo "port $PORT"
S0=$(svc); O=$(shell); L0=$(wc -l < "$A/bootstrap.log"); U0=$(stat -f %m "$A/update-status.json" 2>/dev/null || echo 0)
say "before: shell [$O] service [$S0] ready $(ready) log lines $L0"
[ "$(echo $O | wc -w)" -eq 1 ] || { say "not exactly one shell"; exit 1; }; [ "$(echo $S0 | wc -w)" -eq 2 ] || { say "not exactly two service processes"; exit 1; }
[ "$(ready)" = true ] || { say "the service is not ready"; exit 1; }
D=$(osascript -l JavaScript "$HERE/dialogs.js"); say "screen $D"; case "$D" in *UserNotificationCenter*|*SecurityAgent*|*coreauth*|*CoreServicesUIAgent*|*universalAccessAuthWarn*|*LocalAuthentication*) say "A QUESTION STANDS ON THE SCREEN"; [ -n "$RESHELL_CI" ] || exit 1;; esac
kill $O; for i in $(seq 1 20); do [ -z "$(shell)" ] && break; sleep 0.5; done; [ -z "$(shell)" ] || { say "the shell did not end"; exit 1; }
say "shell ended; service [$(svc)] ready $(ready)"; [ "$(svc)" = "$S0" ] || { say "THE SERVICE CHANGED WHEN THE SHELL ENDED"; exit 1; }; [ "$(ready)" = true ] || { say "NOT READY AFTER THE SHELL ENDED"; exit 1; }
env -i HOME="$HOME" USER="$(id -un)" LOGNAME="$(id -un)" SHELL=/bin/zsh PATH=/usr/bin:/bin:/usr/sbin:/sbin /usr/bin/open -g /Applications/Avibe.app || { say "open failed"; exit 1; }
ok=; for i in $(seq 1 90); do sleep 1; tail -n +$((L0+1)) "$A/bootstrap.log" | grep -qE 'outcome="?(Ready|Failed)' && break; done; sleep 6
say "new log lines:"; tail -n +$((L0+1)) "$A/bootstrap.log" | cut -c1-260
U1=$(stat -f %m "$A/update-status.json" 2>/dev/null || echo 0); D=$(osascript -l JavaScript "$HERE/dialogs.js"); say "after: shell [$(shell)] service [$(svc)] ready $(ready) update-status $U0 -> $U1 | screen $D"
b=""; [ "$(svc)" = "$S0" ] || b="$b service-changed"; [ -n "$(ready)" ] || b="$b not-ready"; [ -n "$(shell)" ] || b="$b no-shell"; [ "$U1" -gt "$U0" ] || b="$b update-status-old"
case "$D" in *UserNotificationCenter*|*SecurityAgent*|*coreauth*|*CoreServicesUIAgent*|*universalAccessAuthWarn*|*LocalAuthentication*) b="$b question-on-screen";; esac
tail -n +$((L0+1)) "$A/bootstrap.log" | grep -q 'Failed' && b="$b failed-in-log"
[ -z "$b" ] && { say "RESHELL GOOD"; exit 0; }; say "RESHELL NOT GOOD:$b"; exit 1
