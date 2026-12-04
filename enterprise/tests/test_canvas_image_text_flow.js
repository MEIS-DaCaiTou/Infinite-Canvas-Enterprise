/* Real controller/lifecycle with local receipts: no supplier or browser needed. */
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
class Element{
    constructor(){this.hidden=false;this.style={};this.nodes=new Map();this.listeners=new Map();this.values=new Set();this.classList={contains:k=>this.values.has(k),add:k=>this.values.add(k),remove:k=>this.values.delete(k)};}
    setAttribute(){}addEventListener(name,fn){this.listeners.set(name,fn);}append(){}
    contains(element){return element?.container===this;}
    querySelector(key){if(!this.nodes.has(key))this.nodes.set(key,new Element());return this.nodes.get(key);}
}
const log=new Element(),observations=[],requests=[],source={url:'/assets/input/source.webp'},node={id:'source',imageTextEdits:{
    [source.url]:{lines:null,ocr:{id:'old',state:'succeeded'},ocrKey:'p|qwen-vl-ocr-2025-11-20',imageKey:''}}};
const context={console,window:null,document:{body:new Element(),createElement:()=>new Element(),addEventListener(){},querySelectorAll:()=>[]},
    StudioI18n:{t:key=>key},CanvasModelPicker:{profileFor:()=>({}),sizeError:()=>''},
    CanvasTaskQuery:{requestId:()=> '2'.repeat(32)},MutationObserver:class{constructor(fn){observations.push(fn);}observe(){}},
    innerWidth:1149,innerHeight:1013,requestAnimationFrame:()=>1,cancelAnimationFrame(){},addEventListener(){},
    setTimeout:fn=>{fn();return 1;}};
context.window=context;
context.fetch=async(url,options={})=>{
    requests.push({url,method:options.method||'GET'});
    if(url==='/api/config')return {ok:true,json:async()=>({api_providers:[{id:'p',protocol:'openai',chat_models:['qwen-vl-ocr-2025-11-20','qwen3-vl-plus'],image_models:['gpt-image-2','seedream-v5.5'],builtin_model_image_profiles:{'seedream-v5.5':{mode:'pixel',supports_custom_size:true},'gpt-image-2':{mode:'pixel',supports_custom_size:true}}}]})};
    if(url.endsWith('/old'))return {ok:true,json:async()=>({status:'failed',error:'文字识别失败：返回格式损坏',error_code:'IMAGE_TEXT_INVALID_JSON'})};
    if(options.method==='POST')return {ok:true,json:async()=>({status:'queued'})};
    return {ok:true,json:async()=>({status:'succeeded',result:{model:'qwen-vl-ocr-2025-11-20',text:'[{"text":"小糯米","rotate_rect":[166,92,164,47,0]}]'}})};
};
vm.createContext(context);
for(const file of ['static/js/model-picker.js','static/js/canvas-llm-tasks.js','static/js/canvas-image-text.js'])vm.runInContext(fs.readFileSync(file,'utf8'),context);
const opened=[],restored=[],controller=context.CanvasImageText.install({node:()=>node,source:()=>source,save(){},logModal:log,
    dimensions:async()=>({w:790,h:1162}),bounds:()=>({x:10,y:10,width:200,height:300,naturalWidth:790,naturalHeight:1162}),
    onOpen:()=>log.classList.remove('open'),sourcePreview:async()=>({state:'available'}),prepare:async()=>({canvas_id:'c',node_id:'source'}),
    openTask:id=>opened.push(id),restore:value=>restored.push(value)});
