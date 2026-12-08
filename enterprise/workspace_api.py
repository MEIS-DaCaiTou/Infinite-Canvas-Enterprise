"""三层空间工作区领域接口（组织树、画布访问模式、跨空间独立快照沉淀、管理员归属交接）。

统一挂载于 /enterprise/api/workspace，不直接修改上游 main.py 核心路由语义，
全部写盘复用 enterprise.local_json 锁与原子写入。
"""
from __future__ import annotations

import copy
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from enterprise import db as edb
from enterprise import ws as enterprise_ws
from enterprise.character_repository import CharacterRepository
from enterprise.config import PATH_ROOTS
from enterprise.local_json import atomic_write_json, document_lock, read_json
from enterprise.policies import scope_filters
from enterprise.policies import workspace_scope as ws_scope


_TRANSIENT_NODE_KEYS = frozenset({
    "pendingTaskId",
    "activeTaskId",
    "taskId",
    "callSource",
    "credentialSourceId",
    "credentialRevision",
    "running",
    "isRunning",
    "submitting",
    "isGenerating",
    "queuePosition",
    "prompt_id",
})


_CANVAS_NON_MEDIA_ROOT_KEYS = frozenset({
    "logs",
    "active_tasks",
    "pending_tasks",
})


def _extract_media_urls_from_obj(value: Any, found: set[str] | None = None) -> set[str]:
    """递归提取对象内全部受保护本地媒体 URL（统一规范化查询串、编码及 Comfy 文件引用）。"""
    from enterprise.interceptors import _extract_local_resource_urls

    return _extract_local_resource_urls(value, found)


def _extract_canvas_media_urls(canvas_doc: Mapping[str, Any] | None) -> set[str]:
    """提取整张画布当前全部有效的受保护本地媒体引用（含正文节点、运行产物与自定义封面，排除瞬态日志/任务键）。"""
    if not isinstance(canvas_doc, Mapping):
        return set()
    effective_doc = {
        key: val
        for key, val in canvas_doc.items()
        if key not in _CANVAS_NON_MEDIA_ROOT_KEYS
    }
    return _extract_media_urls_from_obj(effective_doc)


def _strip_ephemeral_canvas_state(canvas_data: dict[str, Any]) -> dict[str, Any]:
    """清理画布快照中的运行中任务绑定、私人日志与渠道凭据信息，保留全部创作结构。"""
    cloned = copy.deepcopy(canvas_data)
    cloned.pop("deleted_at", None)
    cloned["logs"] = []
    cloned.pop("active_tasks", None)
    cloned.pop("pending_tasks", None)
    nodes = cloned.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, dict):
                continue
            for key in _TRANSIENT_NODE_KEYS:
                node.pop(key, None)
            if str(node.get("status") or "").lower() in {"running", "queued", "pending", "submitting"}:
                node["status"] = "idle"
    return cloned


def _canvas_dir() -> Path:
    return PATH_ROOTS.DATA_ROOT / "canvases"


def _asset_library_path() -> Path:
    return PATH_ROOTS.DATA_ROOT / "asset_library.json"


def _prompt_library_path() -> Path:
    return PATH_ROOTS.DATA_ROOT / "prompt_libraries.json"


def _projects_path() -> Path:
    return PATH_ROOTS.DATA_ROOT / "projects.json"


def _safe_id(value: str, label: str = "标识") -> str:
    text = str(value or "").strip()
    if not text or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", text):
        raise HTTPException(400, f"{label}格式无效")
    return text


def _count_domain_by_owner(domain: str, users: Mapping[str, Mapping[str, Any]]) -> tuple[dict[str, int], int]:
    """统计指定业务域下各成员个人对象数与未归属数。"""
    counts: dict[str, int] = {}
    unowned = 0
    if domain == "canvas":
        scopes = ws_scope.list_canvas_scopes()
        cdir = _canvas_dir()
        if cdir.is_dir():
            for path in cdir.glob("*.json"):
                try:
                    raw = read_json(path)
                except Exception:
                    continue
                if not isinstance(raw, dict) or raw.get("deleted_at"):
                    continue
                cid = str(raw.get("id") or path.stem)
                meta = scopes.get(cid, ws_scope.ScopeMeta(scope="personal"))
                if meta.scope != "personal":
                    continue
                if meta.owner_user_id:
                    counts[meta.owner_user_id] = counts.get(meta.owner_user_id, 0) + 1
                else:
                    unowned += 1
        return counts, unowned

    if domain == "asset":
        scopes = ws_scope.list_asset_scopes()
        for (otype, _oid), meta in scopes.items():
            if otype != "item" or meta.scope != "personal":
                continue
            if meta.owner_user_id:
                counts[meta.owner_user_id] = counts.get(meta.owner_user_id, 0) + 1
            else:
                unowned += 1
        # 也检查 asset_library.json 中未入映射表的孤儿 item
        apath = _asset_library_path()
        if apath.is_file():
            try:
                raw = read_json(apath)
                root = raw.get("library") if isinstance(raw.get("library"), dict) else raw
                for lib in (root or {}).get("libraries") or []:
                    for cat in (lib or {}).get("categories") or []:
                        for item in (cat or {}).get("items") or []:
                            iid = str((item or {}).get("id") or "")
                            if iid and ("item", iid) not in scopes:
                                unowned += 1
            except Exception:
                pass
        return counts, unowned

    if domain == "prompt":
        scopes = ws_scope.list_prompt_scopes()
        for (otype, _oid), meta in scopes.items():
            if otype != "item" or meta.scope != "personal":
                continue
            if meta.owner_user_id:
                counts[meta.owner_user_id] = counts.get(meta.owner_user_id, 0) + 1
            else:
                unowned += 1
        return counts, unowned

    if domain == "local":
        conn = edb.get_db()
        try:
            for row in conn.execute("SELECT user_id, resource_url FROM user_resource_map WHERE resource_url LIKE '/assets/uploads/%'"):
                uid = str(row["user_id"] or "")
                url = str(row["resource_url"] or "")
                rel = url[len("/assets/uploads/"):]
                meta = ws_scope.infer_local_path_scope(rel, conn=conn)
                if meta.scope != "personal":
                    continue
                if uid:
                    counts[uid] = counts.get(uid, 0) + 1
                else:
                    unowned += 1
        finally:
            conn.close()
        return counts, unowned

    if domain == "character":
        repo = CharacterRepository(PATH_ROOTS.DATA_ROOT)
        for uid in users:
            try:
                rows = [r for r in repo.list(uid) if not r.get("archived")]
                if rows:
                    counts[uid] = len(rows)
            except Exception:
                continue
        return counts, 0

    return counts, unowned


