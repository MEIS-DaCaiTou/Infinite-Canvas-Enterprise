/* Exercise the production marketing adapter, shared pending task and finalizer. */
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('static/js/smart-canvas.js','utf8');
const extract=(start,end)=>{const a=source.indexOf(start),b=source.indexOf(end,a);assert(a>=0&&b>a);return source.slice(a,b);};
const input={id:'source',x:20,y:50,w:340,h:500,images:[{url:'/assets/original.webp',width:790,height:1162}]},calls=[];
const context={console,structuredClone,Map,Promise,canvas:{id:'canvas'},nodes:[input],viewport:{x:10,y:20,scale:1},
    nodeRect:n=>({x:n.x,y:n.y,width:n.w,height:n.h}),
    CanvasLayerLayout:{resultRect:()=>({x:500,y:50,width:340,height:500}),frame:()=>assert.fail('Submitting layer split must not reframe'),freeRect:()=>assert.fail('Result must retain its reserved position')},
    uid:()=> 'result',inheritNodeMetaFromImage(){},
    addConnection(){},pushUndo(){},tr:k=>k,nowMs:()=>1000,render(){},scheduleSave(){},toast(){},
    CallSourceHint:{preview:async()=>({state:'legacy'})},apiProviderById:()=>({id:'ark',name:'Ark',has_key:false}),
    taskCanvasSource:async()=>({canvas_id:'canvas'}),
    CanvasTaskQuery:{imageRequest:payload=>({taskId:'image-task',payload}),submitImage:async request=>{calls.push(request);return {status:'queued'};},runTiming:()=>null},
    resumeSmartPendingNode:async node=>{context.pendingNode=node;},
    smartPendingTasks:node=>node.pendingTasks||[],pendingSmartGenerationLog:()=>({}),
    appendSmartPendingResults:(node,images)=>{node.images.push(...images);return true;},
    mediaNodeDefaultScale:()=>1,CanvasLayerDocument:{fromOutputs:()=>({width:790,height:1162,layers:[]})}};
vm.createContext(context);
vm.runInContext(extract('function createNode(','\nfunction createPromptNode'),context);
vm.runInContext(extract('function parseSizeValue(','\nfunction parseRatioValue'),context);
const firstRender=[];
context.render=()=>{const node=context.nodes.find(n=>n.id==='result');if(node&&firstRender.length===0)firstRender.push(JSON.parse(JSON.stringify(node)));};
vm.runInContext(extract('function createLayerResultNode(','\nlet layerFocusAnimation'),context);
vm.runInContext('separate='+extract('    separate:async(id,index,parameters)=>{','\n    query:async').trim().replace(/^separate:/,'').replace(/,$/,''),context);
vm.runInContext(extract('function finalizeSmartPendingTask(','\nasync function resumeSmartPendingNode'),context);
vm.runInContext(extract('function imageLayout(','\nfunction smartLoopCount'),context);
(async()=>{
    const settings={provider_id:'ark',model:'native55',size:'2K',layer_options:{}};
    await assert.rejects(context.separate('source',0,settings),/layers.providerKeyMissing/);
    assert.equal(context.nodes.length,1);assert.equal(calls.length,0,'Missing key must not create or submit an output');
    context.CallSourceHint.preview=async()=>({state:'not_authorized'});
    await assert.rejects(context.separate('source',0,settings),/layers.notAuthorized/);
    assert.equal(context.nodes.length,1);assert.equal(calls.length,0,'Denied access must not create an output');
    context.CallSourceHint.preview=async()=>({state:'available'});
    const before={...context.viewport},target=await context.separate('source',0,settings);
    await Promise.resolve();
    assert.equal(target.images.length,0,'Waiting output must not show the source as a generated image');
    assert.equal(target.pendingTasks[0].imageIndex,0);assert.equal(target.runStartedAt,1000);
    const pendingLayout=context.imageLayout([],1,target);
    assert.equal(pendingLayout.width,340);assert.equal(pendingLayout.height,500,'Pending layout must reserve the final portrait frame');
    assert.equal(target.runInputRefs[0].url,input.images[0].url);assert.deepEqual(context.viewport,before);
    assert.equal(firstRender[0].runSettings.provider_id,'ark');assert.equal(firstRender[0].runSettings.model,'native55');
    assert.equal(firstRender[0].sourceNodeId,'source');assert.equal(firstRender[0].runInputRefs[0].url,input.images[0].url,'Composer must see the actual source and model on its first render');
    assert.equal(calls.length,1);assert.equal(context.pendingNode,target);
    const position={x:target.x,y:target.y};
    context.finalizeSmartPendingTask(target,'image-task',[{url:'/assets/output/layer.png'}],'image',{recordLog:false});
    assert.deepEqual({x:target.x,y:target.y},position,'Returned layers must not jump to a second free slot');
    assert(target.layerDocument);assert.equal(target.pending,0);assert.equal(target.images[0].url,input.images[0].url);
    context.uid=()=> 'fusion-result';
    const fusion=context.createLayerResultNode(input,{width:1392,height:2048},[],{provider_id:'fixture',model:'seedream-v5.5',size:'1392x2048'},{select:false});
    assert.equal(fusion.runSettings.resolution,'custom');assert.equal(fusion.runSettings.customSize,'1392x2048');
    assert.equal(fusion.runSettings.customWidth,1392);assert.equal(fusion.runSettings.customHeight,2048,'Fusion must not inherit the unrelated 1:1/4K composer default');
    console.log('Marketing source preflight, shared pending output, stable viewport and result position passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
