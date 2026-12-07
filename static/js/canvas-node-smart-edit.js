/* Node presentation of the shared annotation editor. Tasks and native image
   results stay on the existing canvas task path; the source is never replaced. */
(function(root){
    'use strict';
    const clone=value=>JSON.parse(JSON.stringify(value));
    const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    function draft(state){
        return {sourceKey:state.sourceKey,marks:clone(state.marks),prompt:state.prompt,
            modelKey:state.modelKey,resolution:state.resolution,textColor:state.textColor};
    }
    function restore(value,key){
        if(!value||value.sourceKey!==key||!Array.isArray(value.marks)||typeof value.prompt!=='string')return {};
        return {marks:clone(value.marks),prompt:value.prompt,modelKey:value.modelKey||'',
            resolution:value.resolution||'',textColor:value.textColor||'#ff3355'};
    }
    function progress(receipt){
        const value=receipt?.progress_percent??receipt?.progress?.percent??receipt?.progress;
        return typeof value==='number'&&Number.isFinite(value)?Math.max(0,Math.min(100,Math.round(value))):null;
    }
    function resultRect(source,doc,occupied){
        const width=source.width,height=Math.round(width*doc.height/doc.width),gap=160,choices=[];
        for(let column=0;column<6;column++)for(let row=0;row<6;row++){
            const rect={x:source.x+source.width+gap+column*(width+gap),y:source.y+row*(height+100),width,height};
            if(!occupied.some(r=>rect.x<r.x+r.width+80&&rect.x+width+80>r.x&&rect.y<r.y+r.height+100&&rect.y+height+100>r.y))choices.push(rect);
        }
        return choices.sort((a,b)=>Math.hypot(a.x-source.x,a.y-source.y)-Math.hypot(b.x-source.x,b.y-source.y))[0];
    }
    function pendingHtml(node,layout){
        const task=node.pendingTasks?.find(t=>!t.failed),percent=task?.progressPercent;
        const label=typeof percent==='number'?`${percent}% 生成中…`:'生成中…';
        return `<div class="node-smart-pending" style="width:${layout.width}px;height:${layout.height}px" role="status" aria-label="${label}"><span>${label}</span><i aria-hidden="true"></i></div>`;
    }
    function compareHtml(node){
        if(!node.nodeEditSource?.image?.url||!node.images?.length)return '';
        return '<button type="button" class="node-smart-compare" aria-label="对比原图" title="按住对比原图" aria-pressed="false"><i data-lucide="columns-2"></i></button>';
    }
    function bindCompare(element,node){
        const button=element.querySelector('.node-smart-compare');if(!button)return;
        let overlay;
        const stop=()=>{overlay?.remove();overlay=null;button.setAttribute('aria-pressed','false');};
        const start=()=>{
            if(overlay)return;
            overlay=document.createElement('img');overlay.className='node-smart-original';overlay.src=node.nodeEditSource.image.url;overlay.alt='原图';
            element.querySelector('.node-body').append(overlay);button.setAttribute('aria-pressed','true');
        };
        button.onpointerdown=e=>{if(e.button!==0)return;e.preventDefault();e.stopPropagation();button.setPointerCapture(e.pointerId);start();};
        button.onpointerup=button.onpointercancel=button.onlostpointercapture=stop;
        button.onkeydown=e=>{if(e.key===' '||e.key==='Enter'){e.preventDefault();start();}};
        button.onkeyup=e=>{if(e.key===' '||e.key==='Enter'){e.preventDefault();stop();}};
        button.onblur=stop;button.onclick=e=>e.stopPropagation();
    }
    class NodeEdit{
        constructor(adapter,editor){
            this.adapter=adapter;this.sessions=new Map();
            const delegate={...adapter,nodeMode:true,outsideCloseOnPointerDown:false,backgroundResult:true,
                session:id=>this.sessions.get(id),pendingEdit:()=>'',editSettings:id=>adapter.node(id)?.nodeSmartEdit,
                editDraft:(id,key)=>restore(adapter.node(id)?.nodeSmartEditDraft,key),
                saveEditDraft:state=>{
                    const node=adapter.node(state.nodeId);if(!node||state.preparing)return;
                    const value=draft(state);if(JSON.stringify(value)===JSON.stringify(node.nodeSmartEditDraft))return;
                    node.nodeSmartEditDraft=value;adapter.save();
                },
                saveEditSettings:(id,value)=>{const node=adapter.node(id);if(node){node.nodeSmartEdit=value;adapter.save();}},
                modelDescription:model=>`${model.profile.supports_mask?'支持精确区域蒙版编辑':'支持参考图与标记引导编辑'} · ${model.model}`,
                separate:(id,index,parameters)=>{
                    const image=parameters._editTarget.sourceImage;
                    const {_editTarget,...settings}=parameters;
                    return adapter.separate(id,index,{...settings,_reference:image,
                        _nodeEditSource:{nodeId:id,image:clone(image)},creation_title:(adapter.title(id)||'图片')+'_智能编辑'});
                },
                onEditOpen:()=>{adapter.onEditOpen();document.body.classList.add('node-smart-editing');},
                onEditClose:()=>{document.body.classList.remove('node-smart-editing');document.querySelectorAll('.is-node-smart-editing').forEach(el=>el.classList.remove('is-node-smart-editing'));adapter.onEditClose();},
                layerBounds:id=>{const element=adapter.element(id);element?.classList.add('is-node-smart-editing');return adapter.bounds(id);},
                restoreViewport:()=>{}
            };
            this.edit=root.CanvasLayerSmartEdit.install(delegate,editor);
        }
        async open(id,index=0){
            this.close(false);
            const node=this.adapter.node(id),image=this.adapter.image(id,index);
            if(!node||!image?.url)return;
            const session={node,imageModelKey:this.adapter.preferredModel?.(),doc:root.CanvasLayerDocument.fromOutputs([image],image)};
            this.sessions.set(id,session);this.adapter.select(id,index);
            await this.edit.open(id,session.doc.layers[0].id);
        }
        close(restore=false){this.edit.close(restore);}
        owns(id){return this.edit.owns(id);}
    }
    const api={draft,restore,progress,resultRect,pendingHtml,compareHtml,bindCompare,NodeEdit,install:(adapter,editor)=>new NodeEdit(adapter,editor)};
    root.CanvasNodeSmartEdit=api;if(typeof module!=='undefined')module.exports=api;
})(typeof window!=='undefined'?window:globalThis);
