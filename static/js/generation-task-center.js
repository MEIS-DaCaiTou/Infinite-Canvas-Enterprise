/* Personal durable receipts inside the existing canvas log panel. No generation endpoint. */
(function(root){
    'use strict';
    const tr=(zh,en)=>root.StudioI18n?.lang?.()==='en'?en:zh;
    const esc=value=>String(value ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const labels={queued:'排队中',running:'运行中',succeeded:'已完成',failed:'明确失败',cancelled:'已取消',unknown:'待核对',partial:'部分结果',unavailable:'记录不可读'};
    const attemptLabels={...labels,started:'平台已创建',submitting:'正在向供应商提交',accepted:'供应商已受理',generated:'待归档',querying:'核对中',manual:'需人工核对'};
    const label=value=>attemptLabels[value] || value;
    function errorMessage(data){
        const detail=data?.detail;
        if(typeof detail==='string'&&detail)return detail;
        const code=detail?.code||data?.code;
        if(code==='DEPARTMENT_SCHEMA_UPGRADE_REQUIRED')return tr(
            '开发实例数据库尚未完成版本迁移，请联系管理员完成迁移后再试。',
            'The instance database needs a schema upgrade. Ask the administrator to complete it before retrying.');
        if(typeof detail?.message==='string'&&detail.message)return detail.message;
        if(typeof data?.error==='string'&&data.error)return data.error;
        const message=tr('请求暂不可用，请稍后重试','The request is temporarily unavailable. Please try again.');
        return typeof code==='string'&&/^[A-Z][A-Z0-9_]+$/.test(code)?message+' ('+code+')':message;
    }
    async function json(url,options={}){
        const response=await fetch(url,{cache:'no-store',...options});
        if(!response.ok){
            if(response.status===401)throw new Error('请通过企业入口登录后查看生成任务');
            const data=await response.json().catch(()=>({}));throw new Error(errorMessage(data));
        }
        return response.json();
    }
    const date=value=>value?new Date(value*1000).toLocaleString():'未记录';
    // Advisory only. The server still makes and persists the authoritative
    // selection at acceptance; this never carries or changes credentials.
    const sourceRequests=new Map(), sourceHints=new Set();
    async function authorizedSource(providerId){
        if(!sourceRequests.has(providerId)){
            const request=json('/enterprise/api/business/source-preview?'+new URLSearchParams({provider_id:providerId}))
                .finally(()=>sourceRequests.delete(providerId));
            sourceRequests.set(providerId,request);
        }
        return sourceRequests.get(providerId);
    }
    root.CallSourceHint={preview:authorizedSource,async update(element, provider, silent=false){
        if(!element)return;
        element._sourceHintProvider=provider;sourceHints.add(element);
        const token=Symbol();element._sourceHintToken=token;
        if(!provider){element.textContent='调用来源：请先选择可用平台';return;}
        if(provider.managed_source_supported!==true){
            element.textContent='调用来源：此平台未接通渠道密钥';return;
        }
        if(!silent)element.textContent='正在读取预计调用来源…';
        try{
            const result=await authorizedSource(provider.id);
            if(element._sourceHintToken!==token)return;
            if(result.state==='available') element.textContent=`预计调用：${result.scope==='department'?'部门专用':'公司共享'} · ${result.name}（实际以任务受理为准）`;
            else if(result.state==='not_authorized') element.textContent='该平台已配置渠道密钥，但当前账号没有可用授权，请在对应密钥的“授权员工”中核对';
            else if(result.state==='legacy') element.textContent='此平台未配置渠道密钥，沿用原平台配置（实际以任务受理为准）';
            else element.textContent='调用来源暂不可确认，请稍后刷新';
        }catch(_error){if(element._sourceHintToken===token)element.textContent='调用来源暂不可读，请稍后刷新';}
    }};
    function refreshSourceHints(){
        if(typeof document !== 'undefined' && document.visibilityState==='hidden')return;
        for(const element of sourceHints){
            if(!element.isConnected){sourceHints.delete(element);continue;}
            root.CallSourceHint.update(element,element._sourceHintProvider,true);
        }
    }
    if(typeof document !== 'undefined'){
        document.addEventListener('visibilitychange',refreshSourceHints);
        root.addEventListener('focus',refreshSourceHints);
        root.setInterval(refreshSourceHints,10000);
    }
    function attach({modalId,listId,createPrompt,previewMedia,canvasContext,addResult,tasksOnly=false}){
        const modal=document.getElementById(modalId),logs=document.getElementById(listId);
        if(!modal || !logs)return;
        const tabs=document.createElement('div');tabs.className='generation-task-tabs';tabs.setAttribute('role','tablist');
        tabs.innerHTML='<button type="button" role="tab" aria-selected="true" data-view="logs">生成日志</button><button type="button" role="tab" aria-selected="false" data-view="tasks">生成任务</button><span>仅显示本人任务</span>';
        const pane=document.createElement('div');pane.className='generation-task-pane';pane.hidden=true;
        pane.innerHTML='<div class="generation-task-filters"><select aria-label="任务状态"><option value="">全部状态</option>'+Object.entries(labels).map(([key,label])=>`<option value="${key}">${label}</option>`).join('')+'</select><select aria-label="任务类型"><option value="">全部类型</option><option value="canvas_image">API 图片</option><option value="canvas_comfy">ComfyUI</option><option value="canvas_video">API 视频</option><option value="canvas_llm">LLM 文本</option><option value="canvas_audio">角色语音</option></select><button type="button" data-refresh>刷新</button></div><div class="generation-task-status" role="status"></div><div class="generation-task-list"></div><button type="button" class="generation-task-more" hidden>查看更早任务</button>';
        if(!tasksOnly) logs.before(tabs);
        logs.after(pane);
        const list=pane.querySelector('.generation-task-list'),notice=pane.querySelector('[role=status]'),more=pane.querySelector('.generation-task-more');
        const filters=pane.querySelectorAll('select'),details=new Map();
        let rows=[],cursor=null,view='logs',epoch=0,timer=null,expanded='',loading=false,pending=false,openingView='logs',linkedTask='';
        function stop(){clearTimeout(timer);timer=null;}
        function schedule(){
            stop();
            if(view==='tasks' && modal.classList.contains('open') && rows.some(row=>['queued','running'].includes(row.status) || ['querying','waiting'].includes(row.auto_recovery?.status)))timer=setTimeout(()=>load(),5000);
        }
        function draw(){
            list.innerHTML=rows.length?rows.map(row=>`<article class="generation-task-row"><div class="generation-task-row-head"><div><span class="generation-task-badge" data-state="${esc(row.status)}">${esc(labels[row.status] || row.status)}</span><strong>${esc(row.workflow || row.model || row.provider || '生成任务')}</strong><p>${esc(date(row.created_at))} · ${esc(row.provider || row.type || '')} · ${Number(row.output_count || 0)} 个结果</p></div><button type="button" data-detail="${esc(row.id)}" ${row.status==='unavailable'?'disabled':''}>${expanded===row.id?'收起':'详情'}</button></div>${expanded===row.id?'<div class="generation-task-detail"></div>':''}</article>`).join(''):'<div class="log-empty">暂无匹配任务；此前没有持久回执的历史任务无法补录。</div>';
            list.querySelectorAll('[data-detail]').forEach(button=>button.onclick=async()=>{
                expanded=expanded===button.dataset.detail?'':button.dataset.detail;draw();if(expanded)await detail(expanded);
            });
            if(expanded && details.has(expanded))drawDetail(details.get(expanded));
            more.hidden=!cursor;
        }
        async function detail(id){
            const token=epoch;
            try{
                const data=await json('/enterprise/api/me/generation-tasks/'+encodeURIComponent(id));
                if(token!==epoch)return;
                details.set(id,data);
                if(id===linkedTask && !rows.some(row=>row.id===id)){rows.unshift(data);draw();}
                else if(expanded===id)drawDetail(data);
            }catch(error){if(token===epoch)notice.textContent=error.message;}
        }
        function drawDetail(data){
            const container=list.querySelector('.generation-task-detail');if(!container)return;
            const query=data.reconciliation;
            const automatic=data.auto_recovery;
            const autoLabels={querying:'自动续查中',waiting:'等待自动续查',manual:'自动续查已暂停，需要人工核对',complete:'自动续查已结束'};
            const prepared=data.image_preparation;
            const referenceDetails=(prepared?.items || []).map(item=>{
                const dimensions=item.source_width && item.source_height && item.width && item.height;
                const action=item.transport==='url' ? tr('远程 URL 直传，未读取尺寸','Remote URL; dimensions not inspected')
                    : item.processing==='original' ? tr('原图直传','Original file')
                    : item.processing==='resized' ? tr('超限缩小','Resized to input limits')
                    : item.processing==='converted' ? tr('重新编码／方向校正，分辨率保持','Re-encoded/oriented; resolution retained')
                    : dimensions && (item.source_width!==item.width || item.source_height!==item.height) ? tr('已缩小（历史记录）','Resized (historical record)')
                    : dimensions ? tr('尺寸保持','Resolution retained') : tr('历史记录未提供尺寸','Dimensions not recorded');
                const reasons={model_pixels:tr('模型输入总像素限制','Model input pixel limit'),model_edge:tr('模型输入边长限制','Model input edge limit'),model_file_bytes:tr('模型输入文件体积限制','Model input file limit'),format:tr('输入格式转换','Input format conversion'),orientation:tr('EXIF 方向校正','EXIF orientation correction')};
                return `<div><span>${esc(tr('输入图','Input')+' '+(item.index+1)+' · '+action)}</span>
                    ${dimensions?`<small>${esc(tr('原始','Original')+' '+item.source_width+' × '+item.source_height+' → '+tr('提交','Submitted')+' '+item.width+' × '+item.height)}${item.mime?' · '+esc(item.mime.replace('image/','').toUpperCase()):''}${item.alpha?' · Alpha':''}</small>`:''}
                    ${item.reasons?.length?`<small>${item.reasons.map(reason=>esc(reasons[reason] || reason)).join(' · ')}</small>`:''}</div>`;
            }).join('');
            const attempts=(data.attempts || []).map(item=>{
                const usage=item.reported_usage || {};
                const counts=Object.entries(usage).filter(([key])=>!['reported_cost','currency'].includes(key));
                return `<div><span>子请求 ${item.index+1} · ${esc(label(item.status))}</span>
                    <small>${esc(item.provider || '')} · ${esc(item.model || '')}</small>
                    <code>${esc(item.upstream_task_id ? '供应商任务 ID：'+item.upstream_task_id :
                        data.type === 'online-image' && item.status === 'succeeded'
                            ? '已返回图片；此回执未记录供应商异步任务 ID' : '未取得供应商任务 ID')}</code>
                    ${item.started_at?`<small>提交 ${esc(date(item.started_at))}${item.accepted_at?' · 受理 '+esc(date(item.accepted_at)):''}${item.finished_at?' · 结束 '+esc(date(item.finished_at)):''}</small>`:''}
                    ${item.provider_request_id?`<code>供应商请求追踪 ID：${esc(item.provider_request_id)}</code>`:''}
                    ${item.error?`<small>${esc(item.error)}</small>`:''}
                    ${counts.length?`<small>供应商报告用量：${counts.map(([key,value])=>`${esc(key)} ${esc(value)}`).join(' · ')}</small>`:''}
                    ${usage.reported_cost!==undefined?`<small>供应商报告费用 ${esc(usage.reported_cost)} ${esc(usage.currency || '（币种未提供）')}，尚非平台结算</small>`:''}</div>`;
            }).join('');
            container.innerHTML=`<div class="generation-task-id">平台任务 ID：${esc(data.id)}</div>
                ${data.queue_released?'<p class="generation-task-note">管理员已释放该任务占用名额，原任务记录仍保留。</p>':''}
                <p class="generation-task-note">调用密钥：${data.call_source ? esc((data.call_source.scope === 'department' ? '部门专用' : '公司共享') + ' · ' + (data.call_source.source_name || '未命名来源')) : '未记录渠道密钥来源'}</p>
                ${prepared?`<p class="generation-task-note">${esc(tr(`参考图 ${prepared.count} 张，原文件 ${(prepared.source_bytes/1048576).toFixed(2)} MiB → 提交副本 ${(prepared.prepared_bytes/1048576).toFixed(2)} MiB；原素材保留`,`References: ${prepared.count}; ${(prepared.source_bytes/1048576).toFixed(2)} MiB originals → ${(prepared.prepared_bytes/1048576).toFixed(2)} MiB submission copies; originals retained`))}</p>`:''}
                ${referenceDetails?`<div class="generation-task-attempts generation-task-references">${referenceDetails}</div>`:''}
                ${data.error?`<p class="generation-task-error">${esc(data.error)}</p>`:''}
                <div class="generation-task-attempts">${attempts}</div>
                <p class="generation-task-note">${esc(data.cost_note || '')}</p>
                ${query?`<p class="generation-task-note">最近核对：${esc(label(query.status))} · ${esc(date(query.finished_at || query.started_at))} · 共 ${query.count || 0} 次</p>`:''}
                ${automatic?`<p class="generation-task-note">${esc(autoLabels[automatic.status] || automatic.status)}${automatic.next_query_at?' · 下次 '+esc(date(automatic.next_query_at)):''}${automatic.reason?' · '+esc(automatic.reason):''}</p>`:''}
                <div class="generation-task-source">
                    <span>${esc(data.source?.available ? '来源：'+data.source.title : data.source?.message || '此历史任务未记录来源画布')}</span>
                    ${data.source?.available?'<button type="button" data-open-source>定位原画布</button>':''}
                    ${data.source?.available && data.source.message?`<small>${esc(data.source.message)}</small>`:''}
                </div>
                <div class="generation-task-results"></div>
                ${data.type==='comfy'&&(data.can_cancel||data.cancellation_pending)?'<button type="button" class="generation-task-cancel" '+(data.cancellation_pending?'disabled':'')+'>'+(data.cancellation_pending?'等待取消确认':'取消该任务')+'</button><p class="generation-task-note">取消按原任务 ID 执行，与画布输出卡片是否存在无关。</p>':''}
                ${data.can_query?'<button type="button" class="generation-task-query">'+(data.type==='llm'?'恢复已接收文本':'继续查询原任务')+'</button>':data.status==='unknown'?'<p class="generation-task-note">当前没有可安全续查的受理身份，请核对供应商记录；不会自动重新生成。</p>':''}`;
            const cancelButton=container.querySelector('.generation-task-cancel');
            if(cancelButton&&!data.cancellation_pending)cancelButton.onclick=async()=>{
                if(cancelButton.disabled)return;
                const token=epoch;cancelButton.disabled=true;notice.textContent='正在取消原任务…';
                try{
                    const response=await json('/enterprise/api/me/comfy-tasks/'+encodeURIComponent(data.id)+'/cancel',{method:'POST'});
                    if(token===epoch){await load();notice.textContent=response.message || '取消请求已受理，正在核对原任务';}
                }catch(error){if(token===epoch){notice.textContent=error.message;cancelButton.disabled=false;}}
            };
            const sourceButton=container.querySelector('[data-open-source]');
            if(sourceButton)sourceButton.onclick=async()=>{
                const token=epoch;sourceButton.disabled=true;
                try{
                    const fresh=await json('/enterprise/api/me/generation-tasks/'+encodeURIComponent(data.id));
                    if(token!==epoch || expanded!==data.id)return;
                    if(!fresh.source?.available)throw new Error(fresh.source?.message || '来源画布不可访问');
                    root.location.assign(fresh.source.url);
                }catch(error){if(token===epoch)notice.textContent=error.message;}
                finally{sourceButton.disabled=false;}
            };
            const results=container.querySelector('.generation-task-results');
            for(const item of data.items || []){
                const card=document.createElement('div');card.className='generation-task-result';results.append(card);
                if(item.kind==='text'){
                    const button=document.createElement('button');button.type='button';button.className='generation-task-text';
                    button.innerHTML=ComfyOutputs.card(item);button.onclick=()=>ComfyOutputs.open(item,{createPrompt});card.append(button);
                }else{
                    const link=document.createElement('a');link.href=item.url;link.target='_blank';link.rel='noopener';link.className='generation-task-media';
                    if(item.kind==='image') {const image=document.createElement('img');image.src=item.url;image.alt=item.name || '生成结果';link.append(image);}
                    else link.textContent=item.name || item.kind || '查看结果';
                    if(previewMedia && ['image','video'].includes(item.kind))link.onclick=event=>{event.preventDefault();previewMedia(item);};
                    card.append(link);
                }
                if(addResult && canvasContext && ['image','video','audio','text'].includes(item.kind)){
                    const button=document.createElement('button');button.type='button';button.textContent='放入当前画布';card.append(button);
                    button.onclick=async()=>{
                        const token=epoch,context=canvasContext();button.disabled=true;
                        try{
                            if(!context?.id)throw new Error('请先打开目标画布');
                            const fresh=await json('/enterprise/api/me/generation-tasks/'+encodeURIComponent(data.id)+'?'+new URLSearchParams({target_canvas_id:context.id}));
                            const found=fresh.items?.find(value=>value.url===item.url && value.kind===item.kind && (value.result_id || value.url)===(item.result_id || item.url));
                            if(!fresh.reuse_allowed || !found)throw new Error('结果已不可访问，请刷新任务记录');
                            const value={...found};if(value.kind==='text')value.text=await ComfyOutputs.text(value);
                            if(token!==epoch || expanded!==data.id || !context.isCurrent())return;
                            await addResult(value,fresh);notice.textContent='已放入当前画布，可继续连线使用';
                        }catch(error){if(token===epoch)notice.textContent=error.message;}
                        finally{button.disabled=false;}
                    };
                }
            }
            const queryButton=container.querySelector('.generation-task-query');
            if(queryButton)queryButton.onclick=async()=>{
                const token=epoch;queryButton.disabled=true;notice.textContent='正在核对原任务，不会重新生成…';
                try{
                    const url=data.type==='comfy'?'/api/canvas-comfy-tasks/'+encodeURIComponent(data.id)+'?resume=true':(data.type==='llm'?'/api/canvas-llm-tasks/':data.type==='video'?'/api/canvas-video-tasks/':'/api/canvas-image-tasks/')+encodeURIComponent(data.id)+'/reconcile';
                    await json(url,data.type==='comfy'?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
                    if(token===epoch){notice.textContent='已查询原任务';await load();}
                }catch(error){if(token===epoch){notice.textContent=error.message;queryButton.disabled=false;}}
            };
            root.lucide?.createIcons();
        }
        async function load(append=false){
            if(loading){pending=true;return;}
            loading=true;more.disabled=true;const token=epoch;stop();notice.textContent='读取任务记录…';
            const params=new URLSearchParams({status:filters[0].value,kind:filters[1].value,limit:'30'});
            if(append && cursor)params.set('cursor',cursor);
            try{
                const data=await json('/enterprise/api/me/generation-tasks?'+params);
                if(token!==epoch)return;
                rows=append?[...rows,...data.items]:data.items;cursor=data.next_cursor;
                notice.textContent=data.scan_limited?'已检索本批记录，可继续查看更早任务':'任务记录保存在服务器；查询不会重新生成';draw();
                if(expanded && (expanded===linkedTask || rows.some(row=>row.id===expanded)))await detail(expanded);
            }catch(error){if(token===epoch)notice.textContent=error.message;}
            finally{
                loading=false;more.disabled=false;
                if(pending){pending=false;if(view==='tasks' && modal.classList.contains('open'))load();}
                else if(token===epoch)schedule();
            }
        }
        function select(next){
            view=next;epoch++;stop();logs.hidden=next==='tasks';pane.hidden=next!=='tasks';
            modal.querySelector('.log-panel')?.classList.toggle('generation-task-active',next==='tasks');
            tabs.querySelectorAll('button').forEach(button=>button.setAttribute('aria-selected',String(button.dataset.view===next)));
            if(next==='tasks')load();
        }
        tabs.querySelectorAll('button').forEach(button=>button.onclick=()=>select(button.dataset.view));
        filters.forEach(filter=>filter.onchange=()=>{epoch++;expanded='';load();});
        pane.querySelector('[data-refresh]').onclick=()=>load();more.onclick=()=>load(true);
        root.GenerationTaskCenter.openTasks=({kind='',taskId=''}={})=>{
            filters[0].value='';filters[1].value=kind;expanded=linkedTask=taskId;
            if(modal.classList.contains('open'))select('tasks');
            else {openingView='tasks';modal.classList.add('open');}
        };
        new MutationObserver(()=>{if(!modal.classList.contains('open')){epoch++;stop();}else {select(openingView);openingView='logs';}}).observe(modal,{attributes:true,attributeFilter:['class']});
        const reuseTask=canvasContext && new URLSearchParams(root.location.search).get('reuse_task');
        if(reuseTask)root.GenerationTaskCenter.openTasks({kind:'canvas_image',taskId:reuseTask});
    }
    root.GenerationTaskCenter={attach};
})(window);
