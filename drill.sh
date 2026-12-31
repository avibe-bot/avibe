#!/bin/bash
A="$HOME/Library/Application Support/bot.avibe.desktop"; cd "$(dirname "$0")"; export RESHELL_CI=1; say(){ echo "$(date +%T) == $*"; }
curl -sSfL -o /tmp/a.dmg "https://dl.avibe.bot/releases/download/gh-v3.3.0rc12/Avibe_3.3.0-rc.12_aarch64-apple-darwin.dmg" || gh release download gh-v3.3.0rc12 -R avibe-bot/avibe -p 'Avibe_3.3.0-rc.12_aarch64-apple-darwin.dmg' -O /tmp/a.dmg --clobber || exit 1
echo "ea26743a5ec5e5beac720294485a591b09fd45730d1bb413473e3fae0c4056b4  /tmp/a.dmg" | shasum -a 256 -c || exit 1
hdiutil attach -nobrowse -quiet -mountpoint /tmp/am /tmp/a.dmg && ditto /tmp/am/Avibe.app /Applications/Avibe.app && hdiutil detach -quiet /tmp/am
op(){ env -i HOME="$HOME" USER="$(id -un)" LOGNAME="$(id -un)" SHELL=/bin/zsh PATH=/usr/bin:/bin:/usr/sbin:/sbin /usr/bin/open -g /Applications/Avibe.app; }
svc(){ ps -axo pid=,command= | awk '/runtime\/trees/ && (/service_main\.py/ || /vibe\.ui_server/) && !/awk/ {print $1}' | sort -n | xargs; }
port(){ local u; u=$(ps -axo pid=,command= | awk '/runtime\/trees/ && /vibe\.ui_server/ && !/awk/ {print $1}' | head -1); lsof -nP -a -p "$u" -iTCP -sTCP:LISTEN -Fn 2>/dev/null | sed -n 's/^n.*:\([0-9]*\)$/\1/p' | sort -un | while read -r q; do curl -s -m 5 "http://127.0.0.1:$q/ready" | grep -q '"product":"avibe"' && { echo "$q"; break; }; done; }
op; for i in $(seq 1 90); do PORT=$(port); [ -n "$PORT" ] && break; sleep 2; done; sleep 12; say "first start ready=$(curl -s -m 5 http://127.0.0.1:$PORT/ready | head -c 80) service [$(svc)]"; cat "$A/bootstrap.log" | cut -c1-240; ps -axo pid,ppid,command | grep -E 'avibe-desktop|service_main|ui_server' | grep -v grep | cut -c1-200
say "A: healthy shell"; bash reshell.sh; a=$?
say "B: his case, the service does not answer while the shell starts"; S=$(svc); L=$(wc -l < "$A/bootstrap.log"); kill -STOP $S; pkill -f '^/Applications/Avibe\.app/Contents/MacOS/avibe-desktop'; sleep 2; op
for i in $(seq 1 240); do sleep 1; tail -n +$((L+1)) "$A/bootstrap.log" | grep -q Failed && break; done; say "after ${i}s:"; tail -n +$((L+1)) "$A/bootstrap.log" | cut -c1-260; kill -CONT $S; sleep 25; say "service back [$(svc)] was [$S] ready=$(curl -s -m 5 http://127.0.0.1:$PORT/ready | head -c 80); shell alone:"; tail -n +$((L+1)) "$A/bootstrap.log" | tail -3 | cut -c1-260
say "C: replace only the shell"; bash reshell.sh; c=$?
screencapture -x evidence.png 2>/dev/null; say "RESULT healthy=$a failed-state=$c"; [ "$c" = 0 ] && [ "$a" = 0 ]
