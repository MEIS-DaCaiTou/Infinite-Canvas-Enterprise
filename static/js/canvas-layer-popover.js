/* A node-side layer list, projected from the shared document without changing its paint order. */
(function(root){
    const instances=new Set(),t=key=>root.StudioI18n.t('layers.'+key);
    const esc=value=>String(value ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const icon=name=>`<i data-lucide="${name}"></i>`;
    function layers(document){
        return [...document.layers].reverse().map((layer,index)=>({id:layer.id,
            name:layer.name || (layer.kind==='text'?layer.text:t('image')+' '+(document.layers.length-index)),
            thumbnailUrl:layer.asset?.url || '',visible:layer.visible,
            bounds:{x:layer.x,y:layer.y,width:layer.width,height:layer.height},rotation:layer.rotation || 0}));
    }
    function position(board,panel,viewport){
        const gap=10,pad=8,preferred=board.right+gap;
        return {left:Math.max(pad,Math.min(viewport.width-panel.width-pad,
            preferred+panel.width<=viewport.width-pad?preferred:board.left-gap-panel.width)),
            top:Math.max(pad,Math.min(viewport.height-panel.height-pad,board.top))};
    }
    class Popover{
        constructor(options){
            this.o=options;this.s=options.session;
            this.panel=document.createElement('section');this.panel.className='layer-popover-portal';
            this.panel.setAttribute('role','dialog');this.panel.setAttribute('aria-label',t('layers'));
            this.panel.id='node-layers-'+options.nodeId;document.body.append(this.panel);
            this.hover=document.createElement('div');this.hover.className='layer-popover-hover';this.hover.hidden=true;options.board.append(this.hover);
            this.panel.onpointerdown=this.panel.onmousedown=event=>event.stopPropagation();
            this.panel.onclick=event=>{
                event.stopPropagation();const button=event.target.closest('[data-popover-visible]'),row=event.target.closest('[data-popover-row]');
                if(!row || this.o.blocked())return;
                event.preventDefault();
                if(button)this.o.onVisibility(row.dataset.popoverRow);else this.o.onSelect(row.dataset.popoverRow);
            };
            this.panel.onpointerover=event=>this.setHover(event.target.closest('[data-popover-row]')?.dataset.popoverRow || '');
            this.panel.onpointerleave=()=>this.setHover('');
            this.panel.onfocusin=event=>this.setHover(event.target.closest('[data-popover-row]')?.dataset.popoverRow || '');
            this.panel.onfocusout=event=>{if(!this.panel.contains(event.relatedTarget))this.setHover('');};
            this.panel.onwheel=event=>event.stopPropagation();instances.add(this);this.render();
        }
        get open(){return Boolean(this.s.layerPanelOpen);}
        contains(target){return this.o.board.contains(target) || this.panel.contains(target) || Boolean(this.o.controls?.contains(target));}
        setOpen(value){
            if(value && this.o.blocked())return;
            if(value)instances.forEach(other=>{if(other!==this)other.setOpen(false);});
            this.s.layerPanelOpen=value;this.setHover('');this.render();this.o.onDisclosure(value);
        }
        toggle(){this.setOpen(!this.open);}
        render(){
            const rows=layers(this.s.doc),scroll=this.panel.querySelector('.layer-popover-list')?.scrollTop || 0;
            this.panel.innerHTML=`<header>${esc(t('layers'))} <span>${rows.length}</span></header><div class="layer-popover-list" role="list" aria-label="${esc(t('layers'))}">${rows.map(layer=>
                `<div class="layer-popover-row ${layer.visible?'':'is-hidden'} ${layer.id===this.o.selected()?'is-selected':''}" data-popover-row="${esc(layer.id)}" role="listitem">
                <button type="button" class="layer-popover-select" aria-label="${esc(t('selectLayer'))} ${esc(layer.name)}" title="${esc(layer.name)}">
                <span class="layer-popover-thumbnail">${layer.thumbnailUrl?`<img src="${esc(layer.thumbnailUrl)}" alt="" draggable="false">`:icon('type')}</span><span class="layer-popover-name">${esc(layer.name)}</span></button>
                <button type="button" class="layer-popover-visibility" data-popover-visible aria-label="${esc(t(layer.visible?'hide':'showOnly'))} ${esc(layer.name)}" aria-pressed="${layer.visible}">${icon(layer.visible?'eye':'eye-off')}</button></div>`).join('')}
                ${rows.length?'':`<p class="layer-popover-empty">${esc(t('emptyHint'))}</p>`}</div>`;
            this.panel.querySelector('.layer-popover-list').scrollTop=scroll;
            root.lucide?.createIcons({root:this.panel});this.layout();
        }
        setHover(id){
            this.hoveredLayerId=id;this.panel.querySelectorAll('[data-popover-row]').forEach(row=>row.classList.toggle('is-hovered',row.dataset.popoverRow===id));this.layoutHover();
        }
        layoutHover(){
            const layer=this.s.doc.layers.find(item=>item.id===this.hoveredLayerId),doc=this.s.doc;
            this.hover.hidden=!this.open || !layer?.visible || this.o.blocked();if(this.hover.hidden)return;
            const scale=this.o.board.clientWidth/doc.width;
            Object.assign(this.hover.style,{left:layer.x*scale+'px',top:layer.y*scale+'px',width:layer.width*scale+'px',height:layer.height*scale+'px',transform:`rotate(${layer.rotation || 0}deg)`});
        }
        layout(){
            const visible=this.open&&!this.o.blocked();this.panel.classList.toggle('is-open',visible);this.panel.setAttribute('aria-hidden',String(!visible));this.panel.inert=!visible;
            if(visible){const r=this.o.board.getBoundingClientRect(),p=position(r,{width:this.panel.offsetWidth,height:this.panel.offsetHeight},{width:innerWidth,height:innerHeight});Object.assign(this.panel.style,{left:p.left+'px',top:p.top+'px'});}
            this.layoutHover();
        }
        destroy(){instances.delete(this);this.panel.remove();this.hover.remove();}
    }
    if(typeof document!=='undefined'){
        let down;
        document.addEventListener('pointerdown',event=>{down=event.button===0?{x:event.clientX,y:event.clientY,target:event.target,pointerId:event.pointerId}:null;},true);
        document.addEventListener('pointerup',event=>{
            const start=down;down=null;if(!start || start.pointerId!==event.pointerId || Math.hypot(event.clientX-start.x,event.clientY-start.y)>5)return;
            instances.forEach(popover=>{if(popover.open&&!popover.contains(start.target)&&!popover.contains(event.target)){
                popover.setOpen(false);popover.o.onOutside(event.target);
            }});
        },true);
        document.addEventListener('pointercancel',()=>{down=null;},true);
        document.addEventListener('keydown',event=>{if(event.key==='Escape'&&[...instances].some(p=>p.open&&!p.o.blocked())){instances.forEach(p=>p.setOpen(false));event.preventDefault();event.stopImmediatePropagation();}},true);
    }
    const api={Popover,layers,position};root.CanvasLayerPopover=api;if(typeof module!=='undefined')module.exports=api;
})(typeof window!=='undefined'?window:globalThis);
