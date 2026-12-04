const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const path=require('node:path'),base=path.resolve(__dirname,'../..');
const read=name=>fs.readFileSync(path.join(base,'static/js',name),'utf8');
const D=require('../../static/js/canvas-layer-document.js');
const {Session}=require('../../static/js/canvas-layer-session.js');
const layout=require('../../static/js/canvas-layer-layout.js');
const source=read('smart-canvas.js');
const asset={url:'/assets/reference.png',width:100,height:80};
const doc=D.fromOutputs([asset]);
Object.assign(doc.layers[0],{x:230,y:-25,width:100,height:80,rotation:90,opacity:.6,flipX:true,crop:{x:.1,y:.2,width:.5,height:.7}});
const plan=D.extractLayer(doc,doc.layers[0].id);
assert.equal(plan.remaining.layers.length,0);assert.equal(doc.layers.length,1);
assert.deepEqual(plan.bounds,{x:240,y:-35,width:80,height:100});
assert.equal(plan.document.layers[0].opacity,.6);assert.equal(plan.document.layers[0].flipX,true);
assert.deepEqual(plan.document.layers[0].crop,doc.layers[0].crop);

// Exercise actual surface handlers: single click works before edit mode, tiny
// pointer jitter is a click; off-board release preserves the layer and its pixels.
const context={CanvasLayerDocument:D,CanvasLayerBitmap:{},CanvasLayerLayout:layout,StudioI18n:{t:k=>k},window:{}};
vm.runInNewContext(read('canvas-layer-surface.js'),context);
const Surface=context.window.CanvasLayerSurface.Surface;
const surfaceLayout=Surface.prototype.layout;
Surface.prototype.paint=function(){};Surface.prototype.layout=function(){};
const root={getBoundingClientRect:()=>({left:0,top:0,width:200,height:160}),addEventListener(){},setPointerCapture(){}};
const session=new Session({images:[asset]}),layer=session.doc.layers[0];
let selected=0,changed=0,dropped=0,modeChanges=0;
const surface=new Surface(root,session,{canEdit:()=>false,canInteract:()=>true,onSelect:()=>selected++,onMode:()=>modeChanges++,onChange:()=>changed++});
surface.hit=()=>layer;
const event=(x,y,extra={})=>({button:0,clientX:x,clientY:y,pointerId:1,target:{closest:()=>null},preventDefault(){this.prevented=true;},stopPropagation(){this.stopped=true;},...extra});
let down=event(30,30);root.onpointerdown(down);assert.equal(selected,1);assert(down.prevented&&down.stopped);
root.onpointermove(event(31,30));root.onpointerup(event(31,30));assert.equal(changed,0);assert.equal(session.undo.length,0);
assert.equal(modeChanges,0,'a selection click must not rebuild the surface between the two clicks of a double-click');
root.onpointerdown(event(30,30));root.onpointermove(event(50,50));root.onpointerup(event(50,50));assert.equal(changed,1);assert.equal(dropped,0);
root.onpointerdown(event(50,50));root.onpointermove(event(250,50));root.onpointerup(event(250,50));assert.equal(dropped,0);assert.equal(changed,2);assert.equal(session.doc.layers.length,1);assert.equal(layer.asset.url,asset.url);assert.equal(session.doc.width,100);assert.equal(layer.x,110);
root.onpointerdown(event(30,30,{ctrlKey:true}));assert.equal(selected,3);