def _build_org_tree(actor: ws_scope.ActorContext, domain: str) -> dict[str, Any]:
    if not (actor.is_system_admin or (actor.is_dept_manager and actor.department_id)):
        raise HTTPException(403, "仅部门管理员或系统管理员可查看组织成员目录")

    conn = edb.get_db()
    try:
        users, user_dept, dept_names = ws_scope.load_directory_maps(conn)
        managers: set[str] = set()
        if actor.departments_ready:
            for row in conn.execute("SELECT user_id FROM department_members WHERE manager = 1"):
                if row["user_id"]:
                    managers.add(str(row["user_id"]))
    finally:
        conn.close()

    counts, unowned_count = _count_domain_by_owner(domain, users)

    departments_payload: list[dict[str, Any]] = []
    unassigned_members: list[dict[str, Any]] = []
    inactive_members: list[dict[str, Any]] = []

    by_dept: dict[str, list[dict[str, Any]]] = {dept_id: [] for dept_id in dept_names}
    for uid, urec in sorted(users.items(), key=lambda kv: str(kv[1].get("display_name") or kv[1].get("username") or "").lower()):
        active = bool(urec.get("is_active", 1))
        dept_id = str(user_dept.get(uid) or "")
        entry = {
            "user_id": uid,
            "username": str(urec.get("username") or ""),
            "display_name": str(urec.get("display_name") or urec.get("username") or uid),
            "role": str(urec.get("role") or ("admin" if urec.get("is_admin") else "user")),
            "is_active": active,
            "is_dept_manager": uid in managers,
            "department_id": dept_id,
            "department_name": str(dept_names.get(dept_id) or ""),
            "count": counts.get(uid, 0),
        }
        if not active:
            if actor.is_system_admin:
                inactive_members.append(entry)
            continue
        if dept_id and dept_id in by_dept:
            if actor.is_system_admin or dept_id == actor.department_id:
                by_dept[dept_id].append(entry)
        elif actor.is_system_admin:
            unassigned_members.append(entry)

    for dept_id, dept_name in sorted(dept_names.items(), key=lambda kv: kv[1]):
        if not actor.is_system_admin and dept_id != actor.department_id:
            continue
        members = by_dept.get(dept_id, [])
        departments_payload.append({
            "id": dept_id,
            "name": dept_name,
            "member_count": len(members),
            "total_count": sum(int(m["count"]) for m in members),
            "members": members,
        })

    return {
        "domain": domain,
        "departments": departments_payload,
        "unassigned_members": unassigned_members if actor.is_system_admin else [],
        "inactive_members": inactive_members if actor.is_system_admin else [],
        "unowned_count": unowned_count if actor.is_system_admin else 0,
    }