const action=name=>controller.click({target:{closest:()=>({dataset:{textAction:name}})}});
(async()=>{
    await controller.open('source');
    assert.equal(controller.state.draft.ocrKey,'p|qwen-vl-ocr-2025-11-20','an existing recognition task keeps its original model');
    assert.equal(node.imageTextEdits[source.url].ocr.state,'failed');
    assert.doesNotMatch(controller.portal.innerHTML.match(/<select data-text-setting="ocrKey"[^>]*>/)[0],/disabled/,'a failed task allows choosing a different model before an explicitly confirmed retry');
    assert.equal(requests.filter(r=>r.url.endsWith('/old')).length,1);
    log.classList.add('open');observations.forEach(fn=>fn());
    assert.equal(controller.portal.hidden,true,'Opening logs hides editor without losing its draft');
    await controller.open('source');
    assert(!log.classList.contains('open'),'Opening text editing closes the log modal');
    assert.equal(requests.filter(r=>r.url.endsWith('/old')).length,1,'Failed reopen must not query again');
    await action('retry');await action('cancelRetry');
    assert.equal(node.imageTextEdits[source.url].ocr.id,'old');
    assert.equal(requests.filter(r=>r.method==='POST').length,0,'Retry/cancel must not submit');
    await action('viewFailure');assert.deepEqual(opened,['old']);assert(controller.portal.hidden);
    await controller.open('source');await action('retry');
    const submitted=action('confirmRetry');await action('confirmRetry');await submitted;
    assert.equal(requests.filter(r=>r.method==='POST').length,1,'Confirmation double-click must submit once');
    assert.equal(node.imageTextEdits[source.url].ocrHistory[0].id,'old');
    assert.equal(node.imageTextEdits[source.url].lines[0].original,'小糯米');
    const first=controller.state.draft.lines[0],second={...first,id:'second',original:'穿出松弛',value:'穿出松弛'};
    controller.state.draft.lines.push(second);
    const row=id=>{const r={dataset:{textLine:id},container:controller.portal};r.closest=()=>r;return r;};
    const firstRow=row(first.id),secondRow=row(second.id),send=(name,event)=>controller.portal.listeners.get(name)(event);
    const highlighted=()=>/data-line-id="([^"]+)"[^>]*class="selected"/.exec(controller.overlay.innerHTML)?.[1];
    send('pointerover',{target:firstRow});assert.equal(highlighted(),first.id,'Hover links a row without selecting it');
    send('pointerout',{relatedTarget:null});assert.equal(highlighted(),undefined,'Leaving an unselected row hides its box');
    send('focusin',{target:firstRow});assert.equal(highlighted(),first.id);
    send('pointerover',{target:secondRow});assert.equal(highlighted(),second.id,'Hover temporarily overrides the focused row');
    send('pointerout',{relatedTarget:firstRow});assert.equal(highlighted(),first.id,'Moving between rows tracks the new row');
    send('pointerover',{target:secondRow});send('pointerout',{relatedTarget:null});
    assert.equal(highlighted(),first.id,'Leaving hover restores the selected edit');
    const smart=fs.readFileSync('static/js/smart-canvas.js','utf8'),start=smart.indexOf('shell.onclick = e => {');
    const blank={shell:{},selectionJustFinished:false,didPan:false,canvasImageText:controller,canvasNodeSmartEdit:{close(){}},
        document:{getElementById:()=>null},closeCreateMenu(){},clearSelection(){},render(){}};
    vm.createContext(blank);vm.runInContext(smart.slice(start,smart.indexOf('\n};',start)+3),blank);
    const click=button=>blank.shell.onclick({button,target:{closest:()=>null}});
    blank.didPan=true;click(0);assert(controller.state,'A canvas pan must keep text editing open');
    blank.didPan=false;blank.selectionJustFinished=true;click(0);assert(controller.state,'A box-selection gesture must not dismiss');
    blank.selectionJustFinished=false;click(2);assert(controller.state,'Right click must not dismiss');
    blank.shell.onclick({button:0,target:{closest:selector=>selector==='.smart-minimap'?{}:null}});
    assert(controller.state,'The minimap is navigation, not blank canvas');
    blank.shell.onclick({button:0,target:{closest:()=>firstRow}});assert(controller.state,'Clicking the image or a control stays inside the flow');
    const oldRestores=restored.length;click(0);
    assert.equal(controller.state,null);assert(controller.portal.hidden&&controller.overlay.hidden);
    assert.equal(controller.overlay.innerHTML,'');assert.equal(controller.selected,'');assert.equal(controller.hovered,'');
    assert.equal(restored.length,oldRestores,'Blank dismissal keeps the current canvas viewport');
    await controller.open('source');assert.equal(controller.state.draft.lines[0].original,'小糯米');
    assert.equal(requests.filter(r=>r.method==='POST').length,1,'Hover, dismissal and reopen never create a new paid task');
    controller.close();
    delete node.imageTextEdits[source.url];node.runSettings={provider_id:'p',model:'gpt-image-2'};
    await controller.open('source');
    assert.equal(controller.state.draft.ocrKey,'p|qwen3-vl-plus');
    assert.equal(controller.state.draft.imageKey,'p|seedream-v5.5','new text editing uses its task default rather than inheriting an unrelated generation model');
    assert.match(controller.portal.innerHTML,/<details>[\s\S]*data-text-setting="ocrKey"[\s\S]*data-text-setting="imageKey"[\s\S]*<\/details>/,'both advanced model selectors live inside settings');
    assert.equal(requests.filter(r=>r.method==='POST').length,1,'choosing defaults never submits or retries a task');
    controller.state.models.image=controller.state.models.image.filter(m=>m.model==='gpt-image-2');controller.state.draft.imageKey='';controller.render();
    assert.match(controller.portal.innerHTML,/<select[^>]*data-text-setting="imageKey"[^>]*><option value="" selected disabled>/,'no matching default remains visibly unselected until the user explicitly chooses a model');
    console.log('Text failure/recovery, hover priority, selection restoration and click-versus-pan dismissal passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
