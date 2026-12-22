const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
function read(file){ return fs.readFileSync(path.join(__dirname,'../../static',file),'utf8'); }
function section(src,start,end){
    const i=src.indexOf(start), j=src.indexOf(end,i+1);
    assert(i>=0 && j>i);
    return src.slice(i,j);
}
const smart=read('js/smart-canvas.js');
async function checkFailure(error,keep=false,hasResult=false){
    const original={id:'source',images:[{url:'original.png'}]};
    const output={id:'out',layerParentNodeId:'source',sourceTaskId:'job',images:hasResult?[{url:'good.png'}]:[],
        pendingTasks:[{taskId:'job',imageIndex:0,kind:'image'}]};
    const notices=[];
    const ctx=vm.createContext({
        nodes:[original,output],canvas:{connections:[{from:'source',to:'out'}]},
        selectedId:'out',selectedIds:['out'],selectedImage:{},render(){},scheduleSave(){},
        tr:k=>k,isSmartGroupNode:()=>false,isHistoryGroupNode:()=>false,
        showGenerationFailure:text=>notices.push(text)
    });
    vm.runInContext(section(smart,'function removeSmartNode(','function clearNodeMediaBeforeDelete(')
        +section(smart,'function smartPendingTasks(','\n}')
        +'\n}\n'+section(smart,'async function resumeSmartPendingNode(','function resumeSmartPendingTasks('),ctx);
    await ctx.resumeSmartPendingNode(output,{submissions:new Map([['job',Promise.reject(error)]])});
    assert.equal(ctx.nodes[0],original);
    assert.equal(original.images[0].url,'original.png');
    assert.equal(ctx.nodes.includes(output),keep);
    assert.equal(ctx.canvas.connections.length,Number(keep));
    assert.deepEqual(notices,error.definiteRejection?['denied']:[]);
}
async function checkOnline(){
    const online=read('online.html');
    const ctx=vm.createContext({composer:{},refs:{},selectedModel:'test',provider:'provider',providerById:()=>({}),
        CanvasModelPicker:{profileFor:()=>({max_references:10})},notice:{},
        attachReference(){ const id=Object.keys(ctx.refs).length+1;ctx.refs[id]=null;return id; },
        handleFile(file,id){ctx.refs[id]=file.name;}});
    vm.runInContext(section(online,'function referenceLimit()','function updateReferenceCount()')
        +section(online,'function addFiles(list)','files.onchange ='),ctx);
    const files=Array.from({length:10},(_,i)=>({type:'image/png',name:String(i)}));
    ctx.addFiles(files);
    ctx.addFiles(files.slice(0,1));
    assert.deepEqual(Object.values(ctx.refs),files.map(f=>f.name));
    assert.match(ctx.notice.textContent,/10/);
}
(async()=>{
    await checkFailure({message:'denied',definiteRejection:true});
    await checkFailure({message:'denied',definiteRejection:true},true,true);
    await checkFailure({message:'timeout',imageTrackingUnknown:true,imageStatus:'待核对'},true);
    await checkOnline();
    console.log('PASS: rejected, partial, unknown, ten references and overflow');
})().catch(error=>{console.error(error);process.exitCode=1;});
async function checkTurn(){
    class Element {
        children=[];
        style={};
        setAttribute(){}
        removeAttribute(){}
        append(...items){this.children.push(...items);}
        scrollIntoView(){}
        getBoundingClientRect(){return {top:0};}
        querySelector(){return null;}
        focus(){}
    }
    const thread=new Element(),input={value:'edit',focus(){}},btn={},composer=new Element(),notice={};
    const elements={promptInput:input,thread,genBtn:btn,welcome:{}};
    const refs={1:{url:'original'}},sent=[],edits=[];
    const ctx=vm.createContext({
        document:{getElementById:id=>elements[id],createElement:()=>new Element()},
        Image:Element,innerHeight:800,notice,input,composer,refs,refUploads:{},provider:'demo',selectedModel:'image',
        currentSize:()=>'1024x1024',ratio:'1:1',resolution:'1K',customRatioWidth:1,customRatioHeight:1,
        CanvasModelPicker:{imageParameters:()=>({}),profileFor:()=>({}),sizeError:()=>''},
        providerById:()=>({}),referenceLimit:()=>10,QUALITY_PROTOCOLS:new Set(),providerProtocol:()=>'api',outputCount:1,
        CanvasTaskQuery:{
            imageRequest:payload=>payload,imageStatus:task=>task.status,
            submitImage:async payload=>{sent.push(payload);return {status:'succeeded',result:{images:['edited']}};}
        },
        renderHistoryCards(){},clearSlot:key=>delete refs[key],attachReference:ref=>edits.push(ref)
    });
    vm.runInContext(section(read('online.html'),'async function submitImage()','function historyPreviewUrl'),ctx);
    await Promise.all([ctx.submitImage(),ctx.submitImage()]);
    assert.equal(sent.length,1,notice.textContent);
    assert.equal(sent[0].reference_images[0].url,'original');
    assert.equal(input.value,'');
    const result=thread.children[0].children.at(-1).children[0];
    result.children.find(item=>item.textContent==='继续编辑').onclick();
    assert.equal(edits[0].url,'edited');
    input.value='retry';
    ctx.CanvasTaskQuery.submitImage=async()=>{throw Object.assign(new Error('denied'),{definiteRejection:true});};
    await ctx.submitImage();
    assert.equal(input.value,'retry');
    assert.equal(btn.disabled,false);
    assert.equal(thread.children.length,2);
    console.log('PASS: submit once, continue editing, preserve failed prompt');
}
checkTurn().catch(error=>{console.error(error);process.exitCode=1;});