// Auto frames retain their layers at any distance. Only a manually sized inline
// board can extract; moving back inside cancels the pending extraction.
for(const manual of [false,true]){
    const node={x:10,y:20,w:200,h:160,images:[asset,{...asset,url:'/top.png'}]},s=new Session(node);
    if(manual)s.doc.boardSizing={mode:'manual',minWidth:100,minHeight:80};
    const initialDoc=JSON.stringify(s.doc),box={left:0,top:0,width:200,height:160};let received=null,updates=0;
    let pointerDownAfter;const inlineRoot={...root,getBoundingClientRect:()=>({...box}),addEventListener:(_type,fn)=>pointerDownAfter=fn};
    let baseline;
    const inline=new Surface(inlineRoot,s,{autoBounds:true,onChange(){updates++;},onSelection(){},onMode(){},
        onBoardStart(){baseline={x:node.x,y:node.y,w:node.w};},
        onBoardResize(bounds,doc){const scale=baseline.w/doc.width;Object.assign(node,{x:baseline.x+bounds.left*scale,y:baseline.y+bounds.top*scale,w:bounds.width*scale,h:bounds.height*scale});Object.assign(box,{left:node.x-10,top:node.y-20,width:node.w,height:node.h});},
        onDropOutside(layer,before){received={layer,before};}});
    inline.hit=()=>s.doc.layers[1];
    inlineRoot.onpointerdown(event(80,60));inlineRoot.onpointermove(event(210,60));
    assert.equal(inline.gesture.detach,false);inlineRoot.onpointermove(event(225,60));
    assert.equal(inline.gesture.detach,manual);
    if(manual)assert.equal(node.w,200,'the manual frame stops following a layer being extracted');
    else assert(node.w>200,'the automatic frame follows a far-away layer instead of extracting it');
    inlineRoot.onpointermove(event(200,60));inlineRoot.onpointerup(event(200,60));
    assert.equal(received,null);assert.equal(updates,1);
    s.history(-1);Object.assign(box,{left:0,top:0,width:200,height:160});
    inlineRoot.onpointerdown(event(80,60));inlineRoot.onpointermove(event(225,60));inlineRoot.onpointerup(event(225,60));
    if(manual){
        assert(received);assert.equal(JSON.stringify(received.before.doc),initialDoc);assert.equal(received.before.layout.x,10);assert.equal(received.layer.asset.url,'/top.png');
        assert.equal(updates,1,'extraction and a normal layer save must not both run');
    }else{assert.equal(received,null);assert.equal(updates,2);assert.equal(s.doc.layers.length,2);}
    s.history(-1);Object.assign(box,{left:0,top:0,width:200,height:160});received=null;
    inlineRoot.onpointerdown(event(80,60));inlineRoot.onpointermove(event(-40,60));inlineRoot.onpointercancel();
    assert.equal(received,null);assert.equal(JSON.stringify(s.doc),initialDoc);assert.equal(node.x,10);
    if(!manual){
        Object.assign(box,{left:0,top:0,width:200,height:160});
        const boardDown=event(200,160,{target:{closest:selector=>selector==='[data-board-edge]'?{dataset:{boardEdge:'se'}}:null}});
        inlineRoot.onpointerdown(boardDown);pointerDownAfter(boardDown);inlineRoot.onpointermove(event(240,180));inlineRoot.onpointerup(event(240,180));
        assert.equal(s.doc.boardSizing.mode,'manual');assert.equal(s.doc.width,120);assert.equal(s.doc.height,90);
        assert.equal(new Session({...node,layerDraft:D.clone(s.doc)}).doc.boardSizing.mode,'manual','reopening keeps the manually defined frame');
        s.history(-1);assert.notEqual(s.doc.boardSizing?.mode,'manual','undo restores automatic sizing and its original frame');
    }
}

// Inline automatic frame: repeated pointer moves use the original screen scale,
// keep the untouched layer in the same world position, and undo the node frame too.
{
    const node={x:10,y:20,w:200,h:160,images:[asset,{...asset,url:'/top.png'}]},s=new Session(node);
    const box={left:0,top:0,width:200,height:160};let initial;
    const autoRoot={...root,getBoundingClientRect:()=>({...box})};
    const auto=new Surface(autoRoot,s,{autoBounds:true,onChange(){},onSelection(){},onMode(){},
        onBoardStart(){initial={x:node.x,y:node.y,w:node.w};},onBoardResize(bounds,doc){
            const scale=initial.w/doc.width;node.x=initial.x+bounds.left*scale;node.y=initial.y+bounds.top*scale;node.w=bounds.width*scale;node.h=bounds.height*scale;
            Object.assign(box,{left:bounds.left*scale,top:bounds.top*scale,width:node.w,height:node.h});
        }});
    auto.hit=()=>s.doc.layers[1];autoRoot.onpointerdown(event(80,60));autoRoot.onpointermove(event(20,60));
    assert.equal(node.x,-50);assert.equal(node.w,260);assert.equal(s.doc.layers[0].x,30);
    autoRoot.onpointermove(event(-20,60));assert.equal(node.x,-90);assert.equal(node.w,300,'no growth feedback from the new frame');
    assert.equal(node.x+s.doc.layers[0].x*2,10,'untouched image does not jump');
    autoRoot.onpointerup(event(-20,60));assert.equal(s.undo.length,1);s.history(-1);assert.equal(node.x,10);assert.equal(node.w,200);assert.equal(s.doc.width,100);
    s.history(1);assert.equal(node.x,-90);assert.equal(s.doc.width,150);
    const reopened=new Session({...node,layerDraft:JSON.parse(JSON.stringify(s.doc))});assert.equal(reopened.doc.width,150);assert.equal(reopened.doc.layers[0].x,50);
    const legacyNode={x:10,y:20,images:[asset]},legacy=new Session(legacyNode);legacy.remember();legacyNode.w=442;legacyNode.h=354;legacy.doc.width=130;legacy.history(-1);
    assert.equal(legacyNode.w,undefined,'undo restores absent geometry fields on old imported nodes');assert.equal(legacyNode.h,undefined);
    const match=/geometry:\(id,doc\)=>\{([^\n]+)\}/.exec(source);assert(match);
    const geometryContext={nodes:[{id:'board',layerDocument:{width:100,height:80}}],CanvasLayerDocument:D,scheduleConnectionLayerRefresh(){geometryContext.refreshed=true;}};
    vm.runInNewContext('geometry=(id,doc)=>{'+match[1]+'}',geometryContext);geometryContext.geometry('board',{width:130,height:80});
    assert.equal(geometryContext.nodes[0].layerDraft.width,130);assert.equal(geometryContext.refreshed,true,'live connections use the expanded document before pointer release');
    Object.assign(box,{left:-100,top:0,width:300,height:160});
    autoRoot.onpointerdown(event(20,60));autoRoot.onpointermove(event(-60,20));autoRoot.onpointercancel();assert.equal(node.x,-90);assert.equal(s.doc.width,150);
}

