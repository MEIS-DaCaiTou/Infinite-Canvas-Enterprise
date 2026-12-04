const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const classes=new Set(),handlers={};let focusCount=0;
const dialog={open:true,classList:{remove(...names){names.forEach(n=>classes.delete(n));},toggle(name,value){value?classes.add(name):classes.delete(name);}},addEventListener(type,handler){(handlers[type] ||= []).push(handler);},focus(){focusCount++;},setAttribute(){},getBoundingClientRect:()=>({right:1000}),querySelector(){return {style:{},setAttribute(){},getBoundingClientRect:()=>({right:800})};},querySelectorAll(){return []}};
const node={id:'node',images:[],pendingTasks:[]};
const context={document:{createElement:()=>dialog,body:{append(){}}},StudioI18n:{t:key=>key},
    addEventListener(){},innerWidth:1200,innerHeight:900,CanvasLayerDocument:require('../../static/js/canvas-layer-document.js'),CanvasLayerViewport:require('../../static/js/canvas-layer-viewport.js'),
    CanvasLayerSurface:{html:()=>'',toolHtml:()=>''}};
context.window=context;
vm.runInNewContext(fs.readFileSync('static/js/canvas-layer-editor.js','utf8'),context);
const editor=context.CanvasLayerEditor.install({node:()=>node});
const positionBoard=editor.positionBoard,bindDrag=editor.bindDrag,run=editor.run,generate=editor.generate;
editor.session={doc:{layers:[]},node,prompt:'保留商品与文字',outputMode:'fusion',undo:[],redo:[]};
editor.nodeId='node';editor.imageModels=[{provider:'fixture',model:'seedream-v5.5',label:'fixture · seedream-v5.5'}];
editor.bindDrag=editor.positionBoard=editor.paint=()=>{};
const executed=[];editor.run=async action=>executed.push(action);
const click=action=>editor.click({target:{closest:selector=>selector==='[data-action]'?{dataset:{action},closest:()=>null}:null}});
(async()=>{
    editor.render();assert(focusCount>0,"render restores dialog keyboard focus");const header=dialog.innerHTML.split('</header>')[0];
    assert.ok(header.indexOf('board-download-menu')<header.indexOf('data-action="output"'));
    await click('output');assert.equal(editor.popup,'fusion');assert.equal(executed.length,0,'opening the prompt must never submit');
    assert.match(dialog.innerHTML,/data-session-setting="prompt"/);assert.match(dialog.innerHTML,/保留商品与文字/);
    await click('board-download-menu');assert.equal(editor.popup,'board-download');
    assert.doesNotMatch(dialog.innerHTML,/id="layer-fusion-panel"/,'only one header popup at a time');
    const menu=dialog.innerHTML.split('id="layer-board-download"')[1].split('</div>')[0];
    assert.match(menu,/data-action="zip"/);assert.match(menu,/data-action="psd"/);assert.doesNotMatch(menu,/data-action="(?:split|export|download-layer)"/);
    await click('mode-menu');assert.match(dialog.innerHTML,/role="menuitemradio" aria-checked="true" data-action="mode-fusion"/);
    await click('mode-merge');await click('output');assert.deepEqual(executed,['merge'],'merge stays local');
    await click('mode-fusion');await click('output');await click('dismiss-popup');assert.equal(editor.popup,null);
    assert.equal(editor.session.prompt,'保留商品与文字');
    await click('output');await click('fusion');assert.deepEqual(executed,['merge','fusion'],'only the card Generate button invokes fusion');
    editor.popup='fusion';await editor.click({target:{closest:()=>null}});assert.equal(editor.popup,null,'outside clicks dismiss the popup');
    let host;
    editor.smartEdit={open:async(id,selected,presentation)=>{host=presentation;}};
    editor.close=()=>{throw Error('fullscreen smart edit must not close its parent dialog');};
    await click('edit-panel');assert.equal(host.fullscreen,true);assert.equal(host.container(),dialog);
    assert.equal(host.contains({closest:selector=>selector.includes('.layer-list-pane')?{}:null}),true,'sidebar actions are handled by their click, not a parent-replacing pointerdown dismissal');
    const {Session}=require('../../static/js/canvas-layer-session.js'),session=new Session({id:'visible',images:[{url:'/assets/original.png',width:100,height:100}]});
    const image=session.doc.layers[0],text=context.CanvasLayerDocument.addText(session.doc,'标签');session.selected=image.id;editor.session=session;editor.changed=()=>{};
    const row={dataset:{layerId:text.id}},visibility={dataset:{action:'visible'},closest:selector=>selector==='[data-layer-id]'?row:selector==='.layer-list-pane'?{}:null};
    const rowClick=()=>editor.click({target:{closest:selector=>selector==='[data-action]'?visibility:null}});
    await rowClick();assert.equal(text.visible,false);assert.equal(image.visible,true);assert.equal(session.selected,image.id,'hiding another row must not retarget selection');
    session.history(-1);assert.equal(session.doc.layers.find(l=>l.id===text.id).visible,true);session.selected='';
    let cancelled=0;editor.smartEditing=true;editor.smartEdit.close=()=>{cancelled++;editor.smartEditing=false;};
    await rowClick();assert.equal(cancelled,1);assert.equal(session.doc.layers.find(l=>l.id===text.id).visible,false,'the first sidebar click both exits smart edit and toggles the requested row');
    assert.equal(session.doc.layers.find(l=>l.id===image.id).visible,true);
    const previousSession=editor.session,previousQuery=dialog.querySelectorAll;
    const listSession=new Session({id:'list',images:[{url:'/a.png',width:100,height:100}]});const listBottom=listSession.doc.layers[0],listTop=listSession.addImage({url:'/b.png'},40,40);editor.session=listSession;
    let listCaptures=0;const makeRow=(id,top)=>({dataset:{layerId:id},classList:{add(){},remove(){}},setPointerCapture(){listCaptures++;},addEventListener(){},getBoundingClientRect:()=>({left:0,right:200,top,bottom:top+50,height:50})});
    const topRow=makeRow(listTop.id,0),bottomRow=makeRow(listBottom.id,60);
    dialog.querySelectorAll=()=>[topRow,bottomRow];const pointer=(x,y)=>({button:0,clientX:x,clientY:y,pointerId:1,preventDefault(){},stopPropagation(){},target:{closest:selector=>selector==='[data-layer-id]'?bottomRow:null}});
    handlers.pointerdown[0](pointer(80,80));handlers.pointerup[0](pointer(80,80));assert.equal(listCaptures,0,"plain click keeps the pick button as its event target");
    handlers.pointerdown[0](pointer(80,80));handlers.pointermove[0](pointer(80,10));handlers.pointerup[0](pointer(80,10));assert.equal(listSession.doc.layers.at(-1).id,listBottom.id,'pointer drag follows the top-to-bottom list order');
    listSession.selected=listTop.id;const key=key=>({key,target:{closest:()=>null,matches:()=>false},preventDefault(){},stopPropagation(){}});
    handlers.keydown[0](key('Delete'));assert.equal(listSession.doc.layers.length,1);assert.equal(listSession.doc.layers[0].id,listBottom.id);
    handlers.keydown[0]({...key('z'),ctrlKey:true});assert.equal(listSession.doc.layers.length,2,'keyboard undo restores the removed layer');
    editor.session=previousSession;dialog.querySelectorAll=previousQuery;
    session.selected=text.id;let textEdits=0;editor.surface={editText:layer=>{assert.equal(layer.id,text.id);textEdits++;}};
    await click('edit-text');assert.equal(textEdits,1);editor.render();assert.doesNotMatch(dialog.innerHTML,/class="layer-text-edit"/,'fullscreen text entry uses the same surface editor as double-click');
    const querySelector=dialog.querySelector;let floatingMarkup='';
    dialog.querySelector=selector=>selector==='.layer-stage'?{querySelector:()=>({remove(){}}),insertAdjacentHTML:(_position,html)=>floatingMarkup=html}:querySelector();
    editor.selectionChanged();assert.match(floatingMarkup,/data-action="edit-text"/,'selection refresh updates the toolbar without replacing the artboard');dialog.querySelector=querySelector;
    const selected={id:'target',kind:'image',visible:true,x:100,y:300,width:200,height:300,rotation:0};
    editor.session={doc:{width:1000,height:1500,layers:[selected]},selected:'target',tool:'select'};
    const stage={clientWidth:800,clientHeight:700,getBoundingClientRect:()=>({left:300,top:60,right:1100,bottom:760,width:800,height:700}),setPointerCapture(){}},board={style:{},getBoundingClientRect(){
        const factor=Number(this.style.transform?.match(/scale\(([^)]+)\)/)?.[1]||1),left=300+parseFloat(this.style.left||0),top=60+parseFloat(this.style.top||0),width=parseFloat(this.style.width||0)*factor,height=parseFloat(this.style.height||0)*factor;return{left,top,width,height,right:left+width,bottom:top+height};
    }},selection={style:{}};
    dialog.querySelector=selector=>({'.layer-stage':stage,'.layer-artboard':board,'.layer-selection':selection}[selector]||null);
    editor.positionBoard=positionBoard;editor.smartEditing=true;editor.view={x:60,y:20,zoom:.4};const originalView={...editor.view};
    host=editor.smartPresentation();host.focusLayer('node','target',{width:800,height:1200});
    function aligned(){const r=board.getBoundingClientRect(),bounds=host.layerBounds(),scale=r.width/editor.doc.width;
        assert.ok(Math.abs(r.left+selected.x*scale-bounds.left)<1e-8);assert.ok(Math.abs(r.top+selected.y*scale-bounds.top)<1e-8);
        assert.ok(Math.abs(selected.width*scale-bounds.width)<1e-8);assert.ok(Math.abs(selected.height*scale-bounds.height)<1e-8);
    }
    aligned();host.pan(85,-40);host.zoom(700,400,-15);aligned();assert.deepEqual(editor.view,originalView,'source focus, pan and zoom must not change the saved board view');
    let hitLayer=selected,closed=0,layouts=0;
    editor.render=()=>{};
    editor.smartEdit={state:{pan:false},layout(){layouts++;},close(){closed++;host.onEditClose();}};
    context.CanvasLayerSurface.Surface=function(root,session,options){this.point=()=>({x:20,y:30});this.hit=()=>hitLayer;this.layout=()=>{};assert.equal(options.canInteract(),false,'surrounding layers cannot accidentally move during annotation');};
    bindDrag.call(editor);
    const event={button:0,clientX:700,clientY:400,pointerId:1,preventDefault(){},deltaX:30,deltaY:45};
    stage.onwheel(event);aligned();assert.equal(layouts,1);assert.deepEqual(editor.view,originalView);
    editor.smartEdit.state.pan=true;stage.onpointerdown(event);stage.onpointermove({...event,clientX:730,clientY:420});stage.onpointerup();aligned();assert.deepEqual(editor.view,originalView);
    editor.smartEdit.state.pan=false;hitLayer={id:'surrounding-layer'};stage.onpointerdown(event);
    assert.equal(closed,1);assert.equal(editor.selected,'surrounding-layer','an outside click exits and selects the visible surrounding layer in one action');assert.deepEqual(editor.view,originalView);
    assert.equal(editor.smartView,null);assert.equal(editor.smartEditing,false);
    const tools=[{disabled:false},{disabled:false}],history={undo:{},redo:{}};
    dialog.querySelectorAll=()=>tools;
    dialog.querySelector=selector=>selector.includes('undo')?history.undo:history.redo;
    const unchanged={...editor.view};
    host.syncHistory({pendingTaskId:'same-task',submitting:false,undo:[{}],redo:[]});
    assert(classes.has('is-smart-waiting'));assert(tools.every(t=>t.disabled));assert(history.undo.disabled);
    host.syncHistory({pendingTaskId:'',submitting:false,undo:[{}],redo:[]});
    assert(!classes.has('is-smart-waiting'));assert(tools.every(t=>!t.disabled));assert(!history.undo.disabled);
    assert.deepEqual(editor.view,unchanged,'Waiting/failed controls must not reframe the board');
    // Change both the board and form while config/image/upload promises are pending.
    // The one request must still describe exactly the image captured on click.
    const captured=[],draws=[],paintContext={scale(){},save(){},restore(){},translate(){},rotate(){},beginPath(){},moveTo(){},lineTo(){},stroke(){}};
    paintContext.drawImage=(image,...args)=>draws.push({url:image.url,args});
    const bitmap={getContext:()=>paintContext,toDataURL:()=>JSON.stringify({width:bitmap.width,height:bitmap.height,draws})};
    const createElement=context.document.createElement;context.document.createElement=()=>bitmap;
    let configReady,imageReady,uploadReady,loadingStarted,uploadStarted;
    const loading=new Promise(resolve=>loadingStarted=resolve),uploading=new Promise(resolve=>uploadStarted=resolve);
    editor.ensureConfig=()=>new Promise(resolve=>configReady=resolve);
    editor.loadImage=async url=>{if(url==='/original.png'){loadingStarted();await new Promise(resolve=>imageReady=resolve);}return {url,width:1689,height:2484};};
    editor.adapter.upload=async data=>{captured.push(JSON.parse(data));uploadStarted();return new Promise(resolve=>uploadReady=resolve);};
    editor.adapter.separate=async(id,index,params)=>{captured.push({id,index,params});return {id:'output'};};
    const fusionSession={node:{layerSettings:{provider_id:'fixture'}},imageModelKey:'fixture|seedream-v5.5',outputResolution:2048,prompt:'preserve the garment',
        doc:{width:1689,height:2484,layers:[{id:'source',kind:'image',asset:{url:'/original.png'},visible:true,opacity:1,x:0,y:0,width:1689,height:2484,rotation:0}]}};
    const submission=editor.submitImage(fusionSession,'board');
    fusionSession.doc.width=600;fusionSession.prompt='new draft';fusionSession.outputResolution=1024;fusionSession.imageModelKey='other|different';
    configReady([{provider:'fixture',model:'seedream-v5.5'},{provider:'other',model:'different'}]);await loading;
    fusionSession.doc.layers[0].asset.url='/later.png';fusionSession.doc.layers[0].x=200;imageReady();await uploading;
    fusionSession.prompt='another draft';fusionSession.doc.layers=[];uploadReady({url:'/captured.png'});await submission;
    assert.equal(captured[0].width,1689);assert.equal(captured[0].height,2484);assert.equal(captured[0].draws[0].url,'/original.png');
    assert.equal(captured[1].params.size,'1392x2048');assert.equal(captured[1].params.provider_id,'fixture');assert.equal(captured[1].params.model,'seedream-v5.5');
    assert.equal(captured[1].params.prompt,'preserve the garment');assert.equal(captured[1].params._reference.url,'/captured.png');
    editor.ensureConfig=async()=>[{provider:'other',model:'different'}];
    await assert.rejects(editor.submitImage({...fusionSession,imageModelKey:'removed|model'},'board'),/layers.noProvider/);
    assert.equal(captured.length,2,'A removed explicit model must not silently send to another provider');
    context.document.createElement=createElement;

    // A closed editor can reopen a different board while its old composite is
    // still decoding. Old work must neither submit to nor close that new view.
    const D=context.CanvasLayerDocument,paint=D.paint;
    context.CanvasLayerNode={layout(){}};
    context.document.createElement=()=>({toDataURL:()=>'/pixels-from-A'});
    for(const action of ['merge','save']){
        let finish,painted,writes=0,closes=0;
        const a={id:'A',layerDraft:{width:100,height:100,layers:[]}},b={id:'B',layerDraft:{width:200,height:200,layers:[]}};
        const pane=Object.create(Object.getPrototypeOf(editor));
        Object.assign(pane,{nodeId:'A',openVersion:1,session:{doc:a.layerDraft},dialog:{open:true,close(){closes++;}},render(){},loadImage(){},
            adapter:{node:id=>id==='A'?a:b,merge:async()=>{writes++;},commit:async()=>{writes++;}}});
        D.paint=doc=>{painted=doc;return new Promise(resolve=>{finish=resolve;});};
        const old=run.call(pane,action);assert.equal(painted.width,100);
        pane.nodeId='B';pane.session={doc:b.layerDraft};pane.openVersion=2;pane.busy=true;pane.error='current view';
        finish();await old;
        assert.equal(writes,0);assert.equal(closes,0);assert.equal(pane.busy,true);assert.equal(pane.error,'current view');
    }
    let finish,fusionCloses=0;
    const pane=Object.create(Object.getPrototypeOf(editor));
    Object.assign(pane,{nodeId:'A',openVersion:1,session:{},dialog:{close(){fusionCloses++;}},submitImage:()=>new Promise(resolve=>{finish=resolve;})});
    const oldFusion=generate.call(pane);pane.nodeId='B';pane.session={};pane.openVersion=2;finish();await oldFusion;
    assert.equal(fusionCloses,0,'an accepted old fusion cannot close a reopened editor');
    D.paint=paint;context.document.createElement=createElement;
    console.log('Fullscreen output, deferred fusion, waiting controls, stable viewport and preserved prompt passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
