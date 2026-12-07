'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function makeClassList(initial = []) {
    const set = new Set(initial);
    return {
        add: (...names) => names.forEach(n => set.add(n)),
        remove: (...names) => names.forEach(n => set.delete(n)),
        toggle: (name, force) => {
            if (force === undefined) {
                if (set.has(name)) { set.delete(name); return false; }
                set.add(name); return true;
            }
            if (force) set.add(name); else set.delete(name);
            return Boolean(force);
        },
        contains: (name) => set.has(name),
    };
}

function makeFakeElement(tagName = 'div') {
    const children = [];
    const attrs = {};
    const listeners = {};
    const el = {
        tagName: tagName.toUpperCase(),
        style: {},
        dataset: {},
        classList: makeClassList(),
        children,
        setAttribute: (k, v) => { attrs[k] = String(v); },
        getAttribute: (k) => attrs[k] ?? null,
        appendChild: (c) => { children.push(c); return c; },
        remove: () => {},
        addEventListener: (type, fn) => { (listeners[type] ||= []).push(fn); },
        querySelector: () => null,
        querySelectorAll: () => [],
        getBoundingClientRect: () => ({ left: 20, bottom: 80, width: 120, height: 32 }),
    };
    return el;
}

async function testWorkspaceScopeUiReadOnlyStateAndFetchGuard() {
    const dispatched = [];
    const rawFetchCalls = [];
    const rootListeners = {};
    const docListeners = {};
    const bodyEl = makeFakeElement('body');
    const htmlEl = makeFakeElement('html');

    const fakeFetch = async (url, init = {}) => {
        rawFetchCalls.push({ url: String(url), method: String(init.method || 'GET').toUpperCase(), headers: init.headers || {} });
        if (String(url).includes('/enterprise/api/workspace/context')) {
            return new Response(JSON.stringify({
                schema_v5_ready: true,
                user_id: 'u_mgr',
                department_id: 'dept_design',
                department_name: '设计部',
                is_dept_manager: true,
                is_system_admin: false,
            }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        if (String(url).includes('/enterprise/api/workspace/canvases/pub_dept_1/access')) {
            return new Response(JSON.stringify({
                enterprise_scope: 'department',
                enterprise_department_id: 'dept_design',
                enterprise_department_name: '设计部',
                default_read_only: true,
                can_edit: true,
                can_maintain_template: true,
                can_custody_edit: false,
                can_save_copy: true,
            }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    };

    const windowObj = {
        location: { origin: 'http://127.0.0.1:8000', href: 'http://127.0.0.1:8000/static/smart-canvas.html?id=pub_dept_1', search: '?id=pub_dept_1' },
        innerWidth: 1280,
        fetch: fakeFetch,
        confirm: () => true,
        addEventListener: (t, fn) => { (rootListeners[t] ||= []).push(fn); },
        removeEventListener: () => {},
        dispatchEvent: (evt) => {
            dispatched.push(evt);
            (rootListeners[evt.type] || []).forEach(fn => fn(evt));
            return true;
        },
        history: { replaceState: () => {} },
    };

    const documentObj = {
        documentElement: htmlEl,
        body: bodyEl,
        createElement: makeFakeElement,
        getElementById: (id) => bodyEl.children.find(c => c.id === id) || null,
        addEventListener: (t, fn) => { (docListeners[t] ||= []).push(fn); },
    };

    class FakeCustomEvent {
        constructor(type, init = {}) {
            this.type = type;
            this.detail = init.detail;
        }
    }

    const ctx = vm.createContext({
        window: windowObj,
        document: documentObj,
        fetch: (...args) => windowObj.fetch(...args),
        CustomEvent: FakeCustomEvent,
        Response,
        Headers,
        URL,
        URLSearchParams,
        sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        setTimeout,
        clearTimeout,
        console,
    });
    windowObj.window = windowObj;

    const src = fs.readFileSync(path.join(__dirname, '../../static/js/workspace-scope-ui.js'), 'utf8');
    vm.runInContext(src, ctx);

    const ui = windowObj.WorkspaceScopeUI;
    assert.ok(ui && typeof ui.applyCanvasAccessState === 'function');
    assert.ok(typeof ui.isCanvasReadOnly === 'function');

    const access = await ui.mountCanvasAccessBar('pub_dept_1', { kind: 'smart', titleGetter: () => '部门公共模板' });
    assert.equal(access.default_read_only, true);
    assert.equal(ui.isCanvasReadOnly(), true);
    assert.equal(htmlEl.classList.contains('ice-canvas-readonly'), true);
    assert.equal(bodyEl.classList.contains('ice-canvas-readonly'), true);
    assert.ok(dispatched.some(e => e.type === 'ice-canvas-readonly-change' && e.detail.readOnly === true));

    // 只读态下的 /touch 必须静默返回 200 且不发真实请求、不弹出提示条
    const rawCountBeforeTouch = rawFetchCalls.length;
    const touchRes = await windowObj.fetch('/api/canvases/pub_dept_1/touch', { method: 'POST' });
    assert.equal(touchRes.status, 200);
    assert.equal((await touchRes.json()).readonly_noop, true);
    assert.equal(rawFetchCalls.length, rawCountBeforeTouch);
    assert.equal(bodyEl.children.some(c => c.id === 'iceReadOnlyGuideNotice'), false);

    // 只读态下直接 PUT 保存与生图任务提交被拦截返回 403 且触发引导气泡
    const putBlocked = await windowObj.fetch('/api/canvases/pub_dept_1', { method: 'PUT', body: '{}' });
    assert.equal(putBlocked.status, 403);
    assert.equal((await putBlocked.json()).readonly_blocked, true);
    assert.equal(bodyEl.children.some(c => c.id === 'iceReadOnlyGuideNotice'), true);

    const taskBlocked = await windowObj.fetch('/api/canvas-image-tasks', { method: 'POST', body: '{}' });
    assert.equal(taskBlocked.status, 403);

    const segBlocked = await windowObj.fetch('/api/image-segmentation', { method: 'POST', body: '{}' });
    assert.equal(segBlocked.status, 403);

    // 只读态下允许导出工作流与资产校验
    const exportRes = await windowObj.fetch('/api/canvas-workflows/export', { method: 'POST', body: '{}' });
    assert.equal(exportRes.status, 200);

    // 显式解锁维护编辑后，PUT /api/canvases/pub_dept_1 自动携带 X-Enterprise-Edit-Unlock: 1
    ui.applyCanvasAccessState(access, { readOnly: false, unlocked: true });
    assert.equal(ui.isCanvasReadOnly(), false);
    assert.equal(htmlEl.classList.contains('ice-canvas-readonly'), false);
    const putUnlocked = await windowObj.fetch('/api/canvases/pub_dept_1', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
    });
    assert.equal(putUnlocked.status, 200);
    const lastCall = rawFetchCalls[rawFetchCalls.length - 1];
    assert.equal(lastCall.headers['X-Enterprise-Edit-Unlock'], '1');
}

function extractFunctionSource(source, signature) {
    const start = source.indexOf(signature);
    assert.ok(start >= 0, `未找到函数定义: ${signature}`);
    const bodyStart = source.indexOf('{', start);
    let depth = 0;
    let inStr = '';
    let escaped = false;
    for (let i = bodyStart; i < source.length; i++) {
        const ch = source[i];
        if (inStr) {
            if (escaped) { escaped = false; continue; }
            if (ch === '\\') { escaped = true; continue; }
            if (ch === inStr) inStr = '';
            continue;
        }
        if (ch === '"' || ch === "'" || ch === '`') { inStr = ch; continue; }
        if (ch === '{') depth++;
        else if (ch === '}') {
            depth--;
            if (depth === 0) return source.slice(start, i + 1);
        }
    }
    throw new Error(`函数括号未闭合: ${signature}`);
}

function testSmartReadOnlyProvenanceAndClassification() {
    const smartSrc = fs.readFileSync(path.join(__dirname, '../../static/js/smart-canvas.js'), 'utf8').replace(/\r\n/g, '\n');
    const snippets = [
        extractFunctionSource(smartSrc, 'function smartNodeHasCreationProcess(node){'),
        extractFunctionSource(smartSrc, 'function smartNodeProcessBadge(node){'),
        extractFunctionSource(smartSrc, 'function smartReadOnlyReferenceImagesFor(node){'),
        extractFunctionSource(smartSrc, 'function computeSmartSelectionLineage(selectedList){'),
    ].join('\n\n');

    const rawMaterialNode = {
        id: 'n_raw',
        type: 'smart-image',
        images: [{ url: '/assets/raw_sweater.jpg', name: '毛衣原图.jpg' }],
    };
    const genMidNode = {
        id: 'n_gen_mid',
        type: 'smart-image',
        runPrompt: '柔光棚拍冬日羊绒毛衣',
        runSettings: { engine: 'api', apiKind: 'image', provider_id: 'p_jimeng', model: 'seedream-5.0' },
        runInputRefs: [{ url: '/assets/raw_sweater.jpg', name: '毛衣原图.jpg' }],
        images: [{ url: '/output/mid_result.jpg', name: '中间图.jpg' }],
    };
    const genVideoNode = {
        id: 'n_video_final',
        type: 'smart-image',
        runPrompt: '镜头缓慢推近展示针织细节',
        runSettings: { engine: 'api', apiKind: 'video', videoProvider: 'jimeng', videoModel: 'seedance-2.0' },
        runInputRefs: [
            { url: '/output/mid_result.jpg', name: '中间图.jpg', role: 'first_frame' },
            { url: '/assets/audio_bgm.mp3', name: '配乐.mp3', kind: 'audio' },
        ],
        images: [{ url: '/output/final_video.mp4', name: '视频12.mp4', kind: 'video' }],
    };
    const siblingNode = {
        id: 'n_sibling',
        type: 'smart-image',
        nodeEditSource: { nodeId: 'n_gen_mid', image: { url: '/output/mid_result.jpg' } },
        images: [{ url: '/output/sibling_edit.jpg' }],
    };

    const ctx = vm.createContext({
        window: { __iceCanvasReadOnly: true },
        isSmartCanvasReadOnly: () => true,
        smartGroupScopeId: () => '',
        mediaKindForItem: (item) => String(item?.kind || '').toLowerCase() === 'video' ? 'video' : 'image',
        imagesForNode: (node) => node?.images || [],
        nodes: [rawMaterialNode, genMidNode, genVideoNode, siblingNode],
        canvas: {
            connections: [
                { from: 'n_raw', to: 'n_gen_mid', kind: 'input' },
                { from: 'n_gen_mid', to: 'n_video_final', kind: 'flow' },
                { from: 'n_gen_mid', to: 'n_sibling', kind: 'flow' },
            ],
        },
    });
    vm.runInContext(snippets, ctx);

    // 1. 纯上传参考图不应展开空的生成制作栏；AI 生成/局部编辑节点应展开
    assert.equal(ctx.smartNodeHasCreationProcess(rawMaterialNode), false);
    assert.equal(ctx.smartNodeHasCreationProcess(genMidNode), true);
    assert.equal(ctx.smartNodeHasCreationProcess(genVideoNode), true);
    assert.equal(ctx.smartNodeHasCreationProcess(siblingNode), true);
    assert.equal(ctx.smartNodeProcessBadge(genMidNode), 'AI 图片生成');
    assert.equal(ctx.smartNodeProcessBadge(genVideoNode), 'AI 视频生成');
    assert.equal(ctx.smartNodeProcessBadge(siblingNode), '局部智能编辑');

    // 2. 只读回顾参考图只包含当时实际提交的输入参考，绝不把自身成品图塞进输入参考里
    const midRefs = Array.from(ctx.smartReadOnlyReferenceImagesFor(genMidNode)).map(r => r.url);
    assert.deepEqual(midRefs, ['/assets/raw_sweater.jpg']);
    assert.equal(midRefs.includes('/output/mid_result.jpg'), false);

    const videoRefs = Array.from(ctx.smartReadOnlyReferenceImagesFor(genVideoNode)).map(r => r.url);
    assert.deepEqual(videoRefs, ['/output/mid_result.jpg', '/assets/audio_bgm.mp3']);
    assert.equal(videoRefs.includes('/output/final_video.mp4'), false);

    // 3. 蓝色上游溯源链：点击 n_video_final 时沿上游完整回溯 n_raw -> n_gen_mid -> n_video_final，不误亮旁支 n_sibling
    const lineageFinal = ctx.computeSmartSelectionLineage(['n_video_final']);
    assert.equal(lineageFinal.active, true);
    assert.equal(lineageFinal.upstreamEdgeKeys.has('n_gen_mid->n_video_final'), true);
    assert.equal(lineageFinal.upstreamEdgeKeys.has('n_raw->n_gen_mid'), true);
    assert.equal(lineageFinal.upstreamEdgeKeys.has('n_gen_mid->n_sibling'), false);
    assert.equal(lineageFinal.upstreamNodeIds.has('n_gen_mid'), true);
    assert.equal(lineageFinal.upstreamNodeIds.has('n_raw'), true);
    assert.equal(lineageFinal.upstreamNodeIds.has('n_sibling'), false);

    // 4. 点击纯上传参考素材 n_raw 时，下游引用连线高亮，便于一眼看到它被哪些节点使用
    const lineageRaw = ctx.computeSmartSelectionLineage(['n_raw']);
    assert.equal(lineageRaw.downstreamEdgeKeys.has('n_raw->n_gen_mid'), true);
    assert.equal(lineageRaw.upstreamEdgeKeys.size, 0);
}

function testCanvasReadOnlyContracts() {
    const smartSrc = fs.readFileSync(path.join(__dirname, '../../static/js/smart-canvas.js'), 'utf8');
    const smartHtml = fs.readFileSync(path.join(__dirname, '../../static/smart-canvas.html'), 'utf8');
    const classicSrc = fs.readFileSync(path.join(__dirname, '../../static/js/canvas.js'), 'utf8');
    const classicCss = fs.readFileSync(path.join(__dirname, '../../static/css/canvas.css'), 'utf8');
    const shelfSrc = fs.readFileSync(path.join(__dirname, '../../static/js/canvas-asset-shelf.js'), 'utf8');
    const layerNodeSrc = fs.readFileSync(path.join(__dirname, '../../static/js/canvas-layer-node.js'), 'utf8');
    const layerSurfaceSrc = fs.readFileSync(path.join(__dirname, '../../static/js/canvas-layer-surface.js'), 'utf8');
    const cssSrc = fs.readFileSync(path.join(__dirname, '../../static/css/workspace-scope-ui.css'), 'utf8');

    // 智能画布 HTML 结构：原生只读制作栏扩展槽位与锚定图层回放面板
    for (const marker of ['id="composerReadOnlyMeta"', 'id="roCopyPromptBtn"', 'id="roForkBtn"', 'id="roLayerPanel"']) {
        assert.ok(smartHtml.includes(marker), `smart-canvas.html 缺少只读回放容器: ${marker}`);
    }

    // 智能画布首帧同步、节点禁拖、原生 #composer 原地只读回放、蓝色上游溯源连线、图层画板回放与零写入并发保护
    const normalizedSmart = smartSrc.replace(/\r\n/g, '\n');
    for (const marker of [
        '_syncSmartCanvasReadOnlyState(data.enterprise_access);',
        "window.addEventListener('ice-canvas-readonly-change'",
        "composer.classList.add('open', 'ice-ro-composer');",
        'function smartNodeHasCreationProcess(node){',
        'function smartReadOnlyReferenceImagesFor(node){',
        'function renderSmartReadOnlyLayerPanel(node){',
        'function highlightSmartReadOnlyLayer(nodeId, layerId){',
        'function computeSmartSelectionLineage(selectedList){',
        "isRoUpstream ? 'conn-ro-upstream' : ''",
        'function persistActiveSmartSettings(){\n    if(typeof window !== \'undefined\' && window.__iceCanvasReadOnly) return;',
        'function savePromptDraftForCurrent(){\n    if(typeof window !== \'undefined\' && window.__iceCanvasReadOnly) return;',
        'function rememberRecentSmartSettings(source=settings, node=null){\n    if(typeof window !== \'undefined\' && window.__iceCanvasReadOnly) return;',
        'const cleanedDetachedInputs = _isRoOpen ? false : cleanupDetachedRunInputRefs();',
        'target.creationProcess = {',
        'if(isSmartCanvasReadOnly()){\n                if(e.detail >= 2) return;\n                e.preventDefault();\n                e.stopPropagation();\n                roLockedNodePress = {x:e.clientX, y:e.clientY, warned:false};',
        'if(isSmartCanvasReadOnly() && mode !== \'preview\') mode = \'preview\';',
        'if(isSmartCanvasReadOnly()){ notifySmartReadOnlyEdit(); return; }',
        'if(typeof window !== \'undefined\' && window.__iceCanvasReadOnly){notifySmartReadOnlyEdit();return false;}',
        'isReadOnly:()=>Boolean(typeof window !== \'undefined\' && window.__iceCanvasReadOnly),',
        'interactionBlocked:()=>smartLogModal.classList.contains(\'open\') || Boolean(typeof window !== \'undefined\' && window.__iceCanvasReadOnly),',
        'canvasNodeSmartEdit?.close?.(false);',
        'canvasLayerSeparation?.close?.();',
    ]) {
        assert.ok(normalizedSmart.includes(marker), `smart-canvas.js 缺少只读保护/回放片段: ${marker}`);
    }
    const roGateIdx = normalizedSmart.indexOf("if(isSmartCanvasReadOnly()){\n        notifySmartReadOnlyEdit();\n        return;\n    }\n    if(action === 'smart-edit')");
    assert.ok(roGateIdx > 0, 'smart-canvas.js 的 smart-edit/marketing/layers 入口必须位于只读拦截之后');

    // 图层节点与图层画布内联编辑只读锁
    const normalizedLayerNode = layerNodeSrc.replace(/\r\n/g, '\n');
    for (const marker of [
        '!adapter.isReadOnly?.()',
        'if(adapter.isReadOnly?.()){window.WorkspaceScopeUI?.notifyReadOnlyEdit?.();return;}',
        'Boolean(adapter.isReadOnly?.())',
    ]) {
        assert.ok(normalizedLayerNode.includes(marker), `canvas-layer-node.js 缺少只读保护片段: ${marker}`);
    }
    assert.ok(layerSurfaceSrc.includes('root.ondblclick=event=>{if(this.o.canInteract?!this.o.canInteract():this.o.canEdit&&!this.o.canEdit())return;'), 'canvas-layer-surface.js 缺少双击文本只读保护');

    // 普通画布首帧同步、节点禁拖、蓝色上游溯源连线、表单只读/禁用、并发零任务恢复保护
    const normalizedClassic = classicSrc.replace(/\r\n/g, '\n');
    for (const marker of [
        'if(typeof _syncClassicCanvasReadOnlyState === \'function\') _syncClassicCanvasReadOnlyState(data.enterprise_access);',
        'if(!(typeof window !== \'undefined\' && window.__iceCanvasReadOnly)) await touchCanvasOpened(canvas.id);',
        'roLockedClassicPress = {sx:e.clientX, sy:e.clientY, node, warned:false};',
        'function computeClassicSelectionLineage(){',
        "link-ro-upstream",
        'if(!(typeof window !== \'undefined\' && window.__iceCanvasReadOnly)) resumeCanvasImageTasks();',
        'const retainedDraft = Boolean(typeof window !== \'undefined\' && window.__iceCanvasReadOnly) ? null : CanvasConflictDraft.read(canvas.id);',
        'if(isClassicCanvasReadOnly()){ dragNode = null; return; }',
        "el.querySelectorAll('textarea').forEach(ta => { ta.readOnly = true; });",
        "el.querySelectorAll('input, select').forEach(ctrl => { ctrl.disabled = true; });",
        'if(!isClassicCanvasReadOnly()) linkControlsEl.appendChild(linkDeleteButton(c, a, b));',
        'outputRerunBtn.style.display = isClassicCanvasReadOnly() ? \'none\' : \'\';',
        'if(isClassicCanvasReadOnly()) active = false;',
        'if(isClassicCanvasReadOnly()){ notifyClassicReadOnlyEdit(); return; }',
    ]) {
        assert.ok(normalizedClassic.includes(marker), `canvas.js 缺少只读保护片段: ${marker}`);
    }
    assert.ok(classicCss.includes('.link.link-ro-upstream'), 'canvas.css 缺少普通画布蓝色上游连线样式');

    // 素材架阻止插入只读画布，保留收藏能力与 requestId HTTP 兼容修复
    const normalizedShelf = shelfSrc.replace(/\r\n/g, '\n');
    assert.ok(normalizedShelf.includes('CanvasTaskQuery.requestId'));
    assert.ok(normalizedShelf.includes("if(window.__iceCanvasReadOnly){notify('当前画布为只读预览，请点击左上角「一键做同款」后再插入素材',true)"));

    // CSS 只读保护与即梦风格原生制作栏/图层回放/蓝色溯源样式（不再一刀切隐藏 #composer）
    assert.equal(cssSrc.includes('html.ice-canvas-readonly #composer,'), false, 'workspace-scope-ui.css 不应再全局隐藏只读态原生 #composer');
    assert.ok(cssSrc.includes('.composer.ice-ro-composer'));
    assert.ok(cssSrc.includes('.ro-layer-panel'));
    assert.ok(cssSrc.includes('.conn-ro-upstream'));
    assert.ok(cssSrc.includes('.layer-render-item.ice-ro-layer-highlight'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly #outputRerunBtn'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly #imageEditApplyBtn'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly .reference-shelf-insert'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly .layer-node-portal'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly .canvas-layer-separation'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly .canvas-multi-size'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly .canvas-image-text'));
    assert.ok(cssSrc.includes('cursor: pointer !important;'));
}

async function main() {
    await testWorkspaceScopeUiReadOnlyStateAndFetchGuard();
    testSmartReadOnlyProvenanceAndClassification();
    testCanvasReadOnlyContracts();
    console.log('canvas readonly mode: passed');
}

main().catch(err => {
    console.error(err);
    process.exitCode = 1;
});