// While typing, the transparent input is the only text renderer. Blurring to a
// toolbar commits the document without removing that toolbar before its click.
const textSession=new Session({images:[asset]}),textLayer=D.addText(textSession.doc,'原文');textSession.selected=textLayer.id;
const elements=new Map(textSession.doc.layers.map(l=>[l.id,{style:{},parentElement:{style:{},classList:{toggle(){}}}}])),selection={style:{}},crop={hidden:true},mask={hidden:true};
const textRoot={classList:{toggle(){}},clientWidth:200,style:{setProperty(){}},getBoundingClientRect:()=>({width:200}),querySelector:key=>key==='.layer-selection'?selection:key==='.layer-crop-frame'?crop:mask,querySelectorAll:()=>[]};
const textSurface=Object.create(Surface.prototype);Object.assign(textSurface,{root:textRoot,s:textSession,o:{},elements,editingText:textLayer.id});
surfaceLayout.call(textSurface);assert.equal(elements.get(textLayer.id).style.visibility,'hidden');assert.equal(elements.get(textSession.doc.layers[0].id).style.visibility,'');assert.equal(selection.hidden,true);
textSurface.editingText='';surfaceLayout.call(textSurface);assert.equal(elements.get(textLayer.id).style.visibility,'');
context.CanvasLayerAnnotations={TextInput:class {commit(){} open(_root,_value,callbacks){this.callbacks=callbacks;}}};
let textChanges=0,textDrafts=0;textSurface.o={onChange:()=>textChanges++,onDraft:()=>textDrafts++};textSurface.editText(textLayer);
textSurface.textInput.callbacks.change('新文字',{width:.3,height:.2});textSurface.textInput.callbacks.commit('新文字',{width:.3,height:.2},'blur');
assert.equal(textChanges,0);assert(textDrafts>0);assert.equal(textLayer.text,'新文字');assert.equal(textSurface.editingText,'');
textSurface.editText(textLayer);textSurface.textInput.callbacks.commit('确认文字',{width:.4,height:.2},'confirm');assert.equal(textChanges,1);
textSession.history(-1);assert.equal(textSession.doc.layers.find(l=>l.id===textLayer.id).text,'新文字','toolbar and double-click text editing share one undo boundary');

// The canvas adapter creates an ordinary, independent image with a single
// undo boundary; no layer-parent/task/source reference is copied to it.
const owner={id:'board',x:10,y:20,w:340,layerDocument:doc},nodes=[owner];let undo=0;
const detachCode=source.slice(source.indexOf('    detach:(node,plan,asset'),source.indexOf('    flush:async id=>'));
const detachedContext={CanvasLayerDocument:D,nodes,tr:k=>k,snapshotForUndo:()=>({nodes:D.clone(nodes)}),pushUndo:()=>undo++,createNode:(x,y,images)=>{const n={id:'independent',x,y,images};nodes.push(n);return n;},scheduleSave(){},selectedIds:[],selectedImage:{}};
vm.runInNewContext('const adapter={'+detachCode+'};adapter.detach(nodes[0],plan,asset);',Object.assign(detachedContext,{plan,asset}));
const separate=nodes[1];assert.equal(undo,1);assert.equal(owner.layerDraft.layers.length,0);assert.equal(owner.layerDocument.layers.length,1);
for(const key of ['layerParentNodeId','sourceNodeId','sourceTaskId','layerTaskId'])assert.equal(separate[key],undefined);
separate.x+=500;assert.equal(owner.x,10);

