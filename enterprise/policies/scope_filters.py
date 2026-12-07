"""各业务域列表过滤、元信息注入与新建/删除空间归属登记辅助模块。

将项目、画布、素材库、画布资产、提示词库、本地素材目录的三层空间处理逻辑
从 interceptors.py 中解耦，统一复用 workspace_scope 策略。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping, Optional

from enterprise import db as edb
from enterprise.config import PATH_ROOTS
from enterprise.policies import workspace_scope as ws_scope


DEFAULT_PROJECT_ID = "default"
SYSTEM_ASSET_LIBRARY_ID = "default"
SYSTEM_ASSET_CATEGORY_IDS = frozenset({"characters", "scenes", "workflows"})

_AUDIO_EXTS = (".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac")
_VIDEO_EXTS = (".mp4", ".webm", ".mov", ".mkv")
_ARCHIVE_EXTS = (".zip", ".json")
_CANVAS_PREVIEW_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}


def _normalize_preview_media(value: Any, fallback_kind: str = "") -> tuple[str, str] | None:
    """校验并识别画布预览媒体（仅保留图片或视频 URL，剔除音频与工作流压缩包）。"""
    raw_url = ""
    explicit_kind = fallback_kind
    if isinstance(value, str):
        raw_url = value.strip()
    elif isinstance(value, Mapping):
        for key in ("url", "src", "path", "output", "output_url", "outputUrl", "video", "video_url", "videoUrl"):
            candidate = str(value.get(key) or "").strip()
            if candidate:
                raw_url = candidate
                break
        explicit_kind = str(value.get("kind") or value.get("mediaKind") or value.get("type") or fallback_kind).lower()
    if not raw_url or not raw_url.startswith(("/assets/", "/output/", "http://", "https://")):
        return None
    clean_path = raw_url.split("?", 1)[0].split("#", 1)[0].lower()
    if "audio" in explicit_kind or clean_path.endswith(_AUDIO_EXTS) or clean_path.endswith(_ARCHIVE_EXTS):
        return None
    if "video" in explicit_kind or clean_path.endswith(_VIDEO_EXTS):
        return raw_url, "video"
    return raw_url, "image"


def _append_preview_media_items(
    source: Any,
    distinct: list[dict[str, str]],
    seen: set[str],
    *,
    fallback_kind: str = "",
    reverse: bool = True,
) -> None:
    if source is None:
        return
    if isinstance(source, list):
        seq = reversed(source) if reverse else source
        for entry in seq:
            parsed = _normalize_preview_media(entry, fallback_kind=fallback_kind)
            if parsed and parsed[0] not in seen:
                seen.add(parsed[0])
                distinct.append({"url": parsed[0], "kind": parsed[1]})
        return
    if isinstance(source, Mapping):
        for key in ("images", "outputs", "videos"):
            sub = source.get(key)
            if isinstance(sub, list):
                fk = "video" if key == "videos" else fallback_kind
                _append_preview_media_items(sub, distinct, seen, fallback_kind=fk, reverse=reverse)
        parsed = _normalize_preview_media(source, fallback_kind=fallback_kind)
        if parsed and parsed[0] not in seen:
            seen.add(parsed[0])
            distinct.append({"url": parsed[0], "kind": parsed[1]})
        return
    parsed = _normalize_preview_media(source, fallback_kind=fallback_kind)
    if parsed and parsed[0] not in seen:
        seen.add(parsed[0])
        distinct.append({"url": parsed[0], "kind": parsed[1]})


def _extract_canvas_preview_from_doc(raw: Mapping[str, Any]) -> dict[str, Any]:
    """从画布 JSON 文档中提取封面、辅助预览列表及首条提示词摘要。"""
    nodes = raw.get("nodes") if isinstance(raw.get("nodes"), list) else []
    distinct_media: list[dict[str, str]] = []
    seen: set[str] = set()

    # 第一优先级：逆序扫描成品输出 / 智能编组节点
    for node in reversed(nodes):
        if not isinstance(node, Mapping):
            continue
        if str(node.get("type") or "").strip().lower() not in {"output", "smart-group"}:
            continue
        runs = node.get("runs")
        if isinstance(runs, list):
            for run in reversed(runs):
                if isinstance(run, Mapping):
                    _append_preview_media_items(run.get("outputs"), distinct_media, seen)
                    _append_preview_media_items(run.get("images"), distinct_media, seen)
                    _append_preview_media_items(run.get("url"), distinct_media, seen)
                    _append_preview_media_items(run.get("video_url"), distinct_media, seen, fallback_kind="video")
        _append_preview_media_items(node.get("outputs"), distinct_media, seen)
        _append_preview_media_items(node.get("images"), distinct_media, seen)
        _append_preview_media_items(node.get("url"), distinct_media, seen)

    # 第二优先级：逆序扫描常规图片 / 视频 / 生成节点
    for node in reversed(nodes):
        if not isinstance(node, Mapping):
            continue
        if str(node.get("type") or "").strip().lower() in {"output", "smart-group"}:
            continue
        fallback = str(node.get("mediaKind") or node.get("kind") or "").lower()
        _append_preview_media_items(node.get("images"), distinct_media, seen, fallback_kind=fallback)
        _append_preview_media_items(node.get("outputs"), distinct_media, seen, fallback_kind=fallback)
        _append_preview_media_items(node.get("url"), distinct_media, seen, fallback_kind=fallback)
        _append_preview_media_items(node.get("src"), distinct_media, seen, fallback_kind=fallback)
        _append_preview_media_items(node.get("videoUrl"), distinct_media, seen, fallback_kind="video")

    custom_raw = str(raw.get("enterprise_cover_url") or "").strip()
    custom_parsed = _normalize_preview_media(custom_raw) if custom_raw else None
    has_custom_cover = custom_parsed is not None
    if custom_parsed:
        cover_url, cover_kind = custom_parsed
        preview_list = [{"url": cover_url, "kind": cover_kind}] + [m for m in distinct_media if m["url"] != cover_url]
        total_count = len(preview_list)
    elif distinct_media:
        cover_url = distinct_media[0]["url"]
        cover_kind = distinct_media[0]["kind"]
        preview_list = distinct_media
        total_count = len(distinct_media)
    else:
        cover_url = ""
        cover_kind = ""
        preview_list = []
        total_count = 0

    preview_prompt = ""
    for node in reversed(nodes):
        if not isinstance(node, Mapping):
            continue
        txt = str(node.get("text") or node.get("prompt") or "").strip()
        if txt:
            preview_prompt = re.sub(r"\s+", " ", txt)[:96]
            break

    return {
        "cover_url": cover_url,
        "cover_kind": cover_kind,
        "has_custom_cover": has_custom_cover,
        "media_count": total_count,
        "preview_media": preview_list[:4],
        "preview_prompt": preview_prompt,
    }


def _get_canvas_preview_summary(canvas_id: str, canvas_dir: Path | None = None) -> dict[str, Any]:
    """读取画布文件预览摘要（基于 mtime_ns 与文件大小做内存缓存，零额外写盘）。"""
    empty = {
        "cover_url": "",
        "cover_kind": "",
        "has_custom_cover": False,
        "media_count": 0,
        "preview_media": [],
        "preview_prompt": "",
    }
    cid = str(canvas_id or "").strip()
    if not cid:
        return empty
    base_dir = canvas_dir or (edb.PATH_ROOTS.DATA_ROOT / "canvases")
    target = base_dir / f"{cid}.json"
    cache_key = str(target)
    try:
        st = target.stat()
    except OSError:
        _CANVAS_PREVIEW_CACHE.pop(cache_key, None)
        return empty
    cached = _CANVAS_PREVIEW_CACHE.get(cache_key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return empty
    if not isinstance(raw, Mapping):
        return empty
    summary = _extract_canvas_preview_from_doc(raw)
    if len(_CANVAS_PREVIEW_CACHE) > 2048:
        _CANVAS_PREVIEW_CACHE.clear()
    _CANVAS_PREVIEW_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, summary)
    return summary


def _scope_from_request(body: Any, query_params: Mapping[str, Any] | None) -> tuple[str, str]:
    scope = ""
    dept_id = ""
    if isinstance(body, Mapping):
        scope = str(body.get("scope") or body.get("enterprise_scope") or "").strip().lower()
        dept_id = str(body.get("department_id") or body.get("enterprise_department_id") or "").strip()
    if not scope and query_params:
        scope = str(query_params.get("scope") or "").strip().lower()
    if not dept_id and query_params:
        dept_id = str(query_params.get("department_id") or "").strip()
    return scope or "personal", dept_id


def _default_project_name_for_filter(scope_filter: ws_scope.ScopeFilter, dept_names: Mapping[str, str]) -> str:
    if scope_filter.scope == "department" and scope_filter.view_mode == "public":
        dept_label = dept_names.get(scope_filter.department_id, "")
        return f"{dept_label}默认公共区" if dept_label else "部门默认公共区"
    if scope_filter.scope == "company" and scope_filter.view_mode == "public":
        return "公司默认公共区"
    return "默认项目"


def _default_project_id_for_filter(scope_filter: ws_scope.ScopeFilter) -> str:
    if scope_filter.scope == "department" and scope_filter.view_mode == "public":
        return f"__dept_default__:{scope_filter.department_id}" if scope_filter.department_id else "__dept_default__"
    if scope_filter.scope == "company" and scope_filter.view_mode == "public":
        return "__company_default__"
    return DEFAULT_PROJECT_ID


def _canvas_belongs_to_virtual_default(canvas_project: str, canvas_meta: ws_scope.ScopeMeta, project_scopes: Mapping[str, ws_scope.ScopeMeta]) -> bool:
    if not canvas_project or canvas_project == DEFAULT_PROJECT_ID or canvas_project.startswith(("__dept_default__", "__company_default__")):
        return True
    pmeta = project_scopes.get(canvas_project)
    if pmeta is None:
        return True
    if pmeta.scope != canvas_meta.scope:
        return True
    if pmeta.scope == "department" and pmeta.department_id != canvas_meta.department_id:
        return True
    if pmeta.scope == "personal" and pmeta.owner_user_id != canvas_meta.owner_user_id:
        return True
    return False


def _load_canvas_records_summary(canvas_dir: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not canvas_dir.is_dir():
        return rows
    for path in canvas_dir.glob("*.json"):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        rows.append({
            "id": str(raw.get("id") or path.stem),
            "project": str(raw.get("project") or DEFAULT_PROJECT_ID),
            "deleted_at": raw.get("deleted_at"),
        })
    return rows


def filter_projects_with_scope(
    principal: Mapping[str, Any],
    data: dict[str, Any],
    query_params: Mapping[str, Any] | None,
    *,
    canvas_dir: Path | None = None,
) -> Optional[bool]:
    """按三层空间筛选项目列表并注入标准企业元信息。返回 None 表示交回旧逻辑。"""
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, list):
        return None
    actor = ws_scope.resolve_actor_context(principal)
    scope_filter = ws_scope.parse_scope_query(actor, query_params)
    if not scope_filter.explicit and not actor.schema_v5_ready:
        return None

    users, user_dept, dept_names = ws_scope.load_directory_maps()
    project_scopes = ws_scope.list_project_scopes(user_dept=user_dept)
    canvas_scopes = ws_scope.list_canvas_scopes(user_dept=user_dept)

    if not scope_filter.explicit:
        # 向后兼容模式：未传 scope 参数时保持旧行为，仅对可见项目附加元信息
        if actor.is_system_admin:
            enriched = []
            for proj in projects:
                if not isinstance(proj, dict):
                    continue
                pid = str(proj.get("id") or "")
                item = dict(proj)
                if pid == DEFAULT_PROJECT_ID:
                    item.update({
                        "enterprise_scope": "personal",
                        "enterprise_unowned": False,
                        "can_edit": False,
                        "can_delete": False,
                        "can_manage_structure": True,
                    })
                else:
                    meta = project_scopes.get(pid, ws_scope.ScopeMeta(scope="personal"))
                    item.update(ws_scope.build_enterprise_metadata(actor, meta, users=users, user_dept=user_dept, dept_names=dept_names))
                enriched.append(item)
            data["projects"] = enriched
            return True
        return None

    include_counts = data.get("counts_included", True) is not False
    counts: dict[str, int] = {}
    virtual_default_id = _default_project_id_for_filter(scope_filter)
    cdir = canvas_dir or (PATH_ROOTS.DATA_ROOT / "canvases")
    if include_counts:
        for row in _load_canvas_records_summary(cdir):
            if row.get("deleted_at"):
                continue
            cid = row["id"]
            cmeta = canvas_scopes.get(cid, ws_scope.ScopeMeta(scope="personal"))
            if not ws_scope.matches_scope_filter(actor, cmeta, scope_filter, users=users, user_dept=user_dept):
                continue
            pid = row["project"]
            if _canvas_belongs_to_virtual_default(pid, cmeta, project_scopes):
                counts[virtual_default_id] = counts.get(virtual_default_id, 0) + 1
            else:
                counts[pid] = counts.get(pid, 0) + 1

    filtered: list[dict[str, Any]] = []
    # 构造当前视角专属虚拟默认项目（按个人/成员/部门公共/公司公共独立拆分）
    if scope_filter.scope == "department" and scope_filter.view_mode == "public":
        default_meta = ws_scope.ScopeMeta(scope="department", department_id=scope_filter.department_id)
    elif scope_filter.scope == "company" and scope_filter.view_mode == "public":
        default_meta = ws_scope.ScopeMeta(scope="company")
    else:
        target_owner = "" if scope_filter.unowned else (scope_filter.member_id or actor.user_id)
        default_meta = ws_scope.ScopeMeta(
            scope="personal",
            owner_user_id=target_owner,
            contributor_user_id=target_owner,
            owner_department_id=str(user_dept.get(target_owner) or "") if target_owner else "",
        )

    default_entry: dict[str, Any] = {
        "id": virtual_default_id,
        "name": _default_project_name_for_filter(scope_filter, dept_names),
        "order": 0,
        "created_at": 0,
        "updated_at": 0,
        "is_virtual_default": True,
        **ws_scope.build_enterprise_metadata(actor, default_meta, users=users, user_dept=user_dept, dept_names=dept_names),
    }
    default_entry["can_edit"] = False
    default_entry["can_delete"] = False
    if include_counts:
        default_entry["canvas_count"] = counts.get(virtual_default_id, 0)
    filtered.append(default_entry)

    for proj in projects:
        if not isinstance(proj, dict):
            continue
        pid = str(proj.get("id") or "")
        if not pid or pid == DEFAULT_PROJECT_ID:
            continue
        meta = project_scopes.get(pid, ws_scope.ScopeMeta(scope="personal"))
        if not ws_scope.matches_scope_filter(actor, meta, scope_filter, users=users, user_dept=user_dept):
            continue
        item = dict(proj)
        if include_counts:
            item["canvas_count"] = counts.get(pid, 0)
        else:
            item.pop("canvas_count", None)
        item.update(ws_scope.build_enterprise_metadata(actor, meta, users=users, user_dept=user_dept, dept_names=dept_names))
        filtered.append(item)

    data["projects"] = filtered
    data["enterprise_scope"] = scope_filter.scope
    data["enterprise_view_mode"] = scope_filter.view_mode
    data["enterprise_department_id"] = scope_filter.department_id
    return True


def filter_canvases_with_scope(
    principal: Mapping[str, Any],
    data: dict[str, Any],
    query_params: Mapping[str, Any] | None,
) -> Optional[bool]:
    """按三层空间筛选画布列表/回收站并注入标准企业元信息与访问模式。"""
    canvas_list = data.get("canvases") if isinstance(data, dict) else None
    if not isinstance(canvas_list, list):
        return None
    actor = ws_scope.resolve_actor_context(principal)
    scope_filter = ws_scope.parse_scope_query(actor, query_params)
    if not scope_filter.explicit and not actor.schema_v5_ready:
        return None

    users, user_dept, dept_names = ws_scope.load_directory_maps()
    canvas_scopes = ws_scope.list_canvas_scopes(user_dept=user_dept)
    project_scopes = ws_scope.list_project_scopes(user_dept=user_dept)

    if "unreadable_canvas_ids" in data:
        unreadable = data.pop("unreadable_canvas_ids") or []
        if actor.is_system_admin and not scope_filter.explicit:
            data["unreadable_canvas_count"] = len(unreadable)
        else:
            visible_unreadable = 0
            for cid in unreadable:
                cmeta = canvas_scopes.get(str(cid), ws_scope.ScopeMeta(scope="personal"))
                if scope_filter.explicit:
                    if ws_scope.matches_scope_filter(actor, cmeta, scope_filter, users=users, user_dept=user_dept):
                        visible_unreadable += 1
                elif ws_scope.can_read(actor, cmeta):
                    visible_unreadable += 1
            data["unreadable_canvas_count"] = visible_unreadable

    if not scope_filter.explicit:
        if actor.is_system_admin:
            enriched = []
            for canvas in canvas_list:
                if not isinstance(canvas, dict):
                    continue
                cid = str(canvas.get("id") or "")
                meta = canvas_scopes.get(cid, ws_scope.ScopeMeta(scope="personal"))
                item = dict(canvas)
                item.update(ws_scope.build_enterprise_metadata(actor, meta, users=users, user_dept=user_dept, dept_names=dept_names, is_canvas=True))
                item.update(_get_canvas_preview_summary(cid))
                enriched.append(item)
            data["canvases"] = enriched
            return True
        # 普通用户未传 scope 参数时保留原有只看本人个人画布行为，同时补充企业元信息
        filtered = []
        for canvas in canvas_list:
            if not isinstance(canvas, dict):
                continue
            cid = str(canvas.get("id") or "")
            meta = canvas_scopes.get(cid, ws_scope.ScopeMeta(scope="personal"))
            if meta.scope != "personal" or meta.owner_user_id != actor.user_id:
                continue
            item = dict(canvas)
            pid = str(item.get("project") or DEFAULT_PROJECT_ID)
            if _canvas_belongs_to_virtual_default(pid, meta, project_scopes):
                item["project"] = DEFAULT_PROJECT_ID
            item.update(ws_scope.build_enterprise_metadata(actor, meta, users=users, user_dept=user_dept, dept_names=dept_names, is_canvas=True))
            item.update(_get_canvas_preview_summary(cid))
            filtered.append(item)
        data["canvases"] = filtered
        return True

    virtual_default_id = _default_project_id_for_filter(scope_filter)
    filtered = []
    for canvas in canvas_list:
        if not isinstance(canvas, dict):
            continue
        cid = str(canvas.get("id") or "")
        meta = canvas_scopes.get(cid, ws_scope.ScopeMeta(scope="personal"))
        if not ws_scope.matches_scope_filter(actor, meta, scope_filter, users=users, user_dept=user_dept):
            continue
        item = dict(canvas)
        pid = str(item.get("project") or DEFAULT_PROJECT_ID)
        if _canvas_belongs_to_virtual_default(pid, meta, project_scopes):
            item["project"] = virtual_default_id
        item.update(ws_scope.build_enterprise_metadata(actor, meta, users=users, user_dept=user_dept, dept_names=dept_names, is_canvas=True))
        item.update(_get_canvas_preview_summary(cid))
        filtered.append(item)
    data["canvases"] = filtered
    data["enterprise_scope"] = scope_filter.scope
    data["enterprise_view_mode"] = scope_filter.view_mode
    data["enterprise_department_id"] = scope_filter.department_id
    return True


def filter_canvas_assets_with_scope(
    principal: Mapping[str, Any],
    data: dict[str, Any],
    query_params: Mapping[str, Any] | None,
) -> Optional[bool]:
    """按三层空间过滤画布资产并附带画布归属/部门/项目元信息。"""
    if not isinstance(data, dict):
        return None
    actor = ws_scope.resolve_actor_context(principal)
    scope_filter = ws_scope.parse_scope_query(actor, query_params)
    if not scope_filter.explicit and not actor.schema_v5_ready:
        return None

    users, user_dept, dept_names = ws_scope.load_directory_maps()
    canvas_scopes = ws_scope.list_canvas_scopes(user_dept=user_dept)

    allowed_canvases: dict[str, ws_scope.ScopeMeta] = {}
    canvases = data.get("canvases") if isinstance(data.get("canvases"), list) else []
    filtered_canvases: list[dict[str, Any]] = []
    for canvas in canvases:
        if not isinstance(canvas, dict):
            continue
        cid = str(canvas.get("id") or "")
        meta = canvas_scopes.get(cid, ws_scope.ScopeMeta(scope="personal"))
        if scope_filter.explicit:
            ok = ws_scope.matches_scope_filter(actor, meta, scope_filter, users=users, user_dept=user_dept)
        else:
            ok = actor.is_system_admin or (meta.scope == "personal" and meta.owner_user_id == actor.user_id)
        if not ok:
            continue
        allowed_canvases[cid] = meta
        entry = dict(canvas)
        entry.update(ws_scope.build_enterprise_metadata(actor, meta, users=users, user_dept=user_dept, dept_names=dept_names, is_canvas=True))
        filtered_canvases.append(entry)

    items = data.get("items") if isinstance(data.get("items"), list) else []
    filtered_items: list[dict[str, Any]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("canvas_id") or "")
        if cid not in allowed_canvases:
            continue
        meta = allowed_canvases[cid]
        entry = dict(row)
        entry.update(ws_scope.build_enterprise_metadata(actor, meta, users=users, user_dept=user_dept, dept_names=dept_names))
        filtered_items.append(entry)

    data["canvases"] = filtered_canvases
    data["items"] = filtered_items
    by_kind_items: dict[str, int] = {"all": len(filtered_items)}
    by_kind_canvases: dict[str, int] = {"all": len(filtered_canvases)}
    for item in filtered_items:
        k = str(item.get("canvas_kind") or "classic")
        by_kind_items[k] = by_kind_items.get(k, 0) + 1
    for canvas in filtered_canvases:
        k = str(canvas.get("kind") or "classic")
        by_kind_canvases[k] = by_kind_canvases.get(k, 0) + 1
    for cat in data.get("categories") or []:
        if isinstance(cat, dict):
            cid_key = str(cat.get("id") or "all")
            cat["count"] = by_kind_items.get(cid_key, 0)
            cat["canvas_count"] = by_kind_canvases.get(cid_key, 0)
    if scope_filter.explicit:
        data["enterprise_scope"] = scope_filter.scope
        data["enterprise_view_mode"] = scope_filter.view_mode
        data["enterprise_department_id"] = scope_filter.department_id
    return True


def _resolve_asset_item_meta(
    item: Mapping[str, Any],
    cat_meta: ws_scope.ScopeMeta,
    lib_meta: ws_scope.ScopeMeta,
    asset_scopes: Mapping[tuple[str, str], ws_scope.ScopeMeta],
    resource_owners: Mapping[str, str],
    user_dept: Mapping[str, str],
) -> ws_scope.ScopeMeta:
    item_id = str(item.get("id") or "")
    if ("item", item_id) in asset_scopes:
        return asset_scopes[("item", item_id)]
    if lib_meta.scope in {"department", "company"}:
        return lib_meta
    if cat_meta.scope in {"department", "company"}:
        return cat_meta
    url = str(item.get("url") or "").strip()
    if url in resource_owners:
        owner = resource_owners[url]
        return ws_scope.ScopeMeta(
            scope="personal",
            owner_user_id=owner,
            contributor_user_id=owner,
            owner_department_id=str(user_dept.get(owner) or ""),
        )
    if cat_meta.owner_user_id:
        return cat_meta
    return lib_meta


def filter_asset_library_with_scope(
    principal: Mapping[str, Any],
    data: dict[str, Any],
    query_params: Mapping[str, Any] | None,
) -> Optional[bool]:
    """按三层空间过滤图片资产与工作流资产库并注入标准企业元信息。"""
    if not isinstance(data, dict):
        return None
    actor = ws_scope.resolve_actor_context(principal)
    scope_filter = ws_scope.parse_scope_query(actor, query_params)
    include_public = str((query_params or {}).get("include_public") or "").strip().lower() in {"1", "true", "yes"}
    if not scope_filter.explicit and not include_public and not actor.schema_v5_ready:
        return None

    root = data.get("library") if isinstance(data.get("library"), dict) else data
    libraries = root.get("libraries") if isinstance(root, dict) else None
    if not isinstance(libraries, list):
        return None

    users, user_dept, dept_names = ws_scope.load_directory_maps()
    asset_scopes = ws_scope.list_asset_scopes(user_dept=user_dept)
    conn = edb.get_db()
    try:
        resource_owners = {
            str(r["resource_url"]): str(r["user_id"])
            for r in conn.execute("SELECT resource_url, user_id FROM user_resource_map")
            if r["resource_url"] and r["user_id"]
        }
    finally:
        conn.close()

    def _lib_matches(lib_id: str, lib_meta: ws_scope.ScopeMeta) -> bool:
        if include_public:
            # 画布创作聚焦三层模式：只返回 我的 + 部门公共 + 公司公共，严禁混入他人私人库
            if lib_id == SYSTEM_ASSET_LIBRARY_ID:
                return True
            if lib_meta.scope == "company":
                return True
            if lib_meta.scope == "department":
                return ws_scope.can_read(actor, lib_meta)
            return lib_meta.scope == "personal" and lib_meta.owner_user_id == actor.user_id
        if not scope_filter.explicit:
            if actor.is_system_admin:
                return True
            if lib_id == SYSTEM_ASSET_LIBRARY_ID:
                return True
            if lib_meta.scope in {"department", "company"}:
                return ws_scope.can_read(actor, lib_meta)
            return lib_meta.scope == "personal" and lib_meta.owner_user_id == actor.user_id
        # 显式三层空间查询
        if lib_id == SYSTEM_ASSET_LIBRARY_ID:
            return scope_filter.scope == "personal" or (scope_filter.view_mode == "member")
        return ws_scope.matches_scope_filter(actor, lib_meta, scope_filter, users=users, user_dept=user_dept)

    def _cat_matches(lib_id: str, cat_id: str, cat_meta: ws_scope.ScopeMeta, lib_meta: ws_scope.ScopeMeta) -> bool:
        if lib_id == SYSTEM_ASSET_LIBRARY_ID and cat_id in SYSTEM_ASSET_CATEGORY_IDS:
            return True
        if include_public:
            if cat_meta.scope in {"department", "company"}:
                return ws_scope.can_read(actor, cat_meta)
            if lib_meta.scope in {"department", "company"}:
                return ws_scope.can_read(actor, lib_meta)
            return cat_meta.owner_user_id == actor.user_id or (not cat_meta.owner_user_id and lib_meta.owner_user_id == actor.user_id)
        if not scope_filter.explicit:
            if actor.is_system_admin:
                return True
            if cat_meta.scope in {"department", "company"} or lib_meta.scope in {"department", "company"}:
                return ws_scope.can_read(actor, cat_meta if cat_meta.scope != "personal" else lib_meta)
            return cat_meta.owner_user_id == actor.user_id or (not cat_meta.owner_user_id and lib_meta.owner_user_id == actor.user_id)
        if lib_id == SYSTEM_ASSET_LIBRARY_ID:
            return ws_scope.matches_scope_filter(actor, cat_meta, scope_filter, users=users, user_dept=user_dept)
        return True

    def _item_matches(item_meta: ws_scope.ScopeMeta) -> bool:
        if include_public:
            if item_meta.scope in {"department", "company"}:
                return ws_scope.can_read(actor, item_meta)
            return item_meta.scope == "personal" and item_meta.owner_user_id == actor.user_id
        if not scope_filter.explicit:
            if actor.is_system_admin:
                return True
            if item_meta.scope in {"department", "company"}:
                return ws_scope.can_read(actor, item_meta)
            return item_meta.scope == "personal" and item_meta.owner_user_id == actor.user_id
        return ws_scope.matches_scope_filter(actor, item_meta, scope_filter, users=users, user_dept=user_dept)

    filtered_libraries: list[dict[str, Any]] = []
    for lib in libraries:
        if not isinstance(lib, dict):
            continue
        lib_id = str(lib.get("id") or "")
        if lib_id == SYSTEM_ASSET_LIBRARY_ID:
            target_uid = "" if scope_filter.unowned else (scope_filter.member_id or actor.user_id)
            lib_meta = ws_scope.ScopeMeta(
                scope="personal",
                owner_user_id=target_uid,
                contributor_user_id=target_uid,
                owner_department_id=str(user_dept.get(target_uid) or "") if target_uid else "",
            )
        else:
            lib_meta = asset_scopes.get(("library", lib_id), ws_scope.ScopeMeta(scope="personal"))

        if not _lib_matches(lib_id, lib_meta):
            continue

        filtered_categories: list[dict[str, Any]] = []
        for cat in lib.get("categories") or []:
            if not isinstance(cat, dict):
                continue
            cat_id = str(cat.get("id") or "")
            cat_meta = asset_scopes.get(("category", cat_id), lib_meta)
            if not _cat_matches(lib_id, cat_id, cat_meta, lib_meta):
                continue
            filtered_items: list[dict[str, Any]] = []
            for row in cat.get("items") or []:
                if not isinstance(row, dict):
                    continue
                item_meta = _resolve_asset_item_meta(row, cat_meta, lib_meta, asset_scopes, resource_owners, user_dept)
                if not _item_matches(item_meta):
                    continue
                next_item = dict(row)
                next_item.update(ws_scope.build_enterprise_metadata(actor, item_meta, users=users, user_dept=user_dept, dept_names=dept_names))
                filtered_items.append(next_item)
            next_cat = dict(cat)
            next_cat["items"] = filtered_items
            next_cat.update(ws_scope.build_enterprise_metadata(actor, cat_meta, users=users, user_dept=user_dept, dept_names=dept_names))
            filtered_categories.append(next_cat)

        next_lib = dict(lib)
        next_lib["categories"] = filtered_categories
        next_lib.update(ws_scope.build_enterprise_metadata(actor, lib_meta, users=users, user_dept=user_dept, dept_names=dept_names))
        filtered_libraries.append(next_lib)

    if not filtered_libraries and (scope_filter.scope == "personal" or not scope_filter.explicit):
        target_uid = scope_filter.member_id or actor.user_id
        shell_meta = ws_scope.ScopeMeta(
            scope="personal",
            owner_user_id=target_uid,
            contributor_user_id=target_uid,
            owner_department_id=str(user_dept.get(target_uid) or ""),
        )
        shell_ent = ws_scope.build_enterprise_metadata(actor, shell_meta, users=users, user_dept=user_dept, dept_names=dept_names)
        filtered_libraries.append({
            "id": SYSTEM_ASSET_LIBRARY_ID,
            "name": "默认资产库",
            "type": "asset",
            **shell_ent,
            "categories": [
                {"id": "characters", "name": "角色", "type": "image", "items": [], **shell_ent},
                {"id": "scenes", "name": "场景", "type": "image", "items": [], **shell_ent},
                {"id": "workflows", "name": "工作流", "type": "workflow", "items": [], **shell_ent},
            ],
        })

    active_id = str(root.get("active_library_id") or "")
    if not any(str(lib.get("id") or "") == active_id for lib in filtered_libraries):
        active_id = str(filtered_libraries[0].get("id") or "") if filtered_libraries else ""
    root["libraries"] = filtered_libraries
    root["active_library_id"] = active_id
    active_lib = next((lib for lib in filtered_libraries if str(lib.get("id") or "") == active_id), filtered_libraries[0] if filtered_libraries else None)
    root["categories"] = active_lib.get("categories", []) if isinstance(active_lib, dict) else []
    if scope_filter.explicit:
        data["enterprise_scope"] = scope_filter.scope
        data["enterprise_view_mode"] = scope_filter.view_mode
        data["enterprise_department_id"] = scope_filter.department_id
    return True


def filter_prompt_libraries_with_scope(
    principal: Mapping[str, Any],
    data: dict[str, Any],
    query_params: Mapping[str, Any] | None,
) -> bool:
    """对 /api/prompt-libraries 执行企业隔离、历史平滑归入公司公共及三层空间筛选。"""
    if not isinstance(data, dict):
        return False
    root = data.get("library") if isinstance(data.get("library"), dict) else data
    libraries = root.get("libraries") if isinstance(root, dict) else None
    if not isinstance(libraries, list):
        return False

    actor = ws_scope.resolve_actor_context(principal)
    if not actor.schema_v5_ready:
        return False

    ws_scope.ensure_legacy_prompts_scoped(root)
    scope_filter = ws_scope.parse_scope_query(actor, query_params)
    include_public = str((query_params or {}).get("include_public") or "").strip().lower() in {"1", "true", "yes"}
    users, user_dept, dept_names = ws_scope.load_directory_maps()
    prompt_scopes = ws_scope.list_prompt_scopes(user_dept=user_dept)

    filtered_libraries: list[dict[str, Any]] = []
    for lib in libraries:
        if not isinstance(lib, dict):
            continue
        lib_id = str(lib.get("id") or "")
        lib_meta = prompt_scopes.get(("library", lib_id), ws_scope.ScopeMeta(scope="company"))
        if include_public or not scope_filter.explicit:
            # 未显式传 scope（如画布提示词弹窗）：展示 我的 + 部门公共 + 公司公共
            if lib_meta.scope == "personal":
                if lib_meta.owner_user_id != actor.user_id and not (not include_public and actor.is_system_admin):
                    continue
            elif not ws_scope.can_read(actor, lib_meta):
                continue
        else:
            if not ws_scope.matches_scope_filter(actor, lib_meta, scope_filter, users=users, user_dept=user_dept):
                continue

        filtered_cats: list[dict[str, Any]] = []
        for cat in lib.get("categories") or []:
            if not isinstance(cat, dict):
                continue
            cat_id = str(cat.get("id") or "")
            cat_meta = prompt_scopes.get(("category", cat_id), lib_meta)
            filtered_items: list[dict[str, Any]] = []
            for item in cat.get("items") or []:
                if not isinstance(item, dict):
                    continue
                item_id = str(item.get("id") or "")
                item_meta = prompt_scopes.get(("item", item_id), cat_meta)
                if not ws_scope.can_read(actor, item_meta):
                    continue
                next_item = dict(item)
                next_item.update(ws_scope.build_enterprise_metadata(actor, item_meta, users=users, user_dept=user_dept, dept_names=dept_names))
                filtered_items.append(next_item)
            next_cat = dict(cat)
            next_cat["items"] = filtered_items
            next_cat.update(ws_scope.build_enterprise_metadata(actor, cat_meta, users=users, user_dept=user_dept, dept_names=dept_names))
            filtered_cats.append(next_cat)

        next_lib = dict(lib)
        next_lib["categories"] = filtered_cats
        next_lib.update(ws_scope.build_enterprise_metadata(actor, lib_meta, users=users, user_dept=user_dept, dept_names=dept_names))
        filtered_libraries.append(next_lib)

    active_id = str(root.get("active_library_id") or "")
    if not any(str(lib.get("id") or "") == active_id for lib in filtered_libraries):
        active_id = str(filtered_libraries[0].get("id") or "") if filtered_libraries else ""
    root["libraries"] = filtered_libraries
    root["active_library_id"] = active_id
    if scope_filter.explicit:
        data["enterprise_scope"] = scope_filter.scope
        data["enterprise_view_mode"] = scope_filter.view_mode
        data["enterprise_department_id"] = scope_filter.department_id
    return True


def _local_item_meta(
    item: Mapping[str, Any],
    resource_owners: Mapping[str, str],
    user_dept: Mapping[str, str],
) -> ws_scope.ScopeMeta:
    url = str(item.get("url") or "").strip()
    rel = str(item.get("file") or item.get("path") or "").strip()
    if not rel and url.startswith("/assets/uploads/"):
        rel = url[len("/assets/uploads/"):]
    folder_meta = ws_scope.infer_local_path_scope(rel, user_dept=user_dept)
    owner = resource_owners.get(url, "")
    if folder_meta.scope in {"department", "company"}:
        return ws_scope.ScopeMeta(
            scope=folder_meta.scope,
            department_id=folder_meta.department_id,
            owner_user_id="",
            contributor_user_id=owner or folder_meta.contributor_user_id,
        )
    effective_owner = owner or folder_meta.owner_user_id
    return ws_scope.ScopeMeta(
        scope="personal",
        owner_user_id=effective_owner,
        contributor_user_id=effective_owner,
        owner_department_id=str(user_dept.get(effective_owner) or "") if effective_owner else "",
    )


def filter_local_assets_with_scope(
    principal: Mapping[str, Any],
    data: dict[str, Any],
    query_params: Mapping[str, Any] | None,
) -> Optional[bool]:
    """按三层空间过滤本地素材列表与目录树，并注入标准企业元信息。"""
    if not isinstance(data, dict):
        return None
    actor = ws_scope.resolve_actor_context(principal)
    scope_filter = ws_scope.parse_scope_query(actor, query_params)
    include_public = str((query_params or {}).get("include_public") or "").strip().lower() in {"1", "true", "yes"}
    if not scope_filter.explicit and not include_public and not actor.schema_v5_ready:
        return None

    users, user_dept, dept_names = ws_scope.load_directory_maps()
    conn = edb.get_db()
    try:
        resource_owners = {
            str(r["resource_url"]): str(r["user_id"])
            for r in conn.execute("SELECT resource_url, user_id FROM user_resource_map")
            if r["resource_url"] and r["user_id"]
        }
    finally:
        conn.close()

    def _matches(meta: ws_scope.ScopeMeta) -> bool:
        if include_public:
            if meta.scope in {"department", "company"}:
                return ws_scope.can_read(actor, meta)
            return meta.scope == "personal" and meta.owner_user_id == actor.user_id
        if not scope_filter.explicit:
            if actor.is_system_admin:
                return True
            if meta.scope in {"department", "company"}:
                return ws_scope.can_read(actor, meta)
            return meta.scope == "personal" and meta.owner_user_id == actor.user_id
        return ws_scope.matches_scope_filter(actor, meta, scope_filter, users=users, user_dept=user_dept)

    for key in ("items", "files", "assets", "results", "data"):
        rows = data.get(key)
        if not isinstance(rows, list):
            continue
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            meta = _local_item_meta(row, resource_owners, user_dept)
            if not _matches(meta):
                continue
            enriched = dict(row)
            enriched.update(ws_scope.build_enterprise_metadata(actor, meta, users=users, user_dept=user_dept, dept_names=dept_names))
            out.append(enriched)
        data[key] = out

    def _filter_tree(node: Mapping[str, Any], is_root: bool) -> Optional[dict[str, Any]]:
        rel_path = ws_scope.normalize_local_folder_path(str(node.get("path") or ""))
        folder_meta = ws_scope.infer_local_path_scope(rel_path, user_dept=user_dept) if rel_path else ws_scope.ScopeMeta(scope="personal")
        filtered_items = []
        for item in node.get("items") or []:
            if not isinstance(item, dict):
                continue
            meta = _local_item_meta(item, resource_owners, user_dept)
            if not _matches(meta):
                continue
            enriched = dict(item)
            enriched.update(ws_scope.build_enterprise_metadata(actor, meta, users=users, user_dept=user_dept, dept_names=dept_names))
            filtered_items.append(enriched)

        filtered_children = []
        total = len(filtered_items)
        for child in node.get("children") or []:
            if not isinstance(child, Mapping):
                continue
            next_child = _filter_tree(child, False)
            if next_child is not None:
                filtered_children.append(next_child)
                total += int(next_child.get("count") or 0)

        folder_explicitly_matched = bool(rel_path) and _matches(folder_meta)
        if is_root or total > 0 or folder_explicitly_matched:
            next_node = dict(node)
            next_node["items"] = filtered_items
            next_node["children"] = filtered_children
            next_node["count"] = total
            if rel_path:
                next_node.update(ws_scope.build_enterprise_metadata(actor, folder_meta, users=users, user_dept=user_dept, dept_names=dept_names))
            return next_node
        return None

    if isinstance(data.get("tree"), Mapping):
        filtered_tree = _filter_tree(data["tree"], True)
        if filtered_tree is not None:
            data["tree"] = filtered_tree

    if scope_filter.explicit:
        data["enterprise_scope"] = scope_filter.scope
        data["enterprise_view_mode"] = scope_filter.view_mode
        data["enterprise_department_id"] = scope_filter.department_id
    return True


def prompt_library_denial(
    principal: Mapping[str, Any],
    path: str,
    method: str,
    body: Any,
    query_params: Mapping[str, Any] | None,
) -> Optional[tuple[int, str]]:
    """校验 /api/prompt-libraries* 写操作的三层空间权限。返回 (status, message) 或 None。"""
    norm_method = method.upper()
    if norm_method == "GET":
        return None
    actor = ws_scope.resolve_actor_context(principal)
    if not actor.schema_v5_ready:
        return None

    # 1. 新建提示词库：POST /api/prompt-libraries
    if path == "api/prompt-libraries" and norm_method == "POST":
        scope, dept_id = _scope_from_request(body, query_params)
        try:
            ws_scope.resolve_target_scope(actor, scope, dept_id, action="manage_structure")
        except ws_scope.WorkspaceScopeError as exc:
            return exc.status_code, exc.message
        return None

    # 2. 修改/删除提示词库：PATCH/DELETE /api/prompt-libraries/{library_id}
    if path.startswith("api/prompt-libraries/") and path.count("/") == 2 and norm_method in {"PATCH", "DELETE"}:
        lib_id = path.split("/")[2]
        if lib_id not in {"categories", "items"}:
            meta = ws_scope.get_prompt_scope("library", lib_id) or ws_scope.ScopeMeta(scope="company")
            if not ws_scope.can_write(actor, meta, action="manage_structure"):
                return 403, "无权限修改或删除该提示词库"
            return None

    # 3. 提示词分组管理：POST /api/prompt-libraries/categories 或 PATCH/DELETE .../categories/{id}
    if path == "api/prompt-libraries/categories" and norm_method == "POST":
        lib_id = str((body or {}).get("library_id") or "") if isinstance(body, Mapping) else ""
        meta = ws_scope.get_prompt_scope("library", lib_id) or ws_scope.ScopeMeta(scope="company")
        if not ws_scope.can_write(actor, meta, action="manage_structure"):
            return 403, "无权限在此提示词库中新建分组"
        return None
    if path.startswith("api/prompt-libraries/categories/") and norm_method in {"PATCH", "DELETE"}:
        cat_id = path.split("/")[3]
        meta = ws_scope.get_prompt_scope("category", cat_id) or ws_scope.ScopeMeta(scope="company")
        if not ws_scope.can_write(actor, meta, action="manage_structure"):
            return 403, "无权限修改或删除该提示词分组"
        return None

    # 4. 提示词条目增删改：
    if path == "api/prompt-libraries/items" and norm_method == "POST":
        lib_id = str((body or {}).get("library_id") or "") if isinstance(body, Mapping) else ""
        cat_id = str((body or {}).get("category_id") or "") if isinstance(body, Mapping) else ""
        meta = (
            ws_scope.get_prompt_scope("category", cat_id)
            or ws_scope.get_prompt_scope("library", lib_id)
            or ws_scope.ScopeMeta(scope="company")
        )
        if not ws_scope.can_write(actor, meta, action="append_archive"):
            return 403, "无权限向该提示词库归档或新增提示词"
        return None

    if path == "api/prompt-libraries/items/delete" and norm_method == "POST":
        ids = (body or {}).get("ids") if isinstance(body, Mapping) else []
        for item_id in ids or []:
            meta = ws_scope.get_prompt_scope("item", str(item_id)) or ws_scope.ScopeMeta(scope="company")
            if not ws_scope.can_write(actor, meta, action="delete"):
                return 403, "包含无权限删除的提示词条目"
        return None

    if path.startswith("api/prompt-libraries/items/") and norm_method in {"PATCH", "DELETE"}:
        item_id = path.split("/")[3]
        action = "delete" if norm_method == "DELETE" else "edit"
        meta = ws_scope.get_prompt_scope("item", item_id) or ws_scope.ScopeMeta(scope="company")
        if not ws_scope.can_write(actor, meta, action=action):
            return 403, "无权限编辑或删除该提示词条目"
        return None

    return None


def record_prompt_library_write(
    principal: Mapping[str, Any],
    path: str,
    method: str,
    body: Any,
    query_params: Mapping[str, Any] | None,
    response_data: Any,
) -> tuple[str, str]:
    """在提示词库写操作成功后同步写入 workspace_prompt_scopes，返回受影响的 (scope, department_id)。"""
    actor = ws_scope.resolve_actor_context(principal)
    if not actor.schema_v5_ready:
        return "personal", ""
    norm_method = method.upper()
    resp = response_data if isinstance(response_data, Mapping) else {}

    if path == "api/prompt-libraries" and norm_method == "POST":
        scope, dept_id = _scope_from_request(body, query_params)
        if scope == "department" and not dept_id:
            dept_id = actor.department_id
        lib = resp.get("prompt_library") or resp.get("item") or {}
        if isinstance(lib, Mapping) and lib.get("id"):
            lib_id = str(lib["id"])
            ws_scope.set_prompt_scope(
                "library",
                lib_id,
                scope=scope,
                department_id=dept_id,
                owner_user_id=actor.user_id if scope == "personal" else "",
                contributor_user_id=actor.user_id,
            )
            for cat in lib.get("categories") or []:
                if isinstance(cat, Mapping) and cat.get("id"):
                    ws_scope.set_prompt_scope(
                        "category",
                        str(cat["id"]),
                        scope=scope,
                        department_id=dept_id,
                        owner_user_id=actor.user_id if scope == "personal" else "",
                        contributor_user_id=actor.user_id,
                        parent_library_id=lib_id,
                    )
        return scope, dept_id

    if path == "api/prompt-libraries/categories" and norm_method == "POST":
        lib_id = str((body or {}).get("library_id") or "") if isinstance(body, Mapping) else ""
        lib_meta = ws_scope.get_prompt_scope("library", lib_id) or ws_scope.ScopeMeta(scope="personal", owner_user_id=actor.user_id)
        cat = resp.get("category") or {}
        if isinstance(cat, Mapping) and cat.get("id"):
            ws_scope.set_prompt_scope(
                "category",
                str(cat["id"]),
                scope=lib_meta.scope,
                department_id=lib_meta.department_id,
                owner_user_id=lib_meta.owner_user_id,
                contributor_user_id=actor.user_id,
                parent_library_id=lib_id,
            )
        return lib_meta.scope, lib_meta.department_id

    if path == "api/prompt-libraries/items" and norm_method == "POST":
        lib_id = str((body or {}).get("library_id") or "") if isinstance(body, Mapping) else ""
        cat_id = str((body or {}).get("category_id") or "") if isinstance(body, Mapping) else ""
        parent_meta = (
            ws_scope.get_prompt_scope("category", cat_id)
            or ws_scope.get_prompt_scope("library", lib_id)
            or ws_scope.ScopeMeta(scope="personal", owner_user_id=actor.user_id)
        )
        item = resp.get("item") or {}
        if isinstance(item, Mapping) and item.get("id"):
            ws_scope.set_prompt_scope(
                "item",
                str(item["id"]),
                scope=parent_meta.scope,
                department_id=parent_meta.department_id,
                owner_user_id=parent_meta.owner_user_id,
                contributor_user_id=actor.user_id,
                parent_library_id=lib_id,
                parent_category_id=cat_id,
            )
        return parent_meta.scope, parent_meta.department_id

    if norm_method == "DELETE" and path.startswith("api/prompt-libraries/"):
        parts = path.split("/")
        if len(parts) == 3:
            ws_scope.delete_prompt_scope("library", parts[2])
        elif len(parts) == 4 and parts[2] == "categories":
            ws_scope.delete_prompt_scope("category", parts[3])
        elif len(parts) == 4 and parts[2] == "items":
            ws_scope.delete_prompt_scope("item", parts[3])
    elif path == "api/prompt-libraries/items/delete" and norm_method == "POST":
        for item_id in (body or {}).get("ids") or []:
            ws_scope.delete_prompt_scope("item", str(item_id))

    return "personal", ""


def local_folder_denial(
    principal: Mapping[str, Any],
    path: str,
    method: str,
    body: Any,
    query_params: Mapping[str, Any] | None,
) -> Optional[tuple[int, str]]:
    """校验 /api/local-assets/folders 的新建与重命名权限。"""
    if path != "api/local-assets/folders" or method.upper() not in {"POST", "PATCH"}:
        return None
    actor = ws_scope.resolve_actor_context(principal)
    if not actor.schema_v5_ready:
        return None
    if not isinstance(body, Mapping):
        return 400, "文件夹请求参数无效"
    if method.upper() == "POST":
        parent = ws_scope.normalize_local_folder_path(str(body.get("parent") or body.get("folder") or ""))
        scope_param, dept_param = _scope_from_request(body, query_params)
        if parent:
            parent_meta = ws_scope.infer_local_path_scope(parent)
            if not ws_scope.can_write(actor, parent_meta, action="manage_structure"):
                return 403, "无权限在该空间目录下新建文件夹"
        else:
            try:
                ws_scope.resolve_target_scope(actor, scope_param, dept_param, action="manage_structure")
            except ws_scope.WorkspaceScopeError as exc:
                return exc.status_code, exc.message
    else:
        target = ws_scope.normalize_local_folder_path(str(body.get("path") or body.get("folder") or ""))
        if not target:
            return 400, "缺少目标文件夹路径"
        target_meta = ws_scope.infer_local_path_scope(target)
        if not ws_scope.can_write(actor, target_meta, action="manage_structure"):
            return 403, "无权限重命名该文件夹"
    return None
