#!/bin/bash
# What does the system answer when the signed app asks, without a window, for a passkey of its own domain?
set -uo pipefail; cd "$(dirname "$0")"; mkdir -p out; sw_vers | tr '\n' ' '; csrutil status
say() { echo; echo "=== $*"; }
within() { local n=$1; shift; perl -e 'my $n = shift; my $p = fork; if (!$p) { setpgrp; exec @ARGV } $SIG{ALRM} = sub { print "ENDED after $n s without an answer\n"; kill "KILL", -$p; exit 124 }; alarm $n; waitpid $p, 0; exit $? >> 8' "$n" "$@"; }
clang -fobjc-arc -arch arm64 -dynamiclib -framework AppKit -framework AuthenticationServices -framework CoreGraphics -o /tmp/ask.dylib ask.m && codesign -f -s - /tmp/ask.dylib || exit 1
sudo defaults write /Library/Preferences/com.apple.security.libraryvalidation.plist DisableLibraryValidation -bool true
show() { within 30 sudo swcutil show 2>/dev/null | grep -A14 "bot.avibe.desktop" | grep -E "Domain:|Site/Fmwk|Flags:" | sed 's/^ */   /'; }
ask() { # ask NAME, the questions on stdin
  cat > /tmp/ask.txt; : > /tmp/ask.log; open -a /Applications/Avibe.app; sleep "${WAIT:-20}"; osascript -e 'tell application "Avibe" to activate' >/dev/null 2>&1; sleep 1
  P=$(pgrep -f '/Applications/Avibe.app/Contents/MacOS/' | head -1); echo "[$1] app pid ${P:-none}; what the Mac holds:"; show
  within 60 sudo lldb --batch -p "$P" -o 'expression -l c -- (void*)dlopen("/tmp/ask.dylib", 2)' -o 'expression -l c -- (char*)dlerror()' -o 'process detach' > "out/$1.lldb.txt" 2>&1; grep -E "^\(|error" "out/$1.lldb.txt" | head -6
  for i in $(seq 1 "${TURNS:-30}"); do grep -q "ASKED all" /tmp/ask.log && break; sleep 2; [ $i = 3 ] && screencapture -x "out/$1.png"; done; sed "s/^/[$1] /" /tmp/ask.log
  osascript -e 'quit app "Avibe"' >/dev/null 2>&1; sleep 2; pkill -f /Applications/Avibe.app 2>/dev/null; sleep 1; }
put() { hdiutil attach -nobrowse -quiet -mountpoint /tmp/dmg "$1"; rm -rf /Applications/Avibe.app; ditto /tmp/dmg/Avibe.app /Applications/Avibe.app; hdiutil detach -quiet /tmp/dmg; /System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f /Applications/Avibe.app; defaults read /Applications/Avibe.app/Contents/Info.plist CFBundleShortVersionString; codesign --verify --strict /Applications/Avibe.app && echo "signature holds"; }
for v in 8 10; do gh release download gh-v3.3.1rc$v --repo "$REPO" --dir dmg$v --pattern "*aarch64-apple-darwin.dmg" --pattern "*aarch64-apple-darwin.SHA256SUMS"; (cd dmg$v && grep '\.dmg$' *.SHA256SUMS | shasum -a 256 -c -); done
NAMES="app-site-association.cdn-apple.com app-site-association.networking.apple sandbox.avibe.bot avibe.bot"
off() { for n in $NAMES; do echo "127.0.0.1 $n"; echo "::1 $n"; done | sudo tee -a /etc/hosts >/dev/null; sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder; sleep 2; }
on() { sudo sed -i '' '/^127\.0\.0\.1 app-site/d;/^::1 app-site/d;/^127\.0\.0\.1 .*avibe\.bot$/d;/^::1 .*avibe\.bot$/d' /etc/hosts; sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder; sleep 2; }
D=sandbox.avibe.bot
say "A. a first install, with the network"; put dmg8/*.dmg; WAIT=4 TURNS=70 ask A-first <<< "until $D 120"
say "A2. nothing at hand, and a question taken back"; printf "silent $D\nwith-window $D\n" | ask A2-two-kinds
say "B. an update, with the network"; put dmg10/*.dmg; WAIT=4 TURNS=70 ask B-updated-online <<< "until $D 120"
say "C. confirmed, then out of reach; the app and the system service start anew"; show; off; sudo killall swcd 2>/dev/null; printf "silent $D\nsilent $D\n" | ask C-confirmed-offline
say "D. an update without the network"; put dmg8/*.dmg; printf "silent $D\n" | ask D-updated-offline
say "E. reachable again, the app runs on"; on; WAIT=4 TURNS=130 ask E-back <<< "until $D 240"