// New boards reserve their final geometry and reuse existing free placement.
const placement={nodes:[{id:'input',x:0,y:0,w:260,h:390}],CanvasLayerDocument:D,CanvasLayerLayout:layout,tr:k=>k,render(){},scheduleSave(){},
    nodeRect:n=>({x:n.x,y:n.y,width:n.w,height:n.h}),createImageNodeAt(p,images){const n={id:String(this.nodes?.length||Math.random()),x:p.x,y:p.y,images};placement.nodes.push(n);return n;}};
vm.runInNewContext(source.slice(source.indexOf('function createSmartLayerBoard('),source.indexOf('async function openSmartLayerBoard('))+'\nfirst=createSmartLayerBoard({x:500,y:0},asset,{x:0,y:0,width:260,height:390});second=createSmartLayerBoard({x:500,y:0},asset,{x:0,y:0,width:260,height:390});',Object.assign(placement,{asset}));
assert.equal(placement.first.x,420);assert(placement.second.y>=placement.first.y+placement.first.h+100);

// Run the real clipboard functions, including multi-select and internal links.
const copiedDoc=D.fromOutputs([asset]);copiedDoc.layers[0].sourceNodeId='input';
const original={id:'board',type:'smart-image',x:20,y:30,layerDocument:copiedDoc,layerParentNodeId:'input',sourceTaskId:'old',layerTaskId:'old'};
let serial=0;
const clipboard={nodes:[original,{id:'input',x:0,y:0}],canvas:{connections:[{from:'input',to:'board'}]},selectedIds:['board'],selectedId:'',selectedImage:{},
    document:{activeElement:{}},isEditableTarget:()=>false,selectedNodeIds:()=>clipboard.selectedIds,uid:()=> 'copy-'+(++serial),
    clearSmartNodeTransientRunState(){},toast(){},pushUndo(){},render(){},scheduleSave(){},lastMouseWorld:{x:500,y:500},Date};
const clipCode=source.slice(source.indexOf('function cloneSmartNode('),source.indexOf('// 跨页"素材库'));
vm.runInNewContext(clipCode+'\ncopySelectedNodes();pasteNodes();',clipboard);
const copy=clipboard.nodes.at(-1);assert.equal(copy.layerParentNodeId,undefined);assert.equal(copy.sourceTaskId,undefined);assert.equal(copy.layerTaskId,undefined);
assert.equal(copy.layerDocument.layers[0].sourceNodeId,undefined);
copy.layerDocument.layers[0].x=999;assert.equal(original.layerDocument.layers[0].x,0);
clipboard.selectedIds=['input','board'];vm.runInNewContext('copySelectedNodes();pasteNodes();',clipboard);
const [inputCopy,boardCopy]=clipboard.nodes.slice(-2);
assert.equal(boardCopy.layerParentNodeId,inputCopy.id);assert.equal(boardCopy.layerDocument.layers[0].sourceNodeId,inputCopy.id);
assert.equal(clipboard.canvas.connections.at(-1).from,inputCopy.id);
// The existing marquee path must include layer boards, not just image outputs.
const marquee={selectionState:{startWorld:{x:0,y:0}},screenToWorld:()=>({x:200,y:200}),
    nodes:[{id:'board',layerDocument:doc,x:10,y:10},{id:'image',x:110,y:10},{id:'outside',x:300,y:10}],
    nodeRect:n=>({...n,width:50,height:50}),selectionBox:{style:{}},render(){},setTimeout(){}};
