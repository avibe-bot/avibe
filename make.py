"""A small update made of 3.3.1rc11 over 3.3.1rc10. rc10 and rc11 do not know the kind `database` yet, so both get that one line as the next release has it; everything else is released or to be released."""
import base64,hashlib,json,re,sys,zipfile
from pathlib import Path
S=Path('src').resolve(); sys.path[:0]=[str(S),str(S/'desktop/program-layer')]
from scripts import program_layer as p
T=Path(sys.argv[1]); base,wheel=next((T/'base').glob('*.whl')),next((T/'wheel').rglob('*.whl')); OLD,NEW=b'TOUCHES = ("vault", "sign-in")',b'TOUCHES = ("vault", "sign-in", "database")'
def knows(data): assert data.count(OLD)==1; return data.replace(OLD,NEW)
files={n:b for n,b in p._wheel_files(base).items()}; files['core/program_layer.py']=knows(files['core/program_layer.py']); rec=next(n for n in files if n.endswith('.dist-info/RECORD')); del files[rec]
lines=''.join(f'{n},sha256={base64.urlsafe_b64encode(hashlib.sha256(b).digest()).rstrip(b"=").decode()},{len(b)}\n' for n,b in files.items())+f'{rec},,\n'
(T/'patched').mkdir(); out=T/'patched'/base.name
with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
    for n,b in files.items(): z.writestr(n,b)
    z.writestr(rec,lines)
sha='055254cd0c03645c97f9ea392401d41f99fb778a'; real=p._constant; p._constant=lambda s,n: ('database',) if n=='TOUCHES' else real(s,n)
print('the signer, if rc10 knew the kind: fits =',p.database_fits('gh-v3.3.1rc10',sha,repo=S),'| carries over =',p.carries_over('gh-v3.3.1rc10',sha,p.merges_since('gh-v3.3.1rc10',sha,repo=S),repo=S))
plan=p.Plan(name=f'6735-{sha[:12]}',version='3.3.1rc10.post6735',source_sha=sha,over={'3.3.1rc10':6707},touched={'database':6708},consents=[],base_tag='gh-v3.3.1rc10',run_id=0,run_attempt=1)
layer=p.layer_files(plan,wheel,base,repo=S); layer['core/program_layer.py']=knows(layer['core/program_layer.py'])
(T/'layer.zip').write_bytes(p.archive(p.with_bytecode(layer))); (T/'plan.json').write_text(json.dumps(plan.__dict__)); print(len(layer),'files in the layer')
