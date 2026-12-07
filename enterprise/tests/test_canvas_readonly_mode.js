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

    // 只读态弹出节点参数学习卡，解锁编辑后自动关闭
    const inspEl = ui.showReadOnlyNodeInspector({
        nodeId: 'n_demo',
        kindLabel: 'AI 图片生成',
        title: '毛衣静物海报',
        subtitle: '4096 × 4096',
        params: [
            { label: '生成引擎', value: 'API 生成' },
            { label: '生图模型', value: 'seedream-5.0' },
            { label: '画幅比例', value: '1:1' },
        ],
        prompts: [{ label: '生成提示词', text: '柔和自然光下的冬日毛衣叠放产品摄影' }],
        refs: [{ url: '/assets/input/ref1.jpg', name: '参考图1', role: '参考图 1' }],
        layers: [{ kind: 'image', name: '主图', size: '4096 × 4096' }],
    });
    assert.ok(inspEl);
    assert.equal(inspEl.id, 'iceRoNodeInspector');
    assert.ok(inspEl.innerHTML.includes('seedream-5.0'));
    assert.ok(inspEl.innerHTML.includes('柔和自然光下的冬日毛衣叠放产品摄影'));
    assert.ok(inspEl.innerHTML.includes('图层结构清单'));

    // 显式解锁维护编辑后，参数学习卡自动关闭，且 PUT /api/canvases/pub_dept_1 自动携带 X-Enterprise-Edit-Unlock: 1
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

function testCanvasReadOnlyContracts() {
    const smartSrc = fs.readFileSync(path.join(__dirname, '../../static/js/smart-canvas.js'), 'utf8');
    const classicSrc = fs.readFileSync(path.join(__dirname, '../../static/js/canvas.js'), 'utf8');
    const shelfSrc = fs.readFileSync(path.join(__dirname, '../../static/js/canvas-asset-shelf.js'), 'utf8');
    const layerNodeSrc = fs.readFileSync(path.join(__dirname, '../../static/js/canvas-layer-node.js'), 'utf8');
    const layerSurfaceSrc = fs.readFileSync(path.join(__dirname, '../../static/js/canvas-layer-surface.js'), 'utf8');
    const cssSrc = fs.readFileSync(path.join(__dirname, '../../static/css/workspace-scope-ui.css'), 'utf8');

    // 智能画布首帧同步、只读节点彻底禁止拖动、点击查看参数学习卡、隐藏 composer、节点悬浮栏参数/复制提示词与编辑/营销/图层入口锁
    const normalizedSmart = smartSrc.replace(/\r\n/g, '\n');
    for (const marker of [
        '_syncSmartCanvasReadOnlyState(data.enterprise_access);',
        "window.addEventListener('ice-canvas-readonly-change'",
        'if(isSmartCanvasReadOnly()){\n        composer.classList.remove(\'open\');',
        "key:'inspect'",
        "key:'copy-prompt'",
        'if(isSmartCanvasReadOnly()){\n                if(e.detail >= 2) return;\n                e.preventDefault();\n                e.stopPropagation();\n                roLockedNodePress = {x:e.clientX, y:e.clientY, warned:false};',
        'function buildSmartReadOnlyInspectorSpec(node){',
        'syncSmartReadOnlyNodeInspector(selectedNode());',
        'if(isSmartCanvasReadOnly() && mode !== \'preview\') mode = \'preview\';',
        'if(isSmartCanvasReadOnly()){ notifySmartReadOnlyEdit(); return; }',
        'if(typeof window !== \'undefined\' && window.__iceCanvasReadOnly){notifySmartReadOnlyEdit();return false;}',
        'isReadOnly:()=>Boolean(typeof window !== \'undefined\' && window.__iceCanvasReadOnly),',
        'interactionBlocked:()=>smartLogModal.classList.contains(\'open\') || Boolean(typeof window !== \'undefined\' && window.__iceCanvasReadOnly),',
        'canvasNodeSmartEdit?.close?.(false);',
        'canvasLayerSeparation?.close?.();',
    ]) {
        assert.ok(normalizedSmart.includes(marker), `smart-canvas.js 缺少只读保护片段: ${marker}`);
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

    // 普通画布首帧同步、只读节点锁定防拖动、点击查看参数学习卡、表单只读/禁用、连线删除按钮隐藏、防误触运行/划刀/灯箱重跑
    const normalizedClassic = classicSrc.replace(/\r\n/g, '\n');
    for (const marker of [
        'if(typeof _syncClassicCanvasReadOnlyState === \'function\') _syncClassicCanvasReadOnlyState(data.enterprise_access);',
        'if(!(typeof window !== \'undefined\' && window.__iceCanvasReadOnly)) await touchCanvasOpened(canvas.id);',
        'roLockedClassicPress = {sx:e.clientX, sy:e.clientY, node, warned:false};',
        'showClassicReadOnlyNodeInspector(node);',
        'function buildClassicReadOnlyInspectorSpec(node){',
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

    // 素材架阻止插入只读画布，保留收藏能力与 requestId HTTP 兼容修复
    const normalizedShelf = shelfSrc.replace(/\r\n/g, '\n');
    assert.ok(normalizedShelf.includes('CanvasTaskQuery.requestId'));
    assert.ok(normalizedShelf.includes("if(window.__iceCanvasReadOnly){notify('当前画布为只读预览，请点击左上角「一键做同款」后再插入素材',true)"));

    // CSS 只读隐藏锁、锁定指针态与只读节点参数学习卡样式
    assert.ok(cssSrc.includes('html.ice-canvas-readonly #composer'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly #outputRerunBtn'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly #imageEditApplyBtn'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly .reference-shelf-insert'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly .layer-node-portal'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly .canvas-layer-separation'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly .canvas-multi-size'));
    assert.ok(cssSrc.includes('html.ice-canvas-readonly .canvas-image-text'));
    assert.ok(cssSrc.includes('.ice-ro-inspector'));
    assert.ok(cssSrc.includes('cursor: pointer !important;'));
}

async function main() {
    await testWorkspaceScopeUiReadOnlyStateAndFetchGuard();
    testCanvasReadOnlyContracts();
    console.log('canvas readonly mode: passed');
}

main().catch(err => {
    console.error(err);
    process.exitCode = 1;
});
