const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const pickerContext=vm.createContext({window:{},document:{querySelectorAll:()=>[]},
    fetch:async()=>({ok:true,json:async()=>({favorites:[],view:'all'})})});
vm.runInContext(fs.readFileSync(path.resolve(__dirname,'../../static/js/model-picker.js'),'utf8'),pickerContext);
global.StudioI18n={t:key=>key};
global.CanvasModelPicker={...pickerContext.window.CanvasModelPicker,profileFor:(p,m)=>p.builtin_model_image_profiles?.[m]||{}};
const text=require('../../static/js/canvas-image-text.js');
const line={text:'秋冬新品',points:[{x:10,y:20},{x:300,y:20},{x:300,y:80},{x:10,y:80}]};
const result=lines=>JSON.stringify({coordinate_system:'normalized_1000',lines});
const lines=text.parseLines('```json\n'+result([line])+'\n```');
assert.equal(lines[0].original,'秋冬新品');assert.equal(text.changed(lines).length,0);
for(const invalid of [result([{...line,points:[{x:NaN,y:0},...line.points.slice(1)]}]),result([{...line,points:line.points.map(p=>({...p,x:2000}))}]),result([{...line,points:line.points.map(()=>({x:0,y:0}))}]),JSON.stringify({lines:[line]}),'plain text'])assert.throws(()=>text.parseLines(invalid));
assert.deepEqual(text.parseLines(result([])),[]);
// Actual Qwen response: convert the received coordinates, never rerun OCR.
const rotated=JSON.stringify([{text:'秋冬新品',rotate_rect:[224,82,71,383,90]}]);
const located=text.parseLines(rotated,'qwen-vl-ocr-2025-11-20')[0];
assert.equal(located.original,'秋冬新品');
assert.deepEqual(located.points.map(p=>({x:Math.round(p.x*10)/10,y:Math.round(p.y*10)/10})),[{x:415.5,y:46.5},{x:415.5,y:117.5},{x:32.5,y:117.5},{x:32.5,y:46.5}]);
assert.throws(()=>text.parseLines(rotated));
// The reported live response contains three positions but no recognized words.
// Reading that receipt must never invent labels or silently accept it as empty.
const positionsOnly=result([[166,94,51,195,90],[172,526,47,219,90],[842,526,47,219,90]]);
assert.throws(()=>text.parseLines(positionsOnly,'qwen-vl-ocr-2025-11-20'),{code:'IMAGE_TEXT_MISSING_TEXT'});
assert.throws(()=>text.parseLines(JSON.stringify([[166,94,51,195,90]]),'qwen-vl-ocr-2025-11-20'),{code:'IMAGE_TEXT_MISSING_TEXT'});
assert.throws(()=>text.parseLines(result([{points:line.points}])) ,{code:'IMAGE_TEXT_MISSING_TEXT'});
assert.equal(text.parseLines(result([{text:'秋冬新品',rotate_rect:[224,82,71,383,90]}]),'qwen-vl-ocr')[0].original,'秋冬新品');
assert.equal(text.parseLines(JSON.stringify([line]),'qwen-vl-ocr')[0].original,'秋冬新品');
for(const rect of [[10,10,-1,20,0],[10,10,20,20,180],[10,10,20,20,'90'],[10,10,2000,2000,0]])assert.throws(()=>text.parseLines(JSON.stringify([{text:'bad',rotate_rect:rect}]),'qwen-vl-ocr'));
const source={url:'/assets/source.png',width:1024,height:1536},model={provider_id:'old-workshop',model:'seedream-v5.5',profile:{}};
lines[0].value='春季新品';let request=text.requestFor(lines,model,source);
assert.match(request.prompt,/春季新品/);assert.match(request.prompt,/秋冬新品/);assert.equal(request.size,'1024x1536');assert.equal(request.provider_id,'old-workshop');
lines[0].value='';assert.match(text.requestFor(lines,model,source).prompt,/"action":"remove"/);
lines[0].value=lines[0].original;assert.throws(()=>text.requestFor(lines,model,source));
assert.equal(source.url,'/assets/source.png');
// The owner's 790x1162 original is a legal reference, but 3,620 pixels
// below Seedream's minimum output. Only adapt the requested output.
const seedream={mode:'pixel',supports_custom_size:true,size_rules:{min_pixels:921600,max_pixels:4624220,max_aspect:16}};
const smallSource={url:'/assets/original.webp',width:790,height:1162},beforeSource={...smallSource};
lines[0].value='小糯米服装';
request=text.requestFor(lines,{...model,profile:seedream},smallSource);
assert.equal(request.size,'792x1165');
assert.equal(global.CanvasModelPicker.sizeError(seedream,request.size),'');
assert.deepEqual(smallSource,beforeSource,'the original reference and OCR coordinates are not resized');
assert.deepEqual(JSON.parse(request.prompt.split('\n')[1])[0].points,lines[0].points);
assert.equal(text.outputSizeFor({width:1024,height:1536},seedream),'1024x1536','valid output dimensions stay exact');
assert.match(global.CanvasModelPicker.sizeError(seedream,'790x1162'),/917980.*921600/);
assert.match(global.CanvasModelPicker.sizeError(seedream,'4096x4096'),/16777216.*4624220/);
for(const frame of [{width:3000,height:4000},{width:1162,height:790},{width:1600,height:100},{width:100,height:1600}]){
    const size=text.outputSizeFor(frame,seedream),[w,h]=size.split('x').map(Number);
    assert.equal(global.CanvasModelPicker.sizeError(seedream,size),'');
    assert(Math.abs(w/h/(frame.width/frame.height)-1)<.02,'retain the full source frame');
}
const gpt={mode:'pixel',supports_custom_size:true,size_rules:{min_pixels:655360,max_pixels:8294400,max_edge:3840,max_aspect:3,multiple:16}};
assert.equal(global.CanvasModelPicker.sizeError(gpt,text.outputSizeFor(smallSource,gpt)),'','other selectable editing models retain their own rounding rules');
assert.throws(()=>text.outputSizeFor({width:100,height:2000},seedream),/16/,'an unsupported aspect ratio must not be cropped or stretched');
assert.throws(()=>text.outputSizeFor(smallSource,{mode:'pixel',supports_custom_size:false,size_presets:['1024x1024']}));
assert.deepEqual(text.imageRect({width:200,height:200,naturalWidth:400,naturalHeight:200,fit:'contain'}),{x:0,y:50,width:200,height:100});
assert.deepEqual(text.imageRect({width:200,height:200,naturalWidth:400,naturalHeight:200,fit:'cover'}),{x:-100,y:0,width:400,height:200});
const models=text.modelsFor({api_providers:[{id:'a',protocol:'openai',chat_models:['qwen-vl-ocr','qwen3-vl-plus','gpt-image-2'],image_models:['edit'],builtin_model_image_profiles:{edit:{mode:'pixel',supports_custom_size:true}}},{id:'b',enabled:false,chat_models:['qwen-vl-ocr','qwen3-vl-plus']},{id:'c',protocol:'apimart',chat_models:['qwen-vl-ocr','qwen3-vl-plus']}]});
assert.deepEqual(models.ocr.map(m=>m.key),['a|qwen-vl-ocr','a|qwen3-vl-plus']);assert.equal(models.image.length,1);
// Exercise the real result constructor: comparison must use the unannotated
// source captured at submit time, even when the canvas source later changes.
const smart=fs.readFileSync(path.resolve(__dirname,'../../static/js/smart-canvas.js'),'utf8');
const start=smart.indexOf('function createLayerResultNode('),end=smart.indexOf('\nlet layerFocusAnimation',start);
assert(start>=0&&end>start);
const edges=[],context=vm.createContext({nodeRect:()=>({x:0,y:0,width:100,height:150}),
    CanvasLayerLayout:{resultRect:()=>({x:200,y:0,width:100,height:150})},
    nodes:[],createNode:(x,y,images,options)=>{const node={id:'edited',x,y,images};options.initialize?.(node);return node;},addConnection:(...args)=>edges.push(args)});