vm.runInNewContext(source.slice(source.indexOf('function finishSelection('),source.indexOf('function groupSelectedNodes('))+'\nfinishSelection({});',marquee);
assert.deepEqual(Array.from(marquee.selectedIds),['board','image']);
// Repeated moves must never replace the source with a scaled canvas export.
const originalPixels={url:'/assets/high-resolution.png',width:4096,height:3072,z_index:0};
let sharp=D.fromOutputs([originalPixels]);Object.assign(sharp.layers[0],{x:10.25,y:20.75,width:100,height:75});
for(let cycle=0;cycle<20;cycle++){
    const output=D.extractLayer(sharp,sharp.layers[0].id);
    assert.deepEqual(output.directAsset,originalPixels);assert.equal(output.bounds.width,100);
    const restored=D.placeLayer(output.document,{x:10.25,y:20.75,width:100,height:75});
    sharp={...sharp,layers:[restored]};assert.deepEqual(restored.asset,originalPixels);
}
let styled=D.clone(doc);
for(let cycle=0;cycle<20;cycle++){
    const output=D.extractLayer(styled,styled.layers[0].id),restored=D.placeLayer(output.document,output.bounds);
    assert.equal(output.directAsset,null);assert.equal(restored.asset.url,doc.layers[0].asset.url);
    assert.deepEqual(restored.crop,doc.layers[0].crop);assert.equal(restored.rotation,90);assert.equal(restored.opacity,.6);assert.equal(restored.flipX,true);
    styled={...styled,layers:[restored]};
}
// A canvas drag is a move, not an asset import: repeated in/out cycles conserve
// the number of image entities and undo restores both sides of each transfer.
const moving={CanvasLayerDocument:D,nodes:[{id:'target',x:0,y:0,w:340,layerDocument:D.fromOutputs([asset])},{id:'loose',x:500,y:500,images:[asset]}],
    canvas:{connections:[{from:'loose',to:'target'}]},selectedIds:[],selectedId:'loose',selectedImage:{},
    isSmartGroupNode:()=>false,undoStack:[],undoSuppressed:false,UNDO_LIMIT:40,render(){},scheduleSave(){},toast(){},tr:k=>k};
moving.createNode=(x,y,images)=>{const n={id:'loose-'+(++serial),x,y,images};moving.nodes.push(n);return n;};
const undoCode=source.slice(source.indexOf('function snapshotForUndo('),source.indexOf('let comfyWorkflowCache'));
const moveCode=source.slice(source.indexOf('    moveInto:(node,sourceId,doc)=>{'),source.indexOf('    detach:(node,plan,asset'));
vm.runInNewContext(undoCode+'\nconst adapter={'+moveCode+detachCode+'};',moving);
for(let cycle=0;cycle<5;cycle++){
    const target=moving.nodes[0],loose=moving.nodes[1],s=new Session(target);
    s.addImage(loose.images[0],100,80);moving.next=s.doc;moving.oldId=loose.id;
    vm.runInNewContext('adapter.moveInto(nodes[0],oldId,next);',moving);
    assert.equal(moving.nodes.length,1);assert.equal(moving.nodes[0].layerDraft.layers.length,2);
    assert.equal(moving.canvas.connections.some(c=>c.from===moving.oldId||c.to===moving.oldId),false);
    moving.plan=D.extractLayer(moving.next,moving.next.layers.at(-1).id);moving.asset=asset;
    vm.runInNewContext('adapter.detach(nodes[0],plan,asset);',moving);
    assert.equal(moving.nodes.length,2);assert.equal(moving.nodes[0].layerDraft.layers.length,1);
    assert.equal(moving.nodes.filter(n=>n.images).length,1);
}
vm.runInNewContext('performUndo();',moving);
assert.equal(moving.nodes.length,1);assert.equal(moving.nodes[0].layerDraft.layers.length,2);
vm.runInNewContext('performUndo();',moving);
assert.equal(moving.nodes.length,2);assert.equal(moving.nodes[0].layerDraft.layers.length,1);
console.log('Layer gestures, outside extraction, independent node, collision placement and multi-node clipboard passed');
console.log('Five move-in/out cycles conserve images; canvas undo restores both sides without copies');

// Automatic previews already wrote their draft to the node. Canvas undo must
// recover the pointer-down board, not that intermediate off-board position.
moving.before=new Session(moving.nodes[0]).snapshot();const originalBefore=JSON.stringify(moving.before.doc);
moving.nodes[0].layerDraft=D.clone(moving.before.doc);moving.nodes[0].layerDraft.layers[0].x+=600;moving.nodes[0].x-=80;
moving.plan=D.extractLayer(moving.nodes[0].layerDraft,moving.nodes[0].layerDraft.layers[0].id);
vm.runInNewContext('adapter.detach(nodes[0],plan,asset,{x:10,y:20,width:340},before);performUndo();',moving);
assert.equal(JSON.stringify(moving.nodes[0].layerDraft),originalBefore);assert.equal(moving.nodes[0].x,moving.before.layout.x);

