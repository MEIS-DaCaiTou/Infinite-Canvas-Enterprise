const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const D=require('../../static/js/canvas-layer-document.js'),N=require('../../static/js/canvas-node-smart-edit.js'),R=require('../../static/js/canvas-node-references.js');
const read=name=>fs.readFileSync(path.resolve(__dirname,'../../static/js',name),'utf8');
const a={id:'first',kind:'marker',number:1,rect:{x:.1,y:.2,width:.3,height:.2},points:[{x:.1,y:.2}]};
const saved=N.draft({sourceKey:'original-a',marks:[a],prompt:'将【1】换成红色',modelKey:'p|m',resolution:'1.5k'});
saved.marks[0].rect.x=.7;assert.equal(a.rect.x,.1);
assert.equal(N.restore(saved,'original-a').prompt,'将【1】换成红色');assert.deepEqual(N.restore(saved,'original-b'),{});
assert.equal(N.progress({progress:17}),17);assert.equal(N.progress({progress:{percent:43}}),43);
assert.equal(N.progress({status:'running'}),null);assert.equal(N.progress({progress:NaN}),null);
assert.match(N.pendingHtml({pendingTasks:[{progressPercent:43}]},{width:340,height:500}),/43%/);
assert.doesNotMatch(N.pendingHtml({pendingTasks:[{}]},{width:340,height:500}),/\d+%/,'do not invent supplier progress');
for(const [fp,tp,expected] of [['out','in',{from:'a',to:'b'}],['in','out',{from:'b',to:'a'}],['in','in',null],['out','out',null]])assert.deepEqual(R.connection('a',fp,'b',tp),expected);
assert.equal(R.connection('a','out','a','in'),null);
const placed=N.resultRect({x:0,y:0,width:340,height:500},{width:1000,height:1500},[{x:500,y:0,width:340,height:1800}]);
assert.equal(placed.x,1000);assert.equal(placed.y,0,'a nearby free column is preferred over the bottom of a long occupied column');
assert.deepEqual(R.withoutSource([{nodeId:'a',url:'a'},{nodeId:'b',url:'b'}],'a'),[{nodeId:'b',url:'b'}]);
const candidates=R.candidates([{id:'a',images:[{url:'video.mp4',kind:'video'},{url:'photo.png',kind:'image'}]},{id:'target',images:[{url:'self.png'}]}],'target',n=>n.images);
assert.equal(candidates.length,1);assert.equal(candidates[0].imageIndex,1);assert.equal(candidates[0].nodeId,'a');
// Comparison is temporary and must recover on pointer loss and keyboard release.
let comparison;
const compareButton={setAttribute:(key,value)=>compareButton[key]=value,setPointerCapture(){}};
const oldDocument=global.document;
global.document={createElement:()=>({remove(){comparison=null;}})};
const comparisonNode={nodeEditSource:{image:{url:'original.png'}},images:[{url:'edited.png'}]};
N.bindCompare({querySelector:selector=>selector==='.node-smart-compare'?compareButton:{append:image=>comparison=image}},comparisonNode);
compareButton.onpointerdown({button:0,pointerId:1,preventDefault(){},stopPropagation(){}});
assert.equal(comparison.src,'original.png');assert.equal(compareButton['aria-pressed'],'true');
assert.equal(comparisonNode.images[0].url,'edited.png');compareButton.onlostpointercapture();assert.equal(comparison,null);
compareButton.onkeydown({key:' ',preventDefault(){}});assert.equal(comparison.src,'original.png');compareButton.onkeyup({key:' ',preventDefault(){}});assert.equal(comparison,null);
global.document=oldDocument;
// Reopening a second group image while the first uploads must not change provenance.
let delegate,submitted;
const context={window:{CanvasLayerDocument:D,CanvasLayerSmartEdit:{install:adapter=>{delegate=adapter;return {close(){}};}}}};
vm.runInNewContext(read('canvas-node-smart-edit.js'),context);
const source={id:'source',images:[{url:'first.png'},{url:'second.png'}]};
const nodeEdit=new context.window.CanvasNodeSmartEdit.NodeEdit({node:()=>source,title:()=> '服装',separate:async(...args)=>{submitted=args;return {sourceTaskId:'one-task'};}},{});
nodeEdit.sessions.set('source',{doc:D.fromOutputs([{url:'second.png'}])});
(async()=>{
    await delegate.separate('source',0,{_editTarget:{sourceImage:{url:'first.png',width:790,height:1162}},_references:[{url:'uploaded-first.png'}],prompt:'换红',size:'1024x1536'});
    assert.equal(submitted[2]._reference.url,'first.png');assert.equal(submitted[2]._nodeEditSource.image.url,'first.png');
    assert.equal(submitted[2].creation_title,'服装_智能编辑');assert.equal(submitted[2]._editTarget,undefined);assert.equal(source.images[0].url,'first.png');
    // Run shared submission through an upload pause and close/reopen.
    const scope={window:{CanvasLayerDocument:D,StudioI18n:{t:k=>k}},document:{},CanvasLayerSession:{}};
    vm.runInNewContext(read('canvas-layer-smart-edit.js'),scope);
    const E=scope.window.CanvasLayerSmartEdit,controller=Object.create(E.SmartEdit.prototype);
    const doc=D.fromOutputs([{url:'native.png',width:1024,height:1536}]),layer=doc.layers[0];
    const model={provider_id:'p',model:'m',profile:{mode:'pixel',supports_custom_size:true,resolutions:['1.5K'],max_references:10,size_rules:{min_pixels:1,max_pixels:10000000}}};
    let release,posts=0,settings;const upload=new Promise(resolve=>release=resolve);
    controller.state={nodeId:'source',layerId:layer.id,source:layer,sourceKey:E.sourceKey(layer),session:{doc},document:doc,
        base:{width:1024,height:1536,toDataURL:()=> 'data:image/png;base64,opaque'},prompt:'把衣服改红',marks:[],resolution:'1.5k'};
    const originalState=controller.state;
    Object.assign(controller,{model:()=>model,choices:()=>[{value:'1.5k',size:'1024x1536'}],error:()=>'',render(){},sync(){},
        adapter:{nodeMode:true,backgroundResult:true,upload:async()=>upload,saveEditSettings:(_id,value)=>settings=value,
            separate:async(_id,_index,value)=>{posts++;assert.equal(value._editTarget.sourceImage.url,'native.png');return {sourceTaskId:'background-task'};}}});
    const submitting=controller.generate();assert.equal(originalState.submitting,true);
    const reopened={prompt:'新的编辑草稿'};controller.state=reopened;release({url:'uploaded-native.png'});await submitting;
    assert.equal(posts,1);assert.equal(settings.model,'m');assert.equal(controller.state,reopened);assert.equal(reopened.pendingTaskId,undefined);
    // Actual host adapter saves a task once, on the derived node, without leaking UI fields.
    const smart=read('smart-canvas.js'),code=smart.slice(smart.indexOf('    separate:async(id,index,parameters)=>{'),smart.indexOf('    query:async id=>'));
    let payload,target,requests=0;
    const host={CanvasNodeSmartEdit:N,nodeRect:()=>({x:0,y:0,width:340,height:500}),canvas:{id:'canvas'},nodes:[source],CallSourceHint:{preview:async()=>({state:'available'})},apiProviderById:()=>({has_key:true}),
        tr:k=>k,pushUndo(){},render(){},scheduleSave(){},structuredClone,nowMs:()=>100,
        createLayerResultNode:(_source,_doc,_images,_settings,options)=>{assert.equal(options.select,false);return target={id:'output'};},
        CanvasTaskQuery:{imageRequest:value=>{payload=value;return {taskId:'persisted-task',payload};},submitImage:async()=>{requests++;return {}; }},
        taskCanvasSource:async node=>({node_id:node.id}),resumeSmartPendingNode:async()=>{},toast(){}};
    vm.runInNewContext('adapter={'+code+'}',host);
    await host.adapter.separate('source',0,{provider_id:'p',model:'m',size:'1024x1536',prompt:'改衣服',_reference:source.images[0],
        _references:[{url:'native-source.png'}],_nodeEditSource:{nodeId:'source',image:source.images[0]},_stayOnSource:true,creation_title:'服装_智能编辑'});
    assert.equal(requests,1);assert.equal(target.nodeEditSource.image.url,'first.png');assert.equal(target.title,'服装_智能编辑');
    assert.equal(target.layerEditTarget,undefined);assert.equal(payload._nodeEditSource,undefined);assert.equal(payload.reference_images[0].url,'native-source.png');
    assert.equal(payload.source.node_id,'output');assert.equal(target.pendingTasks[0].taskId,'persisted-task');
    // Native completion retains title and position, adjusts only display aspect ratio.
    const finishCode=smart.slice(smart.indexOf('function finalizeSmartPendingTask('),smart.indexOf('async function resumeSmartPendingNode('));
    const out={id:'output',x:980,y:160,w:340,h:500,title:'服装_智能编辑',nodeEditSource:{nodeId:'source',image:source.images[0]},layerParentNodeId:'source',pending:1,pendingTasks:[{taskId:'persisted-task'}]};
    const completion={smartPendingTasks:n=>n.pendingTasks||[],CanvasTaskQuery:{runTiming:()=>null},pendingSmartGenerationLog:()=>({}),
        appendSmartPendingResults:(node,images)=>{node.images=images;return true;},nowMs:()=>200,mediaNodeDefaultScale:()=>1,
        MEDIA_GROUP_DEFAULT_SCALE:1,MEDIA_NODE_DEFAULT_SCALE:1,MEDIA_GROUP_PREVIOUS_DEFAULT_SCALE:1,recordSmartPendingGenerationLog(){}};
    vm.createContext(completion);vm.runInContext(finishCode,completion);
    completion.finalizeSmartPendingTask(out,'persisted-task',[{url:'edited-native.png',width:1000,height:1500}],'image',{recordLog:false});
    assert.equal(out.title,'服装_智能编辑');assert.equal(out.x,980);assert.equal(out.y,160);assert.equal(out.h,510);
    assert.equal(out.nodeEditSource.image.url,'first.png');assert.equal(out.images[0].width,1000);assert.equal(out.pendingTasks,undefined);
    for(const line of smart.split('\n').filter(line=>line.includes('onOpen:()=>{')&&/multi-size|image-text-editing|separation/.test(line))){
        const callback=line.match(/onOpen:(\(\)=>\{.*?\}),/)[1];let closes=0;
        const scene={canvasNodeSmartEdit:{close:()=>closes++},canvasImageText:{close(){}},canvasMultiSize:{close(){}},canvasLayerSeparation:{close(){}},
            closeSmartCanvasLog(){},setMarketingPanel(){},document:{body:{classList:{add(){}}}}};
        vm.runInNewContext('open='+callback,scene);scene.open();assert.equal(closes,1,'switching marketing tools closes node Smart Edit');
    }
    console.log('Node Smart Edit: frozen source, asynchronous exit, native result, provenance, legal ports and reference indices passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