vm.runInContext(smart.slice(smart.indexOf('function parseSizeValue('),smart.indexOf('\nfunction parseRatioValue(')),context);
vm.runInContext(smart.slice(start,end),context);
const input={url:'/assets/original.png',name:'original',width:1024,height:1536};
const resultNode=context.createLayerResultNode({id:'source',images:[input]},source,[],{model:'native55'},
    {select:false,inputRefs:[input]});
input.url='/assets/changed-later.png';
assert.equal(resultNode.sourceNodeId,'source');
assert.equal(resultNode.runInputRefs[0].url,'/assets/original.png');
assert.equal(JSON.parse(JSON.stringify(resultNode)).runInputRefs[0].width,1024,'source survives save/reopen');
assert.deepEqual(edges,[['source','edited','flow']]);
// Exercise the shared lifecycle with the actual incomplete receipt shape.
// Both reopen and explicit query must read that same receipt without submitting.
global.window=global;
global.CanvasTaskQuery={requestId:()=>assert.fail('Reading received OCR must not allocate a new request')};
require('../../static/js/canvas-llm-tasks.js');
(async()=>{
    const id='canvas_llm_06c5835b045f4d458afadaf86cd1513e',reads=[];
    const query=()=>global.CanvasLLMTasks.run(null,{task:{id,state:'succeeded'},
        prepare:()=>assert.fail('Reading received OCR must not prepare a new task'),onState:ticket=>assert.equal(ticket.id,id),
        onResult:result=>text.parseLines(result.text,result.model),
        fetcher:async(url,options)=>{reads.push({url,method:options.method||'GET'});return {ok:true,json:async()=>({status:'succeeded',result:{text:positionsOnly,model:'qwen-vl-ocr-2025-11-20'}})};}});
    await assert.rejects(query(),{code:'IMAGE_TEXT_MISSING_TEXT'});
    await assert.rejects(query(),{code:'IMAGE_TEXT_MISSING_TEXT'});
    assert.deepEqual(reads,Array.from({length:2},()=>({url:'/api/canvas-llm-tasks/'+id,method:'GET'})));
    console.log('Image text parsing, received-result errors, GET-only recovery, rewrite, deletion and comparison source passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
