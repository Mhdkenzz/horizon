"""Makes speech.recipe and decoder.recipe. Needs `pip install onnx`; only for changing the voice model.

    python make_recipes.py <folder with flow_lm_main_int8.onnx and mimi_decoder.onnx> <output folder>

The published models take and return a whole 1000-row attention cache at every step, and copying it costs more than the
speech itself. These versions take the rows used so far and return only the new ones. The numbers they produce are the
same. A recipe rebuilds the changed file from the download: "copy <offset> <length>" or "data <base64>".
"""
import base64
import onnx,numpy as np,sys
from onnx import numpy_helper as h,helper as H,TensorProto as T
SRC,DST=sys.argv[1:3]
F=lambda n,s:H.make_tensor_value_info(n,T.FLOAT,s)
def prune(g):
    P={o:n for n in g.node for o in n.output};need=set();todo=[o.name for o in g.output]
    while todo:
        x=todo.pop();n=P.get(x)
        if n is None or id(n) in need:continue
        need.add(id(n));todo+=[i for i in n.input if i]
    keep=[n for n in g.node if id(n) in need];used={i for n in keep for i in n.input}|{o.name for o in g.output}
    del g.node[:];g.node.extend(keep)
    init=[i for i in g.initializer if i.name in used];del g.initializer[:];g.initializer.extend(init)
    ins=[i for i in g.input if i.name in used];del g.input[:];g.input.extend(ins);del g.value_info[:]
def const(g,name,v,t='int64'):g.initializer.append(h.from_array(np.array(v,t),name))
def rewire(g,old,new):
    for n in g.node:
        for k,i in enumerate(n.input):
            if i==old:n.input[k]=new
def swap(g,name,new):  # drop the node that produced `name`, put `new` nodes in its place
    out=[]
    for n in g.node:out+=new if name in n.output else [n]
    del g.node[:];g.node.extend(out)
def finish(m,f):
    # order nodes again
    g=m.graph;known={i.name for i in g.input}|{i.name for i in g.initializer}|{''};left=list(g.node);out=[]
    while left:
        rest=[]
        for n in left:
            if all(i in known for i in n.input):out.append(n);known|=set(n.output)
            else:rest.append(n)
        assert len(rest)<len(left);left=rest
    del g.node[:];g.node.extend(out);onnx.checker.check_model(m);onnx.save(m,DST+'/'+f);print(f,len(out),'nodes')
def speech():
    m=onnx.load(SRC+'/flow_lm_main_int8.onnx');g=m.graph;ks=[];vs=[]
    L=sum(n.op_type=='Softmax' for n in g.node)
    for l in range(L):
        a='/transformer/layers.%d/self_attn/'%l
        ks.append(a+'rope/Reshape_4_output_0');vs.append(a+'Squeeze_2_output_0')
        swap(g,a+'Gather_6_output_0',[H.make_node('Concat',['k%d'%l,ks[l]],[a+'Gather_6_output_0'],axis=1)])
        swap(g,a+'Gather_7_output_0',[H.make_node('Concat',['v%d'%l,vs[l]],[a+'Gather_7_output_0'],axis=1)])
        rewire(g,'state_%d'%(3*l+2),'offset')
        g.input.extend([F('k%d'%l,[1,'past',16,64]),F('v%d'%l,[1,'past',16,64])])
    g.input.append(H.make_tensor_value_info('offset',T.INT64,[1]))
    g.node.append(H.make_node('Concat',[x for p in zip(ks,vs) for x in p],['rows'],axis=0))
    outs=[o for o in g.output if not o.name.startswith('out_state')];del g.output[:];g.output.extend(outs+[F('rows',[2*L,'new',16,64])])
    prune(g);finish(m,'speech.onnx')
def decoder():
    m=onnx.load(SRC+'/mimi_decoder.onnx');g=m.graph;rows=[]
    const(g,'zero_',0);const(g,'one_',1);const(g,'shape_',[1,1,-1])
    for l in range(2):
        a='/decoder_transformer/transformer/layers.%d/self_attn/'%l;k=a+'rope/Reshape_4_output_0';v=a+'new_v'
        g.input.extend([F('k%d'%l,[1,'past',8,64]),F('v%d'%l,[1,'past',8,64])])
        g.node.append(H.make_node('Transpose',[a+'Squeeze_2_output_0'],[v],perm=[0,2,1,3]))
        for past,new,out in(('k%d'%l,k,'Gather_10_output_0'),('v%d'%l,v,'Gather_11_output_0')):
            swap(g,a+out,[H.make_node('Concat',[past,new],[a+out+'_t'],axis=1),H.make_node('Transpose',[a+out+'_t'],[a+out],perm=[0,2,1,3])])
        rewire(g,'state_%d'%(21+3*l),'offset')
        # positions of the cached rows: offset-past .. offset+new
        s=a+'pos_';swap(g,a+'Unsqueeze_8_output_0',[
            H.make_node('Shape',['k%d'%l],[s+'ps']),H.make_node('Gather',[s+'ps','one_'],[s+'p'],axis=0),
            H.make_node('Shape',[k],[s+'ns']),H.make_node('Gather',[s+'ns','one_'],[s+'n'],axis=0),
            H.make_node('Squeeze',['offset'],[s+'o']),H.make_node('Sub',[s+'o',s+'p'],[s+'a']),H.make_node('Add',[s+'o',s+'n'],[s+'b']),
            H.make_node('Range',[s+'a',s+'b','one_'],[s+'r']),H.make_node('Reshape',[s+'r','shape_'],[a+'Unsqueeze_8_output_0'])])
        rows+=[k,v]
    g.input.append(H.make_tensor_value_info('offset',T.INT64,[1]))
    g.node.append(H.make_node('Concat',rows,['rows'],axis=0))
    P={o:n for n in g.node for o in n.output};ins={i.name for i in g.input}
    outs=[]
    for o in g.output:
        if o.name.startswith('out_state_') and (int(o.name[10:]) in (*range(19,25),51,54) or P[o.name].op_type=='Identity' and P[o.name].input[0] in ins):continue
        outs.append(o)
    del g.output[:];g.output.extend(outs+[F('rows',[4,'new',8,64])]);prune(g)
    a={i.name for i in g.input};b={o.name[4:] for o in g.output if o.name.startswith('out_')};print('state in/out differ:',{x for x in a if x.startswith('state_')}^b)
    finish(m,'decoder.onnx')
speech();decoder()
def recipe(source,made,out):
    src=open(source,'rb').read();dst=open(made,'rb').read();g=onnx.load(made).graph;spans=[]
    for t in [*g.initializer,*(a.t for n in g.node for a in n.attribute if a.type==4)]:
        if len(t.raw_data)>=256 and (s:=src.find(t.raw_data))>=0:spans.append((dst.find(t.raw_data),s,len(t.raw_data)))
    at=0
    with open(out,'w') as f:
        def data(b):
            if b:f.write('data %s\n'%base64.b64encode(b).decode())
        for d,s,n in sorted(set(spans)):
            if d<at:continue
            data(dst[at:d]);f.write('copy %d %d\n'%(s,n));at=d+n
        data(dst[at:])
recipe(SRC+'/flow_lm_main_int8.onnx',DST+'/speech.onnx',DST+'/speech.recipe')
recipe(SRC+'/mimi_decoder.onnx',DST+'/decoder.onnx',DST+'/decoder.recipe')
