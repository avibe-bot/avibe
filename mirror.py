"""A stand-in for the release mirror: one switch file says which list is served. Its keys are made here and go with the machine."""
import base64,hashlib,http.server,json,pathlib,ssl,sys,time
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import ec,utils
W=pathlib.Path(sys.argv[2])
class Key:
    def __init__(s,f):
        p=W/f
        if not p.exists(): p.write_bytes(ec.generate_private_key(ec.SECP256K1()).private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        s.k=serialization.load_pem_private_key(p.read_bytes(),None); s.pub=s.k.public_key().public_bytes(serialization.Encoding.X962,serialization.PublicFormat.CompressedPoint).hex()
    def seal(s,kind,pay,kid):
        raw=json.dumps({'schema_version':1,'kind':kind,**pay}).encode(); d=hashlib.sha256(f'avibe:program-layer:{kind}:v1\n'.encode()+raw).digest()
        return {'schema_version':1,'key_id':kid,'payload':base64.b64encode(raw).decode(),'signature':s.k.sign(d,ec.ECDSA(utils.Prehashed(hashes.SHA256()))).hex()}
root,layer,otherkey=Key('root.pem'),Key('layer.pem'),Key('otherkey.pem')
if sys.argv[1]=='root': print(root.pub); sys.exit()
def wheels(): return {p.name:p for p in W.glob('wheels/*.whl')}
def listing(names,seq,by=layer):
    R=[{'tag':('gh-v' if 'rc' in v else 'v')+v,'prerelease':'rc' in v,'published_at':'2027-01-02T00:00:00Z','commit':'0'*40,'assets':[{'name':n,'size':1,'sha256':hashlib.sha256(wheels()[n].read_bytes()).hexdigest()}]} for n in names for v in [n.split('-')[1]]]
    e=by.seal('releases',{'repository':'avibe-bot/avibe','sequence':seq,'after':0,'by':'run','withdrawn':[],'releases':R},'layer')
    return {**e,'keys':root.seal('keys',{'version':1,'keys':[{'key_id':'layer','public_key':layer.pub}]},'test-root')}
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(s):
        mode=(W/'mode').read_text().strip(); path=s.path.split('?')[0]; body=None
        new=[n for n in sorted(wheels()) if n.split('-')[1] in (W/'offer').read_text().split()]
        if path=='/index/releases.signed.json' and mode!='none':
            d=listing(new,int((W/'seq').read_text()),otherkey if mode=='otherkey' else layer)
            if mode=='changed': p=base64.b64decode(d['payload']); i=p.index(b'"sha256": "')+11; d['payload']=base64.b64encode(p[:i]+(b'0' if p[i:i+1]!=b'0' else b'1')+p[i+1:]).decode()
            if mode=='real-changed':
                d=json.loads((W/'real.json').read_bytes()); p=base64.b64decode(d['payload']); i=p.index(b'"sha256":"')+10; d['payload']=base64.b64encode(p[:i]+(b'0' if p[i:i+1]!=b'0' else b'1')+p[i+1:]).decode()
            if mode=='unsigned': d={**json.loads(base64.b64decode(d['payload']))}
            body=json.dumps(d).encode()
        elif path.startswith('/releases/') and path.rsplit('/',1)[1] in wheels():
            body=wheels()[path.rsplit('/',1)[1]].read_bytes()
            if mode=='swapped': body=body+b'x'
        with open(W/'asked.log','a') as f: print(time.strftime('%H:%M:%S'),mode,path,len(body) if body else 404,file=f)
        s.send_response(200 if body else 404); s.send_header('Content-Length',str(len(body or b''))); s.end_headers(); s.wfile.write(body or b'')
    def log_message(s,*a): pass
c=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); c.load_cert_chain(W/'srv.pem',W/'srv.key'); srv=http.server.ThreadingHTTPServer(('127.0.0.1',443),H); srv.socket=c.wrap_socket(srv.socket,server_side=True); srv.serve_forever()
