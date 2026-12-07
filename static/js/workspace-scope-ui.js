/* 共享三层空间（我的 / 本部门 / 全公司）UI 与跨画布协作辅助模块 */
(function (root) {
    'use strict';

    let cachedContext = null;
    let contextPromise = null;

    function esc(text) {
        return String(text == null ? '' : text).replace(/[&<>"']/g, s => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        }[s]));
    }

    function scopeLabel(scope) {
        if (scope === 'department') return '部门公共';
        if (scope === 'company') return '公司公共';
        return '我的';
    }

    async function loadContext(force = false) {
        if (!force && cachedContext) return cachedContext;
        if (!force && contextPromise) return contextPromise;
        contextPromise = fetch('/enterprise/api/workspace/context', { credentials: 'same-origin' })
            .then(res => (res.ok ? res.json() : null))
            .then(data => {
                cachedContext = data || {
                    user_id: '',
                    is_system_admin: false,
                    is_dept_manager: false,
                    department_id: '',
                    department_name: '',
                    available_scopes: ['personal', 'company'],
                    writable_public_scopes: [],
                    manageable_public_scopes: [],
                    departments: [],
                    schema_v5_ready: false,
                };
                return cachedContext;
            })
            .catch(() => ({
                user_id: '',
                is_system_admin: false,
                is_dept_manager: false,
                department_id: '',
                department_name: '',
                available_scopes: ['personal', 'company'],
                writable_public_scopes: [],
                manageable_public_scopes: [],
                departments: [],
                schema_v5_ready: false,
            }))
            .finally(() => { contextPromise = null; });
        return contextPromise;
    }

    async function loadOrgTree(domain = 'canvas') {
        const res = await fetch(`/enterprise/api/workspace/org-tree?domain=${encodeURIComponent(domain)}`, {
            credentials: 'same-origin',
        });
        if (!res.ok) return null;
        return res.json();
    }

    function buildScopeQueryParams(state) {
        const params = new URLSearchParams();
        if (!state || !state.scope) return params;
        params.set('scope', state.scope);
        if (state.viewMode) params.set('view_mode', state.viewMode);
        if (state.departmentId) params.set('department_id', state.departmentId);
        if (state.memberId) params.set('member_id', state.memberId);
        if (state.unowned) params.set('unowned', '1');
        if (state.inactive) params.set('inactive', '1');
        if (state.unassigned) params.set('unassigned', '1');
        return params;
    }

    function mountScopeBar(container, { context, activeScope, onChange, block = false }) {
        if (!container) return;
        const scopes = (context && Array.isArray(context.available_scopes) && context.available_scopes.length)
            ? context.available_scopes
            : ['personal', 'company'];
        const labels = { personal: '我的', department: '本部门', company: '全公司' };
        container.innerHTML = '';
        const bar = document.createElement('div');
        bar.className = 'ws-scope-bar' + (block ? ' ws-scope-block' : '');
        bar.setAttribute('role', 'tablist');
        scopes.forEach(sc => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'ws-scope-pill' + (sc === activeScope ? ' active' : '');
            btn.dataset.scope = sc;
            btn.textContent = labels[sc] || sc;
            btn.onclick = () => {
                if (sc === activeScope) return;
                onChange && onChange(sc);
            };
            bar.appendChild(btn);
        });
        container.appendChild(bar);
    }

    function mountOrgTree(container, { context, orgTree, scopeState, onSelect, domainLabel = '内容' }) {
        if (!container) return;
        container.innerHTML = '';
        if (!scopeState || scopeState.scope === 'personal') {
            container.hidden = true;
            return;
        }
        container.hidden = false;
        const wrap = document.createElement('div');
        wrap.className = 'ws-org-section';

        const isDept = scopeState.scope === 'department';
        const isComp = scopeState.scope === 'company';
        const canInspect = isDept
            ? Boolean(context?.can_inspect_dept_members)
            : Boolean(context?.can_inspect_company_members);

        // 1. 公共区入口
        const pubBtn = document.createElement('button');
        pubBtn.type = 'button';
        const pubActive = scopeState.viewMode === 'public' && !scopeState.memberId && !scopeState.unowned && !scopeState.inactive && !scopeState.unassigned;
        pubBtn.className = 'ws-org-item' + (pubActive ? ' active' : '');
        const pubTitle = isDept
            ? `${context?.department_name || '本部门'}公共${domainLabel}`
            : `公司公共${domainLabel}`;
        pubBtn.innerHTML = `<span>${esc(pubTitle)}</span><span class="ws-scope-badge ${isDept ? 'department' : 'company'}">公共</span>`;
        pubBtn.onclick = () => onSelect({
            scope: scopeState.scope,
            viewMode: 'public',
            departmentId: isDept ? (scopeState.departmentId || context?.department_id || '') : '',
            memberId: '',
            unowned: false,
            inactive: false,
            unassigned: false,
        });
        wrap.appendChild(pubBtn);

        // 系统管理员在「本部门」视角下可切换查看指定部门
        if (isDept && context?.is_system_admin && Array.isArray(context.departments) && context.departments.length > 0) {
            const deptSelect = document.createElement('select');
            deptSelect.className = 'ws-org-search';
            const currentDept = scopeState.departmentId || context.department_id || context.departments[0].id;
            context.departments.forEach(d => {
                const opt = document.createElement('option');
                opt.value = d.id;
                opt.textContent = `切换部门：${d.name}`;
                if (d.id === currentDept) opt.selected = true;
                deptSelect.appendChild(opt);
            });
            deptSelect.onchange = () => onSelect({
                scope: 'department',
                viewMode: 'public',
                departmentId: deptSelect.value,
                memberId: '',
                unowned: false,
                inactive: false,
                unassigned: false,
            });
            wrap.appendChild(deptSelect);
        }

        if (!canInspect || !orgTree) {
            container.appendChild(wrap);
            return;
        }

        // 2. 可折叠 + 限高内部滚动的成员空间目录（防止成员较多时挤压下方项目/资产列表）
        const stateStore = root.__wsOrgFoldState || (root.__wsOrgFoldState = { panelCollapsed: {}, deptCollapsed: {} });
        const deptsAll = Array.isArray(orgTree.departments) ? orgTree.departments : [];
        const activeDeptFilter = isDept ? (scopeState.departmentId || context?.department_id || '') : '';
        const visibleDepts = isDept && activeDeptFilter ? deptsAll.filter(d => d.id === activeDeptFilter) : deptsAll;
        const totalMemberCount = visibleDepts.reduce((acc, d) => acc + ((d.members || []).length), 0)
            + (isComp && context?.is_system_admin ? (orgTree.unassigned_members || []).length : 0);

        const panelKey = `${scopeState.scope}:${activeDeptFilter || 'all'}`;
        if (scopeState.viewMode === 'member' || scopeState.inactive || scopeState.unowned) {
            stateStore.panelCollapsed[panelKey] = false;
        }
        const isPanelCollapsed = Boolean(stateStore.panelCollapsed[panelKey]);

        const toggleBtn = document.createElement('button');
        toggleBtn.type = 'button';
        toggleBtn.className = 'ws-org-members-toggle';
        const syncToggleLabel = (collapsed) => {
            toggleBtn.innerHTML = `<span>成员空间（${totalMemberCount}人）</span><span>${collapsed ? '展开 ▸' : '收起 ▾'}</span>`;
            toggleBtn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
        };
        syncToggleLabel(isPanelCollapsed);
        wrap.appendChild(toggleBtn);

        const bodyWrap = document.createElement('div');
        bodyWrap.className = 'ws-org-members-body';
        bodyWrap.hidden = isPanelCollapsed;
        wrap.appendChild(bodyWrap);

        toggleBtn.onclick = () => {
            const next = !bodyWrap.hidden;
            bodyWrap.hidden = next;
            stateStore.panelCollapsed[panelKey] = next;
            syncToggleLabel(next);
        };

        const searchInput = document.createElement('input');
        searchInput.type = 'search';
        searchInput.className = 'ws-org-search';
        searchInput.placeholder = '按成员姓名筛选…';
        bodyWrap.appendChild(searchInput);

        const listBox = document.createElement('div');
        listBox.className = 'ws-org-members-scroll';
        bodyWrap.appendChild(listBox);

        function renderMembers(keyword) {
            const q = String(keyword || '').trim().toLowerCase();
            listBox.innerHTML = '';

            visibleDepts.forEach(dept => {
                const members = (dept.members || []).filter(m =>
                    !q || String(m.display_name || '').toLowerCase().includes(q) || String(m.username || '').toLowerCase().includes(q)
                );
                if (q && !members.length) return;

                const hasActiveMember = members.some(m => scopeState.viewMode === 'member' && scopeState.memberId === m.user_id);
                // 全公司视角存在多个部门且未搜索、未选中本部门成员时，允许按部门自由折叠
                const defaultFold = !q && !hasActiveMember && isComp && visibleDepts.length > 2 && members.length > 5;
                const dKey = `${scopeState.scope}:${dept.id}`;
                const collapsed = !q && !hasActiveMember && (dKey in stateStore.deptCollapsed ? stateStore.deptCollapsed[dKey] : defaultFold);

                const head = document.createElement('button');
                head.type = 'button';
                head.className = 'ws-org-group-head' + (collapsed ? ' collapsed' : '');
                head.innerHTML = `<span><span class="ws-org-group-caret">▾</span>${esc(dept.name)}（${members.length}人）</span><span>${dept.total_count || 0}</span>`;
                head.onclick = () => {
                    stateStore.deptCollapsed[dKey] = !collapsed;
                    renderMembers(searchInput.value);
                };
                listBox.appendChild(head);

                if (!collapsed) {
                    members.forEach(m => {
                        const btn = document.createElement('button');
                        btn.type = 'button';
                        const isAct = scopeState.viewMode === 'member' && scopeState.memberId === m.user_id;
                        btn.className = 'ws-org-item ws-org-item-sub' + (isAct ? ' active' : '');
                        const mgrTag = m.is_dept_manager ? ' · 负责人' : '';
                        btn.innerHTML = `<span>${esc(m.display_name)}${mgrTag}</span><span class="ws-org-count">${m.count || 0}</span>`;
                        btn.onclick = () => onSelect({
                            scope: scopeState.scope,
                            viewMode: 'member',
                            departmentId: dept.id,
                            memberId: m.user_id,
                            unowned: false,
                            inactive: false,
                            unassigned: false,
                        });
                        listBox.appendChild(btn);
                    });
                }
            });

            if (isComp && context?.is_system_admin) {
                const unassigned = (orgTree.unassigned_members || []).filter(m =>
                    !q || String(m.display_name || '').toLowerCase().includes(q) || String(m.username || '').toLowerCase().includes(q)
                );
                if (unassigned.length) {
                    const head = document.createElement('div');
                    head.className = 'ws-org-group-head';
                    head.innerHTML = `<span>未分部门成员（${unassigned.length}）</span>`;
                    listBox.appendChild(head);
                    unassigned.forEach(m => {
                        const btn = document.createElement('button');
                        btn.type = 'button';
                        const isAct = scopeState.viewMode === 'member' && scopeState.memberId === m.user_id;
                        btn.className = 'ws-org-item ws-org-item-sub' + (isAct ? ' active' : '');
                        btn.innerHTML = `<span>${esc(m.display_name)}</span><span class="ws-org-count">${m.count || 0}</span>`;
                        btn.onclick = () => onSelect({
                            scope: 'company',
                            viewMode: 'member',
                            departmentId: '',
                            memberId: m.user_id,
                            unowned: false,
                            inactive: false,
                            unassigned: false,
                        });
                        listBox.appendChild(btn);
                    });
                }

                const inactive = (orgTree.inactive_members || []).filter(m =>
                    !q || String(m.display_name || '').toLowerCase().includes(q) || String(m.username || '').toLowerCase().includes(q)
                );
                if (inactive.length) {
                    const btn = document.createElement('button');
                    btn.type = 'button';
                    btn.className = 'ws-org-item' + (scopeState.inactive ? ' active' : '');
                    btn.innerHTML = `<span>已停用成员</span><span class="ws-org-count">${inactive.length}</span>`;
                    btn.onclick = () => onSelect({
                        scope: 'company',
                        viewMode: 'member',
                        departmentId: '',
                        memberId: '',
                        unowned: false,
                        inactive: true,
                        unassigned: false,
                    });
                    listBox.appendChild(btn);
                }

                const unownedBtn = document.createElement('button');
                unownedBtn.type = 'button';
                unownedBtn.className = 'ws-org-item' + (scopeState.unowned ? ' active' : '');
                unownedBtn.innerHTML = `<span>历史未归属（待认领）</span><span class="ws-org-count">${orgTree.unowned_count || 0}</span>`;
                unownedBtn.onclick = () => onSelect({
                    scope: 'company',
                    viewMode: 'member',
                    departmentId: '',
                    memberId: '',
                    unowned: true,
                    inactive: false,
                    unassigned: false,
                });
                listBox.appendChild(unownedBtn);
            }
        }

        searchInput.oninput = () => renderMembers(searchInput.value);
        renderMembers('');
        container.appendChild(wrap);
    }

    function _createModal(title, fieldsHtml, { confirmText = '确定', onSubmit }) {
        const backdrop = document.createElement('div');
        backdrop.className = 'ws-modal-backdrop';
        backdrop.innerHTML = `
            <div class="ws-modal-card" role="dialog" aria-modal="true">
                <h3 class="ws-modal-title">${esc(title)}</h3>
                <div class="ws-modal-body">${fieldsHtml}</div>
                <div class="ws-modal-err" data-role="err"></div>
                <div class="ws-modal-actions">
                    <button type="button" class="ws-modal-btn" data-role="cancel">取消</button>
                    <button type="button" class="ws-modal-btn primary" data-role="ok">${esc(confirmText)}</button>
                </div>
            </div>`;
        document.body.appendChild(backdrop);
        const close = () => backdrop.remove();
        backdrop.addEventListener('click', e => { if (e.target === backdrop) close(); });
        backdrop.querySelector('[data-role="cancel"]').onclick = close;
        const okBtn = backdrop.querySelector('[data-role="ok"]');
        const errEl = backdrop.querySelector('[data-role="err"]');
        okBtn.onclick = async () => {
            errEl.textContent = '';
            okBtn.disabled = true;
            try {
                const res = await onSubmit(backdrop, errEl);
                if (res !== false) close();
            } catch (err) {
                errEl.textContent = err?.message || '操作失败，请重试';
            } finally {
                okBtn.disabled = false;
            }
        };
        return backdrop;
    }

    async function openCloneCanvasDialog(canvasId, { title = '', defaultScope = 'personal', onDone } = {}) {
        const ctx = await loadContext();
        const scopeOpts = [{ value: 'personal', label: '我的（私有副本）' }];
        if (ctx.department_id || ctx.is_system_admin) {
            scopeOpts.push({ value: 'department', label: `部门公共（${ctx.department_name || '选择部门'} · 快照归档）` });
        }
        if (ctx.is_system_admin) {
            scopeOpts.push({ value: 'company', label: '公司公共（全员只读模板）' });
        }
        const depts = ctx.departments || [];
        const fields = `
            <div class="ws-modal-field">
                <label>目标空间</label>
                <select data-field="scope">${scopeOpts.map(o => `<option value="${o.value}" ${o.value === defaultScope ? 'selected' : ''}>${esc(o.label)}</option>`).join('')}</select>
            </div>
            <div class="ws-modal-field" data-wrap="dept" style="display:none">
                <label>目标部门</label>
                <select data-field="dept">${depts.map(d => `<option value="${esc(d.id)}" ${d.id === ctx.department_id ? 'selected' : ''}>${esc(d.name)}</option>`).join('')}</select>
            </div>
            <div class="ws-modal-field">
                <label>目标项目</label>
                <select data-field="project"><option value="default">默认项目</option></select>
            </div>
            <div class="ws-modal-field">
                <label>画布名称</label>
                <input type="text" data-field="title" maxlength="120" value="${esc(defaultScope === 'personal' ? (title ? title + '（副本）' : '') : title)}" placeholder="输入新画布名称">
            </div>`;

        const modal = _createModal(
            defaultScope === 'personal' ? '另存为我的副本' : '归档 / 沉淀画布快照',
            fields,
            {
                confirmText: defaultScope === 'personal' ? '生成副本' : '确认归档',
                onSubmit: async (el) => {
                    const scope = el.querySelector('[data-field="scope"]').value;
                    const deptId = el.querySelector('[data-field="dept"]')?.value || ctx.department_id || '';
                    const projectId = el.querySelector('[data-field="project"]').value;
                    const name = el.querySelector('[data-field="title"]').value.trim();
                    const res = await fetch(`/enterprise/api/workspace/canvases/${encodeURIComponent(canvasId)}/clone`, {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            target_scope: scope,
                            target_department_id: scope === 'department' ? deptId : '',
                            target_project_id: projectId,
                            title: name,
                        }),
                    });
                    const data = await res.json().catch(() => ({}));
                    if (!res.ok) throw new Error(data.detail || data.error || '归档/复制失败');
                    onDone && onDone(data);
                },
            }
        );

        const scopeEl = modal.querySelector('[data-field="scope"]');
        const deptWrap = modal.querySelector('[data-wrap="dept"]');
        const deptEl = modal.querySelector('[data-field="dept"]');
        const projEl = modal.querySelector('[data-field="project"]');

        async function refreshProjects() {
            const sc = scopeEl.value;
            deptWrap.style.display = (sc === 'department' && ctx.is_system_admin && depts.length > 0) ? '' : 'none';
            const qs = new URLSearchParams({ scope: sc, view_mode: 'public', include_counts: 'false' });
            if (sc === 'department') qs.set('department_id', deptEl?.value || ctx.department_id || '');
            const res = await fetch(`/api/projects?${qs}`, { credentials: 'same-origin' });
            if (!res.ok) return;
            const data = await res.json();
            const list = Array.isArray(data.projects) ? data.projects : [];
            projEl.innerHTML = list.map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('') || '<option value="default">默认项目</option>';
        }
        scopeEl.onchange = refreshProjects;
        if (deptEl) deptEl.onchange = refreshProjects;
        refreshProjects();
    }

    async function openPromoteAssetDialog({ url, name = '', kind = 'image', sourceItemId = '', registrations = null, classification = null, defaultScope = 'department', onDone } = {}) {
        const ctx = await loadContext();
        const scopeOpts = [{ value: 'personal', label: '我的素材库' }];
        if (ctx.department_id || ctx.is_system_admin) {
            scopeOpts.push({ value: 'department', label: `部门公共素材库（${ctx.department_name || '选择部门'}）` });
        }
        if (ctx.is_system_admin) {
            scopeOpts.push({ value: 'company', label: '公司公共素材库' });
        }
        const effectiveDefault = scopeOpts.some(o => o.value === defaultScope) ? defaultScope : 'personal';
        const depts = ctx.departments || [];
        const fields = `
            <div class="ws-modal-field">
                <label>目标空间</label>
                <select data-field="scope">${scopeOpts.map(o => `<option value="${o.value}" ${o.value === effectiveDefault ? 'selected' : ''}>${esc(o.label)}</option>`).join('')}</select>
            </div>
            <div class="ws-modal-field" data-wrap="dept" style="display:none">
                <label>目标部门</label>
                <select data-field="dept">${depts.map(d => `<option value="${esc(d.id)}" ${d.id === ctx.department_id ? 'selected' : ''}>${esc(d.name)}</option>`).join('')}</select>
            </div>
            <div class="ws-modal-field">
                <label>目标资产库</label>
                <select data-field="library"><option value="">自动选择默认库</option></select>
            </div>
            <div class="ws-modal-field">
                <label>目标分组</label>
                <select data-field="category"><option value="">自动选择默认分组</option></select>
            </div>
            <div class="ws-modal-field">
                <label>素材名称</label>
                <input type="text" data-field="name" maxlength="160" value="${esc(name)}" placeholder="输入素材名称">
            </div>`;

        const modal = _createModal('归档 / 沉淀到素材库', fields, {
            confirmText: '确认归档',
            onSubmit: async (el) => {
                const scope = el.querySelector('[data-field="scope"]').value;
                const deptId = el.querySelector('[data-field="dept"]')?.value || ctx.department_id || '';
                const libId = el.querySelector('[data-field="library"]').value;
                const catId = el.querySelector('[data-field="category"]').value;
                const title = el.querySelector('[data-field="name"]').value.trim();
                const res = await fetch('/enterprise/api/workspace/assets/promote', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        url,
                        name: title,
                        kind,
                        source_item_id: sourceItemId,
                        registrations,
                        classification,
                        target_scope: scope,
                        target_department_id: scope === 'department' ? deptId : '',
                        target_library_id: libId,
                        target_category_id: catId,
                    }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || data.error || '归档素材失败');
                onDone && onDone(data);
            },
        });

        const scopeEl = modal.querySelector('[data-field="scope"]');
        const deptWrap = modal.querySelector('[data-wrap="dept"]');
        const deptEl = modal.querySelector('[data-field="dept"]');
        const libEl = modal.querySelector('[data-field="library"]');
        const catEl = modal.querySelector('[data-field="category"]');
        let loadedLibs = [];

        function syncCategories() {
            const lib = loadedLibs.find(l => l.id === libEl.value);
            const cats = (lib?.categories || []).filter(c => (c.type || 'image') === 'image');
            catEl.innerHTML = cats.length
                ? cats.map(c => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join('')
                : '<option value="">自动创建/使用默认分组</option>';
        }

        async function refreshLibs() {
            const sc = scopeEl.value;
            deptWrap.style.display = (sc === 'department' && ctx.is_system_admin && depts.length > 0) ? '' : 'none';
            const qs = new URLSearchParams({ scope: sc, view_mode: 'public', catalog: '1' });
            if (sc === 'department') qs.set('department_id', deptEl?.value || ctx.department_id || '');
            const res = await fetch(`/api/asset-library?${qs}`, { credentials: 'same-origin' });
            if (!res.ok) { loadedLibs = []; syncCategories(); return; }
            const data = await res.json();
            loadedLibs = data.library?.libraries || [];
            libEl.innerHTML = loadedLibs.length
                ? loadedLibs.map(l => `<option value="${esc(l.id)}">${esc(l.name)}</option>`).join('')
                : '<option value="">自动创建空间公共资产库</option>';
            syncCategories();
        }
        scopeEl.onchange = refreshLibs;
        if (deptEl) deptEl.onchange = refreshLibs;
        libEl.onchange = syncCategories;
        refreshLibs();
    }

    async function openPromotePromptDialog({ name = '', positive = '', negative = '', description = '', params = {}, defaultScope = 'department', onDone } = {}) {
        const ctx = await loadContext();
        const scopeOpts = [{ value: 'personal', label: '我的提示词库' }];
        if (ctx.department_id || ctx.is_system_admin) {
            scopeOpts.push({ value: 'department', label: `部门公共提示词库（${ctx.department_name || '选择部门'}）` });
        }
        if (ctx.is_system_admin) {
            scopeOpts.push({ value: 'company', label: '公司公共提示词库' });
        }
        const effectiveDefault = scopeOpts.some(o => o.value === defaultScope) ? defaultScope : 'personal';
        const depts = ctx.departments || [];
        const fields = `
            <div class="ws-modal-field">
                <label>目标空间</label>
                <select data-field="scope">${scopeOpts.map(o => `<option value="${o.value}" ${o.value === effectiveDefault ? 'selected' : ''}>${esc(o.label)}</option>`).join('')}</select>
            </div>
            <div class="ws-modal-field" data-wrap="dept" style="${effectiveDefault === 'department' && ctx.is_system_admin && depts.length ? '' : 'display:none'}">
                <label>目标部门</label>
                <select data-field="dept">${depts.map(d => `<option value="${esc(d.id)}" ${d.id === ctx.department_id ? 'selected' : ''}>${esc(d.name)}</option>`).join('')}</select>
            </div>
            <div class="ws-modal-field">
                <label>提示词名称</label>
                <input type="text" data-field="name" maxlength="120" value="${esc(name)}">
            </div>`;
        const modal = _createModal('归档 / 沉淀提示词', fields, {
            confirmText: '确认归档',
            onSubmit: async (el) => {
                const sc = el.querySelector('[data-field="scope"]').value;
                const deptId = el.querySelector('[data-field="dept"]')?.value || ctx.department_id || '';
                const title = el.querySelector('[data-field="name"]').value.trim();
                const res = await fetch('/enterprise/api/workspace/prompts/promote', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        name: title,
                        positive,
                        negative,
                        description,
                        params,
                        target_scope: sc,
                        target_department_id: sc === 'department' ? deptId : '',
                    }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || data.error || '归档提示词失败');
                onDone && onDone(data);
            },
        });
        const scopeEl = modal.querySelector('[data-field="scope"]');
        const deptWrap = modal.querySelector('[data-wrap="dept"]');
        scopeEl.onchange = () => {
            deptWrap.style.display = (scopeEl.value === 'department' && ctx.is_system_admin && depts.length) ? '' : 'none';
        };
    }

    async function openPromoteCharacterDialog({ characterId, name = '', sourceScope = 'personal', sourceDepartmentId = '', sourceOwnerId = '', defaultScope = 'department', onDone } = {}) {
        const ctx = await loadContext();
        const scopeOpts = [{ value: 'personal', label: '我的角色库（私有副本）' }];
        if (ctx.department_id || ctx.is_system_admin) {
            scopeOpts.push({ value: 'department', label: `部门公共角色库（${ctx.department_name || '选择部门'}）` });
        }
        if (ctx.is_system_admin) {
            scopeOpts.push({ value: 'company', label: '公司公共角色库' });
        }
        const effectiveDefault = scopeOpts.some(o => o.value === defaultScope) ? defaultScope : 'personal';
        const depts = ctx.departments || [];
        const fields = `
            <div class="ws-modal-field">
                <label>目标空间</label>
                <select data-field="scope">${scopeOpts.map(o => `<option value="${o.value}" ${o.value === effectiveDefault ? 'selected' : ''}>${esc(o.label)}</option>`).join('')}</select>
            </div>
            <div class="ws-modal-field" data-wrap="dept" style="${effectiveDefault === 'department' && ctx.is_system_admin && depts.length ? '' : 'display:none'}">
                <label>目标部门</label>
                <select data-field="dept">${depts.map(d => `<option value="${esc(d.id)}" ${d.id === ctx.department_id ? 'selected' : ''}>${esc(d.name)}</option>`).join('')}</select>
            </div>
            <div class="ws-modal-field">
                <label>角色名称</label>
                <input type="text" data-field="name" maxlength="80" value="${esc(name)}">
            </div>`;
        const modal = _createModal('沉淀 / 复制角色副本', fields, {
            confirmText: '确认保存',
            onSubmit: async (el) => {
                const sc = el.querySelector('[data-field="scope"]').value;
                const deptId = el.querySelector('[data-field="dept"]')?.value || ctx.department_id || '';
                const title = el.querySelector('[data-field="name"]').value.trim();
                const res = await fetch(`/enterprise/api/me/characters/${encodeURIComponent(characterId)}/promote`, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        source_scope: sourceScope,
                        source_department_id: sourceDepartmentId,
                        source_owner_id: sourceOwnerId,
                        target_scope: sc,
                        target_department_id: sc === 'department' ? deptId : '',
                        name: title,
                    }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || data.error || '操作失败');
                onDone && onDone(data);
            },
        });
        const scopeEl = modal.querySelector('[data-field="scope"]');
        const deptWrap = modal.querySelector('[data-wrap="dept"]');
        scopeEl.onchange = () => {
            deptWrap.style.display = (scopeEl.value === 'department' && ctx.is_system_admin && depts.length) ? '' : 'none';
        };
    }

    const FORK_NOTICE_KEY = 'ice_forked_canvas_notice';
    const SPARKLE_SVG = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9.937 15.5A2 2 0 0 0 8.5 14.063l-6.135-1.582a.5.5 0 0 1 0-.962L8.5 9.936A2 2 0 0 0 9.937 8.5l1.582-6.135a.5.5 0 0 1 .963 0L14.063 8.5A2 2 0 0 0 15.5 9.937l6.135 1.581a.5.5 0 0 1 0 .964L15.5 14.063a2 2 0 0 0-1.437 1.437l-1.582 6.135a.5.5 0 0 1-.963 0z"/></svg>';

    function _cleanForkTitle(rawTitle) {
        const base = String(rawTitle || '').trim()
            .replace(/[（(](?:公司公共|部门公共|只读)[）)]$/g, '')
            .trim();
        if (!base) return '';
        if (base.endsWith('（副本）') || base.endsWith('(副本)')) return base;
        return `${base}（副本）`.slice(0, 120);
    }

    // 底部居中轻量浮层提示条（用于副本创建后「一键换项目」与只读态 Edit-to-Fork 柔和引导）
    let _activeNoticeTimer = null;
    function _showCanvasFloatNotice({ id = 'iceCanvasFloatNotice', text = '', ctaLabel = '', onCta = null, autoHideMs = 10000 } = {}) {
        const old = document.getElementById(id);
        if (old) old.remove();
        clearTimeout(_activeNoticeTimer);

        const el = document.createElement('div');
        el.id = id;
        el.className = 'ice-canvas-float-notice';
        el.setAttribute('role', 'status');
        el.innerHTML = `
            <span class="ice-notice-text">${esc(text)}</span>
            ${ctaLabel ? `<button type="button" class="ice-notice-cta">${esc(ctaLabel)}</button>` : ''}
            <button type="button" class="ice-notice-close" aria-label="关闭">×</button>`;
        document.body.appendChild(el);

        const dismiss = () => {
            clearTimeout(_activeNoticeTimer);
            el.remove();
        };
        el.querySelector('.ice-notice-close').onclick = dismiss;
        const ctaBtn = el.querySelector('.ice-notice-cta');
        if (ctaBtn && typeof onCta === 'function') {
            ctaBtn.onclick = () => onCta({ el, ctaBtn, dismiss });
        }

        const startTimer = () => {
            if (autoHideMs > 0) {
                clearTimeout(_activeNoticeTimer);
                _activeNoticeTimer = setTimeout(dismiss, autoHideMs);
            }
        };
        el.addEventListener('mouseenter', () => clearTimeout(_activeNoticeTimer));
        el.addEventListener('mouseleave', startTimer);
        startTimer();
        return { el, dismiss };
    }

    // 一键做同款：零弹窗直接克隆到「我的 → 默认项目」并无缝跳转进入可编辑个人画布
    let _quickForkInFlight = false;
    async function quickForkCanvas(canvasId, { title = '', kind = 'classic', projectId = 'default', buttonEl = null, onError = null } = {}) {
        if (!canvasId || _quickForkInFlight) return null;
        _quickForkInFlight = true;
        const origHtml = buttonEl ? buttonEl.innerHTML : '';
        if (buttonEl) {
            buttonEl.disabled = true;
            buttonEl.textContent = '正在创建副本…';
        }
        try {
            const res = await fetch(`/enterprise/api/workspace/canvases/${encodeURIComponent(canvasId)}/clone`, {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    target_scope: 'personal',
                    target_department_id: '',
                    target_project_id: projectId || 'default',
                    title: _cleanForkTitle(title),
                }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.detail || data.error || '创建个人副本失败');
            const nc = data.canvas;
            if (nc && nc.id) {
                try {
                    sessionStorage.setItem(FORK_NOTICE_KEY, JSON.stringify({
                        canvasId: nc.id,
                        sourceTitle: String(title || nc.title || '').trim(),
                        projectId: nc.project || 'default',
                        ts: Date.now(),
                    }));
                } catch (_) {}
                const targetPage = (nc.kind || kind) === 'smart' ? '/static/smart-canvas.html' : '/static/canvas.html';
                window.location.href = `${targetPage}?id=${encodeURIComponent(nc.id)}&project=${encodeURIComponent(nc.project || 'default')}&v=20261207.2`;
            }
            return data;
        } catch (err) {
            if (typeof onError === 'function') onError(err);
            else _showCanvasFloatNotice({ text: err?.message || '一键做同款失败，请稍后重试', autoHideMs: 4500 });
            return null;
        } finally {
            _quickForkInFlight = false;
            if (buttonEl) {
                buttonEl.disabled = false;
                buttonEl.innerHTML = origHtml;
            }
        }
    }

    // 轻量个人项目移动弹窗（用于副本创建后「更换项目」或个人画布移动项目）
    async function openMovePersonalProjectDialog(canvasId, { currentProjectId = 'default', onMoved = null } = {}) {
        let projects = [{ id: 'default', name: '默认项目' }];
        try {
            const res = await fetch('/api/projects?scope=personal&view_mode=public&include_counts=false', { credentials: 'same-origin' });
            if (res.ok) {
                const data = await res.json();
                if (Array.isArray(data.projects) && data.projects.length) {
                    projects = data.projects;
                }
            }
        } catch (_) {}

        const fields = `
            <div class="ws-modal-field">
                <label>选择「我的」空间下的目标项目</label>
                <select data-field="project">
                    ${projects.map(p => `<option value="${esc(p.id)}" ${p.id === currentProjectId ? 'selected' : ''}>${esc(p.name)}</option>`).join('')}
                </select>
            </div>`;
        _createModal('更换所属项目', fields, {
            confirmText: '确认移动',
            onSubmit: async (el) => {
                const sel = el.querySelector('[data-field="project"]');
                const nextProjId = sel.value || 'default';
                const nextProjName = sel.options[sel.selectedIndex]?.textContent || '默认项目';
                const res = await fetch(`/api/canvases/${encodeURIComponent(canvasId)}/meta`, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ project: nextProjId }),
                });
                if (!res.ok) {
                    const data = await res.json().catch(() => ({}));
                    throw new Error(data.detail || data.error || '移动项目失败');
                }
                try {
                    const nextUrl = new URL(window.location.href);
                    nextUrl.searchParams.set('project', nextProjId);
                    window.history.replaceState(null, '', nextUrl.toString());
                } catch (_) {}
                if (typeof onMoved === 'function') onMoved(nextProjId, nextProjName);
            },
        });
    }

    function _normalizeCandidateMedia(entry, fallbackKind = '') {
        let rawUrl = '';
        let explicitKind = String(fallbackKind || '').toLowerCase();
        if (typeof entry === 'string') {
            rawUrl = entry.trim();
        } else if (entry && typeof entry === 'object') {
            const keys = ['url', 'src', 'path', 'output', 'output_url', 'outputUrl', 'video', 'video_url', 'videoUrl'];
            for (const k of keys) {
                const candidate = String(entry[k] || '').trim();
                if (candidate) { rawUrl = candidate; break; }
            }
            explicitKind = String(entry.kind || entry.mediaKind || entry.type || fallbackKind || '').toLowerCase();
        }
        if (!rawUrl || !(/^(?:\/assets\/|\/output\/|https?:\/\/)/i.test(rawUrl))) return null;
        const clean = rawUrl.split('?')[0].split('#')[0].toLowerCase();
        if (explicitKind.includes('audio') || /\.(mp3|wav|flac|ogg|m4a|aac|zip|json)$/.test(clean)) return null;
        const kind = (explicitKind.includes('video') || /\.(mp4|webm|mov|mkv)$/.test(clean)) ? 'video' : 'image';
        return { url: rawUrl, kind };
    }

    function _extractCandidateCovers(canvasDoc) {
        const nodes = Array.isArray(canvasDoc?.nodes) ? canvasDoc.nodes : [];
        const result = [];
        const seen = new Set();
        const pushSource = (src, fallbackKind = '') => {
            if (!src) return;
            if (Array.isArray(src)) {
                for (let i = src.length - 1; i >= 0; i--) pushSource(src[i], fallbackKind);
                return;
            }
            if (src && typeof src === 'object' && !src.url && !src.src && !src.path) {
                if (Array.isArray(src.outputs)) pushSource(src.outputs, fallbackKind);
                if (Array.isArray(src.images)) pushSource(src.images, fallbackKind);
                if (Array.isArray(src.videos)) pushSource(src.videos, 'video');
                return;
            }
            const parsed = _normalizeCandidateMedia(src, fallbackKind);
            if (parsed && !seen.has(parsed.url)) {
                seen.add(parsed.url);
                result.push(parsed);
            }
        };
        for (let i = nodes.length - 1; i >= 0; i--) {
            const node = nodes[i];
            if (!node || typeof node !== 'object') continue;
            const nt = String(node.type || '').toLowerCase();
            if (nt !== 'output' && nt !== 'smart-group') continue;
            if (Array.isArray(node.runs)) {
                for (let r = node.runs.length - 1; r >= 0; r--) {
                    const run = node.runs[r];
                    if (!run || typeof run !== 'object') continue;
                    pushSource(run.outputs);
                    pushSource(run.images);
                    pushSource(run.url);
                    pushSource(run.video_url, 'video');
                }
            }
            pushSource(node.outputs);
            pushSource(node.images);
            pushSource(node.url);
        }
        for (let i = nodes.length - 1; i >= 0; i--) {
            const node = nodes[i];
            if (!node || typeof node !== 'object') continue;
            const nt = String(node.type || '').toLowerCase();
            if (nt === 'output' || nt === 'smart-group') continue;
            const fk = String(node.mediaKind || node.kind || '').toLowerCase();
            pushSource(node.images, fk);
            pushSource(node.outputs, fk);
            pushSource(node.url, fk);
            pushSource(node.src, fk);
            pushSource(node.videoUrl, 'video');
        }
        return result;
    }

    function _previewImgUrl(rawUrl, width = 360) {
        if (!rawUrl) return '';
        if (rawUrl.startsWith('/assets/') || rawUrl.startsWith('/output/')) {
            return `/api/media-preview?w=${width}&url=${encodeURIComponent(rawUrl)}`;
        }
        return rawUrl;
    }

    // 设置画布自定义封面弹窗（可选自动提取或画布内任意图片/视频节点）
    async function openCanvasCoverDialog(canvasId, { onSaved = null } = {}) {
        if (!canvasId) return;
        let canvasDoc = null;
        try {
            const res = await fetch(`/api/canvases/${encodeURIComponent(canvasId)}`, { credentials: 'same-origin' });
            if (!res.ok) throw new Error('读取画布内容失败');
            const data = await res.json();
            canvasDoc = data.canvas || data;
        } catch (err) {
            _showCanvasFloatNotice({ text: err?.message || '读取画布失败，无法加载候选封面', autoHideMs: 3600 });
            return;
        }

        const currentCover = String(canvasDoc?.enterprise_cover_url || '').trim();
        const candidates = _extractCandidateCovers(canvasDoc);
        let selectedCover = currentCover;

        const bodyHtml = `
            <div class="ws-cover-picker-tip">选择画布中任意视觉节点作为卡片封面；也可保留「自动提取」始终展示最新成品画面。</div>
            <div class="ws-cover-picker-grid" data-role="grid">
                <button type="button" class="ws-cover-option ws-cover-auto ${selectedCover === '' ? 'selected' : ''}" data-cover-url="">
                    <div class="ws-cover-auto-box">
                        <span>${SPARKLE_SVG}</span>
                        <strong>自动提取最新画面</strong>
                        <small>默认随内容动态更新</small>
                    </div>
                </button>
                ${candidates.map((m, idx) => `
                <button type="button" class="ws-cover-option ${selectedCover === m.url ? 'selected' : ''}" data-cover-url="${esc(m.url)}" title="设为封面 #${idx + 1}">
                    ${m.kind === 'video'
                        ? `<video src="${esc(m.url)}" muted preload="metadata" playsinline></video><span class="ws-cover-kind-chip">视频</span>`
                        : `<img src="${esc(_previewImgUrl(m.url, 360))}" loading="lazy" alt="候选封面" onerror="if(!this.dataset.fb){this.dataset.fb='1';this.src='${esc(m.url)}';}">`}
                </button>`).join('')}
            </div>
            ${candidates.length === 0 ? '<div class="ws-cover-picker-empty">当前画布暂无图片或视频节点，生成或上传视觉素材后即可在此指定封面。</div>' : ''}`;

        const modal = _createModal('设置画布封面', bodyHtml, {
            confirmText: '保存封面',
            onSubmit: async () => {
                const res = await fetch(`/enterprise/api/workspace/canvases/${encodeURIComponent(canvasId)}/cover`, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ cover_url: selectedCover }),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(data.detail || data.error || '设置画布封面失败');
                _showCanvasFloatNotice({
                    text: selectedCover ? '已更新画布自定义封面' : '已恢复自动提取最新画面作为封面',
                    autoHideMs: 3200,
                });
                if (typeof onSaved === 'function') onSaved(data);
            },
        });
        modal.querySelector('.ws-modal-card')?.classList.add('ws-modal-wide');
        const gridEl = modal.querySelector('[data-role="grid"]');
        gridEl?.querySelectorAll('.ws-cover-option').forEach(btn => {
            btn.onclick = () => {
                selectedCover = btn.dataset.coverUrl || '';
                gridEl.querySelectorAll('.ws-cover-option').forEach(el => el.classList.toggle('selected', el === btn));
            };
        });
    }

    // 同步维护前端只读锁状态、DOM 类名与变更事件（消除首帧异步竞态）
    function isCanvasReadOnly() {
        return Boolean(root.__iceCanvasReadOnly);
    }

    function _syncReadOnlyClasses(readOnly) {
        const flag = Boolean(readOnly);
        if (typeof document !== 'undefined') {
            document.documentElement?.classList?.toggle('ice-canvas-readonly', flag);
            document.body?.classList?.toggle('ice-canvas-readonly', flag);
        }
    }

    function applyCanvasAccessState(access, options = {}) {
        if (access && typeof access === 'object') {
            root.__iceCanvasAccess = access;
        }
        const prevReadOnly = root.__iceCanvasReadOnly;
        const prevUnlocked = root.__iceCanvasEditUnlocked;
        const nextReadOnly = Object.prototype.hasOwnProperty.call(options, 'readOnly')
            ? Boolean(options.readOnly)
            : Boolean((access && access.default_read_only) ?? root.__iceCanvasAccess?.default_read_only);
        const nextUnlocked = Boolean(!nextReadOnly && options.unlocked);
        root.__iceCanvasReadOnly = nextReadOnly;
        root.__iceCanvasEditUnlocked = nextUnlocked;
        _syncReadOnlyClasses(nextReadOnly);
        if (!nextReadOnly) {
            hideReadOnlyNodeInspector();
        }
        if (prevReadOnly !== nextReadOnly || prevUnlocked !== nextUnlocked || options.forceEvent) {
            try {
                if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function' && typeof CustomEvent === 'function') {
                    window.dispatchEvent(new CustomEvent('ice-canvas-readonly-change', {
                        detail: {
                            readOnly: nextReadOnly,
                            unlocked: nextUnlocked,
                            access: root.__iceCanvasAccess || null,
                        },
                    }));
                }
            } catch (_) {}
        }
        return nextReadOnly;
    }

    if (typeof document !== 'undefined' && !document.body) {
        document.addEventListener('DOMContentLoaded', () => {
            if (typeof root.__iceCanvasReadOnly === 'boolean') {
                _syncReadOnlyClasses(root.__iceCanvasReadOnly);
            }
        }, { once: true });
    }

    // 安装客户端只读拦截守卫（与后端 403 形成双保险，并在误触编辑时柔和引导「一键做同款」）
    let _lastReadOnlyGuideAt = 0;
    function _setRequestHeader(init, key, value) {
        const nextInit = { ...(init || {}) };
        if (typeof Headers !== 'undefined' && nextInit.headers instanceof Headers) {
            const cloned = new Headers(nextInit.headers);
            cloned.set(key, value);
            nextInit.headers = cloned;
            return nextInit;
        }
        if (Array.isArray(nextInit.headers)) {
            const filtered = nextInit.headers.filter(([k]) => String(k || '').toLowerCase() !== key.toLowerCase());
            filtered.push([key, value]);
            nextInit.headers = filtered;
            return nextInit;
        }
        nextInit.headers = { ...(nextInit.headers || {}), [key]: value };
        return nextInit;
    }

    function _installReadOnlyFetchGuard(canvasId, onReadOnlyBlocked) {
        root.__iceReadOnlyCanvasId = canvasId || root.__iceReadOnlyCanvasId || '';
        if (onReadOnlyBlocked) {
            root.__iceReadOnlyBlockedCallback = onReadOnlyBlocked;
        }
        if (root.__iceReadOnlyFetchInstalled) return;
        root.__iceReadOnlyFetchInstalled = true;
        const origFetch = root.fetch.bind(root);
        root.fetch = function (input, init) {
            try {
                const activeCid = root.__iceReadOnlyCanvasId || canvasId || '';
                const method = String((init && init.method) || (input && input.method) || 'GET').toUpperCase();
                const url = typeof input === 'string' ? input : (input && input.url) || '';
                const isCanvasTouch = Boolean(activeCid) && (
                    url.includes(`/api/canvases/${encodeURIComponent(activeCid)}/touch`)
                    || url.includes(`/api/canvases/${activeCid}/touch`)
                );

                if (root.__iceCanvasReadOnly && method !== 'GET' && method !== 'HEAD') {
                    // 非本人画布打开时的 touch 请求静默返回成功，绝不弹引导提示
                    if (isCanvasTouch) {
                        return Promise.resolve(new Response(
                            JSON.stringify({ ok: true, readonly_noop: true }),
                            { status: 200, headers: { 'Content-Type': 'application/json' } }
                        ));
                    }
                    const isAllowedArchiveOrExport = url.startsWith('/enterprise/api/workspace/')
                        || url.includes('/api/canvas-assets/check')
                        || url.includes('/api/canvas-workflows/export')
                        || url.includes('/api/asset-library')
                        || url.includes('/api/local-assets');
                    const isCanvasSpecificWrite = Boolean(activeCid) && (
                        url.includes(`/api/canvases/${encodeURIComponent(activeCid)}`)
                        || url.includes(`/api/canvases/${activeCid}`)
                    );
                    const isCanvasWrite = !isAllowedArchiveOrExport && (
                        isCanvasSpecificWrite
                        || url.includes('/api/canvas-image-tasks')
                        || url.includes('/api/canvas-comfy-tasks')
                        || url.includes('/api/canvas-video')
                        || url.includes('/api/canvas-llm')
                        || url.includes('/api/runninghub/')
                        || url.includes('/api/online-image')
                        || url.includes('/api/generate')
                        || url.includes('/api/ms/generate')
                        || url.includes('/api/angle/generate')
                        || url.includes('/api/canvas-workflows/import')
                        || url.includes('/api/ai/upload')
                        || url.includes('/api/upload')
                        || url.includes('/api/comfyui/upload-base64')
                        || url.includes('/api/image-segmentation')
                    );
                    if (isCanvasWrite) {
                        const now = Date.now();
                        if (now - _lastReadOnlyGuideAt > 2500 && typeof root.__iceReadOnlyBlockedCallback === 'function') {
                            _lastReadOnlyGuideAt = now;
                            try { root.__iceReadOnlyBlockedCallback(); } catch (_) {}
                        }
                        return Promise.resolve(new Response(
                            JSON.stringify({ error: '当前为只读预览模式，请点击「一键做同款」后继续创作', code: 403, readonly_blocked: true }),
                            { status: 403, headers: { 'Content-Type': 'application/json' } }
                        ));
                    }
                } else if (!root.__iceCanvasReadOnly && root.__iceCanvasEditUnlocked && method !== 'GET' && method !== 'HEAD') {
                    const isCanvasSpecificWrite = Boolean(activeCid) && (
                        url.includes(`/api/canvases/${encodeURIComponent(activeCid)}`)
                        || url.includes(`/api/canvases/${activeCid}`)
                    );
                    if (isCanvasSpecificWrite) {
                        init = _setRequestHeader(init, 'X-Enterprise-Edit-Unlock', '1');
                    }
                }
            } catch (_) {}
            return origFetch(input, init);
        };
    }

    async function mountCanvasAccessBar(canvasId, { kind = 'classic', titleGetter = () => '', onProjectMoved = null } = {}) {
        if (!canvasId) return null;
        _installReadOnlyFetchGuard(canvasId, null);
        const ctx = await loadContext();
        if (!ctx.schema_v5_ready) return null;
        let access = null;
        try {
            const res = await fetch(`/enterprise/api/workspace/canvases/${encodeURIComponent(canvasId)}/access`, {
                credentials: 'same-origin',
            });
            if (!res.ok) return null;
            access = await res.json();
        } catch (_) {
            return null;
        }

        let currentProjectId = new URLSearchParams(window.location.search).get('project') || 'default';
        const handleProjectMoved = (nextProjId, nextProjName) => {
            currentProjectId = nextProjId || 'default';
            if (typeof onProjectMoved === 'function') onProjectMoved(currentProjectId, nextProjName);
            _showCanvasFloatNotice({ text: `已移动到「我的 · ${nextProjName || '默认项目'}」`, autoHideMs: 3600 });
        };

        const showEditToForkGuide = (customText = '') => {
            const sc = access.enterprise_scope || 'personal';
            const label = sc === 'company'
                ? '公司公共模板'
                : sc === 'department'
                    ? `${access.enterprise_department_name || '部门'}公共模板`
                    : '成员画布';
            _showCanvasFloatNotice({
                id: 'iceReadOnlyGuideNotice',
                text: customText || `当前为${label}只读预览，不会修改原模板`,
                ctaLabel: '一键做同款继续创作',
                autoHideMs: 7000,
                onCta: ({ ctaBtn }) => quickForkCanvas(canvasId, {
                    title: titleGetter() || '',
                    kind,
                    buttonEl: ctaBtn,
                }),
            });
        };

        root.__iceQuickForkCurrent = (buttonEl = null) => quickForkCanvas(canvasId, {
            title: titleGetter() || '',
            kind,
            buttonEl,
        });

        _installReadOnlyFetchGuard(canvasId, showEditToForkGuide);
        let readOnly = Boolean(access.default_read_only);
        let custodyEnabled = false;
        let templateEditEnabled = false;
        applyCanvasAccessState(access, { readOnly, unlocked: false });

        let bar = document.getElementById('iceCanvasAccessBar');
        if (bar) bar.remove();
        bar = document.createElement('div');
        bar.id = 'iceCanvasAccessBar';
        document.body.appendChild(bar);

        let openMenuEl = null;
        const closeMenu = () => {
            if (openMenuEl) {
                openMenuEl.remove();
                openMenuEl = null;
            }
            bar.querySelector('.ice-access-more-btn')?.classList.remove('open');
        };
        document.addEventListener('mousedown', e => {
            if (openMenuEl && !openMenuEl.contains(e.target) && !e.target.closest('.ice-access-more-btn')) {
                closeMenu();
            }
        });
        document.addEventListener('keydown', e => {
            if (e.key === 'Escape') closeMenu();
        });

        const openAdvancedClone = (defaultScope) => openCloneCanvasDialog(canvasId, {
            title: titleGetter() || '',
            defaultScope,
            onDone: (data) => {
                if (defaultScope === 'personal' && data?.canvas?.id) {
                    const nc = data.canvas;
                    const targetPage = (nc.kind || kind) === 'smart' ? '/static/smart-canvas.html' : '/static/canvas.html';
                    window.location.href = `${targetPage}?id=${encodeURIComponent(nc.id)}&project=${encodeURIComponent(nc.project || 'default')}&v=20261207.2`;
                    return;
                }
                const targetLabel = data?.canvas?.enterprise_scope === 'company' ? '公司公共模板' : '部门公共模板';
                _showCanvasFloatNotice({ text: `已发布独立快照至「${targetLabel}」`, autoHideMs: 4000 });
            },
        });

        function renderBar() {
            closeMenu();
            const sc = access.enterprise_scope || 'personal';
            const isPublicTemplate = sc === 'department' || sc === 'company';
            const isOwnPersonal = sc === 'personal' && !readOnly && !custodyEnabled;
            const kindClass = kind === 'smart' ? 'kind-smart' : 'kind-classic';

            const deptName = access.enterprise_department_name || '部门';
            const ownerName = access.enterprise_owner_name || '成员';

            if (isOwnPersonal) {
                // 场景 1：个人画布（本人正常创作态）—— 极简不打扰
                bar.className = `ice-canvas-access-bar ${kindClass} compact`;
                bar.innerHTML = `
                    <span class="ws-scope-badge personal">我的</span>
                    <button type="button" class="ice-access-more-btn" data-act="more" title="更多空间操作" aria-label="更多空间操作">···</button>`;
            } else if (custodyEnabled) {
                // 场景 4b：系统管理员显式开启的代管编辑中
                bar.className = `ice-canvas-access-bar ${kindClass} custody`;
                bar.innerHTML = `
                    <span class="ws-scope-badge readonly">代管编辑中 · ${esc(ownerName)}</span>
                    <button type="button" class="ice-access-btn warn" data-act="custody-exit">退出代管</button>`;
            } else if (isPublicTemplate && readOnly) {
                // 场景 2：公共模板（只读浏览态）—— 绝不显示「沉淀到公共」，唯一主 CTA「一键做同款」
                const tplBadge = sc === 'company' ? '公司模板 · 只读' : `${deptName}模板 · 只读`;
                bar.className = `ice-canvas-access-bar ${kindClass}`;
                bar.innerHTML = `
                    <span class="ws-scope-badge ${sc}">${esc(tplBadge)}</span>
                    <button type="button" class="ice-access-btn primary" data-act="quick-fork">${SPARKLE_SVG}<span>一键做同款</span></button>
                    <button type="button" class="ice-access-more-btn" data-act="more" title="更多保存选项" aria-label="更多保存选项">▾</button>`;
            } else if (isPublicTemplate && templateEditEnabled && !readOnly) {
                // 场景 3：对应空间管理员显式开启的「母版维护编辑中」
                const tplBadge = sc === 'company' ? '公司模板 · 母版维护中' : `${deptName}模板 · 母版维护中`;
                bar.className = `ice-canvas-access-bar ${kindClass} custody`;
                bar.innerHTML = `
                    <span class="ws-scope-badge ${sc}">${esc(tplBadge)}</span>
                    <button type="button" class="ice-access-btn warn" data-act="template-exit">退出维护</button>
                    <button type="button" class="ice-access-more-btn" data-act="more" title="更多选项" aria-label="更多选项">▾</button>`;
            } else {
                // 场景 4a：管理员巡检成员个人画布（默认只读）—— 主 CTA「一键做同款」，代管编辑/沉淀收进下拉菜单
                bar.className = `ice-canvas-access-bar ${kindClass}`;
                bar.innerHTML = `
                    <span class="ws-scope-badge readonly">成员：${esc(ownerName)} · 只读</span>
                    <button type="button" class="ice-access-btn primary" data-act="quick-fork">${SPARKLE_SVG}<span>一键做同款</span></button>
                    <button type="button" class="ice-access-more-btn" data-act="more" title="更多管理选项" aria-label="更多管理选项">▾</button>`;
            }

            const forkBtn = bar.querySelector('[data-act="quick-fork"]');
            if (forkBtn) {
                forkBtn.onclick = () => quickForkCanvas(canvasId, {
                    title: titleGetter() || '',
                    kind,
                    buttonEl: forkBtn,
                });
            }

            const exitCustodyBtn = bar.querySelector('[data-act="custody-exit"]');
            if (exitCustodyBtn) {
                exitCustodyBtn.onclick = () => {
                    custodyEnabled = false;
                    readOnly = true;
                    root.__iceCanvasCustodyMode = false;
                    applyCanvasAccessState(access, { readOnly: true, unlocked: false });
                    renderBar();
                };
            }

            const exitTemplateBtn = bar.querySelector('[data-act="template-exit"]');
            if (exitTemplateBtn) {
                exitTemplateBtn.onclick = () => {
                    templateEditEnabled = false;
                    readOnly = true;
                    applyCanvasAccessState(access, { readOnly: true, unlocked: false });
                    renderBar();
                };
            }

            const moreBtn = bar.querySelector('[data-act="more"]');
            if (moreBtn) {
                moreBtn.onclick = (e) => {
                    e.stopPropagation();
                    if (openMenuEl) { closeMenu(); return; }

                    const items = [];
                    if (isOwnPersonal) {
                        items.push({
                            label: '设置画布封面…',
                            onClick: () => openCanvasCoverDialog(canvasId),
                        });
                        items.push({
                            label: '移动到其他项目…',
                            onClick: () => openMovePersonalProjectDialog(canvasId, {
                                currentProjectId,
                                onMoved: handleProjectMoved,
                            }),
                        });
                        items.push({
                            label: '另存一份副本…',
                            onClick: () => openAdvancedClone('personal'),
                        });
                        if (ctx.department_id || ctx.is_system_admin) {
                            items.push({ sep: true });
                            items.push({
                                label: '发布为公共模板…',
                                onClick: () => openAdvancedClone(ctx.department_id ? 'department' : 'company'),
                            });
                        }
                    } else if (isPublicTemplate) {
                        if (!readOnly && templateEditEnabled) {
                            items.push({
                                label: '设置画布封面…',
                                onClick: () => openCanvasCoverDialog(canvasId),
                            });
                        }
                        items.push({
                            label: '另存到指定项目…',
                            onClick: () => openAdvancedClone('personal'),
                        });
                        // 仅当系统管理员查看「部门公共模板」时才允许升级同步到公司公共，公司模板本身不再提供沉淀到公共
                        if (sc === 'department' && ctx.is_system_admin) {
                            items.push({ sep: true });
                            items.push({
                                label: '同步到公司公共模板…',
                                onClick: () => openAdvancedClone('company'),
                            });
                        }
                        if (access.can_maintain_template && readOnly) {
                            items.push({ sep: true });
                            items.push({
                                label: '开启母版维护编辑…',
                                warn: true,
                                onClick: () => {
                                    if (!window.confirm('开启后您的修改将直接覆盖该公共母版，建议日常优先使用「一键做同款」克隆个人副本。确定进入母版维护编辑吗？')) return;
                                    templateEditEnabled = true;
                                    readOnly = false;
                                    applyCanvasAccessState(access, { readOnly: false, unlocked: true });
                                    renderBar();
                                },
                            });
                        }
                    } else {
                        // 巡检成员个人画布
                        items.push({
                            label: '另存到指定项目…',
                            onClick: () => openAdvancedClone('personal'),
                        });
                        if (ctx.department_id || ctx.is_system_admin) {
                            items.push({
                                label: '沉淀为公共模板…',
                                onClick: () => openAdvancedClone(ctx.department_id ? 'department' : 'company'),
                            });
                        }
                        if (access.can_custody_edit) {
                            items.push({ sep: true });
                            items.push({
                                label: '开启代管编辑（记审计）',
                                warn: true,
                                onClick: () => {
                                    if (!window.confirm('开启代管编辑后可修改此成员画布，操作将写入审计日志且新生成资源仍归属原画布作者。确定继续？')) return;
                                    custodyEnabled = true;
                                    readOnly = false;
                                    root.__iceCanvasCustodyMode = true;
                                    applyCanvasAccessState(access, { readOnly: false, unlocked: true });
                                    renderBar();
                                },
                            });
                        }
                    }

                    const menu = document.createElement('div');
                    menu.className = 'ice-access-menu';
                    items.forEach(it => {
                        if (it.sep) {
                            const sep = document.createElement('div');
                            sep.className = 'ice-access-menu-sep';
                            menu.appendChild(sep);
                            return;
                        }
                        const btn = document.createElement('button');
                        btn.type = 'button';
                        btn.className = 'ice-access-menu-item' + (it.warn ? ' warn' : '');
                        btn.textContent = it.label;
                        btn.onclick = () => { closeMenu(); it.onClick(); };
                        menu.appendChild(btn);
                    });
                    document.body.appendChild(menu);
                    const rect = bar.getBoundingClientRect();
                    const mw = menu.offsetWidth || 180;
                    const left = Math.min(Math.max(12, rect.left), window.innerWidth - mw - 12);
                    menu.style.left = `${Math.round(left)}px`;
                    menu.style.top = `${Math.round(rect.bottom + 6)}px`;
                    openMenuEl = menu;
                    moreBtn.classList.add('open');
                };
            }
        }

        renderBar();

        // 若刚刚通过「一键做同款」落入本画布，弹出一次轻提示条支持一键换项目
        try {
            const rawNotice = sessionStorage.getItem(FORK_NOTICE_KEY);
            if (rawNotice) {
                const notice = JSON.parse(rawNotice);
                if (notice && notice.canvasId === canvasId && (Date.now() - Number(notice.ts || 0) < 60000)) {
                    sessionStorage.removeItem(FORK_NOTICE_KEY);
                    const srcLabel = notice.sourceTitle ? `「${notice.sourceTitle.slice(0, 18)}」` : '原模板';
                    _showCanvasFloatNotice({
                        id: 'iceForkedReadyNotice',
                        text: `已基于${srcLabel}创建个人副本（我的 · 默认项目）`,
                        ctaLabel: '更换项目',
                        autoHideMs: 12000,
                        onCta: ({ dismiss }) => {
                            dismiss();
                            openMovePersonalProjectDialog(canvasId, {
                                currentProjectId,
                                onMoved: handleProjectMoved,
                            });
                        },
                    });
                }
            }
        } catch (_) {}

        return access;
    }

    function onWorkspaceEvent(handler) {
        if (typeof handler !== 'function') return () => {};
        const listener = (event) => {
            if (event.origin && event.origin !== location.origin) return;
            const t = event.data && event.data.type;
            if ([
                'asset_library_updated',
                'canvas_updated',
                'prompt_library_updated',
                'local_assets_updated',
                'character_library_updated',
            ].includes(t)) {
                handler(event.data);
            }
        };
        window.addEventListener('message', listener);
        return () => window.removeEventListener('message', listener);
    }

    function notifyReadOnlyEdit(customText = '') {
        if (!root.__iceCanvasReadOnly) return;
        const now = Date.now();
        if (now - _lastReadOnlyGuideAt > 2500 && typeof root.__iceReadOnlyBlockedCallback === 'function') {
            _lastReadOnlyGuideAt = now;
            try { root.__iceReadOnlyBlockedCallback(customText); } catch (_) {}
        }
    }

    // ── 即梦风格只读节点参数学习卡（双画布共享） ─────────────────────────
    let _roInspectorEl = null;
    let _roInspectorNodeId = '';
    let _roInspectorEscBound = false;

    async function _copyTextSafe(text) {
        const value = String(text || '');
        if (!value) return false;
        try {
            if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
                await navigator.clipboard.writeText(value);
                return true;
            }
        } catch (_) {}
        try {
            const ta = document.createElement('textarea');
            ta.value = value;
            ta.style.position = 'fixed';
            ta.style.left = '-9999px';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.select();
            const ok = document.execCommand('copy');
            ta.remove();
            return Boolean(ok);
        } catch (_) {
            return false;
        }
    }

    function _formatInspectorCopySummary(spec) {
        const lines = [];
        lines.push(`【${spec.kindLabel || '画布节点'}】${spec.title || '未命名节点'}`);
        if (spec.subtitle) lines.push(`规格：${spec.subtitle}`);
        if (Array.isArray(spec.params) && spec.params.length) {
            lines.push('');
            lines.push('生成参数：');
            spec.params.forEach(p => {
                if (p && p.label && p.value) lines.push(`- ${p.label}：${p.value}`);
            });
        }
        if (Array.isArray(spec.prompts) && spec.prompts.length) {
            spec.prompts.forEach(pr => {
                if (pr && pr.text) {
                    lines.push('');
                    lines.push(`${pr.label || '提示词'}：`);
                    lines.push(pr.text);
                }
            });
        }
        if (Array.isArray(spec.extraParams) && spec.extraParams.length) {
            lines.push('');
            lines.push('工作流 / 扩展参数：');
            spec.extraParams.forEach(item => {
                if (item && item.label && item.value) lines.push(`- ${item.label}：${item.value}`);
            });
        }
        if (Array.isArray(spec.layers) && spec.layers.length) {
            lines.push('');
            lines.push(`图层清单（共 ${spec.layers.length} 层）：`);
            spec.layers.forEach((layer, i) => {
                lines.push(`- #${i + 1} [${layer.kind === 'text' ? '文字' : '图片'}] ${layer.name || ''}${layer.size ? ` (${layer.size})` : ''}${layer.text ? `：${layer.text}` : ''}`);
            });
        }
        return lines.join('\n');
    }

    function hideReadOnlyNodeInspector() {
        if (_roInspectorEl) {
            _roInspectorEl.remove();
            _roInspectorEl = null;
        }
        _roInspectorNodeId = '';
    }

    function showReadOnlyNodeInspector(spec) {
        if (!spec || typeof document === 'undefined' || !document.body) {
            hideReadOnlyNodeInspector();
            return null;
        }
        const nodeId = String(spec.nodeId || '');
        if (!_roInspectorEl || !_roInspectorEl.isConnected) {
            _roInspectorEl = document.createElement('aside');
            _roInspectorEl.id = 'iceRoNodeInspector';
            _roInspectorEl.className = 'ice-ro-inspector';
            _roInspectorEl.setAttribute('role', 'region');
            _roInspectorEl.setAttribute('aria-label', '节点生成参数详情');
            ['mousedown', 'pointerdown', 'click', 'dblclick', 'wheel'].forEach(ev => {
                _roInspectorEl.addEventListener(ev, e => e.stopPropagation());
            });
            document.body.appendChild(_roInspectorEl);
        }
        if (!_roInspectorEscBound) {
            _roInspectorEscBound = true;
            document.addEventListener('keydown', e => {
                if (e.key === 'Escape' && _roInspectorEl && _roInspectorEl.isConnected) {
                    const cb = _roInspectorEl._onClose;
                    hideReadOnlyNodeInspector();
                    if (typeof cb === 'function') cb();
                }
            });
        }
        _roInspectorNodeId = nodeId;
        _roInspectorEl._onClose = typeof spec.onClose === 'function' ? spec.onClose : null;

        const params = (Array.isArray(spec.params) ? spec.params : []).filter(p => p && p.label && String(p.value ?? '').trim() !== '');
        const prompts = (Array.isArray(spec.prompts) ? spec.prompts : []).filter(p => p && String(p.text || '').trim() !== '');
        const refs = (Array.isArray(spec.refs) ? spec.refs : []).filter(r => r && r.url);
        const layers = Array.isArray(spec.layers) ? spec.layers : [];
        const extraParams = (Array.isArray(spec.extraParams) ? spec.extraParams : []).filter(p => p && p.label && String(p.value ?? '').trim() !== '');
        const primaryPrompt = prompts[0]?.text || '';
        const copySummary = _formatInspectorCopySummary({ ...spec, params, prompts, layers, extraParams });

        const paramsHtml = params.length
            ? `<div>
                <div class="ice-ro-section-label"><span>生成参数与规格</span></div>
                <div class="ice-ro-params-grid">${params.map(p => `
                    <div class="ice-ro-param-chip">
                        <span class="ice-ro-param-k">${esc(p.label)}</span>
                        <span class="ice-ro-param-v">${esc(p.value)}</span>
                    </div>`).join('')}
                </div>
            </div>`
            : '';

        const promptsHtml = prompts.length
            ? prompts.map((p, idx) => `
                <div>
                    <div class="ice-ro-section-label">
                        <span>${esc(p.label || '提示词')}</span>
                        <button type="button" class="ice-ro-btn" data-ro-copy-prompt="${idx}" style="height:22px;padding:0 8px;font-size:11px;">复制</button>
                    </div>
                    <div class="ice-ro-prompt-box">${esc(p.text)}</div>
                </div>`).join('')
            : (spec.emptyPromptHint ? `<div class="ice-ro-prompt-empty">${esc(spec.emptyPromptHint)}</div>` : '');

        const refsHtml = refs.length
            ? `<div>
                <div class="ice-ro-section-label"><span>输入参考图（${refs.length}）· 点击可预览</span></div>
                <div class="ice-ro-refs-row">${refs.map((ref, idx) => `
                    <button type="button" class="ice-ro-ref-item" data-ro-ref-idx="${idx}" title="${esc(ref.name || ref.role || '参考图')}">
                        <img class="ice-ro-ref-thumb" src="${esc(ref.thumbUrl || ref.url)}" alt="" loading="lazy">
                        <span class="ice-ro-ref-meta">
                            <span class="ice-ro-ref-role">${esc(ref.role || `参考图 ${idx + 1}`)}</span>
                            <span class="ice-ro-ref-name">${esc(ref.name || '图片')}</span>
                        </span>
                    </button>`).join('')}
                </div>
            </div>`
            : '';

        const layersHtml = layers.length
            ? `<div>
                <div class="ice-ro-section-label"><span>图层结构清单（共 ${layers.length} 层）</span></div>
                <div class="ice-ro-layers-list">${layers.map((layer, idx) => `
                    <div class="ice-ro-layer-row">
                        ${layer.kind === 'text'
                            ? `<span class="ice-ro-layer-kind-pill">T</span>`
                            : (layer.thumbUrl
                                ? `<img class="ice-ro-layer-thumb" src="${esc(layer.thumbUrl)}" alt="" loading="lazy">`
                                : `<span class="ice-ro-layer-kind-pill">图</span>`)}
                        <div class="ice-ro-layer-main">
                            <span class="ice-ro-layer-name">#${idx + 1} ${esc(layer.name || (layer.kind === 'text' ? '文字层' : '图片层'))}${layer.hidden ? '（已隐藏）' : ''}</span>
                            <span class="ice-ro-layer-meta">${esc([layer.size, layer.text ? `“${layer.text.slice(0, 60)}”` : ''].filter(Boolean).join(' · '))}</span>
                        </div>
                    </div>`).join('')}
                </div>
            </div>`
            : '';

        const extraHtml = extraParams.length
            ? `<div>
                <div class="ice-ro-section-label"><span>工作流 / 详细参数（${extraParams.length}）</span></div>
                <div class="ice-ro-extra-grid">${extraParams.map(item => `
                    <div class="ice-ro-extra-item"><strong>${esc(item.label)}:</strong>${esc(item.value)}</div>`).join('')}
                </div>
            </div>`
            : '';

        const hasQuickFork = typeof root.__iceQuickForkCurrent === 'function';
        _roInspectorEl.innerHTML = `
            <div class="ice-ro-inspector-head">
                <div class="ice-ro-inspector-title-wrap">
                    <span class="ice-ro-inspector-kind">${esc(spec.kindLabel || '画布节点')}</span>
                    <span class="ice-ro-inspector-title" title="${esc(spec.title || '')}">${esc(spec.title || '未命名节点')}</span>
                    ${spec.subtitle ? `<span class="ice-ro-inspector-sub">${esc(spec.subtitle)}</span>` : ''}
                </div>
                <div class="ice-ro-inspector-actions">
                    ${primaryPrompt ? `<button type="button" class="ice-ro-btn" data-ro-act="copy-main-prompt">复制提示词</button>` : ''}
                    <button type="button" class="ice-ro-btn" data-ro-act="copy-all">复制参数</button>
                    <button type="button" class="ice-ro-btn icon-close" data-ro-act="close" title="关闭（Esc）" aria-label="关闭">×</button>
                </div>
            </div>
            <div class="ice-ro-inspector-body">
                ${paramsHtml}
                ${promptsHtml}
                ${refsHtml}
                ${layersHtml}
                ${extraHtml}
            </div>
            <div class="ice-ro-inspector-foot">
                <span>只读学习视图 · 节点已锁定不可拖动，可自由复制参数</span>
                ${hasQuickFork ? `<button type="button" class="ice-ro-btn primary" data-ro-act="quick-fork">${SPARKLE_SVG}<span>一键做同款</span></button>` : ''}
            </div>`;

        const flashCopied = (btn, origLabel) => {
            if (!btn) return;
            btn.textContent = '已复制';
            clearTimeout(btn._copyTimer);
            btn._copyTimer = setTimeout(() => { btn.textContent = origLabel; }, 1400);
        };

        const mainCopyBtn = _roInspectorEl.querySelector('[data-ro-act="copy-main-prompt"]');
        if (mainCopyBtn) {
            mainCopyBtn.onclick = async () => {
                if (await _copyTextSafe(primaryPrompt)) flashCopied(mainCopyBtn, '复制提示词');
            };
        }
        const copyAllBtn = _roInspectorEl.querySelector('[data-ro-act="copy-all"]');
        if (copyAllBtn) {
            copyAllBtn.onclick = async () => {
                if (await _copyTextSafe(copySummary)) flashCopied(copyAllBtn, '复制参数');
            };
        }
        _roInspectorEl.querySelectorAll('[data-ro-copy-prompt]').forEach(btn => {
            const idx = Number(btn.dataset.roCopyPrompt || 0);
            btn.onclick = async () => {
                if (await _copyTextSafe(prompts[idx]?.text || '')) flashCopied(btn, '复制');
            };
        });
        _roInspectorEl.querySelectorAll('[data-ro-ref-idx]').forEach(btn => {
            const idx = Number(btn.dataset.roRefIdx || 0);
            btn.onclick = () => {
                const ref = refs[idx];
                if (ref && typeof spec.onPreviewRef === 'function') spec.onPreviewRef(ref, idx);
            };
        });
        const closeBtn = _roInspectorEl.querySelector('[data-ro-act="close"]');
        if (closeBtn) {
            closeBtn.onclick = () => {
                const cb = _roInspectorEl?._onClose;
                hideReadOnlyNodeInspector();
                if (typeof cb === 'function') cb();
            };
        }
        const forkBtn = _roInspectorEl.querySelector('[data-ro-act="quick-fork"]');
        if (forkBtn && hasQuickFork) {
            forkBtn.onclick = () => root.__iceQuickForkCurrent(forkBtn);
        }
        return _roInspectorEl;
    }

    root.WorkspaceScopeUI = {
        loadContext,
        loadOrgTree,
        buildScopeQueryParams,
        mountScopeBar,
        mountOrgTree,
        openCloneCanvasDialog,
        quickForkCanvas,
        openMovePersonalProjectDialog,
        openCanvasCoverDialog,
        openPromoteAssetDialog,
        openPromotePromptDialog,
        openPromoteCharacterDialog,
        mountCanvasAccessBar,
        applyCanvasAccessState,
        isCanvasReadOnly,
        notifyReadOnlyEdit,
        showReadOnlyNodeInspector,
        hideReadOnlyNodeInspector,
        onWorkspaceEvent,
        scopeLabel,
    };
})(window);
