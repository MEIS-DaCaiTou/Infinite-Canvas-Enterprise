// canvas-list.js — Project Workspace.
// Two-pane: LEFT project list, RIGHT pannable/zoomable board of canvas cards.
// Self-contained; relies only on global fetch / StudioI18n / lucide.

/* ===== Small helpers (copied from the previous gate file) ===== */
function refreshIcons(){ if(window.lucide) lucide.createIcons(); }
function tr(key){ return window.StudioI18n ? StudioI18n.t(key) : key; }
function langIsEn(){ return window.StudioI18n?.lang?.() === 'en'; }
function escapeHtml(str){ return String(str == null ? '' : str).replace(/[&<>"']/g, s => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[s])); }
function escapeAttr(str){ return escapeHtml(str); }
function L(zh, en){ return langIsEn() ? en : zh; }
function compactLabel(fullZh, compactZh, en){ return window.innerWidth <= 760 ? L(compactZh, en) : L(fullZh, en); }
const CANVAS_LIST_PROJECT_KEY = 'canvasListCurrentProjectId';

function rememberedProjectId(){
    try {
        return new URLSearchParams(window.location.search).get('project') || localStorage.getItem(CANVAS_LIST_PROJECT_KEY) || 'default';
    } catch(e){
        return 'default';
    }
}

function rememberProjectId(pid){
    if(!pid) return;
    try { localStorage.setItem(CANVAS_LIST_PROJECT_KEY, pid); } catch(e){}
}

function formatCanvasTime(value){
    if(!value) return '--';
    const raw = Number(value);
    const time = raw < 10000000000 ? raw * 1000 : raw;
    const date = new Date(time);
    if(Number.isNaN(date.getTime())) return '--';
    return date.toLocaleString(langIsEn() ? 'en-US' : 'zh-CN', { month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit' });
}

function renderCanvasIcon(icon, size = 16){
    if(!icon || icon === '🧩') return `<i data-lucide="layers" style="width:${size}px;height:${size}px"></i>`;
    if(/[^\x00-\x7F]/.test(icon)) return escapeHtml(icon);
    return `<i data-lucide="${escapeHtml(icon)}" style="width:${size}px;height:${size}px"></i>`;
}

/* ===== DOM refs ===== */
const board = document.getElementById('board');
const boardWorld = document.getElementById('boardWorld');
const boardEmptyHint = document.getElementById('boardEmptyHint');
const boardProjectName = document.getElementById('boardProjectName');
const boardCanvasCount = document.getElementById('boardCanvasCount');
const projectListEl = document.getElementById('projectList');
const trashEntryBtn = document.getElementById('trashEntry');
const trashBadge = document.getElementById('trashBadge');
const trashPanel = document.getElementById('trashPanel');
const trashListEl = document.getElementById('trashList');
const trashCloseBtn = document.getElementById('trashClose');
const newProjectBtn = document.getElementById('newProjectBtn');
const newProjectRow = document.getElementById('newProjectRow');
const newProjectInput = document.getElementById('newProjectInput');
const newProjectConfirm = document.getElementById('newProjectConfirm');
const newProjectCancel = document.getElementById('newProjectCancel');
const newCanvasBtn = document.getElementById('newCanvasBtn');
const importArchiveBtn = document.getElementById('importArchiveBtn');
const importArchiveInput = document.getElementById('importArchiveInput');
const boardRefreshBtn = document.getElementById('boardRefresh');
const boardResetViewBtn = document.getElementById('boardResetView');
const pasteCanvasBtn = document.getElementById('pasteCanvasBtn');
const emptyCreateCanvasBtn = document.getElementById('emptyCreateCanvasBtn');
const statusEl = document.getElementById('boardStatus');
const boardLoadState = document.getElementById('boardLoadState');
const boardLoadMessage = document.getElementById('boardLoadMessage');
const boardLoadRetry = document.getElementById('boardLoadRetry');
const canvasScopeBarEl = document.getElementById('canvasScopeBar');
const canvasOrgTreeEl = document.getElementById('canvasOrgTree');
const viewModeBar = document.getElementById('viewModeBar');
const canvasListViewEl = document.getElementById('canvasListView');

/* ===== State ===== */
let projects = [];
let canvases = [];          // all canvases across projects
let deletedCanvases = [];
let currentProjectId = rememberedProjectId();
let pendingDeleteProjectId = null;
let statusTimer = null;
let clipboardCanvasId = null;   // 剪切的画布（切到别的项目后粘贴）
let listLoadState = 'loading';
let listHasLoaded = false;
let listLoadRevision = 0;
let listUnreadableCount = 0;
let workspaceCtx = null;
let canvasOrgTree = null;
let boardDisplayMode = (() => {
    try {
        const saved = sessionStorage.getItem('canvasListDisplayMode');
        return ['gallery', 'board', 'list'].includes(saved) ? saved : 'gallery';
    } catch (_) {
        return 'gallery';
    }
})();
let galleryKindFilter = 'all';
let listFilterKeyword = '';
let scopeState = {
    scope: 'personal',
    viewMode: 'public',
    departmentId: '',
    memberId: '',
    unowned: false,
    inactive: false,
    unassigned: false,
};

// board viewport (mirrors smart-canvas math)
const viewport = { x: 0, y: 0, scale: 1 };
const MIN_SCALE = 0.3, MAX_SCALE = 2;

/* ===== Status toast ===== */
function setStatus(text){
    if(!statusEl) return;
    if(!text){ statusEl.classList.remove('show'); return; }
    statusEl.textContent = text;
    statusEl.classList.add('show');
    clearTimeout(statusTimer);
    statusTimer = setTimeout(() => statusEl.classList.remove('show'), 2200);
}

/* ===== Viewport math (mirrors smart-canvas.js) ===== */
function applyViewport(){
    boardWorld.style.transform = `translate(${viewport.x}px, ${viewport.y}px) scale(${viewport.scale})`;
    board.style.backgroundSize = `${120 * viewport.scale}px ${120 * viewport.scale}px, ${120 * viewport.scale}px ${120 * viewport.scale}px, ${24 * viewport.scale}px ${24 * viewport.scale}px`;
    board.style.backgroundPosition = `${viewport.x}px ${viewport.y}px, ${viewport.x}px ${viewport.y}px, ${viewport.x}px ${viewport.y}px`;
}
function screenToWorld(clientX, clientY){
    const rect = board.getBoundingClientRect();
    return {
        x: (clientX - rect.left - viewport.x) / viewport.scale,
        y: (clientY - rect.top - viewport.y) / viewport.scale
    };
}
function boardCenterWorld(){
    return {
        x: (board.clientWidth / 2 - viewport.x) / viewport.scale,
        y: (board.clientHeight / 2 - viewport.y) / viewport.scale
    };
}
function resetView(){
    const cards = Array.from(boardWorld.querySelectorAll('.ws-card'));
    if(!cards.length){
        viewport.x = 0; viewport.y = 0; viewport.scale = 1; applyViewport();
        return;
    }
    const bounds = cards.reduce((acc, el) => {
        const x = parseFloat(el.style.left) || 0;
        const y = parseFloat(el.style.top) || 0;
        const w = el.offsetWidth || 248;
        const h = el.offsetHeight || 150;
        acc.minX = Math.min(acc.minX, x);
        acc.minY = Math.min(acc.minY, y);
        acc.maxX = Math.max(acc.maxX, x + w);
        acc.maxY = Math.max(acc.maxY, y + h);
        return acc;
    }, { minX: Infinity, minY: Infinity, maxX: -Infinity, maxY: -Infinity });
    const padding = board.clientWidth < 640 ? 20 : 40;
    const width = Math.max(1, bounds.maxX - bounds.minX);
    const height = Math.max(1, bounds.maxY - bounds.minY);
    const fitScale = Math.min(1, (board.clientWidth - padding * 2) / width, (board.clientHeight - padding * 2) / height);
    viewport.scale = board.clientWidth < 640 ? 1 : Math.min(MAX_SCALE, Math.max(0.9, fitScale));
    const fitsX = width * viewport.scale <= board.clientWidth - padding * 2;
    const fitsY = height * viewport.scale <= board.clientHeight - padding * 2;
    viewport.x = Math.round((fitsX ? (board.clientWidth - width * viewport.scale) / 2 : padding) - bounds.minX * viewport.scale);
    viewport.y = Math.round((fitsY ? Math.max(padding, (board.clientHeight - height * viewport.scale) / 2) : padding) - bounds.minY * viewport.scale);
    applyViewport();
}

/* ===== Board pan & zoom ===== */
let panState = null;
function onBoardPanStart(e){
    if(boardDisplayMode !== 'board') return;
    if(e.button !== 0) return;
    if(e.target.closest('.ws-card') || e.target.closest('.ws-create-card') || e.target.closest('.ws-card-pop') || e.target.closest('button,input,textarea,select')) return;
    closeCardMenu();
    panState = { startX: e.clientX, startY: e.clientY, ox: viewport.x, oy: viewport.y, moved: false };
    board.classList.add('panning');
}
function onBoardPanMove(e){
    if(!panState) return;
    viewport.x = panState.ox + (e.clientX - panState.startX);
    viewport.y = panState.oy + (e.clientY - panState.startY);
    if(Math.abs(e.clientX - panState.startX) > 3 || Math.abs(e.clientY - panState.startY) > 3) panState.moved = true;
    applyViewport();
}
function onBoardPanEnd(){
    if(!panState) return;
    panState = null;
    board.classList.remove('panning');
}
function onBoardWheel(e){
    if(boardDisplayMode !== 'board') return;
    e.preventDefault();
    const rect = board.getBoundingClientRect();
    const px = e.clientX - rect.left, py = e.clientY - rect.top;
    // world point under cursor before zoom
    const wx = (px - viewport.x) / viewport.scale;
    const wy = (py - viewport.y) / viewport.scale;
    const factor = e.deltaY < 0 ? 1.1 : 1 / 1.1;
    const next = Math.min(MAX_SCALE, Math.max(MIN_SCALE, viewport.scale * factor));
    viewport.scale = next;
    // keep the same world point under the cursor
    viewport.x = px - wx * next;
    viewport.y = py - wy * next;
    applyViewport();
}

/* ===== Data loading ===== */
function currentProject(){ return projects.find(p => p.id === currentProjectId) || projects[0] || null; }
function canvasesInProject(pid){ return canvases.filter(c => (c.project || 'default') === pid); }

function _currentScopeQuery(extra = {}) {
    if (!window.WorkspaceScopeUI || !workspaceCtx?.schema_v5_ready) {
        const p = new URLSearchParams();
        Object.entries(extra).forEach(([k, v]) => { if (v !== undefined && v !== null) p.set(k, String(v)); });
        return p.toString();
    }
    const p = window.WorkspaceScopeUI.buildScopeQueryParams(scopeState);
    Object.entries(extra).forEach(([k, v]) => { if (v !== undefined && v !== null) p.set(k, String(v)); });
    return p.toString();
}

function _canCreateInCurrentView() {
    if (!workspaceCtx?.schema_v5_ready) return true;
    if (scopeState.scope === 'personal') return !scopeState.memberId || scopeState.memberId === workspaceCtx.user_id;
    if (scopeState.viewMode !== 'public') return false;
    if (scopeState.scope === 'company') return Boolean(workspaceCtx.is_system_admin);
    if (scopeState.scope === 'department') return Boolean(workspaceCtx.is_system_admin || workspaceCtx.department_id);
    return false;
}

function _canCreateProjectInCurrentView() {
    if (!workspaceCtx?.schema_v5_ready) return true;
    if (scopeState.scope === 'personal') return !scopeState.memberId || scopeState.memberId === workspaceCtx.user_id;
    if (scopeState.viewMode !== 'public') return false;
    if (scopeState.scope === 'company') return Boolean(workspaceCtx.is_system_admin);
    if (scopeState.scope === 'department') return Boolean(workspaceCtx.is_system_admin || workspaceCtx.is_dept_manager);
    return false;
}

function renderScopeShell() {
    if (!window.WorkspaceScopeUI || !workspaceCtx?.schema_v5_ready) return;
    window.WorkspaceScopeUI.mountScopeBar(canvasScopeBarEl, {
        context: workspaceCtx,
        activeScope: scopeState.scope,
        block: true,
        onChange: async (nextScope) => {
            scopeState = {
                scope: nextScope,
                viewMode: 'public',
                departmentId: nextScope === 'department'
                    ? (workspaceCtx.department_id || (workspaceCtx.departments?.[0]?.id || ''))
                    : '',
                memberId: '',
                unowned: false,
                inactive: false,
                unassigned: false,
            };
            if (nextScope !== 'personal' && (workspaceCtx.can_inspect_dept_members || workspaceCtx.can_inspect_company_members)) {
                canvasOrgTree = await window.WorkspaceScopeUI.loadOrgTree('canvas');
            }
            renderScopeShell();
            await loadAll();
        },
    });
    window.WorkspaceScopeUI.mountOrgTree(canvasOrgTreeEl, {
        context: workspaceCtx,
        orgTree: canvasOrgTree,
        scopeState,
        domainLabel: '项目',
        onSelect: async (nextState) => {
            scopeState = { ...nextState };
            renderScopeShell();
            await loadAll();
        },
    });
}

function renderListLoadState(){
    const loading = listLoadState === 'loading';
    const failed = listLoadState === 'error';
    const partial = listLoadState === 'partial';
    boardLoadState.hidden = !loading && !failed && !partial;
    boardLoadMessage.textContent = loading
        ? L('正在加载项目与画布…','Loading projects and canvases…')
        : partial ? L(`${listUnreadableCount} 个画布文件暂不可读，原文件已保留。请重试或联系管理员。`, `${listUnreadableCount} canvas file(s) could not be read. Files are preserved. Retry or contact an administrator.`)
        : listHasLoaded ? L('刷新失败，仍显示上次内容','Refresh failed. Showing the previous list.') : L('加载失败，请重试','Unable to load. Please retry.');
    boardLoadRetry.hidden = !failed && !partial;
    boardLoadRetry.textContent = L('重试','Retry');
    boardRefreshBtn.disabled = loading;
    const canCreateCanvas = listHasLoaded && (typeof _canCreateInCurrentView === 'function' ? _canCreateInCurrentView() : true);
    const canCreateProj = listHasLoaded && (typeof _canCreateProjectInCurrentView === 'function' ? _canCreateProjectInCurrentView() : true);
    newCanvasBtn.disabled = !canCreateCanvas;
    if(newCanvasBtn.style) newCanvasBtn.style.display = (listHasLoaded && !canCreateCanvas) ? 'none' : '';
    newProjectBtn.disabled = !canCreateProj;
    if(newProjectBtn.style) newProjectBtn.style.display = (listHasLoaded && !canCreateProj) ? 'none' : '';
    const isBoardEmptyHidden = typeof boardDisplayMode !== 'undefined' && boardDisplayMode !== 'board';
    boardEmptyHint.classList.toggle('hidden', isBoardEmptyHidden || !listHasLoaded || loading || failed || partial || canvasesInProject(currentProjectId).length > 0);
    if(typeof boardResetViewBtn !== 'undefined' && boardResetViewBtn?.style) boardResetViewBtn.style.display = (typeof boardDisplayMode === 'undefined' || boardDisplayMode === 'board') ? '' : 'none';
    if(typeof emptyCreateCanvasBtn !== 'undefined' && emptyCreateCanvasBtn?.style) emptyCreateCanvasBtn.style.display = (listHasLoaded && !canCreateCanvas) ? 'none' : '';
    if(!listHasLoaded){
        boardProjectName.textContent = loading ? L('加载中…','Loading…') : L('未加载','Not loaded');
        boardCanvasCount.textContent = '—';
    }
}

async function loadAll(){
    const revision = ++listLoadRevision;
    listLoadState = 'loading';
    renderListLoadState();
    try {
        if(typeof workspaceCtx !== 'undefined' && !workspaceCtx && typeof window !== 'undefined' && window.WorkspaceScopeUI){
            workspaceCtx = await window.WorkspaceScopeUI.loadContext();
            if(typeof renderScopeShell === 'function') renderScopeShell();
        }
        const pQs = typeof _currentScopeQuery === 'function' ? _currentScopeQuery({ include_counts: 'false' }) : 'include_counts=false';
        const cQs = typeof _currentScopeQuery === 'function' ? _currentScopeQuery() : '';
        const [pRes, cRes] = await Promise.all([
            fetch('/api/projects' + (pQs ? '?' + pQs : '')),
            fetch('/api/canvases' + (cQs ? '?' + cQs : ''))
        ]);
        if(!pRes.ok || !cRes.ok) throw new Error('Canvas directory request failed');
        const [pData, cData] = await Promise.all([pRes.json(), cRes.json()]);
        if(!Array.isArray(pData.projects) || !Array.isArray(cData.canvases)) throw new Error('Invalid canvas directory response');
        if(revision !== listLoadRevision) return;
        projects = (pData.projects || []).slice().sort((a, b) => (a.order || 0) - (b.order || 0));
        if(!projects.length) projects = [{ id: 'default', name: L('默认项目','Default'), order: 0, canvas_count: 0, is_virtual_default: true }];
        canvases = cData.canvases || [];
        listHasLoaded = true;
        listUnreadableCount = Math.max(0, Number(cData.unreadable_canvas_count) || 0);
        listLoadState = listUnreadableCount ? 'partial' : 'ready';
        if(!projects.find(p => p.id === currentProjectId)){
            const def = projects.find(p => p.is_virtual_default || p.id === 'default') || projects[0];
            currentProjectId = def ? def.id : 'default';
        }
        rememberProjectId(currentProjectId);
        renderProjects();
        renderBoard();
        if(typeof boardDisplayMode === 'undefined' || boardDisplayMode === 'board') resetView();
        refreshTrashCount();
    } catch(e){
        if(revision !== listLoadRevision) return;
        console.warn('Canvas directory could not be refreshed');
        listLoadState = 'error';
        renderListLoadState();
    }
}

function projectCanvasCount(pid){
    return canvasesInProject(pid).length;
}

/* ===== Project sidebar rendering ===== */
function renderProjects(){
    projectListEl.innerHTML = '';
    projects.forEach(p => {
        if(pendingDeleteProjectId === p.id){
            const box = document.createElement('div');
            box.className = 'ws-project-confirm';
            box.innerHTML = `
                <div class="ws-project-confirm-title">${L('删除项目','Delete project')}「${escapeHtml(p.name)}」？${L('其画布将移回默认项目。','Canvases move back to Default.')}</div>
                <div class="ws-project-confirm-actions">
                    <button class="ws-confirm-btn" type="button">${L('删除','Delete')}</button>
                    <button class="ws-cancel-btn" type="button">${L('取消','Cancel')}</button>
                </div>`;
            box.querySelector('.ws-confirm-btn').onclick = () => deleteProject(p.id);
            box.querySelector('.ws-cancel-btn').onclick = () => { pendingDeleteProjectId = null; renderProjects(); };
            projectListEl.appendChild(box);
            return;
        }
        const row = document.createElement('div');
        row.className = 'ws-project-row' + (p.id === currentProjectId ? ' active' : '');
        row.dataset.projectId = p.id;
        const count = projectCanvasCount(p.id);
        const isDefault = Boolean(p.is_virtual_default || p.id === 'default' || String(p.id).startsWith('__'));
        const canManageProj = !isDefault && (p.can_manage_structure !== false);
        row.innerHTML = `
            <span class="ws-project-icon"><i data-lucide="${isDefault ? 'folder' : 'folder-open'}" class="w-4 h-4"></i></span>
            <span class="ws-project-name">${escapeHtml(p.name)}</span>
            <span class="ws-project-count">${count}</span>
            <span class="ws-project-actions">
                ${canManageProj ? `<button class="ws-proj-act rename" type="button" title="${L('重命名','Rename')}" aria-label="${L('重命名','Rename')}"><i data-lucide="pencil" class="w-3.5 h-3.5"></i></button>` : ''}
                ${canManageProj ? `<button class="ws-proj-act del" type="button" title="${L('删除','Delete')}" aria-label="${L('删除','Delete')}"><i data-lucide="trash-2" class="w-3.5 h-3.5"></i></button>` : ''}
            </span>`;
        row.onclick = e => {
            if(e.target.closest('.ws-proj-act')) return;
            selectProject(p.id);
        };
        const renameBtn = row.querySelector('.ws-proj-act.rename');
        if(renameBtn) renameBtn.onclick = e => { e.stopPropagation(); startProjectRename(p.id, row); };
        const delBtn = row.querySelector('.ws-proj-act.del');
        if(delBtn) delBtn.onclick = e => { e.stopPropagation(); pendingDeleteProjectId = p.id; renderProjects(); };
        projectListEl.appendChild(row);
    });
    refreshIcons();
}

function selectProject(pid){
    if(pid === currentProjectId && !trashPanel.classList.contains('active')) return;
    currentProjectId = pid;
    rememberProjectId(pid);
    closeTrashView();
    renderProjects();
    renderBoard();
    if(boardDisplayMode === 'board') resetView();
    else if(canvasListViewEl) canvasListViewEl.scrollTop = 0;
}

function startProjectRename(pid, row){
    const p = projects.find(x => x.id === pid);
    if(!p) return;
    const nameEl = row.querySelector('.ws-project-name');
    if(!nameEl || nameEl.querySelector('input')) return;
    const input = document.createElement('input');
    input.type = 'text'; input.maxLength = 60; input.value = p.name;
    input.className = 'ws-project-name-input';
    nameEl.replaceWith(input);
    input.focus(); input.select();
    input.onclick = e => e.stopPropagation();
    let done = false;
    const finish = commit => {
        if(done) return; done = true;
        const v = input.value.trim();
        if(commit && v && v !== p.name) renameProject(pid, v);
        else renderProjects();
    };
    input.onblur = () => finish(true);
    input.onkeydown = e => {
        e.stopPropagation();
        if(e.key === 'Enter'){ e.preventDefault(); finish(true); }
        if(e.key === 'Escape'){ e.preventDefault(); finish(false); }
    };
}

/* ===== Project CRUD ===== */
function openNewProject(){
    if(!listHasLoaded) return;
    newProjectRow.classList.add('active');
    newProjectInput.value = '';
    newProjectInput.focus();
}
function closeNewProject(){
    newProjectRow.classList.remove('active');
    newProjectInput.value = '';
}
async function createProject(){
    const name = newProjectInput.value.trim() || L('新项目','New project');
    closeNewProject();
    try {
        const body = { name };
        if(workspaceCtx?.schema_v5_ready){
            body.scope = scopeState.scope === 'personal' ? 'personal' : scopeState.scope;
            if(body.scope === 'department') body.department_id = scopeState.departmentId || workspaceCtx.department_id || '';
        }
        const res = await fetch('/api/projects', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        if(!res.ok) throw new Error('create project failed');
        const data = await res.json();
        const proj = data.project;
        if(proj){
            await loadAll();
            selectProject(proj.id);
        }
    } catch(e){
        console.error(e); setStatus(L('创建项目失败','Create project failed'));
    }
}
async function renameProject(pid, name){
    const p = projects.find(x => x.id === pid);
    if(p) p.name = name;
    renderProjects();
    if(pid === currentProjectId) updateBoardHeader();
    try {
        const res = await fetch(`/api/projects/${encodeURIComponent(pid)}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name })
        });
        if(!res.ok) throw new Error('rename project failed');
    } catch(e){ console.error(e); setStatus(L('重命名失败','Rename failed')); loadAll(); }
}
async function deleteProject(pid){
    pendingDeleteProjectId = null;
    try {
        const res = await fetch(`/api/projects/${encodeURIComponent(pid)}`, { method: 'DELETE' });
        if(!res.ok) throw new Error('delete project failed');
        // canvases of deleted project move back to default
        canvases.forEach(c => { if((c.project || 'default') === pid) c.project = 'default'; });
        projects = projects.filter(p => p.id !== pid);
        if(currentProjectId === pid) currentProjectId = 'default';
        rememberProjectId(currentProjectId);
        renderProjects();
        renderBoard();
    } catch(e){ console.error(e); setStatus(L('删除项目失败','Delete project failed')); loadAll(); }
}

/* ===== Board rendering ===== */
function updateBoardHeader(){
    if(!listHasLoaded){ renderListLoadState(); return; }
    const p = currentProject();
    boardProjectName.textContent = p ? p.name : L('默认项目','Default');
    boardCanvasCount.textContent = String(canvasesInProject(currentProjectId).length);
}

function autoLayoutNulls(items){
    // grid layout for cards with null board position; persist each once.
    const X0 = 40, Y0 = 40, XSTRIDE = 276, YSTRIDE = 276, COLS = 4;
    const positioned = items.filter(c => c.board_x != null && c.board_y != null);
    const nulls = items.filter(c => c.board_x == null || c.board_y == null);
    // start index after existing positioned grid slots to reduce overlap
    let i = positioned.length;
    nulls.forEach(c => {
        const col = i % COLS, rowIdx = Math.floor(i / COLS);
        c.board_x = X0 + col * XSTRIDE;
        c.board_y = Y0 + rowIdx * YSTRIDE;
        i++;
        if((c.enterprise_scope || 'personal') === 'personal' && c.can_edit !== false && c.enterprise_can_edit !== false){
            persistMeta(c.id, { board_x: c.board_x, board_y: c.board_y });
        }
    });
}

const _AVATAR_COLORS = ['#4f46e5', '#0284c7', '#059669', '#d97706', '#db2777', '#7c3aed', '#0d9488'];
function _avatarBgForName(name){
    const text = String(name || 'AI');
    let h = 0;
    for(let i = 0; i < text.length; i++) h = (h * 31 + text.charCodeAt(i)) >>> 0;
    return _AVATAR_COLORS[h % _AVATAR_COLORS.length];
}

function _coverPreviewUrl(rawUrl, width = 640){
    const raw = String(rawUrl || '').trim();
    if(!raw) return '';
    if(raw.startsWith('/assets/') || raw.startsWith('/output/')){
        return `/api/media-preview?w=${width}&url=${encodeURIComponent(raw)}`;
    }
    return raw;
}

function _canvasAuthorDisplay(c){
    const sc = c.enterprise_scope || 'personal';
    if(sc === 'personal'){
        return c.enterprise_owner_name || workspaceCtx?.display_name || '我的创作';
    }
    return c.enterprise_contributor_name || (sc === 'company' ? '公司官方模板' : '部门共享模板');
}

function _coverMediaHtml(c, { isBoardCard = false, imgClass = 'ws-gallery-cover-media' } = {}){
    const isSmart = (c.kind || 'classic') === 'smart';
    const promptTxt = String(c.preview_prompt || '').trim();
    const placeholderHtml = (hidden) => `
        <div class="ws-gallery-placeholder ${isSmart ? 'is-smart' : ''}"${hidden ? ' hidden' : ''}>
            ${promptTxt
                ? `<div class="ws-gallery-placeholder-prompt">${escapeHtml(promptTxt)}</div>`
                : `<div class="ws-gallery-placeholder-empty">${isSmart ? '智能画布' : '普通画布'} · 暂无视觉封面</div>`}
        </div>`;
    if(!c.cover_url) return placeholderHtml(false);
    if(c.cover_kind === 'video'){
        return `<video class="${imgClass}" src="${escapeAttr(c.cover_url)}" muted loop playsinline preload="metadata"></video>${placeholderHtml(true)}`;
    }
    const thumbSrc = _coverPreviewUrl(c.cover_url, isBoardCard ? 460 : 640);
    return `<img class="${imgClass}" src="${escapeAttr(thumbSrc)}" loading="lazy" alt="${escapeAttr(c.title)}" data-base-src="${escapeAttr(thumbSrc)}" data-raw-src="${escapeAttr(c.cover_url)}" onerror="if(!this.dataset.fb){this.dataset.fb='1';this.src=this.dataset.rawSrc;}else{this.style.display='none';this.nextElementSibling?.removeAttribute('hidden');}">${placeholderHtml(true)}`;
}

function _restoreSearchFocus(container, shouldRestore, selectionPos){
    if(!shouldRestore) return;
    const el = container?.querySelector('[data-role="list-search"]');
    if(el){
        el.focus();
        try { if(typeof selectionPos === 'number') el.setSelectionRange(selectionPos, selectionPos); } catch(_) {}
    }
}

function _bindCardInteractions(card, c, { openOnClick = true } = {}){
    const forkBtn = card.querySelector('.ws-card-fork-btn, .ws-gallery-fork-cta');
    if(forkBtn){
        forkBtn.onmousedown = e => e.stopPropagation();
        forkBtn.onclick = e => {
            e.stopPropagation();
            window.WorkspaceScopeUI.quickForkCanvas(c.id, {
                title: c.title,
                kind: c.kind || 'classic',
                buttonEl: forkBtn,
                onError: (err) => setStatus(err?.message || '创建副本失败'),
            });
        };
    }
    const menuBtn = card.querySelector('.ws-card-menu');
    if(menuBtn){
        menuBtn.onmousedown = e => e.stopPropagation();
        menuBtn.onclick = e => { e.stopPropagation(); openCardMenu(c.id, menuBtn); };
    }
    const confirmWrap = card.querySelector('.ws-card-delete-confirm');
    if(confirmWrap){
        confirmWrap.onmousedown = e => e.stopPropagation();
        confirmWrap.onclick = e => e.stopPropagation();
    }
    card.querySelector('.ws-card-delete-yes')?.addEventListener('click', e => { e.stopPropagation(); deleteCanvas(c.id); });
    card.querySelector('.ws-card-delete-no')?.addEventListener('click', e => { e.stopPropagation(); card.classList.remove('confirming-delete'); });
    if(openOnClick){
        card.addEventListener('click', e => {
            if(e.target.closest('.ws-card-menu,.ws-card-fork-btn,.ws-gallery-fork-cta,.ws-card-delete-confirm,.ws-card-title-input')) return;
            openCanvas(c);
        });
    }
}

function _galleryFilteredItems(items){
    const q = listFilterKeyword.trim().toLowerCase();
    return items.filter(c => {
        if(galleryKindFilter !== 'all' && (c.kind || 'classic') !== galleryKindFilter) return false;
        if(!q) return true;
        return String(c.title || '').toLowerCase().includes(q)
            || String(c.enterprise_owner_name || '').toLowerCase().includes(q)
            || String(c.enterprise_contributor_name || '').toLowerCase().includes(q)
            || String(c.preview_prompt || '').toLowerCase().includes(q);
    });
}

function renderGalleryView(items){
    if(!canvasListViewEl) return;
    const searchActive = document.activeElement?.dataset?.role === 'list-search';
    const selPos = searchActive ? document.activeElement.selectionStart : null;
    const rows = _galleryFilteredItems(items);
    const canCreateHere = _canCreateInCurrentView();

    canvasListViewEl.innerHTML = `
        <div class="ws-gallery-toolbar">
            <div class="ws-gallery-filters" role="tablist" aria-label="画布类型筛选">
                <button type="button" class="ws-gallery-tab ${galleryKindFilter === 'all' ? 'active' : ''}" data-kind="all">全部 (${items.length})</button>
                <button type="button" class="ws-gallery-tab ${galleryKindFilter === 'smart' ? 'active' : ''}" data-kind="smart">智能画布</button>
                <button type="button" class="ws-gallery-tab ${galleryKindFilter === 'classic' ? 'active' : ''}" data-kind="classic">普通画布</button>
            </div>
            <div class="ws-gallery-right-tools">
                <input type="search" class="ws-list-search" data-role="list-search" value="${escapeAttr(listFilterKeyword)}" placeholder="搜索标题、作者或提示词…">
                <span style="font-size:12px;color:var(--ws-scope-muted)">共 ${rows.length} 个作品</span>
            </div>
        </div>
        ${rows.length ? '<div class="ws-gallery-grid" data-role="grid"></div>' : `
        <div class="ws-gallery-empty">
            <div class="ws-board-empty-icon"><i data-lucide="sparkles" class="w-6 h-6"></i></div>
            <div class="ws-board-empty-text">${items.length ? '未找到匹配的画布作品' : '当前项目暂无画布作品'}</div>
            <div class="ws-board-empty-sub">${items.length ? '尝试更换筛选条件或搜索关键词' : (canCreateHere ? '点击右上角「新建画布」开始你的创作' : '切换到个人空间或挑选公共模板「一键做同款」')}</div>
            ${!items.length && canCreateHere ? '<button type="button" class="ws-primary-btn" data-role="gallery-new"><i data-lucide="plus" class="w-4 h-4"></i><span>新建画布</span></button>' : ''}
        </div>`}`;

    const searchEl = canvasListViewEl.querySelector('[data-role="list-search"]');
    if(searchEl){
        searchEl.oninput = () => { listFilterKeyword = searchEl.value; renderGalleryView(items); refreshIcons(); };
    }
    canvasListViewEl.querySelectorAll('.ws-gallery-tab').forEach(btn => {
        btn.onclick = () => {
            galleryKindFilter = btn.dataset.kind || 'all';
            renderGalleryView(items);
            refreshIcons();
        };
    });
    canvasListViewEl.querySelector('[data-role="gallery-new"]')?.addEventListener('click', () => {
        openCreateCard(boardCenterWorld());
    });

    const gridEl = canvasListViewEl.querySelector('[data-role="grid"]');
    if(gridEl){
        rows.forEach(c => {
            const isSmart = (c.kind || 'classic') === 'smart';
            const sc = c.enterprise_scope || 'personal';
            const isPublicTpl = sc === 'department' || sc === 'company';
            const showQuickFork = Boolean(window.WorkspaceScopeUI && workspaceCtx?.schema_v5_ready && (isPublicTpl || c.default_read_only));
            const scopeTagLabel = sc === 'company' ? '公司模板' : sc === 'department' ? '部门模板' : '只读';
            const author = _canvasAuthorDisplay(c);
            const avatarChar = Array.from(String(author || 'A'))[0]?.toUpperCase() || 'A';
            const avatarBg = _avatarBgForName(author);
            const previewImgs = Array.isArray(c.preview_media) ? c.preview_media.filter(m => m && m.kind !== 'video' && m.url) : [];
            const mediaCount = Number(c.media_count || 0);

            const card = document.createElement('div');
            card.className = 'ws-gallery-card' + (clipboardCanvasId === c.id ? ' cut' : '');
            card.dataset.canvasId = c.id;
            card.innerHTML = `
                <div class="ws-gallery-cover">
                    ${_coverMediaHtml(c, { isBoardCard: false, imgClass: 'ws-gallery-cover-media' })}
                    <div class="ws-gallery-top-tags">
                        <span class="ws-gallery-chip ${isSmart ? 'smart' : ''}">${isSmart ? '智能画布' : '普通画布'}</span>
                        ${showQuickFork ? `<span class="ws-gallery-chip ${isPublicTpl ? sc : 'readonly'}">${escapeHtml(scopeTagLabel)}</span>` : ''}
                    </div>
                    <button class="ws-card-menu" type="button" title="${L('更多','More')}" aria-label="${L('更多','More')}"><i data-lucide="more-horizontal" class="w-4 h-4"></i></button>
                    <div class="ws-gallery-bottom-bar">
                        ${c.cover_kind === 'video'
                            ? '<span class="ws-gallery-media-badge">▶ 视频</span>'
                            : (mediaCount > 1 ? `<span class="ws-gallery-media-badge">${mediaCount} 图</span>` : '<span></span>')}
                        ${previewImgs.length > 1 && c.cover_kind !== 'video'
                            ? `<div class="ws-gallery-dots">${previewImgs.map((_, idx) => `<span class="ws-gallery-dot ${idx === 0 ? 'active' : ''}"></span>`).join('')}</div>`
                            : ''}
                        ${showQuickFork ? '<button class="ws-gallery-fork-cta" type="button" title="零弹窗直接复制到「我的 · 默认项目」并打开编辑"><i data-lucide="sparkles" class="w-3.5 h-3.5"></i><span>一键做同款</span></button>' : ''}
                    </div>
                    <div class="ws-card-delete-confirm">
                        <div class="ws-card-delete-title">${L('移入回收站？','Move to trash?')}</div>
                        <div class="ws-card-delete-actions">
                            <button class="ws-card-delete-yes" type="button">${L('删除','Delete')}</button>
                            <button class="ws-card-delete-no" type="button">${L('取消','Cancel')}</button>
                        </div>
                    </div>
                </div>
                <div class="ws-gallery-info">
                    <div class="ws-card-title" title="${escapeAttr(c.title)}">${escapeHtml(c.title)}</div>
                    <div class="ws-gallery-sub">
                        <span class="ws-gallery-author">
                            <span class="ws-avatar-chip" style="background:${avatarBg}">${escapeHtml(avatarChar)}</span>
                            <span class="ws-gallery-author-name">${escapeHtml(author)}</span>
                        </span>
                        <span class="ws-gallery-stats">${c.node_count != null ? c.node_count : 0} 节点 · ${formatCanvasTime(c.updated_at || c.created_at)}</span>
                    </div>
                </div>`;

            // 视频封面悬停静音预览，多图封面悬停横向擦看
            const coverEl = card.querySelector('.ws-gallery-cover');
            const vidEl = coverEl?.querySelector('video');
            if(vidEl){
                card.addEventListener('mouseenter', () => { vidEl.play?.().catch?.(() => {}); });
                card.addEventListener('mouseleave', () => { try { vidEl.pause?.(); vidEl.currentTime = 0; } catch(_) {} });
            } else if(previewImgs.length > 1 && coverEl){
                const imgEl = coverEl.querySelector('img.ws-gallery-cover-media');
                const dotEls = Array.from(coverEl.querySelectorAll('.ws-gallery-dot'));
                let lastIdx = 0;
                coverEl.addEventListener('mousemove', e => {
                    if(!imgEl || e.target.closest('.ws-card-menu,.ws-gallery-fork-cta')) return;
                    const rect = coverEl.getBoundingClientRect();
                    const ratio = Math.max(0, Math.min(0.999, (e.clientX - rect.left) / Math.max(1, rect.width)));
                    const idx = Math.floor(ratio * previewImgs.length);
                    if(idx === lastIdx) return;
                    lastIdx = idx;
                    const target = previewImgs[idx];
                    imgEl.style.display = '';
                    imgEl.nextElementSibling?.setAttribute('hidden', '');
                    delete imgEl.dataset.fb;
                    imgEl.dataset.rawSrc = target.url;
                    imgEl.src = _coverPreviewUrl(target.url, 640);
                    dotEls.forEach((d, di) => d.classList.toggle('active', di === idx));
                });
                coverEl.addEventListener('mouseleave', () => {
                    if(!imgEl || lastIdx === 0) return;
                    lastIdx = 0;
                    const base = imgEl.dataset.baseSrc || _coverPreviewUrl(c.cover_url, 640);
                    imgEl.style.display = '';
                    imgEl.nextElementSibling?.setAttribute('hidden', '');
                    delete imgEl.dataset.fb;
                    imgEl.dataset.rawSrc = c.cover_url;
                    imgEl.src = base;
                    dotEls.forEach((d, di) => d.classList.toggle('active', di === 0));
                });
            }

            _bindCardInteractions(card, c, { openOnClick: true });
            gridEl.appendChild(card);
        });
    }
    _restoreSearchFocus(canvasListViewEl, searchActive, selPos);
}

function renderListView(items){
    if(!canvasListViewEl) return;
    const searchActive = document.activeElement?.dataset?.role === 'list-search';
    const selPos = searchActive ? document.activeElement.selectionStart : null;
    const q = listFilterKeyword.trim().toLowerCase();
    const rows = items.filter(c => !q
        || String(c.title || '').toLowerCase().includes(q)
        || String(c.enterprise_owner_name || '').toLowerCase().includes(q)
        || String(c.enterprise_contributor_name || '').toLowerCase().includes(q));
    canvasListViewEl.innerHTML = `
        <div class="ws-list-toolbar">
            <input type="search" class="ws-list-search" data-role="list-search" value="${escapeAttr(listFilterKeyword)}" placeholder="搜索画布名称、作者或归档人…">
            <span style="font-size:12px;color:var(--ws-scope-muted)">共 ${rows.length} 块画布</span>
        </div>
        <table class="ws-list-table">
            <thead>
                <tr>
                    <th>画布名称</th>
                    <th>类型</th>
                    <th>归属 / 归档人</th>
                    <th>节点数</th>
                    <th>更新时间</th>
                    <th>操作</th>
                </tr>
            </thead>
            <tbody>
                ${rows.length ? rows.map(c => {
                    const isSmart = (c.kind || 'classic') === 'smart';
                    const sc = c.enterprise_scope || 'personal';
                    const isPublicTpl = sc === 'department' || sc === 'company';
                    const showQuickFork = Boolean(window.WorkspaceScopeUI && workspaceCtx?.schema_v5_ready && (isPublicTpl || c.default_read_only));
                    const canPublishPublic = Boolean(window.WorkspaceScopeUI && workspaceCtx?.schema_v5_ready && (
                        (sc === 'personal' && (workspaceCtx.department_id || workspaceCtx.is_system_admin))
                        || (sc === 'department' && workspaceCtx.is_system_admin)
                    ));
                    const person = sc === 'personal'
                        ? (c.enterprise_owner_name || '未归属')
                        : (c.enterprise_contributor_name ? `归档人：${c.enterprise_contributor_name}` : (sc === 'company' ? '公司公共' : '部门公共'));
                    return `<tr data-cid="${escapeAttr(c.id)}">
                        <td><strong style="cursor:pointer" data-act="open">${escapeHtml(c.title)}</strong></td>
                        <td><span class="ws-card-kind ${isSmart ? 'smart' : 'classic'}">${isSmart ? '智能画布' : '普通画布'}</span></td>
                        <td>${escapeHtml(person)}</td>
                        <td>${c.node_count != null ? c.node_count : 0}</td>
                        <td>${formatCanvasTime(c.updated_at || c.created_at)}</td>
                        <td>
                            ${showQuickFork ? '<button type="button" class="ws-list-act-btn primary" data-act="quick-fork">一键做同款</button>' : ''}
                            <button type="button" class="ws-list-act-btn" data-act="open">${c.default_read_only ? '预览' : '打开'}</button>
                            ${!showQuickFork && window.WorkspaceScopeUI && workspaceCtx?.schema_v5_ready ? '<button type="button" class="ws-list-act-btn" data-act="copy">另存副本</button>' : ''}
                            ${canPublishPublic ? `<button type="button" class="ws-list-act-btn" data-act="archive">${sc === 'department' ? '同步到公司模板' : '发布为公共模板'}</button>` : ''}
                        </td>
                    </tr>`;
                }).join('') : '<tr><td colspan="6" style="text-align:center;color:var(--ws-scope-muted);padding:32px">当前筛选条件下暂无画布</td></tr>'}
            </tbody>
        </table>`;
    const searchEl = canvasListViewEl.querySelector('[data-role="list-search"]');
    if(searchEl){
        searchEl.oninput = () => { listFilterKeyword = searchEl.value; renderListView(items); };
    }
    canvasListViewEl.querySelectorAll('tr[data-cid]').forEach(trEl => {
        const cid = trEl.dataset.cid;
        const target = canvases.find(x => x.id === cid);
        if(!target) return;
        trEl.querySelectorAll('[data-act="open"]').forEach(el => { el.onclick = () => openCanvas(target); });
        const forkBtn = trEl.querySelector('[data-act="quick-fork"]');
        if(forkBtn) forkBtn.onclick = () => window.WorkspaceScopeUI.quickForkCanvas(cid, {
            title: target.title,
            kind: target.kind || 'classic',
            buttonEl: forkBtn,
            onError: (err) => setStatus(err?.message || '创建副本失败'),
        });
        const copyBtn = trEl.querySelector('[data-act="copy"]');
        if(copyBtn) copyBtn.onclick = () => window.WorkspaceScopeUI.openCloneCanvasDialog(cid, {
            title: target.title,
            defaultScope: 'personal',
            onDone: () => { setStatus('已另存为我的副本'); loadAll(); }
        });
        const archBtn = trEl.querySelector('[data-act="archive"]');
        if(archBtn) archBtn.onclick = () => window.WorkspaceScopeUI.openCloneCanvasDialog(cid, {
            title: target.title,
            defaultScope: target.enterprise_scope === 'department' ? 'company' : (workspaceCtx.department_id ? 'department' : 'company'),
            onDone: () => { setStatus('已发布独立模板快照'); loadAll(); }
        });
    });
    _restoreSearchFocus(canvasListViewEl, searchActive, selPos);
}

function _syncViewModeButtons(){
    if(!viewModeBar) return;
    viewModeBar.querySelectorAll('[data-mode]').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.mode === boardDisplayMode);
    });
}

function setDisplayMode(mode){
    const next = ['gallery', 'board', 'list'].includes(mode) ? mode : 'gallery';
    boardDisplayMode = next;
    try { sessionStorage.setItem('canvasListDisplayMode', next); } catch(_) {}
    _syncViewModeButtons();
    renderBoard();
    if(next === 'board') resetView();
    else if(canvasListViewEl) canvasListViewEl.scrollTop = 0;
}

function renderBoard(){
    updateBoardHeader();
    if(typeof _syncViewModeButtons === 'function') _syncViewModeButtons();
    const items = canvasesInProject(currentProjectId);
    autoLayoutNulls(items);
    boardWorld.innerHTML = '';
    const mode = typeof boardDisplayMode === 'undefined' ? 'board' : boardDisplayMode;
    const listEl = typeof canvasListViewEl !== 'undefined' ? canvasListViewEl : null;
    if(mode === 'board'){
        if(boardWorld.style) boardWorld.style.display = '';
        items.forEach(c => boardWorld.appendChild(buildCard(c)));
        if(listEl) listEl.hidden = true;
    } else {
        if(boardWorld.style) boardWorld.style.display = 'none';
        if(listEl){
            listEl.hidden = false;
            if(mode === 'gallery'){
                listEl.className = 'ws-list-view-wrap ws-gallery-wrap';
                renderGalleryView(items);
            } else {
                listEl.className = 'ws-list-view-wrap';
                renderListView(items);
            }
        }
    }
    renderListLoadState();
    updatePasteBtn();
    refreshIcons();
}

function buildCard(c){
    const isSmart = (c.kind || 'classic') === 'smart';
    const sc = c.enterprise_scope || 'personal';
    const isPublicTpl = sc === 'department' || sc === 'company';
    const showQuickFork = Boolean(window.WorkspaceScopeUI && workspaceCtx?.schema_v5_ready && (isPublicTpl || c.default_read_only));
    const scopeTagLabel = sc === 'company'
        ? '公司模板'
        : sc === 'department'
            ? '部门模板'
            : (c.enterprise_owner_name ? `成员：${c.enterprise_owner_name}` : '只读');
    const card = document.createElement('div');
    card.className = 'ws-card ws-card-visual'
        + (showQuickFork ? ' ws-card-has-fork' : '')
        + (String(c.color || '').trim() ? ' cc-marked' : '')
        + (clipboardCanvasId === c.id ? ' cut' : '');
    card.dataset.canvasId = c.id;
    card.style.left = (c.board_x || 0) + 'px';
    card.style.top = (c.board_y || 0) + 'px';
    card.innerHTML = `
        <div class="ws-card-top">
            <span class="ws-card-kind ${isSmart ? 'smart' : 'classic'}">${isSmart ? compactLabel('智能画布','智能','Smart') : compactLabel('普通画布','普通','Classic')}</span>
            ${showQuickFork ? `<span class="ws-scope-badge ${isPublicTpl ? sc : 'readonly'}">${escapeHtml(scopeTagLabel)}</span>` : ''}
            <button class="ws-card-menu" type="button" title="${L('更多','More')}" aria-label="${L('更多','More')}"><i data-lucide="more-horizontal" class="w-4 h-4"></i></button>
        </div>
        <div class="ws-board-card-cover">${_coverMediaHtml(c, { isBoardCard: true, imgClass: 'ws-gallery-cover-media' })}</div>
        <div class="ws-card-title" title="${escapeAttr(c.title)}">${escapeHtml(c.title)}</div>
        <div class="ws-card-meta">
            <span class="ws-card-nodes">${(c.node_count != null ? c.node_count : 0)} ${L('节点','nodes')}</span>
            <span class="ws-card-meta-dot"></span>
            <span class="ws-card-time">${formatCanvasTime(c.updated_at || c.created_at)}</span>
        </div>
        ${showQuickFork ? `
        <div class="ws-card-scope-row">
            <button class="ws-card-fork-btn" type="button" title="零弹窗直接复制到「我的 · 默认项目」并打开编辑"><i data-lucide="sparkles" class="w-3.5 h-3.5"></i><span>一键做同款</span></button>
        </div>` : ''}
        <div class="ws-card-delete-confirm">
            <div class="ws-card-delete-title">${L('移入回收站？','Move to trash?')}</div>
            <div class="ws-card-delete-actions">
                <button class="ws-card-delete-yes" type="button">${L('删除','Delete')}</button>
                <button class="ws-card-delete-no" type="button">${L('取消','Cancel')}</button>
            </div>
        </div>`;
    attachCardDrag(card, c);
    _bindCardInteractions(card, c, { openOnClick: false });
    return card;
}

/* ===== Card drag vs click ===== */
function attachCardDrag(card, c){
    card.addEventListener('mousedown', e => {
        if(e.button !== 0) return;
        if(e.target.closest('.ws-card-menu')) return;
        if(e.target.closest('.ws-card-fork-btn')) return;
        if(e.target.closest('.ws-card-delete-confirm')) return;
        if(card.querySelector('.ws-card-title-input')) return; // editing title
        e.stopPropagation();
        closeCardMenu();
        const startWorld = screenToWorld(e.clientX, e.clientY);
        const origX = c.board_x || 0, origY = c.board_y || 0;
        let moved = false;
        const onMove = ev => {
            const w = screenToWorld(ev.clientX, ev.clientY);
            const dx = w.x - startWorld.x, dy = w.y - startWorld.y;
            if(!moved && (Math.abs(dx * viewport.scale) > 5 || Math.abs(dy * viewport.scale) > 5)){
                moved = true; card.classList.add('dragging');
            }
            if(moved){
                c.board_x = origX + dx; c.board_y = origY + dy;
                card.style.left = c.board_x + 'px';
                card.style.top = c.board_y + 'px';
            }
        };
        const onUp = () => {
            document.removeEventListener('mousemove', onMove);
            document.removeEventListener('mouseup', onUp);
            card.classList.remove('dragging');
            if(moved){
                if(c.can_edit !== false && c.enterprise_can_edit !== false) {
                    persistMeta(c.id, { board_x: Math.round(c.board_x), board_y: Math.round(c.board_y) });
                }
            } else {
                openCanvas(c);
            }
        };
        document.addEventListener('mousemove', onMove);
        document.addEventListener('mouseup', onUp);
    });
}

function openCanvas(c){
    const enc = encodeURIComponent(c.id);
    const project = encodeURIComponent(c.project || currentProjectId || 'default');
    rememberProjectId(c.project || currentProjectId || 'default');
    window.location.href = (c.kind === 'smart')
        ? `/static/smart-canvas.html?id=${enc}&project=${project}&v=20261207.4`
        : `/static/canvas.html?id=${enc}&project=${project}&v=20261207.4`;
}

/* ===== Card create flow ===== */
let createCardEl = null;
let createBackdropEl = null;
function closeCreateCard(){
    createCardEl?.remove(); createCardEl = null;
    createBackdropEl?.remove(); createBackdropEl = null;
}
function openCreateCard(worldPt){
    if(!listHasLoaded) return;
    closeCreateCard();
    closeCardMenu();
    const el = document.createElement('div');
    el.className = 'ws-create-card';
    el.innerHTML = `
        <div class="ws-create-title">${L('新建画布','New canvas')}</div>
        <input class="ws-create-input" type="text" maxlength="80" placeholder="${L('画布名称（可留空）','Canvas name (optional)')}">
        <div class="ws-create-toggle">
            <button class="ws-create-toggle-btn active" type="button" data-kind="classic">${L('普通画布','Classic')}</button>
            <button class="ws-create-toggle-btn" type="button" data-kind="smart">${L('智能画布','Smart')}</button>
        </div>
        <div class="ws-create-actions">
            <button class="ws-create-confirm" type="button">${L('创建','Create')}</button>
            <button class="ws-create-cancel" type="button">${L('取消','Cancel')}</button>
        </div>`;
    if(boardDisplayMode === 'board'){
        el.style.left = worldPt.x + 'px';
        el.style.top = worldPt.y + 'px';
        boardWorld.appendChild(el);
    } else {
        const backdrop = document.createElement('div');
        backdrop.className = 'ws-modal-backdrop ws-create-modal-host';
        backdrop.appendChild(el);
        backdrop.addEventListener('click', e => { if(e.target === backdrop) closeCreateCard(); });
        document.body.appendChild(backdrop);
        createBackdropEl = backdrop;
    }
    createCardEl = el;
    el.addEventListener('mousedown', e => e.stopPropagation());
    const input = el.querySelector('.ws-create-input');
    input.focus();
    el.querySelectorAll('.ws-create-toggle-btn').forEach(btn => {
        btn.onclick = () => {
            el.querySelectorAll('.ws-create-toggle-btn').forEach(b => b.classList.toggle('active', b === btn));
        };
    });
    const confirm = () => {
        if (createCardEl !== el) return;
        const selected = el.querySelector('.ws-create-toggle-btn.active');
        if (selected) return createCanvasOnBoard(input.value.trim(), selected.dataset.kind, worldPt || boardCenterWorld());
    };
    el.querySelector('.ws-create-confirm').onclick = confirm;
    el.querySelector('.ws-create-cancel').onclick = closeCreateCard;
    input.onkeydown = e => {
        e.stopPropagation();
        if(e.isComposing || e.keyCode === 229 || e.repeat) return;
        if(e.key === 'Enter'){ e.preventDefault(); confirm(); }
        if(e.key === 'Escape'){ e.preventDefault(); closeCreateCard(); }
    };
}

async function createCanvasOnBoard(title, kind, worldPt){
    const isSmart = kind === 'smart';
    const base = isSmart ? L('智能画布','Smart canvas') : L('画布','Canvas');
    const name = title || `${base} ${new Date().toLocaleTimeString(langIsEn() ? 'en-US' : 'zh-CN', { hour: '2-digit', minute: '2-digit' })}`;
    closeCreateCard();
    try {
        const persistedProject = String(currentProjectId || 'default').startsWith('__') ? 'default' : currentProjectId;
        const payload = {
            title: name,
            icon: isSmart ? 'sparkles' : '🧩',
            kind: isSmart ? 'smart' : 'classic',
            project: persistedProject,
            board_x: Math.round(worldPt.x),
            board_y: Math.round(worldPt.y)
        };
        if(workspaceCtx?.schema_v5_ready){
            payload.scope = scopeState.scope === 'personal' ? 'personal' : scopeState.scope;
            if(payload.scope === 'department') payload.department_id = scopeState.departmentId || workspaceCtx.department_id || '';
        }
        const res = await fetch('/api/canvases', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        if(!res.ok) throw new Error('create canvas failed');
        const data = await res.json();
        const nc = data.canvas;
        if(nc){
            if(boardDisplayMode !== 'board'){
                openCanvas(nc);
                return;
            }
            await loadAll();
        }
    } catch(e){ console.error(e); setStatus(L('创建失败','Create failed')); }
}

/* ===== Card context menu (rename / delete / move / clone / archive) ===== */
function closeCardMenu(){ document.querySelector('.ws-card-pop')?.remove(); }
function openCardMenu(canvasId, anchorBtn){
    closeCardMenu();
    const c = canvases.find(x => x.id === canvasId);
    if(!c) return;
    const canEdit = c.can_edit !== false;
    const canDelete = c.can_delete !== false;
    const sc = c.enterprise_scope || 'personal';
    const hasV5 = Boolean(window.WorkspaceScopeUI && workspaceCtx?.schema_v5_ready);
    const showQuickFork = hasV5 && (sc === 'department' || sc === 'company' || c.default_read_only);
    // 已是公司公共模板时绝不重复显示「沉淀到公共」；部门公共仅系统管理员可升级同步至公司公共
    const canArchivePublic = hasV5 && (
        (sc === 'personal' && Boolean(workspaceCtx.department_id || workspaceCtx.is_system_admin))
        || (sc === 'department' && Boolean(workspaceCtx.is_system_admin))
    );
    const pop = document.createElement('div');
    pop.className = 'ws-card-pop';
    pop.innerHTML = `
        ${showQuickFork ? `<button class="ws-pop-item" data-act="quick-fork"><i data-lucide="sparkles" class="w-4 h-4"></i><span>${L('一键做同款','Use template')}</span></button>` : ''}
        ${canEdit && hasV5 ? `<button class="ws-pop-item" data-act="set-cover"><i data-lucide="image" class="w-4 h-4"></i><span>${L('设置画布封面…','Set cover…')}</span></button>` : ''}
        ${canEdit ? `<button class="ws-pop-item" data-act="rename"><i data-lucide="pencil" class="w-4 h-4"></i><span>${L('重命名','Rename')}</span></button>` : ''}
        ${hasV5 ? `<button class="ws-pop-item" data-act="clone-personal"><i data-lucide="copy" class="w-4 h-4"></i><span>${L('另存到指定项目…','Save copy to project…')}</span></button>` : ''}
        ${canArchivePublic ? `<button class="ws-pop-item" data-act="archive-public"><i data-lucide="folder-up" class="w-4 h-4"></i><span>${sc === 'department' ? L('同步到公司公共模板…','Sync to company…') : L('发布为公共模板…','Publish as template…')}</span></button>` : ''}
        <button class="ws-pop-item" data-act="export"><i data-lucide="download" class="w-4 h-4"></i><span>${L('导出画布','Export canvas')}</span></button>
        <button class="ws-pop-item" data-act="export-assets"><i data-lucide="archive" class="w-4 h-4"></i><span>${L('跨环境完整导出（含全部资源）','Portable full export')}</span></button>
        ${canEdit ? `<button class="ws-pop-item" data-act="cut"><i data-lucide="scissors" class="w-4 h-4"></i><span>${L('剪切到其他项目','Cut to project')}</span></button>` : ''}
        ${canDelete ? `<div class="ws-pop-sep"></div><button class="ws-pop-item danger" data-act="delete"><i data-lucide="trash-2" class="w-4 h-4"></i><span>${L('删除','Delete')}</span></button>` : ''}`;
    document.body.appendChild(pop);
    const r = anchorBtn.getBoundingClientRect();
    const w = pop.offsetWidth || 188, h = pop.offsetHeight || 160;
    let left = Math.min(r.left, window.innerWidth - w - 12);
    let top = r.bottom + 6;
    if(top + h > window.innerHeight - 12) top = r.top - h - 6;
    pop.style.left = Math.round(Math.max(12, left)) + 'px';
    pop.style.top = Math.round(Math.max(12, top)) + 'px';
    pop.querySelector('[data-act="quick-fork"]')?.addEventListener('click', () => {
        closeCardMenu();
        window.WorkspaceScopeUI.quickForkCanvas(canvasId, {
            title: c.title,
            kind: c.kind || 'classic',
            onError: (err) => setStatus(err?.message || '创建副本失败'),
        });
    });
    pop.querySelector('[data-act="set-cover"]')?.addEventListener('click', () => {
        closeCardMenu();
        window.WorkspaceScopeUI.openCanvasCoverDialog(canvasId, {
            onSaved: () => { setStatus(L('已更新画布封面','Updated cover')); loadAll(); }
        });
    });
    pop.querySelector('[data-act="rename"]')?.addEventListener('click', () => { closeCardMenu(); startCardRename(canvasId); });
    pop.querySelector('[data-act="clone-personal"]')?.addEventListener('click', () => {
        closeCardMenu();
        window.WorkspaceScopeUI.openCloneCanvasDialog(canvasId, {
            title: c.title,
            defaultScope: 'personal',
            onDone: () => { setStatus(L('已另存为我的副本','Saved copy')); loadAll(); }
        });
    });
    pop.querySelector('[data-act="archive-public"]')?.addEventListener('click', () => {
        closeCardMenu();
        window.WorkspaceScopeUI.openCloneCanvasDialog(canvasId, {
            title: c.title,
            defaultScope: sc === 'department' ? 'company' : (workspaceCtx.department_id ? 'department' : 'company'),
            onDone: () => { setStatus(L('已发布独立模板快照','Published template snapshot')); loadAll(); }
        });
    });
    pop.querySelector('[data-act="export"]').onclick = () => { closeCardMenu(); exportCanvas(canvasId); };
    pop.querySelector('[data-act="export-assets"]').onclick = () => { closeCardMenu(); exportCanvasWithResources(canvasId); };
    pop.querySelector('[data-act="cut"]')?.addEventListener('click', () => { closeCardMenu(); cutCanvas(canvasId); });
    pop.querySelector('[data-act="delete"]')?.addEventListener('click', () => { closeCardMenu(); showCardDeleteConfirm(canvasId); });
    refreshIcons();
}

function _findCardEl(canvasId){
    const sel = `[data-canvas-id="${CSS.escape(canvasId)}"]`;
    return canvasListViewEl?.querySelector(sel) || boardWorld.querySelector(sel);
}

function showCardDeleteConfirm(canvasId){
    const card = _findCardEl(canvasId);
    if(!card) return;
    document.querySelectorAll('.ws-card.confirming-delete, .ws-gallery-card.confirming-delete').forEach(el => {
        if(el !== card) el.classList.remove('confirming-delete');
    });
    card.classList.add('confirming-delete');
}

/* ===== Export canvas (download the full canvas JSON) ===== */
async function exportCanvas(id){
    const c = canvases.find(x => x.id === id);
    setStatus(L('正在导出...','Exporting...'));
    try {
        const res = await fetch(`/api/canvases/${encodeURIComponent(id)}`);
        if(!res.ok) throw new Error('export failed');
        const data = await res.json();
        const cv = data.canvas || data;
        const base = String((c?.title) || cv.title || 'canvas').replace(/[\\/:*?"<>|]+/g, '_').trim().slice(0, 60) || 'canvas';
        const blob = new Blob([JSON.stringify(cv, null, 2)], { type: 'application/json' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url; a.download = base + '.json';
        document.body.appendChild(a); a.click(); a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1500);
        setStatus(L('已导出','Exported'));
    } catch(e){ console.error(e); setStatus(L('导出失败','Export failed')); }
}

/* ===== Export canvas with referenced resources ===== */
const ZIP_ENCODER = new TextEncoder();
let ZIP_CRC_TABLE = null;

function safeExportBase(name, fallback = 'canvas'){
    return String(name || fallback).replace(/[\\/:*?"<>|]+/g, '_').trim().slice(0, 60) || fallback;
}

function collectCanvasResourceUrls(value, out = [], seen = new Set()){
    if(value == null) return out;
    if(typeof value === 'string'){
        const text = value.trim();
        if(isCanvasResourceUrl(text) && !seen.has(text)){
            seen.add(text);
            out.push(text);
        }
        return out;
    }
    if(Array.isArray(value)){
        value.forEach(item => collectCanvasResourceUrls(item, out, seen));
        return out;
    }
    if(typeof value === 'object'){
        Object.values(value).forEach(item => collectCanvasResourceUrls(item, out, seen));
    }
    return out;
}

function isCanvasResourceUrl(url){
    return url.startsWith('/assets/') || url.startsWith('/output/') || /^https?:\/\//i.test(url);
}

function exportResourceName(url, index, used){
    let name = '';
    try {
        const parsed = new URL(url, location.origin);
        name = decodeURIComponent(parsed.pathname.split('/').filter(Boolean).pop() || '');
    } catch(e) {
        name = String(url || '').split(/[?#]/)[0].split('/').pop() || '';
    }
    name = safeExportBase(name || `resource-${String(index + 1).padStart(3, '0')}`, `resource-${index + 1}`);
    if(!/\.[a-z0-9]{1,8}$/i.test(name)) name += '.bin';
    let finalName = `resources/${name}`;
    const dot = finalName.lastIndexOf('.');
    const stem = dot > 0 ? finalName.slice(0, dot) : finalName;
    const ext = dot > 0 ? finalName.slice(dot) : '';
    let suffix = 2;
    while(used.has(finalName)){
        finalName = `${stem}-${suffix}${ext}`;
        suffix++;
    }
    used.add(finalName);
    return finalName;
}

async function fetchResourceBytes(url){
    const res = await fetch(url);
    if(!res.ok) throw new Error(`HTTP ${res.status}`);
    return new Uint8Array(await res.arrayBuffer());
}

function zipCrc32(bytes){
    if(!ZIP_CRC_TABLE){
        ZIP_CRC_TABLE = new Uint32Array(256);
        for(let i = 0; i < 256; i++){
            let c = i;
            for(let k = 0; k < 8; k++) c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
            ZIP_CRC_TABLE[i] = c >>> 0;
        }
    }
    let crc = 0xffffffff;
    for(let i = 0; i < bytes.length; i++) crc = ZIP_CRC_TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
    return (crc ^ 0xffffffff) >>> 0;
}

function zipDosTime(date = new Date()){
    const time = (date.getHours() << 11) | (date.getMinutes() << 5) | Math.floor(date.getSeconds() / 2);
    const year = Math.max(1980, date.getFullYear());
    const day = ((year - 1980) << 9) | ((date.getMonth() + 1) << 5) | date.getDate();
    return { time, day };
}

function zipHeader(signature, size){
    const bytes = new Uint8Array(size);
    const view = new DataView(bytes.buffer);
    view.setUint32(0, signature, true);
    return { bytes, view };
}

function createZipBlob(entries){
    const now = zipDosTime();
    const files = [];
    const central = [];
    let offset = 0;
    entries.forEach(entry => {
        const nameBytes = ZIP_ENCODER.encode(entry.name);
        const data = entry.bytes instanceof Uint8Array ? entry.bytes : ZIP_ENCODER.encode(String(entry.bytes || ''));
        const crc = zipCrc32(data);
        const local = zipHeader(0x04034b50, 30 + nameBytes.length);
        local.view.setUint16(4, 20, true);
        local.view.setUint16(6, 0x0800, true);
        local.view.setUint16(8, 0, true);
        local.view.setUint16(10, now.time, true);
        local.view.setUint16(12, now.day, true);
        local.view.setUint32(14, crc, true);
        local.view.setUint32(18, data.length, true);
        local.view.setUint32(22, data.length, true);
        local.view.setUint16(26, nameBytes.length, true);
        local.bytes.set(nameBytes, 30);
        files.push(local.bytes, data);

        const cd = zipHeader(0x02014b50, 46 + nameBytes.length);
        cd.view.setUint16(4, 20, true);
        cd.view.setUint16(6, 20, true);
        cd.view.setUint16(8, 0x0800, true);
        cd.view.setUint16(10, 0, true);
        cd.view.setUint16(12, now.time, true);
        cd.view.setUint16(14, now.day, true);
        cd.view.setUint32(16, crc, true);
        cd.view.setUint32(20, data.length, true);
        cd.view.setUint32(24, data.length, true);
        cd.view.setUint16(28, nameBytes.length, true);
        cd.view.setUint32(42, offset, true);
        cd.bytes.set(nameBytes, 46);
        central.push(cd.bytes);
        offset += local.bytes.length + data.length;
    });
    const centralSize = central.reduce((sum, bytes) => sum + bytes.length, 0);
    const end = zipHeader(0x06054b50, 22);
    end.view.setUint16(8, entries.length, true);
    end.view.setUint16(10, entries.length, true);
    end.view.setUint32(12, centralSize, true);
    end.view.setUint32(16, offset, true);
    return new Blob([...files, ...central, end.bytes], { type:'application/zip' });
}

async function exportCanvasWithResources(id){
    if(window.ICEArchiveTransfer && typeof window.ICEArchiveTransfer.exportCanvasArchivePortable === 'function'){
        try {
            await window.ICEArchiveTransfer.exportCanvasArchivePortable(id, {
                onStatus: (msg) => setStatus(msg),
            });
            return;
        } catch(e){
            console.error(e);
            setStatus(e?.message || L('跨环境导出失败','Export failed'));
            return;
        }
    }
    setStatus(L('导出组件未就绪，请刷新页面后重试','Export module unavailable'));
}

async function importCanvasArchiveFile(file){
    if(!file) return;
    if(!window.ICEArchiveTransfer || typeof window.ICEArchiveTransfer.importArchiveChunked !== 'function'){
        setStatus(L('分片导入组件未就绪，请刷新页面后重试','Import module unavailable'));
        return;
    }
    try {
        const targetScope = (scopeState && scopeState.scope) || 'personal';
        const targetDepartmentId = targetScope === 'department'
            ? ((scopeState && scopeState.departmentId) || (workspaceCtx && workspaceCtx.department_id) || '')
            : '';
        const session = await window.ICEArchiveTransfer.importArchiveChunked(file, {
            mode: 'new_canvas',
            targetProjectId: currentProjectId || 'default',
            targetScope,
            targetDepartmentId,
            onStatus: (msg) => setStatus(msg),
        });
        if(session && session.status === 'completed'){
            await loadAll();
            setStatus(L('画布归档已导入完成','Canvas archive imported'));
        }
    } catch(e){
        console.error(e);
        setStatus(e?.message || L('导入归档失败','Import failed'));
    }
}

/* ===== Cut / paste a canvas across projects ===== */
function cutCanvas(id){
    clipboardCanvasId = id;
    setStatus(L('已剪切，切换到目标项目后点“粘贴到此项目”','Cut — open another project, then Paste'));
    renderBoard();
}
function updatePasteBtn(){
    if(!pasteCanvasBtn) return;
    const show = !!clipboardCanvasId && canvases.some(x => x.id === clipboardCanvasId);
    pasteCanvasBtn.style.display = show ? 'inline-flex' : 'none';
}
async function pasteCanvas(){
    if(!clipboardCanvasId) return;
    const c = canvases.find(x => x.id === clipboardCanvasId);
    const targetPid = currentProjectId;
    clipboardCanvasId = null;
    if(!c){ updatePasteBtn(); renderBoard(); return; }
    if((c.project || 'default') === targetPid){ renderBoard(); setStatus(L('已在当前项目','Already in this project')); return; }
    await moveCanvasToProject(c.id, targetPid);
}

function startCardRename(canvasId){
    const card = _findCardEl(canvasId);
    const c = canvases.find(x => x.id === canvasId);
    if(!card || !c) return;
    const titleEl = card.querySelector('.ws-card-title');
    if(!titleEl || titleEl.querySelector('input')) return;
    const input = document.createElement('input');
    input.type = 'text'; input.maxLength = 80; input.value = c.title || '';
    input.className = 'ws-card-title-input';
    titleEl.innerHTML = ''; titleEl.appendChild(input);
    input.onmousedown = e => e.stopPropagation();
    input.onclick = e => e.stopPropagation();
    input.focus(); input.select();
    let done = false;
    const finish = commit => {
        if(done) return; done = true;
        const v = input.value.trim();
        if(commit && v && v !== c.title) setCanvasTitle(canvasId, v);
        else renderBoard();
    };
    input.onblur = () => finish(true);
    input.onkeydown = e => {
        e.stopPropagation();
        if(e.key === 'Enter'){ e.preventDefault(); finish(true); }
        if(e.key === 'Escape'){ e.preventDefault(); finish(false); }
    };
}

async function setCanvasTitle(id, title){
    const c = canvases.find(x => x.id === id);
    if(c) c.title = title;
    renderBoard();
    await persistMeta(id, { title });
}

async function moveCanvasToProject(id, projectId){
    const c = canvases.find(x => x.id === id);
    if(c) c.project = projectId;
    renderBoard();
    renderProjects();
    setStatus(L('已移动','Moved'));
    await persistMeta(id, { project: projectId });
}

/* ===== Card meta persist (POST /meta) ===== */
async function persistMeta(id, patch){
    try {
        const res = await fetch(`/api/canvases/${encodeURIComponent(id)}/meta`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(patch)
        });
        if(!res.ok) throw new Error('meta save failed');
        const data = await res.json();
        if(data.canvas){
            const idx = canvases.findIndex(x => x.id === id);
            if(idx >= 0) canvases[idx] = { ...canvases[idx], ...data.canvas };
        }
    } catch(e){ console.error(e); setStatus(L('保存失败','Save failed')); }
}

/* ===== Delete canvas (soft -> trash, with confirm) ===== */
async function deleteCanvas(id){
    const c = canvases.find(x => x.id === id);
    if(!c) return;
    try {
        const res = await fetch(`/api/canvases/${encodeURIComponent(id)}`, { method: 'DELETE' });
        if(!res.ok) throw new Error('delete failed');
        canvases = canvases.filter(x => x.id !== id);
        renderBoard();
        renderProjects();
        refreshTrashCount();
        setStatus(L('已移入回收站','Moved to trash'));
    } catch(e){ console.error(e); setStatus(L('删除失败','Delete failed')); }
}

/* ===== Trash / recycle bin ===== */
async function refreshTrashCount(){
    try {
        const qs = _currentScopeQuery();
        const res = await fetch('/api/canvases/trash' + (qs ? '?' + qs : ''));
        if(!res.ok) return;
        const data = await res.json();
        deletedCanvases = data.canvases || [];
        const n = deletedCanvases.length;
        trashBadge.textContent = String(n);
        trashBadge.classList.toggle('visible', n > 0);
    } catch(e){}
}
async function openTrashView(){
    trashEntryBtn.classList.add('active');
    trashPanel.classList.add('active');
    closeCardMenu(); closeCreateCard();
    await loadTrash();
}
function closeTrashView(){
    trashEntryBtn.classList.remove('active');
    trashPanel.classList.remove('active');
}
async function loadTrash(){
    try {
        const qs = _currentScopeQuery();
        const res = await fetch('/api/canvases/trash' + (qs ? '?' + qs : ''));
        if(!res.ok) throw new Error('trash load failed');
        const data = await res.json();
        deletedCanvases = data.canvases || [];
        renderTrash();
        const n = deletedCanvases.length;
        trashBadge.textContent = String(n);
        trashBadge.classList.toggle('visible', n > 0);
    } catch(e){ console.error(e); setStatus(L('加载回收站失败','Load trash failed')); }
}
function renderTrash(){
    trashListEl.innerHTML = '';
    if(!deletedCanvases.length){
        const empty = document.createElement('div');
        empty.className = 'ws-trash-empty';
        empty.textContent = L('回收站为空','Trash is empty');
        trashListEl.appendChild(empty);
        return;
    }
    deletedCanvases.forEach(c => {
        const isSmart = (c.kind || 'classic') === 'smart';
        const projName = (projects.find(p => p.id === (c.project || 'default')) || {}).name || L('默认项目','Default');
        const card = document.createElement('div');
        card.className = 'ws-trash-card';
        card.dataset.canvasId = c.id;
        card.innerHTML = `
            <div class="ws-card-top">
                <span class="ws-card-icon">${renderCanvasIcon(isSmart && /[^\x00-\x7F]/.test(c.icon || '') ? 'sparkles' : c.icon, 17)}</span>
                <span class="ws-card-kind ${isSmart ? 'smart' : 'classic'}">${isSmart ? L('智能','Smart') : L('普通','Classic')}</span>
            </div>
            <div class="ws-card-title">${escapeHtml(c.title)}</div>
            <div class="ws-card-meta"><span class="ws-card-nodes">${escapeHtml(projName)}</span><span class="ws-card-meta-dot"></span><span class="ws-card-time">${formatCanvasTime(c.deleted_at)}</span></div>
            <div class="ws-card-actions">
                <button class="ws-trash-act restore" type="button"><i data-lucide="rotate-ccw" class="w-3.5 h-3.5"></i><span>${L('恢复','Restore')}</span></button>
                <button class="ws-trash-act purge" type="button"><i data-lucide="trash-2" class="w-3.5 h-3.5"></i><span>${L('彻底删除','Delete')}</span></button>
            </div>
            <div class="ws-trash-confirm">
                <div class="ws-trash-confirm-title">${L('彻底删除？不可恢复','Delete permanently?')}</div>
                <div class="ws-trash-confirm-actions">
                    <button class="ws-trash-confirm-yes" type="button">${L('删除','Delete')}</button>
                    <button class="ws-trash-confirm-no" type="button">${L('取消','Cancel')}</button>
                </div>
            </div>`;
        card.querySelector('.ws-trash-act.restore').onclick = () => restoreCanvas(c.id);
        card.querySelector('.ws-trash-act.purge').onclick = () => card.classList.add('confirming');
        card.querySelector('.ws-trash-confirm-yes').onclick = () => purgeCanvas(c.id);
        card.querySelector('.ws-trash-confirm-no').onclick = () => card.classList.remove('confirming');
        trashListEl.appendChild(card);
    });
    refreshIcons();
}
async function restoreCanvas(id){
    try {
        const res = await fetch(`/api/canvases/${encodeURIComponent(id)}/restore`, { method: 'POST' });
        if(!res.ok) throw new Error('restore failed');
        deletedCanvases = deletedCanvases.filter(c => c.id !== id);
        await loadAll();           // restored canvas returns to its stored project
        renderTrash();
        setStatus(L('已恢复','Restored'));
    } catch(e){ console.error(e); setStatus(L('恢复失败','Restore failed')); }
}
async function purgeCanvas(id){
    try {
        const res = await fetch(`/api/canvases/${encodeURIComponent(id)}/purge`, { method: 'DELETE' });
        if(!res.ok) throw new Error('purge failed');
        deletedCanvases = deletedCanvases.filter(c => c.id !== id);
        renderTrash();
        const n = deletedCanvases.length;
        trashBadge.textContent = String(n);
        trashBadge.classList.toggle('visible', n > 0);
        setStatus(L('已彻底删除','Deleted'));
    } catch(e){ console.error(e); setStatus(L('删除失败','Delete failed')); }
}

/* ===== Event bindings ===== */
board.addEventListener('mousedown', onBoardPanStart);
document.addEventListener('mousemove', onBoardPanMove);
document.addEventListener('mouseup', onBoardPanEnd);
board.addEventListener('wheel', onBoardWheel, { passive: false });
board.addEventListener('dblclick', e => {
    if(boardDisplayMode !== 'board') return;
    if(e.target.closest('.ws-card') || e.target.closest('.ws-create-card')) return;
    openCreateCard(screenToWorld(e.clientX, e.clientY));
});

newCanvasBtn.addEventListener('click', () => openCreateCard(boardCenterWorld()));
importArchiveBtn?.addEventListener('click', () => {
    if(importArchiveInput){
        importArchiveInput.value = '';
        importArchiveInput.click();
    }
});
importArchiveInput?.addEventListener('change', (e) => {
    const file = e.target?.files?.[0];
    if(file) importCanvasArchiveFile(file);
});
emptyCreateCanvasBtn?.addEventListener('mousedown', e => e.stopPropagation());
emptyCreateCanvasBtn?.addEventListener('click', e => {
    e.stopPropagation();
    openCreateCard(boardCenterWorld());
});
boardRefreshBtn.addEventListener('click', loadAll);
boardLoadRetry.addEventListener('click', loadAll);
boardResetViewBtn.addEventListener('click', resetView);
pasteCanvasBtn?.addEventListener('click', pasteCanvas);
viewModeBar?.querySelectorAll('[data-mode]').forEach(btn => {
    btn.addEventListener('click', () => setDisplayMode(btn.dataset.mode));
});

newProjectBtn.addEventListener('click', openNewProject);
newProjectConfirm.addEventListener('click', createProject);
newProjectCancel.addEventListener('click', closeNewProject);
newProjectInput.addEventListener('keydown', e => {
    if(e.key === 'Enter'){ e.preventDefault(); createProject(); }
    if(e.key === 'Escape'){ e.preventDefault(); closeNewProject(); }
});

trashEntryBtn.addEventListener('click', () => {
    if(trashPanel.classList.contains('active')) closeTrashView();
    else openTrashView();
});
trashCloseBtn.addEventListener('click', closeTrashView);

// close card menu when clicking outside
document.addEventListener('mousedown', e => {
    if(document.querySelector('.ws-card-pop') && !e.target.closest('.ws-card-pop') && !e.target.closest('.ws-card-menu')){
        closeCardMenu();
    }
    if(document.querySelector('.ws-card.confirming-delete, .ws-gallery-card.confirming-delete') && !e.target.closest('.ws-card.confirming-delete, .ws-gallery-card.confirming-delete')){
        document.querySelectorAll('.ws-card.confirming-delete, .ws-gallery-card.confirming-delete').forEach(el => el.classList.remove('confirming-delete'));
    }
});

document.addEventListener('keydown', e => {
    if(e.key !== 'Escape') return;
    closeCardMenu();
    closeCreateCard();
    document.querySelectorAll('.ws-card.confirming-delete, .ws-gallery-card.confirming-delete').forEach(el => el.classList.remove('confirming-delete'));
    if(trashPanel.classList.contains('active')) closeTrashView();
});

// language switch & live canvas_updated sync from parent (index.html)
let canvasLiveSyncTimer = null;
window.addEventListener('message', event => {
    if(event.origin && event.origin !== location.origin) return;
    if(event.data?.type === 'studio-lang'){
        if(event.data.lang && window.StudioI18n) StudioI18n.set(event.data.lang);
        window.StudioI18n?.apply?.();
        renderProjects();
        renderBoard();
        if(trashPanel.classList.contains('active')) renderTrash();
        refreshIcons();
    } else if(event.data?.type === 'canvas_updated'){
        clearTimeout(canvasLiveSyncTimer);
        canvasLiveSyncTimer = setTimeout(() => { if(listHasLoaded) loadAll(); }, 350);
    }
});

/* ===== Boot ===== */
window.StudioI18n?.apply?.();
applyViewport();
loadAll();
refreshIcons();
