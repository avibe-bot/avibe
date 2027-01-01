import os, sys, time
from pathlib import Path
unit='/system.slice/first-browser.service'; procs=Path('/sys/fs/cgroup'+unit+'/cgroup.procs'); chrome='/w/chromium/chrome-linux64/chrome'
def rows(kind):
    found=[]
    for pid in procs.read_text().split():
        p=Path('/proc')/pid
        try:
            exe=os.readlink(p/'exe'); raw=(p/'cmdline').read_bytes(); uid=p.stat().st_uid
            if kind=='show':
                print('[first]', pid, 'exe', os.path.basename(exe), 'uid', uid, 'NULs', raw.count(b'\0'), 'type', (raw.split(b'--type=')[1].split(b' ')[0].split(b'\0')[0].decode() if b'--type=' in raw else '-'),
                      'ppid', (p/'stat').read_text().rpartition(') ')[2].split()[1], 'cgroup ok', (p/'cgroup').read_text().strip()=='0::'+unit, 'nosandbox', b'--no-sandbox' in raw); continue
            if exe!=chrome or uid!=1101: continue
            if kind=='old' and any(a.startswith(b'--type=') for a in raw.split(b'\0')): continue
            if kind=='new' and b'--type=' in raw.replace(b'\0',b' '): continue
            found.append(pid)
        except FileNotFoundError: continue
    return found
rows('show'); print('[first] old check counts', len(rows('old')), '| new check counts', len(rows('new'))); a=rows('new'); time.sleep(5); print('[first] the same after five seconds', rows('new')==a)