// Hover and release share exactly the same eligible target and do not consume
// a multi-selection, generated placeholder, video or a board editing a task.
const drop={nodes:[{id:'target',x:0,y:0,w:340,h:400,layerDraft:doc}],dragState:{group:[{id:'loose'}]},
    CanvasAssetShelf:{mediaKind:i=>i.kind||'image'},CanvasLayerNode:{canReceive:id=>id==='target'},nodeRect:n=>({x:n.x,y:n.y,width:n.w,height:n.h})};
vm.runInNewContext(source.slice(source.indexOf('function layerDropTargetFor('),source.indexOf('function canAutoConnectDraggedNode(')),drop);
const loose={id:'loose',images:[asset]};assert.equal(drop.layerDropTargetFor(loose,{x:30,y:40}).id,'target');
assert.equal(drop.layerDropTargetFor(loose,{x:500,y:40}),null);
assert.equal(drop.layerDropTargetFor({...loose,pending:1},{x:30,y:40}),null);
assert.equal(drop.layerDropTargetFor({...loose,images:[{kind:'video'}]},{x:30,y:40}),null);
drop.dragState.group.push({id:'another'});assert.equal(drop.layerDropTargetFor(loose,{x:30,y:40}),null);
(async()=>{
    const nodeJs=read('canvas-layer-node.js'),method=nodeJs.slice(nodeJs.indexOf('        async moveAsset('),nodeJs.indexOf('        async output('));
    const target={id:'target',x:10,y:20,w:340,layerDocument:D.fromOutputs([asset])};
    let movedDoc;
    const transfer={D,CanvasLayerLayout:layout,CanvasLayerSession:{Session},editor:{loadImage:async()=>({width:100,height:80})},
        adapter:{node:()=>null,moveInto:(node,id,doc)=>{movedDoc=doc;},render(){}},boards:new Map(),clearTimeout(){},setTimeout(){},t:k=>k};
    vm.runInNewContext('board={'+method+'};',transfer);Object.assign(transfer.board,{node:target,s:new Session(target),geometry:()=>({x:10,y:20,width:340})});
    let connected=true;
    transfer.board.geometry=()=>{assert(connected,'geometry must be captured before an async canvas render');return {x:10,y:20,width:340};};
    transfer.editor.loadImage=async()=>{connected=false;return {width:100,height:80};};
    await transfer.board.moveAsset(asset,'loose',{x:78,y:54,width:68,height:34});
    const layer=movedDoc.layers.at(-1);assert.deepEqual([layer.x,layer.y,layer.width,layer.height],[20,10,20,10]);
    assert.equal(layer.sourceNodeId,undefined);assert.equal(target.layerDocument.layers.length,1);
    const before=JSON.stringify(transfer.board.s.doc);movedDoc=null;connected=true;
    transfer.editor.loadImage=async()=>{throw new Error('decode failed');};
    await assert.rejects(transfer.board.moveAsset(asset,'loose',{}),/decode failed/);
    assert.equal(movedDoc,null);assert.equal(JSON.stringify(transfer.board.s.doc),before);assert.equal(transfer.board.s.busy,false);
    const preview={url:'/assets/transformed-preview.png',width:200,height:100};
    transfer.adapter.node=()=>({layerElement:{previewUrl:preview.url,document:plan.document}});
    transfer.editor.loadImage=async()=>({width:200,height:100});
    await transfer.board.moveAsset(preview,'loose',{x:350,y:190,width:80,height:100});
    const recovered=movedDoc.layers.at(-1);
    assert.equal(recovered.asset.url,doc.layers[0].asset.url);assert.equal(recovered.rotation,90);
    assert.deepEqual(recovered.crop,doc.layers[0].crop);assert.equal(recovered.opacity,.6);assert.equal(recovered.flipX,true);
    assert.notEqual(recovered.id,doc.layers[0].id);
    await transfer.board.moveAsset({url:'/assets/new-edit.png'},'loose',{x:350,y:190,width:80,height:100});
    assert.equal(movedDoc.layers.at(-1).asset.url,'/assets/new-edit.png','newly edited content must not restore stale pixels');
    const detachMethod=nodeJs.slice(nodeJs.indexOf('        async detach('),nodeJs.indexOf('        popupHtml('));
    let sourceFile;
    const direct={D,boards:new Map(),document:{createElement(){throw new Error('A plain move must not rasterize');}},
        adapter:{upload(){throw new Error('A plain move must not upload a replacement');},detach:(node,plan,asset)=>{sourceFile=asset;},render(){}},clearTimeout(){},setTimeout(){}};
    vm.runInNewContext('board={'+detachMethod+'};',direct);
    Object.assign(direct.board,{s:new Session({layerDocument:sharp}),node:{id:'one'},controls(){},geometry:()=>({x:0,y:0,width:340})});
    await direct.board.detach(direct.board.s.doc.layers[0]);assert.deepEqual(sourceFile,originalPixels);

    // Styled extraction waits for a local preview upload. A pending transfer
    // cannot edit its source, and a replaced canvas node never receives old data.
    let release,uploads=0,writes=0,current;
    const pending={D:{...D,paint:async()=>{}},boards:new Map(),document:{createElement:()=>({width:80,height:100,toDataURL:()=>'/preview'})},
        editor:{loadImage:()=>new Promise(resolve=>{release=resolve;})},clearTimeout(){},setTimeout(){},t:k=>k,
        adapter:{node:()=>current,upload:async()=>{uploads++;return {url:'/preview'};},detach(node){if(node!==current)throw new Error('replaced');writes++;},render(){}}};
    vm.runInNewContext('board={'+detachMethod+','+nodeJs.slice(nodeJs.indexOf('        async action('),nodeJs.indexOf('        bind(){'))+'};',pending);
    current={id:'pending',layerDocument:doc};Object.assign(pending.board,{node:current,s:new Session(current),controls(){},message(){},syncGeometry(){throw new Error('old node must never write through its id');},geometry:()=>({x:0,y:0,width:340})});
    const task=pending.board.detach(pending.board.s.doc.layers[0]);assert.equal(pending.board.s.busy,true);
    pending.board.s.remember();const pendingBefore=JSON.stringify(pending.board.s.doc);
    await pending.board.action('undo');assert.equal(JSON.stringify(pending.board.s.doc),pendingBefore);assert.equal(pending.board.s.undo.length,1);
    current={id:'pending',layerDraft:{layers:[{asset:{url:'/replacement-user-edit.png'}}]}};
    release({width:100,height:80});await assert.rejects(task,/replaced/);
    assert.equal(current.layerDraft.layers[0].asset.url,'/replacement-user-edit.png');assert.equal(writes,0);assert.equal(uploads,1);

    // Rendering a saved composite can outlive Undo or a newer local draft.
    // Neither may receive the obsolete board's painted pixels.
    const commitMethod=nodeJs.slice(nodeJs.indexOf('        async commit('),nodeJs.indexOf('        geometry('));
    let finishPaint,commits=0,active;
    const saving={D:{...D,paint:()=>new Promise(resolve=>{finishPaint=resolve;})},
        document:{createElement:()=>({toDataURL:()=>'/saved-preview'})},editor:{loadImage(){}},
        adapter:{node:()=>active,commit:async()=>{commits++;}}};
    vm.runInNewContext('board={'+commitMethod+'};',saving);
    const savedOwner={id:'autosave',layerDraft:D.clone(doc)};
    active=savedOwner;Object.assign(saving.board,{node:savedOwner,s:{doc:savedOwner.layerDraft}});
    const obsolete=saving.board.commit();active={id:'autosave',layerDraft:D.clone(doc)};
    finishPaint();await obsolete;assert.equal(commits,0,'Undo replacement rejects old composite before upload');
    active=savedOwner;const superseded=saving.board.commit();savedOwner.layerDraft=D.clone(doc);
    finishPaint();await superseded;assert.equal(commits,0,'a newer draft rejects old composite before upload');
    saving.board.s.doc=savedOwner.layerDraft;const latest=saving.board.commit();finishPaint();await latest;
    assert.equal(commits,1,'the current board and draft still save once');
    console.log('Move preserves drop geometry and decode failure changes neither side');
    console.log('Twenty plain/styled round trips preserve original pixels and effects; plain move never rasterizes');
})().catch(error=>{console.error(error);process.exitCode=1;});

