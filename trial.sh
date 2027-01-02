#!/bin/bash
# trial.sh TO : on a fresh Linux guest, as an ordinary user with sudo. 0 public 3.3.0 -> TO by its own button; 1 TO's own program under an older number -> TO by the button, from the REAL signed list;
# 2 a list with a wrong signature; 3 an update by itself, against a mirror and keys made here. Ends by itself after 38 minutes at the latest.
# For a rehearsal CODE, CODE_URL and CODE_SUM name another program that reads the signed list; it then updates to TO as well.
set -u; cd "$(dirname "$0")"; TO=$1; CODE=${CODE:-$TO}; [ -n "${LIMITED:-}" ] || { LIMITED=1 exec timeout -k 20 2280 bash "$0" "$@"; }; export PATH="$HOME/.local/bin:$PATH" W=$PWD; say() { echo; echo "== $(date +%H:%M:%S) $*"; }
[ "$(uname)" = Linux ] && [ ! -e "$HOME/.avibe" ] || { echo "not a fresh Linux guest: stopping"; exit 2; }
fetch() { curl -fsS --retry 3 -o "$2" "$1" || { echo "cannot fetch $1"; exit 3; }; }
say "tools"; command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1
uv venv -q mv; uv pip install -q --python mv/bin/python cryptography playwright; sudo env DEBIAN_FRONTEND=noninteractive "$W/mv/bin/python" -m playwright install-deps chromium > deps.log 2>&1; mv/bin/python -m playwright install chromium > browser.log 2>&1 || { tail -3 browser.log; exit 3; }
fetch "https://raw.githubusercontent.com/avibe-bot/avibe/gh-v$TO/install.sh" install.sh; fetch https://dl.avibe.bot/index/releases.signed.json real.json
wheel() { echo "avibe_os-$1-py3-none-any.whl"; }
sum() { mv/bin/python -c "import base64,json,sys; L=json.loads(base64.b64decode(json.load(open('real.json'))['payload'])); print(next(a['sha256'] for r in L['releases'] if r['tag']=='gh-v$1' for a in r['assets']))"; }
whole() { for i in $(seq 90); do v=$(curl -s -m 3 http://127.0.0.1:5123/api/version | mv/bin/python -c "import json,sys; d=json.load(sys.stdin); print('service runs',d['current'],'| offers',d.get('latest'),d.get('has_update'),d.get('error') or '')" 2>/dev/null) && { echo "$v"; return; }; sleep 2; done; echo "SERVICE DOES NOT ANSWER"; }
conf() { mv/bin/python - "$@" <<'P'
import json,pathlib,sys
p=pathlib.Path.home()/'.avibe/config/config.json'; d=json.loads(p.read_text()); d.update(setup_completed=True,language='zh'); u=d.setdefault('update',{})
for a in sys.argv[1:]: k,v=a.split('='); u[k]=json.loads(v)
p.write_text(json.dumps(d,indent=2,ensure_ascii=False)); print('settings',u)
P
}
install() { AVIBE_INSTALL_PACKAGE_SPEC="$1" bash install.sh > "$2.log" 2>&1 < /dev/null; echo "install.sh rc $?"; vibe start > "$2-start.log" 2>&1 < /dev/null; whole; }
stage0() { say "0 PUBLIC 3.3.0, as anybody installs it, -> $TO by its own button"; curl -fsSL https://avibe.bot/install.sh -o public.sh; bash public.sh > public.log 2>&1 < /dev/null; echo "install.sh rc $?"; vibe start > public-start.log 2>&1 < /dev/null; whole; conf prereleases=true auto_update=false; vibe restart > restart0.log 2>&1 < /dev/null; sleep 6; whole
  mv/bin/python press.py from330 offer "$TO"; whole; }
stage1() { say "1 THE REAL SIGNED LIST, THE REAL BUTTON: the program of $TO under the number 3.3.1rc1 -> $TO"; mkdir -p real; fetch "${CODE_URL:-https://dl.avibe.bot/releases/gh-v$CODE/$(wheel $CODE)}" "$(wheel $CODE)"; echo "${CODE_SUM:-$(sum $CODE)}  $(wheel $CODE)" | sha256sum -c || exit 3
  mv/bin/python repack.py "$(wheel $CODE)" - real real 3.3.1rc1 || exit 3; vibe stop > /dev/null 2>&1; sleep 3; install "$W/real/$(wheel 3.3.1rc1)" from; conf prereleases=true auto_update=false; rm -f ~/.avibe/state/release-list.json; vibe restart > restart1.log 2>&1 < /dev/null; sleep 6; whole
  mv/bin/python press.py real offer "$TO"; whole; echo "remembered: $(cat ~/.avibe/state/release-list.json)"; [ "$CODE" = "$TO" ] || { say "  (rehearsal: back onto the program that reads the signed list)"; vibe stop > /dev/null 2>&1; sleep 3; install "$W/real/$(wheel 3.3.1rc1)" again; }; }
stage2() { say "2 A WRONG SIGNATURE"; openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=trial-ca -keyout ca.key -out ca.pem 2>/dev/null; openssl req -newkey rsa:2048 -nodes -subj /CN=dl.avibe.bot -keyout srv.key -out srv.csr 2>/dev/null; printf 'subjectAltName=DNS:dl.avibe.bot' > ext; openssl x509 -req -in srv.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 2 -extfile ext -out srv.pem 2>/dev/null
  sudo cp ca.pem /usr/local/share/ca-certificates/trial-ca.crt; sudo update-ca-certificates >/dev/null 2>&1; export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt UV_NATIVE_TLS=1; mkdir -p wheels; mv/bin/python repack.py "$(wheel $CODE)" - wheels "$(mv/bin/python mirror.py root "$W")" 3.3.90 3.3.91rc1 || exit 3
  echo '127.0.0.1 dl.avibe.bot' | sudo tee -a /etc/hosts >/dev/null; echo 3.3.91rc1 > offer; echo good > mode; date +%s > seq; : > asked.log; sudo sh -c "nohup mv/bin/python mirror.py serve $W > mirror.out 2>&1 &"; sleep 2
  { vibe stop; sleep 3; vibe start; } > restart2.log 2>&1 < /dev/null; sleep 6; whole
  for m in "otherkey the offered version signed by another key" "real-changed the real list with one character changed"; do echo "${m%% *}" > mode; say "  ${m#* }"; mv/bin/python press.py "${m%% *}" refused; timeout 300 vibe upgrade > "up-${m%% *}.log" 2>&1 < /dev/null; echo "vibe upgrade rc $?"; grep -iE "release|latest|failed" "up-${m%% *}.log" | head -3; whole; done
  echo "home page: $(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:5123/)"; grep -c "GET\|/releases/" asked.log; grep "/releases/" asked.log | tail -2; echo "(no package may have been asked for above)"; }
stage3() { say "3 BY ITSELF while idle, from a stable number (a preview never installs unasked): 3.3.90 -> 3.3.91rc1, a mirror and keys made here"; echo none > mode; vibe stop > /dev/null 2>&1; sleep 3; install "$W/wheels/$(wheel 3.3.90)" own; conf prereleases=true auto_update=true check_interval_minutes=1 idle_minutes=1; rm -f ~/.avibe/state/release-list.json; { vibe stop; sleep 3; vibe start; } > restart3.log 2>&1 < /dev/null; sleep 6; whole
  say "  a false list first: two minutes, nothing may happen"; echo otherkey > mode; sleep 125; whole
  say "  the true list"; echo good > mode; t=$(date +%s); for i in $(seq 90); do c=$(curl -s -m 3 http://127.0.0.1:5123/api/version | grep -o '"current": *"[^"]*"'); case "$c" in *3.3.91rc1*) echo "BY ITSELF after $(( $(date +%s) - t )) s: $c"; break;; esac; sleep 8; done; sleep 5; whole; grep -hE "Skipping unattended|System is idle|Update available|older than|does not match|Automatic update" ~/.avibe/logs/*.log | tail -8 | cut -c1-200; }
stage0; stage1; stage2; stage3; df -h / | tail -1
say END
