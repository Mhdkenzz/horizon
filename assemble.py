# assemble.py slim.zip work_dir out.apk : downloads the voice models (127 MB), rebuilds them and puts the APK back together, unsigned
import sys,os,re,zipfile,hashlib,base64,urllib.request
slim,work,out=sys.argv[1:4];here=os.path.dirname(os.path.abspath(__file__));os.makedirs(work,exist_ok=True)
BASE='https://huggingface.co/OpenVoiceOS-Model-Exports/pockettts-en-kyutai-2026_04-unicode/resolve/c1fe1f93a8c86b761c69e18bfd5348bcb7e6c11c/'
M={'speech':('flow_lm_main_int8.onnx','f9bd8106b79a0192c1c43399ab938fb24900a95c1c599870d75a884e99000116','86d3cb7ec43929058bda7c25bfdc5dc39c6dc4dc1e1b6ff2fa72a5932e4431cd'),
'decoder':('mimi_decoder.onnx','86f038caa02a96a0ff9c25526a0ff43a4906c418197ed72d3e30f720ac7ce802','b7b4568da6da3895e571a3827701727fdf84f7eb2d2b405b26c247a9e0e4d058'),
'flow':('flow_lm_flow_int8.onnx','3dd781ee5abee9e195320bf0106bebd6372a852b3b36352524ee78b40554635d',None),
'text':('text_conditioner.onnx','4ecee995fb69f85c7a7493d11f7b5ee15d9950facc7ab3f5c9c49ef1e03847bb',None)}
sha=lambda b:hashlib.sha256(b).hexdigest();voice={}
for name,(f,h,made) in M.items():
    p=os.path.join(work,f)
    if not os.path.exists(p) or sha(open(p,'rb').read())!=h:urllib.request.urlretrieve(BASE+f,p)
    b=open(p,'rb').read();assert sha(b)==h,f
    if made:
        r=bytearray()
        for l in open(os.path.join(here,name+'.recipe')):
            s=l.split();r+=b[int(s[1]):int(s[1])+int(s[2])] if s[0]=='copy' else base64.b64decode(s[1])
        b=bytes(r);assert sha(b)==made,name
    voice['assets/voice/%s.onnx'%name]=b
with zipfile.ZipFile(slim) as i,zipfile.ZipFile(out,'w') as o:
    for e in i.infolist():
        n=zipfile.ZipInfo(e.filename,(1981,1,1,1,1,2));n.compress_type=int(e.comment or b'8');o.writestr(n,i.read(e))
    for k,b in voice.items():
        n=zipfile.ZipInfo(k,(1981,1,1,1,1,2));o.writestr(n,b)
print('ok',os.path.getsize(out))