// The same surface keeps only the actively dragged slot unclipped. Releasing or
// cancelling restores clipping while the full selection stays at real bounds.
const boardSession=new Session({images:[asset]});const second=boardSession.addImage({url:'/sticker.png'},30,20);boardSession.selected=second.id;
second.x=-15;const toggles=new Map(),slots=new Map(boardSession.doc.layers.map(l=>[l.id,{style:{},classList:{toggle:(key,value)=>toggles.set(l.id+key,value)}}]));
const canvases=new Map(boardSession.doc.layers.map(l=>[l.id,{style:{},parentElement:slots.get(l.id)}]));
const frame={style:{}},outline={style:{}},shellClasses=new Map(),surfaceRoot={...textRoot,classList:{toggle:(k,v)=>shellClasses.set(k,v)},querySelector:key=>key==='.layer-selection'?outline:key==='.layer-board-outline'?frame:key==='.layer-crop-frame'?crop:mask};
const clipping=Object.create(Surface.prototype);Object.assign(clipping,{root:surfaceRoot,s:boardSession,o:{},elements:canvases});
surfaceLayout.call(clipping);assert.equal(outline.style.left,'-30px');assert.equal(outline.style.width,'60px');assert.equal(toggles.get(second.id+'is-dragging'),false);
clipping.gesture={kind:'move',layer:second,moved:true};surfaceLayout.call(clipping);assert.equal(toggles.get(second.id+'is-dragging'),true);assert.equal(toggles.get(boardSession.doc.layers[0].id+'is-dragging'),false);assert.equal(shellClasses.get('is-transforming'),true);
clipping.gesture=null;surfaceLayout.call(clipping);assert.equal(toggles.get(second.id+'is-dragging'),false);assert.equal(outline.style.left,'-30px');
assert.equal(clipping.hit({x:-5,y:5}),undefined,'clipped-off pixels do not intercept canvas clicks');
session.history(-1);const redoCount=session.redo.length;
root.onpointerdown(event(30,30));root.onpointerup(event(30,30));assert.equal(session.redo.length,redoCount,'selection must not destroy redo');
root.onpointerdown(event(30,30));root.onpointermove(event(60,60));assert.equal(surface.gesture.moved,true);root.onpointercancel();assert.equal(surface.gesture,null);assert.equal(session.doc.layers[0].x,10,'cancel restores the previous layer position');

