/**
 * 跨环境大画布流式 ZIP64 导出与 16 MiB 分片上传导入共享前端模块（Schema v6 Phase 2）。
 *
 * 特性：
 * 1. 导出前预检完整性（缺失资源即弹窗逐项列出，严禁静默丢图）；通过后直接触发浏览器原生流式下载；
 * 2. 分片导入支持 16 MiB 分片、强制 X-Chunk-SHA256 校验（自动兼容 HTTPS WebCrypto 与非 HTTPS 局域网纯 JS SHA-256 回退）、
 *    失败重试、进度浮层、协作取消与 finalizing 不可取消（409）清晰提示；
 * 3. 同时支持整画布新建（mode="new_canvas"）与画布内大工作流追加（mode="append_workflow"）。
 */
(function (global) {
    'use strict';

    const DEFAULT_CHUNK_BYTES = 16 * 1024 * 1024;
    const LARGE_FILE_CHUNK_THRESHOLD = 32 * 1024 * 1024;

    /* ── 零依赖纯 JS SHA-256 回退（保障内网 HTTP 非安全上下文也能精确算 X-Chunk-SHA256） ── */
    const SHA256_K = new Uint32Array([
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
    ]);

    function sha256PureJs(bytes) {
        const len = bytes.length;
        const bitLenHi = Math.floor((len * 8) / 0x100000000);
        const bitLenLo = (len * 8) >>> 0;
        const paddedLen = (((len + 9 + 63) >> 6) << 6);
        const buf = new Uint8Array(paddedLen);
        buf.set(bytes);
        buf[len] = 0x80;
        const view = new DataView(buf.buffer);
        view.setUint32(paddedLen - 8, bitLenHi, false);
        view.setUint32(paddedLen - 4, bitLenLo, false);

        let h0 = 0x6a09e667, h1 = 0xbb67ae85, h2 = 0x3c6ef372, h3 = 0xa54ff53a;
        let h4 = 0x510e527f, h5 = 0x9b05688c, h6 = 0x1f83d9ab, h7 = 0x5be0cd19;
        const w = new Uint32Array(64);

        for (let off = 0; off < paddedLen; off += 64) {
            for (let i = 0; i < 16; i++) w[i] = view.getUint32(off + i * 4, false);
            for (let i = 16; i < 64; i++) {
                const s0 = ((w[i - 15] >>> 7) | (w[i - 15] << 25)) ^ ((w[i - 15] >>> 18) | (w[i - 15] << 14)) ^ (w[i - 15] >>> 3);
                const s1 = ((w[i - 2] >>> 17) | (w[i - 2] << 15)) ^ ((w[i - 2] >>> 19) | (w[i - 2] << 13)) ^ (w[i - 2] >>> 10);
                w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
            }
            let a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7;
            for (let i = 0; i < 64; i++) {
                const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
                const ch = (e & f) ^ (~e & g);
                const t1 = (h + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
                const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
                const maj = (a & b) ^ (a & c) ^ (b & c);
                const t2 = (S0 + maj) >>> 0;
                h = g; g = f; f = e; e = (d + t1) >>> 0;
                d = c; c = b; b = a; a = (t1 + t2) >>> 0;
            }
            h0 = (h0 + a) >>> 0; h1 = (h1 + b) >>> 0; h2 = (h2 + c) >>> 0; h3 = (h3 + d) >>> 0;
            h4 = (h4 + e) >>> 0; h5 = (h5 + f) >>> 0; h6 = (h6 + g) >>> 0; h7 = (h7 + h) >>> 0;
        }
        return [h0, h1, h2, h3, h4, h5, h6, h7].map((v) => v.toString(16).padStart(8, '0')).join('');
    }

    async function sha256Hex(arrayBuffer) {
        if (global.crypto && global.crypto.subtle && typeof global.crypto.subtle.digest === 'function') {
            try {
                const digest = await global.crypto.subtle.digest('SHA-256', arrayBuffer);
                return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, '0')).join('');
            } catch (_) {
                /* 非安全上下文降级至纯 JS 实现 */
            }
        }
        return sha256PureJs(new Uint8Array(arrayBuffer));
    }

    function formatBytes(bytes) {
        const n = Number(bytes || 0);
        if (n < 1024) return `${n} B`;
        if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
        if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
        return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
    }

    function escapeHtml(value) {
        return String(value ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function makeIdempotencyKey(file, mode, targetKey) {
        const raw = `${mode}|${targetKey}|${file.name}|${file.size}|${file.lastModified || 0}`;
        return `idem_${sha256PureJs(new TextEncoder().encode(raw)).slice(0, 32)}`;
    }

    /* ── 缺失资源清单阻断弹窗（严禁静默丢图） ── */
    function showMissingResourcesModal(title, message, missingList) {
        if (typeof document === 'undefined') return;
        const old = document.getElementById('iceArchiveMissingModal');
        if (old) old.remove();
        const reasonMap = {
            file_missing: '物理文件缺失',
            file_unreadable: '文件不可读',
            access_denied: '无访问权限',
            size_mismatch: '文件大小异常',
            forbidden_path: '非法路径引用',
        };
        const rows = (Array.isArray(missingList) ? missingList : []).slice(0, 50).map((item, idx) => `
            <div style="padding:8px 10px;border-radius:8px;background:rgba(239,68,68,.08);border:1px solid rgba(239,68,68,.2);margin-bottom:6px;font-size:12px;line-height:1.5;">
                <div style="font-weight:600;color:#dc2626;">#${idx + 1} · ${escapeHtml(reasonMap[item.reason] || item.reason || '资源缺失')}</div>
                <div style="word-break:break-all;opacity:.9;">${escapeHtml(item.url || '')}</div>
                ${item.node_id ? `<div style="opacity:.65;">节点：${escapeHtml(item.node_id)} · 字段：${escapeHtml(item.field || '')}</div>` : ''}
            </div>
        `).join('');
        const more = (missingList?.length || 0) > 50 ? `<div style="font-size:12px;opacity:.7;margin-top:4px;">其余 ${missingList.length - 50} 项已省略。</div>` : '';

        const overlay = document.createElement('div');
        overlay.id = 'iceArchiveMissingModal';
        overlay.style.cssText = 'position:fixed;inset:0;z-index:10050;background:rgba(15,23,42,.55);display:flex;align-items:center;justify-content:center;padding:16px;';
        overlay.innerHTML = `
            <div style="width:min(620px,96vw);max-height:82vh;display:flex;flex-direction:column;background:var(--panel,#1e2430);color:var(--text,#f1f5f9);border:1px solid rgba(148,163,184,.25);border-radius:14px;box-shadow:0 20px 60px rgba(0,0,0,.45);overflow:hidden;">
                <div style="padding:14px 18px;border-bottom:1px solid rgba(148,163,184,.18);display:flex;align-items:center;justify-content:space-between;gap:12px;">
                    <strong style="font-size:15px;">${escapeHtml(title || '跨环境完整导出已中止')}</strong>
                    <button type="button" data-close style="background:none;border:none;color:inherit;cursor:pointer;font-size:18px;line-height:1;">×</button>
                </div>
                <div style="padding:14px 18px;overflow:auto;flex:1;">
                    <p style="margin:0 0 12px;font-size:13px;line-height:1.6;">${escapeHtml(message || '检测到缺失或不可访问的本地资源，为防止静默丢图已中止完整导出。')}</p>
                    ${rows}${more}
                </div>
                <div style="padding:12px 18px;border-top:1px solid rgba(148,163,184,.18);display:flex;justify-content:flex-end;">
                    <button type="button" data-close style="padding:7px 16px;border-radius:8px;border:none;background:#3b82f6;color:#fff;cursor:pointer;font-size:13px;">我知道了</button>
                </div>
            </div>
        `;
        overlay.querySelectorAll('[data-close]').forEach((btn) => { btn.onclick = () => overlay.remove(); });
        overlay.onclick = (e) => { if (e.target === overlay) overlay.remove(); };
        document.body.appendChild(overlay);
    }

    /* ── 分片导入进度与取消浮层 ── */
    function createProgressPanel(filename, totalSize, onCancel) {
        if (typeof document === 'undefined') {
            return { update() {}, setCancelDisabled() {}, close() {} };
        }
        const old = document.getElementById('iceArchiveImportProgress');
        if (old) old.remove();
        const box = document.createElement('div');
        box.id = 'iceArchiveImportProgress';
        box.style.cssText = 'position:fixed;right:20px;bottom:20px;z-index:10040;width:min(380px,92vw);background:var(--panel,#1e2430);color:var(--text,#f1f5f9);border:1px solid rgba(148,163,184,.28);border-radius:12px;box-shadow:0 12px 36px rgba(0,0,0,.38);padding:14px 16px;font-size:13px;';
        box.innerHTML = `
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;">
                <strong style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(filename)}">导入归档：${escapeHtml(filename)}</strong>
                <span data-pct style="font-variant-numeric:tabular-nums;font-weight:600;">0%</span>
            </div>
            <div style="height:6px;border-radius:999px;background:rgba(148,163,184,.22);overflow:hidden;margin-bottom:8px;">
                <div data-bar style="height:100%;width:0%;background:#3b82f6;transition:width .18s ease;"></div>
            </div>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
                <span data-msg style="font-size:12px;opacity:.85;">准备初始化（${escapeHtml(formatBytes(totalSize))}）…</span>
                <button type="button" data-cancel style="padding:4px 10px;border-radius:6px;border:1px solid rgba(239,68,68,.45);background:rgba(239,68,68,.12);color:#ef4444;cursor:pointer;font-size:12px;">取消导入</button>
            </div>
        `;
        const barEl = box.querySelector('[data-bar]');
        const pctEl = box.querySelector('[data-pct]');
        const msgEl = box.querySelector('[data-msg]');
        const cancelBtn = box.querySelector('[data-cancel]');
        cancelBtn.onclick = () => { if (typeof onCancel === 'function') onCancel(); };
        document.body.appendChild(box);
        return {
            update(pct, msg) {
                const clamped = Math.max(0, Math.min(100, Math.round(pct)));
                if (barEl) barEl.style.width = `${clamped}%`;
                if (pctEl) pctEl.textContent = `${clamped}%`;
                if (msgEl && msg != null) msgEl.textContent = String(msg);
            },
            setCancelDisabled(disabled, label) {
                if (!cancelBtn) return;
                cancelBtn.disabled = !!disabled;
                if (label) cancelBtn.textContent = label;
                cancelBtn.style.opacity = disabled ? '0.5' : '1';
            },
            close() { box.remove(); },
        };
    }

    /* ── 跨环境流式 ZIP64 导出整张画布 ── */
    async function exportCanvasArchivePortable(canvasId, opts = {}) {
        const onStatus = typeof opts.onStatus === 'function' ? opts.onStatus : () => {};
        onStatus('正在校验画布全部资源完整性…');
        const preflightUrl = `/api/canvases/${encodeURIComponent(canvasId)}/export-archive?preflight=1`;
        const preRes = await fetch(preflightUrl, { cache: 'no-store' });
        if (!preRes.ok) {
            let body = {};
            try { body = await preRes.json(); } catch (_) {}
            if (preRes.status === 409 && body.code === 'ARCHIVE_EXPORT_MISSING_RESOURCES') {
                showMissingResourcesModal('跨环境完整导出已中止（存在缺失资源）', body.error, body.missing_resources);
                onStatus(`导出中止：${(body.missing_resources || []).length} 个资源缺失或不可读`);
                return { ok: false, missing: body.missing_resources || [], error: body.error };
            }
            const errMsg = body.error || body.detail || `导出预检失败（HTTP ${preRes.status}）`;
            onStatus(errMsg);
            throw new Error(errMsg);
        }
        const meta = await preRes.json();
        onStatus(`校验通过（${meta.resource_count || 0} 处引用 / 去重后 ${meta.unique_blob_count || 0} 份资源），正在启动流式 ZIP64 下载…`);

        const downloadUrl = `/api/canvases/${encodeURIComponent(canvasId)}/export-archive`;
        const a = document.createElement('a');
        a.href = downloadUrl;
        a.download = meta.filename || `${canvasId}.zip`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        onStatus(`已开始流式导出：${meta.filename || `${canvasId}.zip`}（共 ${meta.resource_count || 0} 处资源，零截断）`);
        return { ok: true, meta };
    }

    /* ── 16 MiB 分片上传导入（支持取消、重传与 finalizing 409 提示） ── */
    async function importArchiveChunked(file, opts = {}) {
        if (!file) throw new Error('未选择归档文件');
        const mode = opts.mode || 'new_canvas';
        const targetProjectId = opts.targetProjectId || 'default';
        const targetCanvasId = opts.targetCanvasId || '';
        const targetScope = opts.targetScope || 'personal';
        const targetDepartmentId = opts.targetDepartmentId || '';
        const onStatus = typeof opts.onStatus === 'function' ? opts.onStatus : () => {};

        let sessionId = '';
        let cancelRequested = false;
        let cancelResult = null;
        let activeAbort = null;
        const inProgress = ['committing', 'cancelling', 'finalizing'];

        const panel = createProgressPanel(file.name, file.size, () => {
            cancelRequested = true;
            panel.setCancelDisabled(true, '取消中…');
            panel.update(95, '正在通知服务端取消并清理暂存…');
            activeAbort?.abort();
            if (sessionId) requestCancellation();
        });
        function requestCancellation() {
            if (cancelResult) return cancelResult;
            cancelResult = (async () => {
                const delRes = await fetch(`/api/archive-imports/${encodeURIComponent(sessionId)}`, { method: 'DELETE' });
                const delBody = await delRes.json().catch(() => ({}));
                if (delRes.status === 409 && ['ARCHIVE_IMPORT_FINALIZING_NON_CANCELLABLE', 'ARCHIVE_IMPORT_ALREADY_COMPLETED'].includes(delBody.code)) {
                    const msg = delBody.error || '导入已进入画布最终落盘临界阶段，无法取消，将等待完成。';
                    onStatus(msg);
                    panel.update(98, msg);
                    return delBody;
                }
                if (!delRes.ok) throw new Error(delBody.error || delBody.detail || `取消导入失败（HTTP ${delRes.status}）`);
                return delBody;
            })().then(state => ({state}), error => ({error}));
            return cancelResult;
        }
        async function cancellationState() {
            const result = await requestCancellation();
            if (result.error) throw result.error;
            return result.state;
        }

        try {
            const baseKey = makeIdempotencyKey(file, mode, `${targetScope}:${targetDepartmentId}:${targetProjectId}:${targetCanvasId}`);
            const keySlot = `ice.archive.${baseKey}`;
            let idemKey = baseKey;
            try { idemKey = global.sessionStorage?.getItem(keySlot) || baseKey; } catch (_) {}
            const initialize = async (key) => {
                onStatus('正在初始化分片导入会话…');
                const initRes = await fetch('/api/archive-imports/init', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'Idempotency-Key': key,
                    },
                    body: JSON.stringify({
                        filename: file.name,
                        total_size: file.size,
                        mode,
                        target_project_id: targetProjectId,
                        target_canvas_id: targetCanvasId,
                        target_scope: targetScope,
                        target_department_id: targetDepartmentId,
                        chunk_size: opts.chunkSize || DEFAULT_CHUNK_BYTES,
                    }),
                });
                const initData = await initRes.json().catch(() => ({}));
                if (!initRes.ok) {
                    throw new Error(initData.error || initData.detail || `初始化导入会话失败（HTTP ${initRes.status}）`);
                }
                return initData;
            };
            let sessionState = await initialize(idemKey);
            if (!cancelRequested && ['aborted', 'failed'].includes(sessionState.status)) {
                const randomBytes = global.crypto.getRandomValues(new Uint8Array(12));
                idemKey = `${baseKey}_${Array.from(randomBytes, n => n.toString(16).padStart(2, '0')).join('')}`;
                try { global.sessionStorage?.setItem(keySlot, idemKey); } catch (_) {}
                sessionState = await initialize(idemKey);
            }
            sessionId = sessionState.session_id;
            if (cancelRequested) sessionState = await cancellationState();

            if (['uploading', 'interrupted'].includes(sessionState.status)) {
                const chunkSize = Number(sessionState.chunk_size || DEFAULT_CHUNK_BYTES);
                const totalChunks = Number(sessionState.total_chunks || 1);
                const receivedSet = new Set(Array.isArray(sessionState.received_chunks) ? sessionState.received_chunks : []);

                for (let idx = 0; idx < totalChunks; idx++) {
                    if (cancelRequested) break;
                    if (receivedSet.has(idx)) {
                        const pct = Math.round(((idx + 1) / totalChunks) * 80);
                        panel.update(pct, `跳过已上传分片 ${idx + 1}/${totalChunks}`);
                        continue;
                    }
                    const start = idx * chunkSize;
                    const end = Math.min(file.size, start + chunkSize);
                    const sliceBlob = file.slice(start, end);
                    const buf = await sliceBlob.arrayBuffer();
                    const chunkSha = await sha256Hex(buf);

                    let attempt = 0;
                    while (true) {
                        if (cancelRequested) break;
                        attempt++;
                        activeAbort = new AbortController();
                        let putRes;
                        try {
                            putRes = await fetch(`/api/archive-imports/${encodeURIComponent(sessionId)}/chunks/${idx}`, {
                                method: 'PUT',
                                headers: {
                                    'Content-Type': 'application/octet-stream',
                                    'X-Chunk-SHA256': chunkSha,
                                },
                                body: buf,
                                signal: activeAbort.signal,
                            });
                        } catch (error) {
                            if (cancelRequested) break;
                            if (attempt >= 3) throw error;
                            continue;
                        } finally {
                            activeAbort = null;
                        }
                        if (putRes.ok) break;
                        const errBody = await putRes.json().catch(() => ({}));
                        if (attempt >= 3 || putRes.status === 409 || putRes.status === 401 || putRes.status === 403 || putRes.status === 413) {
                            throw new Error(errBody.error || errBody.detail || `分片 #${idx} 上传失败（HTTP ${putRes.status}）`);
                        }
                    }
                    if (cancelRequested) break;
                    const pct = Math.round(((idx + 1) / totalChunks) * 80);
                    const msg = `上传分片 ${idx + 1}/${totalChunks}（${formatBytes(end)} / ${formatBytes(file.size)}）`;
                    panel.update(pct, msg);
                    onStatus(msg);
                }

                if (cancelRequested) {
                    sessionState = await cancellationState();
                } else {
                    panel.update(85, '分片上传完成，正在后台去重入库并构建画布…');
                    onStatus('正在提交归档并去重入库…');

                    const commitRes = await fetch(`/api/archive-imports/${encodeURIComponent(sessionId)}/commit`, { method: 'POST' });
                    sessionState = await commitRes.json().catch(() => ({}));
                    if (!commitRes.ok && sessionState.code !== 'ARCHIVE_IMPORT_IN_PROGRESS' && !cancelRequested) {
                        throw new Error(sessionState.error || sessionState.detail || `提交归档失败（HTTP ${commitRes.status}）`);
                    }
                    if (sessionState.code === 'ARCHIVE_IMPORT_IN_PROGRESS') sessionState.status ||= 'committing';
                    if (cancelRequested) sessionState = await cancellationState();
                }
            }

            while (sessionState && inProgress.includes(sessionState.status)) {
                if (sessionState.status === 'finalizing') {
                    panel.setCancelDisabled(true, '落盘收尾中');
                    panel.update(96, '正在原子写入画布并提交归属（不可取消）…');
                } else if (sessionState.status === 'cancelling') {
                    panel.setCancelDisabled(true, '排空取消中');
                    panel.update(92, '正在安全停止后台解压并清理暂存…');
                } else {
                    panel.update(90, '正在流式解压与内容去重入库…');
                }
                await new Promise((r) => setTimeout(r, 450));
                const pollRes = await fetch(`/api/archive-imports/${encodeURIComponent(sessionId)}`, { cache: 'no-store' });
                if (!pollRes.ok) throw new Error(`查询导入进度失败（HTTP ${pollRes.status}）`);
                sessionState = await pollRes.json();
                if (cancelResult) {
                    const cancellation = await cancelResult;
                    cancelResult = null;
                    if (cancellation.error) throw cancellation.error;
                }
            }

            if (sessionState.status === 'aborted') {
                panel.close();
                onStatus('归档导入已取消');
                return sessionState;
            }
            if (sessionState.status !== 'completed') {
                throw new Error(sessionState.error_message || `导入失败（状态：${sessionState.status}）`);
            }

            panel.update(100, '归档导入完成');
            setTimeout(() => panel.close(), 1400);
            onStatus('跨环境归档导入完成');
            return sessionState;
        } catch (err) {
            panel.close();
            throw err;
        }
    }

    global.ICEArchiveTransfer = {
        DEFAULT_CHUNK_BYTES,
        LARGE_FILE_CHUNK_THRESHOLD,
        sha256Hex,
        formatBytes,
        showMissingResourcesModal,
        exportCanvasArchivePortable,
        importArchiveChunked,
    };
})(typeof window !== 'undefined' ? window : globalThis);
