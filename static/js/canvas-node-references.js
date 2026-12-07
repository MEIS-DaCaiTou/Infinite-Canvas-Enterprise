/* Canvas reference gestures and menus; graph mutations remain in the host. */
(function(root){
    'use strict';
    const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    function connection(fromId,fromPort,toId,toPort){
        if(!fromId||!toId||fromId===toId||!['in','out'].includes(fromPort)||!['in','out'].includes(toPort)||fromPort===toPort)return null;
        return fromPort==='out'?{from:fromId,to:toId}:{from:toId,to:fromId};
    }
    function withoutSource(items,sourceId){return (items||[]).filter(item=>item.nodeId!==sourceId);}
    function candidates(nodes,targetId,imagesFor){
        return nodes.filter(n=>n.id!==targetId).flatMap(node=>imagesFor(node).map((image,index)=>({...image,imageIndex:index})).filter(i=>i.url&&(!i.kind||i.kind==='image')).map(image=>({
            ...image,nodeId:node.id,name:image.name||node.title||'图片',alias:`图${image.imageIndex+1} ${node.title||image.name||'图片'}`
        })));
    }
    class References{
        constructor(adapter){
            this.a=adapter;this.menu=document.createElement('div');this.menu.className='node-reference-menu';this.menu.hidden=true;document.body.append(this.menu);
            this.menu.onmousedown=e=>e.stopPropagation();this.menu.onclick=e=>{
                e.stopPropagation();const action=e.target.closest('[data-node-ref-action]');if(!action||action.disabled)return;
                const value=action.dataset.nodeRefAction;this.menu.hidden=true;
                if(value==='pick')this.pick(this.targetId);
                else if(value==='library')this.a.library();
                else this.a.createConnected(this.targetId,this.port,value);
            };
            document.addEventListener('mousedown',e=>{if(!this.menu.contains(e.target))this.menu.hidden=true;});
            document.addEventListener('keydown',e=>{if(e.key==='Escape'){this.menu.hidden=true;if(this.picking){e.preventDefault();e.stopImmediatePropagation();this.cancel();}}},true);
            adapter.world.addEventListener('mousedown',e=>{if(this.picking&&e.target.closest('.image-node')){e.preventDefault();e.stopImmediatePropagation();}},true);
            adapter.world.addEventListener('click',e=>{
                if(!this.picking)return;
                const node=e.target.closest('.image-node');if(!node)return;e.preventDefault();e.stopImmediatePropagation();
                const found=this.items.find(item=>item.nodeId===node.dataset.id);if(found)this.toggle(found.nodeId);
            },true);
        }
        place(event){
            this.menu.hidden=false;this.menu.style.left=Math.max(8,Math.min(innerWidth-this.menu.offsetWidth-8,event.clientX+8))+'px';
            this.menu.style.top=Math.max(8,Math.min(innerHeight-this.menu.offsetHeight-8,event.clientY+8))+'px';
        }
        portMenu(id,port,event){
            this.targetId=id;this.port=port;
            const upstream=port==='in';
            this.menu.innerHTML=`<strong>${upstream?'添加上下文':'添加下游'}</strong>`+[
                ['image','图片',true],['prompt','文本',true],['layers','图层编辑',!upstream],['video','视频',false],['audio','音频',false]
            ].map(([key,label,enabled])=>`<button type="button" data-node-ref-action="${key}" ${enabled?'':'disabled'}>${label}</button>`).join('');
            this.place(event);
        }
        addMenu(id,event){
            this.targetId=id;this.menu.innerHTML='<button type="button" data-node-ref-action="pick">从画布选择</button><button type="button" data-node-ref-action="library">从资产库选择</button>';this.place(event);
        }
        pick(id){
            this.cancel();this.targetId=id;this.items=this.a.candidates(id);this.selected=new Set();this.picking=true;
            this.panel=document.createElement('aside');this.panel.className='node-reference-picker';this.panel.setAttribute('aria-label','从画布选择参考图');
            this.panel.innerHTML=`<header><strong>画布图片</strong><button type="button" data-ref-cancel aria-label="取消选择">×</button></header><div class="node-reference-list">${this.items.map((item,index)=>`<button type="button" data-ref-pick="${index}" aria-pressed="false"><img src="${esc(item.url)}" alt=""><span>${esc(item.name)}</span></button>`).join('')||'<p>画布里还没有可用图片</p>'}</div>`;
            this.banner=document.createElement('div');this.banner.className='node-reference-banner';this.banner.innerHTML='<span>点击画布图片，选择参考图</span><button type="button" data-ref-cancel>取消</button><button type="button" data-ref-confirm disabled>确认选择 (0)</button>';
            document.body.append(this.panel,this.banner);document.body.classList.add('node-reference-picking');
            this.panel.onmousedown=this.banner.onmousedown=e=>e.stopPropagation();
            this.panel.onclick=this.banner.onclick=e=>{
                e.stopPropagation();if(e.target.closest('[data-ref-cancel]'))return this.cancel();
                const index=e.target.closest('[data-ref-pick]')?.dataset.refPick;
                if(index!==undefined)return this.toggle(this.items[Number(index)].nodeId);
                if(e.target.closest('[data-ref-confirm]')&&!e.target.closest('button').disabled){
                    const target=this.targetId,items=this.items.filter(item=>this.selected.has(item.nodeId));this.cancel();this.a.connect(target,items);
                }
            };
        }
        toggle(id){
            if(this.selected.has(id))this.selected.delete(id);else this.selected.add(id);
            this.panel.querySelectorAll('[data-ref-pick]').forEach(button=>button.setAttribute('aria-pressed',this.selected.has(this.items[Number(button.dataset.refPick)].nodeId)));
            this.a.world.querySelectorAll('.image-node').forEach(node=>node.classList.toggle('is-reference-picked',this.selected.has(node.dataset.id)));
            const button=this.banner.querySelector('[data-ref-confirm]');button.disabled=!this.selected.size;button.textContent=`确认选择 (${this.selected.size})`;
        }
        cancel(){
            this.picking=false;this.panel?.remove();this.banner?.remove();document.body.classList.remove('node-reference-picking');
            this.a.world.querySelectorAll('.is-reference-picked').forEach(el=>el.classList.remove('is-reference-picked'));
        }
    }
    const api={connection,withoutSource,candidates,References,install:adapter=>new References(adapter)};
    root.CanvasNodeReferences=api;if(typeof module!=='undefined')module.exports=api;
})(typeof window!=='undefined'?window:globalThis);
