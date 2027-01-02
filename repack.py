"""repack.py WHEEL - OUT ROOT VERSION... : the released program under another number, trusting a test root, or with ROOT=real the real one."""
import base64,hashlib,json,re,sys,zipfile,io,pathlib
src,repo,out=map(pathlib.Path,sys.argv[1:4]); root_pub=sys.argv[4]
CHANGED=['vibe/release_dependencies.py','vibe/upgrade.py']
def make(version,name=None):
    z=zipfile.ZipFile(src); files={n:z.read(n) for n in z.namelist()}; old=next(n.split('.dist-info')[0] for n in files if n.endswith('.dist-info/METADATA')); new=f'avibe_os-{version}'
    for f in (CHANGED if str(repo)!='-' else ()): files[f]=(repo/f).read_bytes()
    if root_pub!='real':  # 'real': the program as released, only under another number; it goes on trusting our real root alone
        t=files['vibe/release_dependencies.py'].decode(); t2=re.sub(r'ROOTS = \{\n.*?\n\}',f'ROOTS = {{\n    "test-root": "{root_pub}",\n}}',t,count=1,flags=re.S); assert t!=t2; files['vibe/release_dependencies.py']=t2.encode()
    was=old.removeprefix('avibe_os-'); files['vibe/_version.py']=files['vibe/_version.py'].replace(was.encode(),version.encode())
    res={}
    for n,b in files.items():
        if n.endswith('/RECORD'): continue
        n2=n.replace(old+'.dist-info',new+'.dist-info')
        if n2.endswith('.dist-info/METADATA'): b=b.replace(f'\nVersion: {was}\n'.encode(),f'\nVersion: {version}\n'.encode(),1)
        res[n2]=b
    rec=''.join(f'{n},sha256={base64.urlsafe_b64encode(hashlib.sha256(b).digest()).rstrip(b"=").decode()},{len(b)}\n' for n,b in res.items())+f'{new}.dist-info/RECORD,,\n'
    p=out/f'{new}-py3-none-any.whl'
    with zipfile.ZipFile(p,'w',zipfile.ZIP_DEFLATED) as w:
        for n,b in res.items(): w.writestr(n,b)
        w.writestr(f'{new}.dist-info/RECORD',rec)
    return p
out.mkdir(parents=True,exist_ok=True)
for v in sys.argv[5:]: p=make(v); print(p.name,p.stat().st_size,hashlib.sha256(p.read_bytes()).hexdigest())