let canvasHotkey;const keyStart=source.indexOf("window.addEventListener('keydown', e => {");
vm.runInNewContext(source.slice(keyStart,source.indexOf('\n});',keyStart)+4),{window:{addEventListener:(_type,fn)=>canvasHotkey=fn},canvasLayerEditor:{dialog:{open:true}}});
assert.doesNotThrow(()=>canvasHotkey({key:'Delete'}),'fullscreen editing never falls through to deleting the whole canvas node');
vm.runInNewContext(source.slice(keyStart,source.indexOf('\n});',keyStart)+4),{window:{addEventListener:(_type,fn)=>canvasHotkey=fn},canvasLayerEditor:{dialog:{open:false}},smartLogModal:{classList:{contains:()=>true}}});
assert.doesNotThrow(()=>canvasHotkey({key:'Delete'}),'log viewing cannot delete or undo background canvas nodes');
let layerHotkey,blocked=true,targetReads=0;
const modalContext={CanvasLayerDocument:D,StudioI18n:{t:k=>k},document:{addEventListener:(_type,fn)=>layerHotkey=fn},window:{}};
vm.runInNewContext(read('canvas-layer-node.js'),modalContext);
modalContext.window.CanvasLayerNode.install({interactionBlocked:()=>blocked},{dialog:{open:false},smartEdit:{state:null}});
const logKey={key:'Delete',target:{closest:()=>{targetReads++;return true;}}};
layerHotkey(logKey);assert.equal(targetReads,0,'suspended inline controls do not process background shortcuts');
blocked=false;layerHotkey(logKey);assert.equal(targetReads,1,'closing the log restores normal inline key routing');

// Pending local export disables keyboard editing too; otherwise Ctrl+Z can look
// successful before the old export removes the just-restored layer.
const busyKeySource=read('canvas-layer-node.js'),busyKeyStart=busyKeySource.indexOf("    document.addEventListener('keydown',event=>{");
let busyKey,messages=0;const busyBoard={node:{id:'one'},s:{busy:true},message(){messages++;}};
vm.runInNewContext(busyKeySource.slice(busyKeyStart,busyKeySource.indexOf('    window.CanvasLayerNode=')),{
    document:{addEventListener:(_type,fn)=>busyKey=fn},editor:{dialog:{open:false},smartEdit:{}},adapter:{isSingleSelected:()=>true},boards:new Map([['one',busyBoard]]),t:k=>k});
for(const [key,ctrlKey] of [['z',true],['Delete',false],['Escape',false]]){
    const e={key,ctrlKey,target:{closest:()=>false},preventDefault(){this.prevented=true;},stopImmediatePropagation(){this.stopped=true;}};
    busyKey(e);assert.equal(e.prevented,true);assert.equal(e.stopped,true);
}
assert.equal(messages,3);
