import subprocess, sys
from concurrent.futures import ThreadPoolExecutor
T='tests/scenarios/surface_v1/test_surface_connection_closure.py::test_surface_and_web_reach_bot_in_admission_order'
def one(i):
    r=subprocess.run([sys.executable,'-m','pytest','-q','--tb=line','-p','no:cacheprovider',f'--basetemp=/tmp/b{i}',T],capture_output=True,text=True); return r.returncode, r.stdout.strip().split('\n')[-1][:80]
for width in (1,4,8):
    with ThreadPoolExecutor(width) as ex: out=list(ex.map(one,range(width*100,width*100+16)))
    print('WIDTH',width,'red',sum(1 for c,_ in out if c),'of',len(out),out[0][1],flush=True)
