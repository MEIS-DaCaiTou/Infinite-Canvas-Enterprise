const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const D=require('../../static/js/canvas-layer-document.js'),{Session}=require('../../static/js/canvas-layer-session.js');
const handlers={};
class Element{
    constructor(){this.children=[];this.dataset={};this.style={};this.attributes={};this.offsetWidth=240;this.offsetHeight=150;this.clientWidth=200;
        const names=new Set();this.classList={toggle:(name,value)=>value?names.add(name):names.delete(name),contains:name=>names.has(name)};}
    setAttribute(key,value){this.attributes[key]=value;}
    append(child){this.children.push(child);child.parent=this;}
    remove(){if(this.parent)this.parent.children=this.parent.children.filter(child=>child!==this);}
    contains(target){return target===this||this.children.some(child=>child.contains?.(target));}
    getBoundingClientRect(){return{left:100,top:80,right:300,bottom:240,width:200,height:160};}
    set innerHTML(value){this.html=value;this.list ||= {scrollTop:0};this.rows=[...value.matchAll(/data-popover-row="([^"]+)"/g)].map(match=>{
        const row=new Element();row.dataset.popoverRow=match[1];this.append(row);return row;
    });}
    querySelector(selector){if(selector==='.layer-popover-list')return this.list;}
    querySelectorAll(){return this.rows || [];}
}
const document={createElement:()=>new Element(),body:new Element(),addEventListener:(name,handler)=>{handlers[name]=handler;}};
const context={document,StudioI18n:{t:key=>key},innerWidth:1200,innerHeight:800};context.window=context;
vm.runInNewContext(fs.readFileSync('static/js/canvas-layer-popover.js','utf8'),context);
const {Popover,layers,position}=context.CanvasLayerPopover;
const session=new Session({images:[{url:'/base.png',width:100,height:80},{url:'/sticker.png',width:30,height:20}]}),source=D.clone(session.doc);
const order=session.doc.layers.map(layer=>layer.id);
assert.deepEqual(Array.from(layers(session.doc),layer=>layer.id),[...order].reverse(),'topmost first without reversing the stored paint order');
assert.deepEqual(session.doc,source);assert.equal(layers(session.doc)[0].bounds.width,session.doc.layers[1].width);
const board=new Element(),controls=new Element();let selected='',outside=0,visibility=0,blocked=false;
const options={nodeId:'board',board,controls,session,selected:()=>selected,blocked:()=>blocked,onDisclosure(){},
    onOutside(){outside++;},onSelect:id=>{selected=id;session.selected=id;},
    onVisibility:id=>{visibility++;session.action('visible',id);popup.render();}};
const popup=new Popover(options);
popup.toggle();assert(popup.open);assert.equal(selected,'','opening does not select the node');
assert.equal(popup.panel.attributes['aria-hidden'],'false');
const id=order[1],row=popup.panel.rows.find(row=>row.dataset.popoverRow===id);
popup.panel.onpointerover({target:{closest:()=>row}});assert.equal(popup.hoveredLayerId,id);assert.equal(popup.hover.hidden,false);
assert.equal(popup.hover.style.left,session.doc.layers[1].x*2+'px');
popup.panel.onpointerleave();assert.equal(popup.hover.hidden,true);
const event=target=>({target,preventDefault(){},stopPropagation(){this.stopped=true;}});
popup.panel.onclick(event({closest:selector=>selector==='[data-popover-row]'?row:null}));assert.equal(selected,id);
popup.panel.onclick(event({closest:selector=>selector==='[data-popover-row]'?row:selector==='[data-popover-visible]'?{}:null}));
assert.equal(visibility,1);assert.equal(session.doc.layers[1].visible,false);assert(popup.open,'visibility must not dismiss the panel');
assert.match(popup.panel.html,/eye-off/);assert.match(popup.panel.html,/is-hidden/);
popup.setHover(id);assert.equal(popup.hover.hidden,true,'hidden layers do not get canvas hover outlines');
session.history(-1);popup.render();assert.equal(session.doc.layers[1].visible,true,'visibility uses the same undo stack');
const reloaded=new Session({layerDraft:D.clone(session.doc)});assert.equal(reloaded.doc.layers[1].visible,true);
const blank=new Element(),pointer=(target,x=10,y=10)=>({target,clientX:x,clientY:y,pointerId:1,button:0});
handlers.pointerdown(pointer(blank));handlers.pointerup(pointer(blank,40));assert(popup.open,'panning is not an outside click');
handlers.pointerdown(pointer(blank));handlers.pointercancel();handlers.pointerup(pointer(blank));assert(popup.open);
handlers.pointerdown(pointer(row));handlers.pointerup(pointer(row));assert(popup.open,'inside clicks stay open');
handlers.pointerdown(pointer(controls));handlers.pointerup(pointer(controls));assert(popup.open,'the node undo/redo toolbar is part of this editing interaction');
handlers.pointerdown(pointer(blank));handlers.pointerup(pointer(blank));assert.equal(popup.open,false);assert.equal(outside,1);assert.equal(popup.hover.hidden,true);
popup.toggle();const second=new Popover({...options,nodeId:'other',board:new Element(),session:new Session({layerDraft:D.clone(source)})});
second.toggle();assert.equal(popup.open,false);assert(second.open,'opening another list closes the first');
const escape={key:'Escape',preventDefault(){this.prevented=true;},stopImmediatePropagation(){this.stopped=true;}};handlers.keydown(escape);
assert.equal(second.open,false);assert(escape.prevented&&escape.stopped);
blocked=true;popup.toggle();assert.equal(popup.open,false,'log/fullscreen/smart-edit interactions cannot reopen a suspended list');
blocked=false;popup.toggle();blocked=true;popup.layout();assert.equal(popup.panel.attributes['aria-hidden'],'true');assert(popup.panel.inert);
const modalEscape={key:'Escape',preventDefault(){this.prevented=true;},stopImmediatePropagation(){this.stopped=true;}};
handlers.keydown(modalEscape);assert.equal(modalEscape.stopped,undefined,'a suspended list must let the log/fullscreen dialog handle Escape');
const right=position(board.getBoundingClientRect(),{width:240,height:150},{width:1200,height:800});assert.equal(right.left,310);assert.equal(right.top,80);
const left=position({left:900,right:1100,top:700},{width:240,height:150},{width:1200,height:800});assert.equal(left.left,650);assert.equal(left.top,642);
popup.destroy();second.destroy();assert.equal(document.body.children.length,0,'render rebuilds must remove their old portals');
console.log('Node layer popover: ordering, disclosure, hover, visibility/history, outside-click vs pan, modal suspension, placement and teardown passed');