def _ensure_default_public_asset_container(
    root: dict[str, Any],
    *,
    scope: str,
    department_id: str,
    dept_name: str,
    actor: ws_scope.ActorContext,
    target_library_id: str = "",
    target_category_id: str = "",
    category_type: str = "image",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """定位或自动创建目标空间的默认资产库与分类，校验空间一致性。"""
    libraries = root.setdefault("libraries", [])
    scopes = ws_scope.list_asset_scopes()

    target_lib = None
    if target_library_id:
        for lib in libraries:
            if isinstance(lib, dict) and str(lib.get("id") or "") == target_library_id:
                target_lib = lib
                break
        if target_lib is None:
            raise HTTPException(404, "目标资产库不存在")
        lib_id = str(target_lib.get("id") or "")
        if lib_id != "default":
            lib_meta = scopes.get(("library", lib_id), ws_scope.ScopeMeta(scope="personal"))
            if lib_meta.scope != scope or (scope == "department" and lib_meta.department_id != department_id):
                raise HTTPException(403, "目标资产库不属于指定空间")
            if not ws_scope.can_write(actor, lib_meta, action="append_archive"):
                raise HTTPException(403, "无权限向目标资产库归档素材")
    else:
        # 优先复用目标空间下已有库
        if scope == "personal":
            target_lib = next((lib for lib in libraries if isinstance(lib, dict) and str(lib.get("id") or "") == "default"), None)
        else:
            for lib in libraries:
                if not isinstance(lib, dict):
                    continue
                lid = str(lib.get("id") or "")
                meta = scopes.get(("library", lid))
                if meta and meta.scope == scope and (scope != "department" or meta.department_id == department_id):
                    target_lib = lib
                    break
        if target_lib is None:
            new_lib_id = f"lib_{scope}_{department_id or 'global'}_{uuid.uuid4().hex[:8]}"
            lib_name = "公司公共资产库" if scope == "company" else (f"{dept_name}公共资产库" if dept_name else "部门公共资产库")
            default_cat_id = f"cat_{uuid.uuid4().hex[:10]}"
            target_lib = {
                "id": new_lib_id,
                "name": lib_name,
                "type": "asset",
                "categories": [
                    {"id": default_cat_id, "name": "归档素材", "type": category_type, "items": []},
                ],
            }
            libraries.append(target_lib)
            ws_scope.set_asset_scope(
                "library",
                new_lib_id,
                scope=scope,
                department_id=department_id,
                owner_user_id=actor.user_id if scope == "personal" else "",
                contributor_user_id=actor.user_id,
            )
            ws_scope.set_asset_scope(
                "category",
                default_cat_id,
                scope=scope,
                department_id=department_id,
                owner_user_id=actor.user_id if scope == "personal" else "",
                contributor_user_id=actor.user_id,
                parent_library_id=new_lib_id,
            )

    categories = target_lib.setdefault("categories", [])
    target_cat = None
    if target_category_id:
        for cat in categories:
            if isinstance(cat, dict) and str(cat.get("id") or "") == target_category_id:
                target_cat = cat
                break
        if target_cat is None:
            raise HTTPException(404, "目标分类不存在")
    else:
        target_cat = next((c for c in categories if isinstance(c, dict) and str(c.get("type") or "image") == category_type), None)
        if target_cat is None:
            new_cat_id = f"cat_{uuid.uuid4().hex[:10]}"
            target_cat = {"id": new_cat_id, "name": "归档素材" if category_type == "image" else "工作流模板", "type": category_type, "items": []}
            categories.append(target_cat)
            ws_scope.set_asset_scope(
                "category",
                new_cat_id,
                scope=scope,
                department_id=department_id,
                owner_user_id=actor.user_id if scope == "personal" else "",
                contributor_user_id=actor.user_id,
                parent_library_id=str(target_lib.get("id") or ""),
            )
    return target_lib, target_cat


def create_router() -> APIRouter:
    """创建 /api/workspace 路由组（挂载在 /enterprise 前缀下）。"""
    router = APIRouter(prefix="/api/workspace")

    def _require_user(request: Request) -> dict[str, Any]:
        user = getattr(request.state, "user", None)
        if not isinstance(user, dict) or not user.get("user_id"):
            raise HTTPException(401, "请先登录")
        return user

    async def _json_body(request: Request, max_bytes: int = 128 * 1024) -> dict[str, Any]:
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > max_bytes:
                raise HTTPException(413, "请求体过大")
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            raise HTTPException(400, "JSON 格式无效") from None
        if not isinstance(parsed, dict):
            raise HTTPException(400, "请求体必须是 JSON 对象")
        return parsed

    @router.get("/context")
    async def workspace_context(request: Request):
        principal = _require_user(request)

        def _load():
            conn = edb.get_db()
            try:
                actor = ws_scope.resolve_actor_context(principal, conn=conn)
                _, _, dept_names = ws_scope.load_directory_maps(conn)
                depts = []
                for did, dname in sorted(dept_names.items(), key=lambda kv: kv[1]):
                    if actor.is_system_admin or did == actor.department_id:
                        depts.append({"id": did, "name": dname})
                return {**actor.public_dict(), "departments": depts}
            finally:
                conn.close()

        data = await run_in_threadpool(_load)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.get("/org-tree")
    async def workspace_org_tree(request: Request, domain: str = "canvas"):
        principal = _require_user(request)
        norm_domain = str(domain or "canvas").strip().lower()
        if norm_domain not in {"canvas", "asset", "prompt", "local", "character"}:
            raise HTTPException(400, "不支持的组织树域")

        def _load():
            actor = ws_scope.resolve_actor_context(principal)
            return _build_org_tree(actor, norm_domain)

        data = await run_in_threadpool(_load)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.get("/canvases/{canvas_id}/access")
    async def canvas_access(request: Request, canvas_id: str):
        principal = _require_user(request)
        cid = _safe_id(canvas_id, "画布 ID")

        def _load():
            conn = edb.get_db()
            try:
                actor = ws_scope.resolve_actor_context(principal, conn=conn)
                users, user_dept, dept_names = ws_scope.load_directory_maps(conn)
                meta = ws_scope.get_canvas_scope(cid, conn=conn)
                if not ws_scope.can_read(actor, meta):
                    raise HTTPException(404, "画布不存在或无权限访问")
                profile = ws_scope.canvas_access_profile(actor, meta)
                ent = ws_scope.build_enterprise_metadata(actor, meta, users=users, user_dept=user_dept, dept_names=dept_names, is_canvas=True)
                return {"canvas_id": cid, **ent, **profile}
            finally:
                conn.close()

        data = await run_in_threadpool(_load)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.post("/canvases/{canvas_id}/clone")
    async def clone_canvas_snapshot(request: Request, canvas_id: str):
        """将画布以独立快照副本形式另存为私有副本，或归档/沉淀到部门公共/公司公共项目。"""
        principal = _require_user(request)
        cid = _safe_id(canvas_id, "画布 ID")
        body = await _json_body(request)

        def _run():
            actor = ws_scope.resolve_actor_context(principal)
            src_meta = ws_scope.get_canvas_scope(cid)
            if not ws_scope.can_read(actor, src_meta):
                raise HTTPException(404, "源画布不存在或无权限访问")

            try:
                target_scope, target_dept = ws_scope.resolve_target_scope(
                    actor,
                    body.get("target_scope") or "personal",
                    body.get("target_department_id"),
                    action="append_archive",
                )
            except ws_scope.WorkspaceScopeError as exc:
                raise HTTPException(exc.status_code, exc.message) from None

            src_path = _canvas_dir() / f"{cid}.json"
            if not src_path.is_file():
                raise HTTPException(404, "源画布文件不存在")
            try:
                src_data = read_json(src_path)
            except Exception:
                raise HTTPException(503, "源画布暂不可读") from None
            if not isinstance(src_data, dict):
                raise HTTPException(503, "源画布格式无效")
            if src_data.get("deleted_at"):
                raise HTTPException(404, "源画布不存在或已撤下")

            target_project_id = str(body.get("target_project_id") or "").strip()
            if not target_project_id or target_project_id.startswith(("__dept_default__", "__company_default__")) or target_project_id == "default":
                persisted_project = "default"
            else:
                pmeta = ws_scope.get_project_scope(target_project_id)
                if pmeta.scope != target_scope or (target_scope == "department" and pmeta.department_id != target_dept):
                    raise HTTPException(403, "目标项目不属于所选空间")
                if not ws_scope.can_write(actor, pmeta, action="append_archive"):
                    raise HTTPException(403, "无权限向目标项目归档画布")
                persisted_project = target_project_id

            now_ms = int(time.time() * 1000)
            new_id = f"canvas_{now_ms}_{uuid.uuid4().hex[:6]}"
            cloned = _strip_ephemeral_canvas_state(src_data)
            src_title = str(src_data.get("title") or "未命名画布").strip()
            custom_title = str(body.get("title") or "").strip()
            if custom_title:
                cloned["title"] = custom_title[:120]
            elif target_scope == "personal":
                cloned["title"] = f"{src_title}（副本）"[:120]
            else:
                cloned["title"] = src_title[:120]

            cloned["id"] = new_id
            cloned["project"] = persisted_project
            cloned["created_at"] = now_ms
            cloned["updated_at"] = now_ms
            cloned["content_updated_at"] = now_ms
            cloned["pinned"] = False
            cloned["enterprise_source_canvas_id"] = cid
            cloned["enterprise_cloned_at"] = now_ms

            target_path = _canvas_dir() / f"{new_id}.json"
            atomic_write_json(target_path, cloned, create_parent=True)

            ws_scope.set_canvas_scope(
                new_id,
                scope=target_scope,
                department_id=target_dept,
                owner_user_id=actor.user_id if target_scope == "personal" else "",
                contributor_user_id=actor.user_id,
                source_canvas_id=cid,
            )

            media_urls = _extract_canvas_media_urls(cloned)
            if media_urls:
                if target_scope in {"department", "company"}:
                    ws_scope.sync_resource_scope_diff(set(), media_urls, target_scope, department_id=target_dept, granted_by=actor.user_id)
                else:
                    ws_scope.sync_resource_scope_diff(set(), media_urls, "personal", owner_user_id=actor.user_id, granted_by=actor.user_id)
                    edb.record_resource_owners(actor.user_id, media_urls, "canvas_clone")

            ws_scope.audit_workspace_action(actor, "canvas_snapshot_cloned", {
                "source_canvas_id": cid,
                "new_canvas_id": new_id,
                "target_scope": target_scope,
                "target_department_id": target_dept,
                "target_project_id": persisted_project,
                "media_count": len(media_urls),
            })
            return {
                "ok": True,
                "canvas": {
                    "id": new_id,
                    "title": cloned["title"],
                    "kind": str(cloned.get("kind") or "classic"),
                    "project": persisted_project,
                    "enterprise_scope": target_scope,
                    "enterprise_department_id": target_dept,
                    "enterprise_source_id": cid,
                },
                "_broadcast": (target_scope, target_dept, actor.user_id if target_scope == "personal" else ""),
            }

        result = await run_in_threadpool(_run)
        b_scope, b_dept, b_owner = result.pop("_broadcast")
        try:
            await enterprise_ws.broadcast_workspace_event(
                "canvas_updated",
                user=principal,
                scope=b_scope,
                department_id=b_dept,
                owner_user_id=b_owner,
                extra={"canvas_id": result["canvas"]["id"]},
            )
        except Exception:
            pass
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.post("/canvases/{canvas_id}/cover")
    async def set_canvas_cover(request: Request, canvas_id: str):
        """设置或清除画布自定义封面 URL（不修改画布内容与 updated_at，避免引发编辑器保存 409 冲突）。"""
        principal = _require_user(request)
        cid = _safe_id(canvas_id, "画布 ID")
        body = await _json_body(request)

        def _run():
            from enterprise.interceptors import can_access_resource, normalize_resource_url

            actor = ws_scope.resolve_actor_context(principal)
            meta = ws_scope.get_canvas_scope(cid)
            if not ws_scope.can_read(actor, meta):
                raise HTTPException(404, "画布不存在或无权限访问")
            if not ws_scope.can_write(actor, meta, action="edit_content"):
                raise HTTPException(403, "无权限修改该画布封面")

            cover_url = str(body.get("cover_url") or "").strip()
            if cover_url:
                if len(cover_url) > 500 or scope_filters._normalize_preview_media(cover_url) is None:
                    raise HTTPException(400, "封面地址格式无效")
                norm_cover = normalize_resource_url(cover_url)
                if norm_cover and not can_access_resource(principal, norm_cover):
                    raise HTTPException(403, "无权限引用该封面资源")

            canvas_file = _canvas_dir() / f"{cid}.json"
            if not canvas_file.is_file():
                raise HTTPException(404, "画布文件不存在")

            with document_lock(canvas_file):
                try:
                    doc = read_json(canvas_file)
                except Exception:
                    raise HTTPException(503, "画布暂不可读") from None
                if not isinstance(doc, dict):
                    raise HTTPException(503, "画布格式无效")
                # 按整张画布有效媒体集合（正文 + 自定义封面）做前后差量同步，
                # 确保正文图片与封面共图时，清空或替换封面不会误撤正文图片的访问授权。
                old_media_urls = _extract_canvas_media_urls(doc)
                if cover_url:
                    doc["enterprise_cover_url"] = cover_url
                else:
                    doc.pop("enterprise_cover_url", None)
                new_media_urls = _extract_canvas_media_urls(doc)
                # 刻意保持 doc["updated_at"] 不变，避免正在编辑同一画布的窗口保存时触发 409 版本冲突
                atomic_write_json(canvas_file, doc, create_parent=True)

                if meta.scope in {"department", "company"}:
                    ws_scope.sync_resource_scope_diff(
                        old_media_urls,
                        new_media_urls,
                        meta.scope,
                        department_id=meta.department_id,
                        granted_by=actor.user_id,
                    )

            preview = scope_filters._extract_canvas_preview_from_doc(doc)
            ws_scope.audit_workspace_action(actor, "canvas_cover_updated", {
                "canvas_id": cid,
                "has_custom_cover": bool(cover_url),
            })
            return {
                "ok": True,
                "canvas_id": cid,
                **preview,
                "_broadcast": (meta.scope, meta.department_id, meta.owner_user_id),
            }

        result = await run_in_threadpool(_run)
        b_scope, b_dept, b_owner = result.pop("_broadcast")
        try:
            await enterprise_ws.broadcast_workspace_event(
                "canvas_updated",
                user=principal,
                scope=b_scope,
                department_id=b_dept,
                owner_user_id=b_owner,
                extra={"canvas_id": cid},
            )
        except Exception:
            pass
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.post("/assets/promote")
    async def promote_asset_to_library(request: Request):
        """将任意有权访问的媒体（画布资产/图片资产/本地素材/生图历史）以独立条目归档/沉淀到目标空间资产库。"""
        principal = _require_user(request)
        body = await _json_body(request)

        def _run():
            from enterprise.interceptors import can_access_resource, normalize_resource_url

            actor = ws_scope.resolve_actor_context(principal)
            raw_url = str(body.get("url") or "").strip()
            norm_url = normalize_resource_url(raw_url)
            if not norm_url:
                raise HTTPException(400, "请提供有效的本地素材地址")
            if not can_access_resource(principal, norm_url):
                raise HTTPException(403, "无权限访问源素材")

            try:
                target_scope, target_dept = ws_scope.resolve_target_scope(
                    actor,
                    body.get("target_scope") or "personal",
                    body.get("target_department_id"),
                    action="append_archive",
                )
            except ws_scope.WorkspaceScopeError as exc:
                raise HTTPException(exc.status_code, exc.message) from None

            _, _, dept_names = ws_scope.load_directory_maps()
            dept_name = dept_names.get(target_dept, "")
            apath = _asset_library_path()
            with document_lock(apath):
                if apath.is_file():
                    raw = read_json(apath)
                else:
                    raw = {"active_library_id": "default", "libraries": [], "updated_at": 0}
                root = raw.get("library") if isinstance(raw.get("library"), dict) else raw
                if not isinstance(root, dict):
                    root = {"active_library_id": "default", "libraries": [], "updated_at": 0}
                    raw = root

                cat_type = str(body.get("category_type") or "image").strip().lower()
                if cat_type not in {"image", "workflow"}:
                    cat_type = "image"
                target_lib, target_cat = _ensure_default_public_asset_container(
                    root,
                    scope=target_scope,
                    department_id=target_dept,
                    dept_name=dept_name,
                    actor=actor,
                    target_library_id=str(body.get("target_library_id") or "").strip(),
                    target_category_id=str(body.get("target_category_id") or "").strip(),
                    category_type=cat_type,
                )

                items = target_cat.setdefault("items", [])
                existing = next(
                    (it for it in items if isinstance(it, dict) and str(it.get("url") or "") == norm_url),
                    None,
                )
                now_ms = int(time.time() * 1000)
                if existing is not None:
                    item_record = existing
                    already_saved = True
                else:
                    new_item_id = f"asset_{uuid.uuid4().hex[:12]}"
                    name = str(body.get("name") or Path(norm_url).stem or "归档素材").strip()[:160]
                    kind = str(body.get("kind") or "image").strip().lower()
                    item_record = {
                        "id": new_item_id,
                        "name": name,
                        "url": norm_url,
                        "kind": kind,
                        "type": "workflow" if cat_type == "workflow" else kind,
                        "created_at": now_ms,
                        "collected_from": norm_url,
                    }
                    if isinstance(body.get("classification"), Mapping):
                        item_record["classification"] = dict(body["classification"])
                    if isinstance(body.get("registrations"), Mapping):
                        item_record["registrations"] = dict(body["registrations"])
                    if body.get("canvas_kind") in {"classic", "smart"}:
                        item_record["canvas_kind"] = body["canvas_kind"]
                    items.insert(0, item_record)
                    root["updated_at"] = now_ms
                    atomic_write_json(apath, raw, create_parent=True)
                    already_saved = False

                    ws_scope.set_asset_scope(
                        "item",
                        new_item_id,
                        scope=target_scope,
                        department_id=target_dept,
                        owner_user_id=actor.user_id if target_scope == "personal" else "",
                        contributor_user_id=actor.user_id,
                        parent_library_id=str(target_lib.get("id") or ""),
                        parent_category_id=str(target_cat.get("id") or ""),
                        source_item_id=str(body.get("source_item_id") or ""),
                        resource_url=norm_url,
                        source="workspace_promote",
                    )

                if not already_saved:
                    if target_scope in {"department", "company"}:
                        ws_scope.sync_resource_scope_diff(set(), [norm_url], target_scope, department_id=target_dept, granted_by=actor.user_id)
                    else:
                        ws_scope.sync_resource_scope_diff(set(), [norm_url], "personal", owner_user_id=actor.user_id, granted_by=actor.user_id)
                        edb.record_resource_owners(actor.user_id, [norm_url], "workspace_promote")

                ws_scope.audit_workspace_action(actor, "asset_promoted", {
                    "item_id": item_record["id"],
                    "url": norm_url,
                    "target_scope": target_scope,
                    "target_department_id": target_dept,
                    "target_library_id": str(target_lib.get("id") or ""),
                    "target_category_id": str(target_cat.get("id") or ""),
                    "already_saved": already_saved,
                })
                return {
                    "ok": True,
                    "already_saved": already_saved,
                    "item": item_record,
                    "library_id": str(target_lib.get("id") or ""),
                    "category_id": str(target_cat.get("id") or ""),
                    "enterprise_scope": target_scope,
                    "enterprise_department_id": target_dept,
                    "_broadcast": (target_scope, target_dept, actor.user_id if target_scope == "personal" else ""),
                }

        result = await run_in_threadpool(_run)
        b_scope, b_dept, b_owner = result.pop("_broadcast")
        try:
            await enterprise_ws.broadcast_workspace_event(
                "asset_library_updated",
                user=principal,
                scope=b_scope,
                department_id=b_dept,
                owner_user_id=b_owner,
            )
        except Exception:
            pass
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.post("/prompts/promote")
    async def promote_prompt_item(request: Request):
        """将提示词条沉淀/复制到目标空间（个人 / 部门公共 / 公司公共）。"""
        principal = _require_user(request)
        body = await _json_body(request)

        def _run():
            actor = ws_scope.resolve_actor_context(principal)
            try:
                target_scope, target_dept = ws_scope.resolve_target_scope(
                    actor,
                    body.get("target_scope") or "personal",
                    body.get("target_department_id"),
                    action="append_archive",
                )
            except ws_scope.WorkspaceScopeError as exc:
                raise HTTPException(exc.status_code, exc.message) from None

            name = str(body.get("name") or "").strip()
            positive = str(body.get("positive") or body.get("prompt") or "").strip()
            if not name or not positive:
                raise HTTPException(400, "提示词名称与正向内容不能为空")

            _, _, dept_names = ws_scope.load_directory_maps()
            dept_name = dept_names.get(target_dept, "")
            ppath = _prompt_library_path()
            with document_lock(ppath):
                if ppath.is_file():
                    raw = read_json(ppath)
                else:
                    raw = {"active_library_id": "system", "libraries": [], "updated_at": 0}
                root = raw.get("library") if isinstance(raw.get("library"), dict) else raw
                if not isinstance(root, dict):
                    root = {"active_library_id": "system", "libraries": [], "updated_at": 0}
                    raw = root
                ws_scope.ensure_legacy_prompts_scoped(root)
                libraries = root.setdefault("libraries", [])
                prompt_scopes = ws_scope.list_prompt_scopes()

                target_lib_id = str(body.get("target_library_id") or "").strip()
                target_lib = None
                if target_lib_id:
                    target_lib = next((l for l in libraries if isinstance(l, dict) and str(l.get("id") or "") == target_lib_id), None)
                    if target_lib is None:
                        raise HTTPException(404, "目标提示词库不存在")
                    lmeta = prompt_scopes.get(("library", target_lib_id), ws_scope.ScopeMeta(scope="company"))
                    if lmeta.scope != target_scope or (target_scope == "department" and lmeta.department_id != target_dept):
                        raise HTTPException(403, "目标提示词库不属于所选空间")
                    if not ws_scope.can_write(actor, lmeta, action="append_archive"):
                        raise HTTPException(403, "无权限向目标提示词库归档")
                else:
                    for lib in libraries:
                        if not isinstance(lib, dict):
                            continue
                        lid = str(lib.get("id") or "")
                        lmeta = prompt_scopes.get(("library", lid))
                        if lmeta and lmeta.scope == target_scope:
                            if target_scope == "personal" and lmeta.owner_user_id == actor.user_id:
                                target_lib = lib
                                break
                            if target_scope == "department" and lmeta.department_id == target_dept:
                                target_lib = lib
                                break
                            if target_scope == "company" and lid != "system":
                                target_lib = lib
                                break
                    if target_lib is None:
                        new_lib_id = f"plib_{target_scope}_{target_dept or actor.user_id}_{uuid.uuid4().hex[:6]}"
                        lib_name = (
                            "我的提示词库"
                            if target_scope == "personal"
                            else ("公司公共提示词库" if target_scope == "company" else f"{dept_name or '部门'}公共提示词库")
                        )
                        new_cat_id = f"pcat_{uuid.uuid4().hex[:8]}"
                        target_lib = {
                            "id": new_lib_id,
                            "name": lib_name,
                            "categories": [{"id": new_cat_id, "name": "归档提示词", "items": []}],
                        }
                        libraries.append(target_lib)
                        ws_scope.set_prompt_scope(
                            "library",
                            new_lib_id,
                            scope=target_scope,
                            department_id=target_dept,
                            owner_user_id=actor.user_id if target_scope == "personal" else "",
                            contributor_user_id=actor.user_id,
                        )
                        ws_scope.set_prompt_scope(
                            "category",
                            new_cat_id,
                            scope=target_scope,
                            department_id=target_dept,
                            owner_user_id=actor.user_id if target_scope == "personal" else "",
                            contributor_user_id=actor.user_id,
                            parent_library_id=new_lib_id,
                        )

                categories = target_lib.setdefault("categories", [])
                target_cat_id = str(body.get("target_category_id") or "").strip()
                target_cat = (
                    next((c for c in categories if isinstance(c, dict) and str(c.get("id") or "") == target_cat_id), None)
                    if target_cat_id
                    else (categories[0] if categories else None)
                )
                if target_cat is None:
                    new_cat_id = f"pcat_{uuid.uuid4().hex[:8]}"
                    target_cat = {"id": new_cat_id, "name": "归档提示词", "items": []}
                    categories.append(target_cat)
                    ws_scope.set_prompt_scope(
                        "category",
                        new_cat_id,
                        scope=target_scope,
                        department_id=target_dept,
                        owner_user_id=actor.user_id if target_scope == "personal" else "",
                        contributor_user_id=actor.user_id,
                        parent_library_id=str(target_lib.get("id") or ""),
                    )

                now_ms = int(time.time() * 1000)
                new_item_id = f"prompt_{uuid.uuid4().hex[:12]}"
                item_record = {
                    "id": new_item_id,
                    "name": name[:120],
                    "description": str(body.get("description") or "").strip()[:500],
                    "positive": positive,
                    "negative": str(body.get("negative") or "").strip(),
                    "params": dict(body["params"]) if isinstance(body.get("params"), Mapping) else {},
                    "created_at": now_ms,
                    "updated_at": now_ms,
                }
                target_cat.setdefault("items", []).insert(0, item_record)
                root["updated_at"] = now_ms
                atomic_write_json(ppath, raw, create_parent=True)

                ws_scope.set_prompt_scope(
                    "item",
                    new_item_id,
                    scope=target_scope,
                    department_id=target_dept,
                    owner_user_id=actor.user_id if target_scope == "personal" else "",
                    contributor_user_id=actor.user_id,
                    parent_library_id=str(target_lib.get("id") or ""),
                    parent_category_id=str(target_cat.get("id") or ""),
                )
                ws_scope.audit_workspace_action(actor, "prompt_promoted", {
                    "item_id": new_item_id,
                    "target_scope": target_scope,
                    "target_department_id": target_dept,
                    "target_library_id": str(target_lib.get("id") or ""),
                })
                return {
                    "ok": True,
                    "item": item_record,
                    "library_id": str(target_lib.get("id") or ""),
                    "category_id": str(target_cat.get("id") or ""),
                    "enterprise_scope": target_scope,
                    "enterprise_department_id": target_dept,
                    "_broadcast": (target_scope, target_dept, actor.user_id if target_scope == "personal" else ""),
                }

        result = await run_in_threadpool(_run)
        b_scope, b_dept, b_owner = result.pop("_broadcast")
        try:
            await enterprise_ws.broadcast_workspace_event(
                "prompt_library_updated",
                user=principal,
                scope=b_scope,
                department_id=b_dept,
                owner_user_id=b_owner,
            )
        except Exception:
            pass
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.get("/admin/unowned")
    async def admin_list_unowned(request: Request):
        """系统管理员查看各域历史未归属数据与已停用成员清单，供后台批量认领与交接。"""
        principal = _require_user(request)

        def _load():
            actor = ws_scope.resolve_actor_context(principal)
            if not actor.is_system_admin:
                raise HTTPException(403, "仅系统管理员可访问资产治理认领列表")
            users, user_dept, dept_names = ws_scope.load_directory_maps()
            project_scopes = ws_scope.list_project_scopes(user_dept=user_dept)
            canvas_scopes = ws_scope.list_canvas_scopes(user_dept=user_dept)
            asset_scopes = ws_scope.list_asset_scopes(user_dept=user_dept)

            unowned_projects = []
            ppath = _projects_path()
            if ppath.is_file():
                try:
                    raw = read_json(ppath)
                    plist = raw.get("projects") if isinstance(raw, dict) else raw
                    for proj in plist or []:
                        if not isinstance(proj, dict):
                            continue
                        pid = str(proj.get("id") or "")
                        if not pid or pid == "default":
                            continue
                        meta = project_scopes.get(pid, ws_scope.ScopeMeta(scope="personal"))
                        if meta.unowned:
                            unowned_projects.append({"id": pid, "name": str(proj.get("name") or pid)})
                except Exception:
                    pass

            unowned_canvases = []
            cdir = _canvas_dir()
            if cdir.is_dir():
                for path in cdir.glob("*.json"):
                    try:
                        raw = read_json(path)
                    except Exception:
                        continue
                    if not isinstance(raw, dict) or raw.get("deleted_at"):
                        continue
                    cid = str(raw.get("id") or path.stem)
                    meta = canvas_scopes.get(cid, ws_scope.ScopeMeta(scope="personal"))
                    if meta.unowned:
                        unowned_canvases.append({
                            "id": cid,
                            "title": str(raw.get("title") or cid),
                            "kind": str(raw.get("kind") or "classic"),
                        })

            unowned_assets = []
            apath = _asset_library_path()
            if apath.is_file():
                try:
                    raw = read_json(apath)
                    root = raw.get("library") if isinstance(raw.get("library"), dict) else raw
                    for lib in (root or {}).get("libraries") or []:
                        if not isinstance(lib, dict):
                            continue
                        lid = str(lib.get("id") or "")
                        if lid != "default" and asset_scopes.get(("library", lid), ws_scope.ScopeMeta(scope="personal")).unowned:
                            unowned_assets.append({"object_type": "library", "id": lid, "name": str(lib.get("name") or lid)})
                        for cat in lib.get("categories") or []:
                            for item in (cat or {}).get("items") or []:
                                if not isinstance(item, dict):
                                    continue
                                iid = str(item.get("id") or "")
                                if iid and asset_scopes.get(("item", iid), ws_scope.ScopeMeta(scope="personal")).unowned:
                                    unowned_assets.append({
                                        "object_type": "item",
                                        "id": iid,
                                        "name": str(item.get("name") or iid),
                                        "library_id": lid,
                                        "url": str(item.get("url") or ""),
                                    })
                except Exception:
                    pass

            inactive_users = []
            for uid, urec in users.items():
                if not bool(urec.get("is_active", 1)):
                    inactive_users.append({
                        "user_id": uid,
                        "username": str(urec.get("username") or ""),
                        "display_name": str(urec.get("display_name") or urec.get("username") or uid),
                        "department_id": str(user_dept.get(uid) or ""),
                        "department_name": str(dept_names.get(str(user_dept.get(uid) or "")) or ""),
                    })

            return {
                "unowned_projects": unowned_projects,
                "unowned_canvases": unowned_canvases,
                "unowned_assets": unowned_assets,
                "inactive_users": inactive_users,
            }

        data = await run_in_threadpool(_load)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.post("/admin/assign-owner")
    async def admin_assign_owner(request: Request):
        """系统管理员分配或调整单个对象的空间与归属（项目/画布/素材库/素材项/提示词库）。"""
        principal = _require_user(request)
        body = await _json_body(request)

        def _run():
            actor = ws_scope.resolve_actor_context(principal)
            if not actor.is_system_admin:
                raise HTTPException(403, "仅系统管理员可调整对象空间归属")
            domain = str(body.get("domain") or "").strip().lower()
            obj_id = _safe_id(str(body.get("object_id") or ""), "对象 ID")
            target_scope = str(body.get("target_scope") or "personal").strip().lower()
            target_dept = str(body.get("target_department_id") or "").strip()
            target_user = str(body.get("target_user_id") or "").strip()

            if target_scope not in ws_scope.VALID_SCOPES:
                raise HTTPException(400, "目标空间无效")
            if target_scope == "personal" and not target_user:
                raise HTTPException(400, "分配到个人空间必须指定目标用户")
            if target_scope == "department" and (not target_dept or not ws_scope.department_exists(target_dept)):
                raise HTTPException(400, "分配到部门公共空间必须指定有效部门")

            if domain == "project":
                ws_scope.set_project_scope(obj_id, scope=target_scope, department_id=target_dept, owner_user_id=target_user, contributor_user_id=actor.user_id)
            elif domain == "canvas":
                ws_scope.set_canvas_scope(obj_id, scope=target_scope, department_id=target_dept, owner_user_id=target_user, contributor_user_id=actor.user_id)
            elif domain in {"asset_library", "asset_category", "asset_item"}:
                otype = domain.split("_", 1)[1]
                ws_scope.set_asset_scope(otype, obj_id, scope=target_scope, department_id=target_dept, owner_user_id=target_user, contributor_user_id=actor.user_id)
            elif domain in {"prompt_library", "prompt_category", "prompt_item"}:
                otype = domain.split("_", 1)[1]
                ws_scope.set_prompt_scope(otype, obj_id, scope=target_scope, department_id=target_dept, owner_user_id=target_user, contributor_user_id=actor.user_id)
            else:
                raise HTTPException(400, "不支持的治理对象类型")

            ws_scope.audit_workspace_action(actor, "admin_scope_assigned", {
                "domain": domain,
                "object_id": obj_id,
                "target_scope": target_scope,
                "target_department_id": target_dept,
                "target_user_id": target_user,
            })
            return {"ok": True}

        data = await run_in_threadpool(_run)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.post("/admin/handover-user")
    async def admin_handover_user(request: Request):
        """系统管理员将指定（通常为离职/停用）成员的个人项目、画布、素材、提示词与角色批量交接给接任成员。

        已归档至部门公共空间的资产与画布不受影响，永久保留在原部门。
        """
        principal = _require_user(request)
        body = await _json_body(request)

        def _run():
            actor = ws_scope.resolve_actor_context(principal)
            if not actor.is_system_admin:
                raise HTTPException(403, "仅系统管理员可执行离职资产交接")
            from_uid = _safe_id(str(body.get("from_user_id") or ""), "源用户 ID")
            to_uid = _safe_id(str(body.get("to_user_id") or ""), "接收用户 ID")
            if from_uid == to_uid:
                raise HTTPException(400, "源用户与接收用户不能相同")
            target_user = edb.get_user_by_id(to_uid)
            if not target_user or not target_user.get("is_active"):
                raise HTTPException(400, "接收用户不存在或未启用")

            now = int(time.time())
            summary = {"projects": 0, "canvases": 0, "assets": 0, "prompts": 0, "resources": 0, "characters": 0}
            conn = edb.get_db()
            try:
                cur = conn.execute("UPDATE user_project_map SET user_id = ? WHERE user_id = ?", (to_uid, from_uid))
                summary["projects"] = cur.rowcount
                cur = conn.execute("UPDATE user_canvas_map SET user_id = ? WHERE user_id = ?", (to_uid, from_uid))
                summary["canvases"] = cur.rowcount
                cur = conn.execute("UPDATE user_asset_object_map SET user_id = ?, updated_at = ? WHERE user_id = ?", (to_uid, now, from_uid))
                summary["assets"] = cur.rowcount
                cur = conn.execute("UPDATE user_resource_map SET user_id = ? WHERE user_id = ?", (to_uid, from_uid))
                summary["resources"] = cur.rowcount
                if ws_scope.is_v5_ready(conn):
                    conn.execute(
                        "UPDATE workspace_project_scopes SET owner_user_id = ?, updated_at = ? WHERE scope = 'personal' AND owner_user_id = ?",
                        (to_uid, now, from_uid),
                    )
                    conn.execute(
                        "UPDATE workspace_canvas_scopes SET owner_user_id = ?, updated_at = ? WHERE scope = 'personal' AND owner_user_id = ?",
                        (to_uid, now, from_uid),
                    )
                    conn.execute(
                        "UPDATE workspace_asset_scopes SET owner_user_id = ?, updated_at = ? WHERE scope = 'personal' AND owner_user_id = ?",
                        (to_uid, now, from_uid),
                    )
                    cur = conn.execute(
                        "UPDATE workspace_prompt_scopes SET owner_user_id = ?, updated_at = ? WHERE scope = 'personal' AND owner_user_id = ?",
                        (to_uid, now, from_uid),
                    )
                    summary["prompts"] = cur.rowcount
                    conn.execute(
                        "UPDATE workspace_local_folder_scopes SET owner_user_id = ?, updated_at = ? WHERE scope = 'personal' AND owner_user_id = ?",
                        (to_uid, now, from_uid),
                    )
                    conn.execute(
                        "UPDATE workspace_character_scopes SET owner_user_id = ?, storage_path = ?, updated_at = ? WHERE scope = 'personal' AND owner_user_id = ?",
                        (to_uid, to_uid, now, from_uid),
                    )
                    ws_scope.transfer_personal_resource_grants(from_uid, to_uid, conn=conn)
                from enterprise.migrations.media_cas_v6 import is_media_cas_schema_ready

                if is_media_cas_schema_ready(conn):
                    conn.execute(
                        "UPDATE media_logical_refs SET owner_user_id = ?, updated_at = ? WHERE scope = 'personal' AND owner_user_id = ?",
                        (to_uid, now, from_uid),
                    )
                conn.commit()
            finally:
                conn.close()

            # 合并转移个人角色 JSON 记录
            repo = CharacterRepository(PATH_ROOTS.DATA_ROOT)
            src_chars = [c for c in repo.list(from_uid) if not c.get("archived")]
            if src_chars:
                def _append(rows):
                    existing_ids = {r.get("id") for r in rows}
                    moved = 0
                    for ch in src_chars:
                        if ch.get("id") not in existing_ids and len(rows) < 500:
                            rows.append(ch)
                            moved += 1
                    return moved

                moved_count = repo.mutate(to_uid, _append)
                repo.mutate(from_uid, lambda rows: [r.update(archived=True) for r in rows])
                summary["characters"] = moved_count

            ws_scope.audit_workspace_action(actor, "admin_user_assets_handover", {
                "from_user_id": from_uid,
                "to_user_id": to_uid,
                "summary": summary,
            })
            return {"ok": True, "summary": summary}

        data = await run_in_threadpool(_run)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    return router
