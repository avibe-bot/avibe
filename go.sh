#!/bin/bash
# go.sh fresh|over : installs 3.3.0 the way a user does, from the public address, with the installer that v3.3.0 ships
set -uo pipefail; RAW=https://raw.githubusercontent.com/avibe-bot/avibe; export PATH="$HOME/.local/bin:$PATH"
bad(){ echo "BAD $*"; exit 1; }; ready(){ for i in $(seq 1 90); do r=$(curl -s -m 4 http://127.0.0.1:5123/ready); case "$r" in *'"ready":true'*) echo "ready after ${i}: $r"; return 0;; esac; sleep 2; done; return 1; }
if [ "$1" = over ]; then
  curl -fsSL https://avibe.bot/install.sh -o old.sh && shasum -a 256 old.sh; UV_EXCLUDE_NEWER=2026-12-31T00:00:00Z bash old.sh || bad "old installer"
  vibe version; vibe version | grep -q '3\.2\.14' || bad "not 3.2.14 first"; vibe start --no-open-browser || bad "3.2.14 start"; ready || bad "3.2.14 not ready"; echo keep > ~/.avibe/state/keep-me.txt
fi
curl -fsSL $RAW/v3.3.0/install.sh -o new.sh && shasum -a 256 new.sh; bash new.sh; r=$?; echo "installer ended $r"; [ $r = 0 ] || bad "new installer"
command -v vibe; vibe version | tee v.txt; grep -qE '3\.3\.0$' v.txt || bad "version"
bash -lc 'command -v vibe && vibe version' || echo "NOTE: a new login shell does not find vibe"
[ "$1" = over ] && { vibe restart || bad restart; [ -f ~/.avibe/state/keep-me.txt ] || bad "home changed"; }; [ "$1" = fresh ] && { vibe start --no-open-browser || bad start; }
ready || bad "3.3.0 not ready"; curl -s http://127.0.0.1:5123/ | grep -qi '<html' && echo page-ok || bad page; vibe status | head -12; vibe stop && echo "RESULT GOOD $1"
