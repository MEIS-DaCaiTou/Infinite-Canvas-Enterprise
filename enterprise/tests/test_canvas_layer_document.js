const assert=require('node:assert/strict');
const D=require('../../static/js/canvas-layer-document.js');
const items=Array.from({length:100},(_,index)=>({url:`/assets/output/${index}.png`,z_index:index,
    width:index===0?2000:400,height:index===0?1000:200,
    bounding_box:{normalized:[100,200,300,600]}}));
let doc=D.fromOutputs(items.reverse());
assert.equal(doc.layers.length,100);assert.equal(doc.width,2000);assert.equal(doc.height,1000);
assert.equal(doc.layers[0].asset.z_index,0);
assert.deepEqual([doc.layers[1].x,doc.layers[1].y,doc.layers[1].width,doc.layers[1].height],[200,200,400,400]);
assert.equal(D.hit(doc,220,220).id,'layer-99');
doc.layers[99].visible=false;assert.equal(D.hit(doc,220,220).id,'layer-98');
D.moveLayer(doc,'layer-1',1);assert.equal(doc.layers[2].id,'layer-1');
const source=doc.layers[2];source.asset.text_recognition={text:'Sale',lines:[{
    bounding_box:{absolute:[100,300,700,400]},runs:[{text:'Sale',style:{bold:true,foreground_color:'#123456'}}]}]};
const texts=D.textLayers(source,doc);assert.equal(texts[0].text,'Sale');assert.equal(texts[0].x,100);
assert.equal(texts[0].y,300);assert.equal(texts[0].color,'#123456');assert.equal(texts[0].bold,true);
doc.layers.push(...texts);doc.layers[2].visible=false;
const restored=JSON.parse(JSON.stringify(doc));assert.deepEqual(restored,doc);
assert.equal(restored.layers[2].asset.text_recognition.text,'Sale');
const added=D.addText(doc,'New headline');assert.equal(added.text,'New headline');
assert.equal(doc.layers[0].locked,false);assert.equal(doc.layers[0].width,2000);
const before={x:10,y:20,width:100,height:200,rotation:0,kind:'image'};
const resized={...before};D.resize(resized,before,'se',50,0);
assert.deepEqual([resized.x,resized.y,resized.width,resized.height],[10,20,150,300]);
// Identical URLs at different z indices remain different editable layers.
assert.equal(D.fromOutputs([{url:'/same.png',z_index:0},{url:'/same.png',z_index:1}]).layers.length,2);
console.log('Layer document: 100 outputs, coordinates, hit testing, ordering, OCR and persistence passed');

const vertical={...before};D.resize(vertical,before,'se',0,100);
assert.deepEqual([vertical.x,vertical.y,vertical.width,vertical.height],[10,20,150,300]);
const rotated={...before};D.rotate(rotated,before,{x:110,y:120},{x:60,y:170});
assert.equal(rotated.rotation,90);assert.deepEqual([rotated.x,rotated.y,rotated.width,rotated.height],[10,20,100,200]);
// Automatic board bounds follow translations, preserve hidden source layers, and
// retain the original pixel scale. Explicitly cropped boards do not expand.
{
    const moving=D.fromOutputs([{url:'/base.png',width:100,height:80},{url:'/top.png',width:100,height:80}]);
    moving.layers[1].x=-30;moving.layers[1].y=20;
    assert.deepEqual(D.reframe(moving,true),{left:-30,top:0,width:130,height:100});
    assert.equal(moving.layers[0].x,30);assert.equal(moving.layers[1].x,0);assert.equal(moving.layers[1].asset.url,'/top.png');
    moving.layers[1].x=30;moving.layers[1].y=0;
    assert.deepEqual(D.reframe(moving,true),{left:30,top:0,width:100,height:80},'moving back shrinks to content, not the last expanded frame');
    moving.layers[1].visible=false;moving.layers[1].x=-900;
    D.reframe(moving,true);assert.equal(moving.width,100);assert.equal(moving.layers[1].x,-900,'hidden layers keep their full coordinates');
    moving.layers[0].rotation=90;
    D.reframe(moving);assert.equal(moving.height,100);assert.equal(moving.layers[0].width,100);
    moving.boardSizing.mode='manual';const manual=JSON.stringify(moving);assert.equal(D.reframe(moving,true),null);assert.equal(JSON.stringify(moving),manual);
}

{
    const crop = D.fromOutputs([{url:'base',width:2000,height:1000},{url:'crop',width:200,height:100}],{},{decomposition:true}).layers[1];
    assert.deepEqual([crop.width,crop.height,crop.visible,crop.needsPlacement],[200,100,false,true]);
    const full = D.fromOutputs([{url:'base',width:800,height:800},{url:'overlay',width:800,height:800}],{},{decomposition:true}).layers[1];
    assert.equal(full.visible,true);
}

// Layer fidelity uses the source only where it is actually visible.
async function testSourcePixels(){
    const F=require('../../static/js/canvas-layer-fidelity.js');
    const covered=new Uint8Array(3), original=[11,22,33,255,44,55,66,255,77,88,99,0];
    const front=[0,0,0,255,0,0,0,0];
    F.restorePixels(original,covered,3,front,1,0,2,false);
    assert.deepEqual(front,[44,55,66,255,0,0,0,0]);
    const back=[1,1,1,255,2,2,2,255,3,3,3,255];
    F.restorePixels(original,covered,3,back,0,0,3,true);
    assert.deepEqual(back,[11,22,33,255,2,2,2,255,3,3,3,255]);
    const fixture=D.fromOutputs([{url:'base',width:4,height:2},{url:'top',bounding_box:{absolute:[2,0,4,2]}}],{url:'input'});
    const load=async()=>({naturalWidth:8,naturalHeight:4});
    const previous=global.document;
    global.document={createElement:()=>({getContext:()=>({drawImage(){},getImageData:(x,y,w,h)=>({data:new Uint8Array(w*h*4)}),putImageData(){}}),toDataURL:()=>'png'})};
    try{
        const upload=async(data,url)=>({url});
        const result=await F.restore(fixture,load,upload,()=>true);
        assert.equal(result.width,8);
        assert.deepEqual(result.layers[1].asset.bounding_box.absolute,[4,0,8,4]);
        assert.equal(result.layers[1].asset.url,'layer-1.png');
        assert.equal(fixture.layers[1].x,2);
        assert.equal(await F.restore(fixture,load,assert.fail,()=>false),fixture);
        await assert.rejects(F.restore(fixture,load,async()=>null,()=>true),/Missing layer/);
        fixture.layers[1].asset.text_recognition={text:'秋冬版'};
        const ocr=await F.restore(fixture,load,upload,()=>true);
        assert.equal(ocr.width,4);
        assert.equal(ocr.layers[1].asset.text_recognition.text,'秋冬版');
    }finally{global.document=previous;}
}
testSourcePixels().catch(error=>{console.error(error);process.exitCode=1;});
