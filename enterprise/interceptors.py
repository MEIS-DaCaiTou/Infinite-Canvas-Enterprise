"""
企业层拦截器 - 请求前置检查 & 响应后置过滤
核心逻辑：实现用户数据隔离，不修改任何上游文件

数据隔离策略：
  - 画布（canvases）：通过 user_canvas_map 表记录归属关系
  - 对话（conversations）：通过 user_conversation_map 表记录归属关系
  - 本地资源（/assets、/output、/api/view、/api/download-output）：
    优先使用 user_resource_map，必要时回溯画布/对话引用
  - 管理员可查看所有数据（is_admin=True 时跳过过滤）
  - 普通用户对无归属/未知归属默认拒绝
"""
import json
import os
import ipaddress
import hashlib
import socket
import re
import subprocess
import copy
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from fastapi.responses import JSONResponse
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from enterprise import db as edb
from enterprise import ws as enterprise_ws
from enterprise import history_records
from enterprise import collection_query
from enterprise import local_uploads
from enterprise.history_query_index import HistoryQueryCache, HistoryQueryIndex
from enterprise.resource_index import ResourceReferenceIndex
from enterprise.policies import workspace_scope as ws_scope
from enterprise.policies import scope_filters
from enterprise.config import (
    ENTERPRISE_HIDE_UPSTREAM_AUTHOR,
    ENTERPRISE_HISTORY_QUERY_INDEX_ENABLED,
    ENTERPRISE_REPO_URL,
    ENTERPRISE_UPDATE_ENABLED,
    GATEWAY_PORT,
    PATH_ROOTS,
    ROOT_DIR,
    UPSTREAM_PORT,
)


# ── 不需要过滤的静态资源后缀 ──────────────────────────────
_STATIC_EXTS = {
    ".js", ".css", ".ico", ".png", ".jpg", ".jpeg",
    ".gif", ".svg", ".woff", ".woff2", ".ttf", ".eot", ".map",
    ".webp", ".mp4", ".webm",
}

# ── 需要先鉴权再透传（不缓冲）的路径前缀 ──────────────────
_STREAM_PREFIXES = (
    "api/view",
    "api/download-output",
    "api/media-preview",
    "output/",
    "assets/",
)

_PUBLIC_ASSET_PREFIXES = (
    "/assets/images/",
)

_PROTECTED_LOCAL_RESOURCE_PREFIXES = (
    "/assets/input/",
    "/assets/output/",
    "/assets/uploads/",
    "/assets/library/",
    "/output/",
)

_CANVAS_DATA_DIR = PATH_ROOTS.DATA_ROOT / "canvases"
_CONVERSATION_DATA_DIR = PATH_ROOTS.DATA_ROOT / "conversations"
_HISTORY_FILE = PATH_ROOTS.DATA_ROOT / "history.json"
_ASSET_LIBRARY_FILE = PATH_ROOTS.DATA_ROOT / "asset_library.json"
_RESOURCE_REFERENCES = ResourceReferenceIndex()
_COLLECTION_QUERIES = collection_query.QuerySnapshots()
_HISTORY_QUERIES = None
DEFAULT_PROJECT_ID = "default"


def start_collection_queries():
    global _HISTORY_QUERIES
    if ENTERPRISE_HISTORY_QUERY_INDEX_ENABLED and _HISTORY_QUERIES is None:
        _HISTORY_QUERIES = HistoryQueryCache(
            HistoryQueryIndex(_HISTORY_FILE, PATH_ROOTS.CACHE_ROOT / 'queries' / 'history-v2.sqlite3'),
            history_id_for_record, min_source_bytes=_COLLECTION_QUERIES.max_cached_bytes,
        )


def stop_collection_queries():
    global _HISTORY_QUERIES
    cache, _HISTORY_QUERIES = _HISTORY_QUERIES, None
    if cache is not None:
        cache.close()

_HISTORY_GENERATION_PATHS = {
    "api/online-image",
    "api/image-task-query",
    "api/angle/generate",
    "api/angle/poll_status",
    "generate",
    "api/ms/generate",
    "api/generate",
}

_INPUT_REUSE_PATHS = {
    "api/online-image",
    "api/chat",
    "api/chat/stream",
    "api/generate",
    "api/canvas-image-tasks",
    "api/canvas-llm-tasks",
    "api/canvas-video-tasks",
    "api/canvas-comfy-tasks",
    "api/runninghub/upload-asset",
    "api/runninghub/submit",
    "api/runninghub/workflow-submit",
}

_INPUT_REUSE_PREFIXES = (
    "api/canvas-image-tasks/",
    "api/canvas-llm-tasks/",
    "api/canvas-video-tasks/",
    "api/canvas-comfy-tasks/",
)

TASK_TYPE_RUNNINGHUB = "runninghub"
TASK_TYPE_PROVIDER_IMAGE = "provider_image"
TASK_TYPE_ANGLE = "angle"
TASK_TYPE_MODELSCOPE = "modelscope"
TASK_TYPE_CANVAS_IMAGE = "canvas_image"
TASK_TYPE_CANVAS_COMFY = "canvas_comfy"
TASK_TYPE_CANVAS_VIDEO = "canvas_video"
TASK_TYPE_CANVAS_LLM = "canvas_llm"
TASK_TYPE_COMFY_GENERATE = "comfy_generate"

_IMAGE_TASK_QUERY_TYPES = (
    TASK_TYPE_PROVIDER_IMAGE,
    TASK_TYPE_CANVAS_IMAGE,
    TASK_TYPE_ANGLE,
    TASK_TYPE_MODELSCOPE,
    TASK_TYPE_CANVAS_VIDEO,
)

_TASK_ID_KEYS = {
    "task_id",
    "taskId",
    "request_id",
    "requestId",
    "prompt_id",
    "promptId",
    "submit_id",
    "submitId",
}

_LOCAL_ASSET_MANAGE_PATHS = {
    "api/local-assets/delete",
    "api/local-assets/move",
    "api/local-assets/items",
    "api/local-assets/caption",
    "api/local-assets/classify",
}

_LOCAL_ASSET_RESPONSE_PATHS = {
    "api/local-assets/upload",
    "api/local-assets/import-urls",
    "api/local-assets/items",
    "api/local-assets/move",
}

_ASSET_LIBRARY_ITEM_ACTIONS = {"delete", "move", "classify", "crop"}
_ASSET_LIBRARY_NEW_ITEM_PATHS = {
    "api/asset-library/items",
    "api/asset-library/items/batch",
    "api/asset-library/items/crop",
    "api/asset-library/workflows/upload",
    "api/shared-folders/import",
    "api/canvas-workflows/export-to-library",
}
_ASSET_LIBRARY_SYSTEM_LIBRARY_IDS = {"default"}
_ASSET_LIBRARY_SYSTEM_CATEGORY_IDS = {"characters", "scenes", "workflows"}

_COMFY_INPUT_RESPONSE_PATHS = {
    "api/upload",
    "api/comfyui/upload-base64",
}

_FEATURE_GATE_EXEMPT_UPLOAD_PATHS = {
    "api/ai/upload",
    "api/ai/upload-base64",
    "api/ai/import-local-image",
    "api/upload",
    "api/comfyui/upload-base64",
    "api/local-assets/upload",
}

_RUNTIME_MEDIA_KEY_PARTS = (
    "image",
    "images",
    "image_url",
    "image_urls",
    "reference_image",
    "reference_images",
    "video",
    "videos",
    "audio",
    "audios",
    "mask",
    "filename",
    "file",
    "url",
)

_RUNTIME_MEDIA_EXT_RE = re.compile(
    r"\.(png|jpe?g|webp|gif|bmp|tiff?|mp4|webm|mov|m4v|avi|mkv|mp3|wav|m4a|aac|ogg|flac)(?:\?|$)",
    re.I,
)

MANAGED_MODELSCOPE_TOKEN = "__enterprise_managed_modelscope_token__"

FEATURE_API_SETTINGS = "api_settings_access"
FEATURE_WORKFLOW_SETTINGS = "workflow_settings_access"
FEATURE_RUNNINGHUB_GENERATION = "runninghub_generation"
FEATURE_VIDEO_GENERATION = "video_generation"
FEATURE_IMAGE_TOOLS_GENERATION = "image_tools_generation"
FEATURE_ASSET_LIBRARY_MANAGE = "asset_library_manage"
FEATURE_HISTORY_BATCH_DELETE = "history_batch_delete"
FEATURE_LOCAL_ASSET_MANAGE = "local_asset_manage"
FEATURE_SYSTEM_UPDATE = "system_update"

_SENSITIVE_SETTINGS_KEY_PARTS = (
    "api_key",
    "apikey",
    "access_key",
    "secret",
    "credential",
    "wallet_key",
    "password",
    "cookie",
)

_SENSITIVE_SETTINGS_EXACT_KEYS = {
    "token",
    "api_token",
    "access_token",
    "refresh_token",
    "auth_token",
    "bearer_token",
    "ms_token",
    "modelscope_token",
    "base_url",
    "baseurl",
    "api_base",
    "api_base_url",
    "endpoint_url",
    "key_preview",
    "key_env",
    "wallet_key_preview",
    "wallet_key_env",
    "volcengine_access_key_preview",
    "volcengine_access_key_env",
    "volcengine_secret_key_preview",
    "volcengine_secret_key_env",
    "has_key",
    "has_api_key",
    "has_ms_key",
    "has_wallet_key",
    "has_volcengine_access_key",
    "has_volcengine_secret_key",
    "raw",
}


def is_static_asset(path: str) -> bool:
    suffix = PurePosixPath(path).suffix.lower()
    return suffix in _STATIC_EXTS


def is_public_asset_path(path: str) -> bool:
    from enterprise.media.paths import has_unsafe_media_path_segment, is_forbidden_blob_url

    normalized = "/" + path.lstrip("/")
    if is_forbidden_blob_url(normalized) or has_unsafe_media_path_segment(normalized, check_query=False):
        return False
    return any(normalized.startswith(prefix) for prefix in _PUBLIC_ASSET_PREFIXES)


def is_stream_path(path: str) -> bool:
    if path == "api/canvas-workflows/export":
        return True
    return not is_public_asset_path(path) and any(path.startswith(p) for p in _STREAM_PREFIXES)


# ── 权限判断基础函数 ──────────────────────────────────────

def _is_admin(user: dict) -> bool:
    return bool(user.get("is_admin"))


def _user_id(user: dict) -> str:
    return str(user.get("user_id") or "")


def _deny_not_found(message: str = "资源不存在或无权限访问") -> JSONResponse:
    return JSONResponse(
        {"error": message, "code": 404},
        status_code=404,
    )


def _deny_forbidden(message: str = "无权限访问") -> JSONResponse:
    return JSONResponse(
        {"error": message, "code": 403},
        status_code=403,
    )


def can_access_canvas(user: dict, canvas_id: str) -> bool:
    """管理员可访问全部；Schema v5 启用后按三层空间与部门管理员策略判定读权限。"""
    if _is_admin(user):
        return True
    owner = edb.get_canvas_owner(canvas_id)
    if owner and owner == _user_id(user):
        return True
    if ws_scope.is_v5_ready():
        actor = ws_scope.resolve_actor_context(user)
        meta = ws_scope.get_canvas_scope(canvas_id)
        return ws_scope.can_read(actor, meta)
    return False


def can_access_conversation(user: dict, conversation_id: str) -> bool:
    """管理员可访问全部；普通用户只允许访问归属自己的对话。"""
    if _is_admin(user):
        return True
    owner = edb.get_conversation_owner(conversation_id)
    return bool(owner and owner == _user_id(user))


def can_access_project(user: dict, project_id: str) -> bool:
    """普通用户可访问自己的项目、默认项目视图，以及 Schema v5 授权的部门/公司公共项目。"""
    project_id = str(project_id or "").strip()
    if not project_id:
        return False
    if _is_admin(user) or project_id == DEFAULT_PROJECT_ID or project_id.startswith(("__dept_default__", "__company_default__")):
        return True
    if edb.get_project_owner(project_id) == _user_id(user):
        return True
    if ws_scope.is_v5_ready():
        actor = ws_scope.resolve_actor_context(user)
        meta = ws_scope.get_project_scope(project_id)
        return ws_scope.can_read(actor, meta)
    return False


def _query_get(query_params: Optional[Mapping[str, Any]], key: str) -> str:
    if not query_params:
        return ""
    value = query_params.get(key)
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return str(value)


def _json_from_body(body: bytes | None) -> Any:
    if not body:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except Exception:
        return None


def rewrite_managed_modelscope_token_body(path: str, body: bytes | None) -> bytes | None:
    """Let legacy pages keep working without exposing the real ModelScope token."""
    if path not in {"generate", "api/angle/generate", "api/ms/generate"}:
        return body
    payload = _json_from_body(body)
    if not isinstance(payload, dict):
        return body
    if str(payload.get("api_key") or "") != MANAGED_MODELSCOPE_TOKEN:
        return body
    payload["api_key"] = ""
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _normalized_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(key or "").strip().lower()).strip("_")


def _is_sensitive_settings_key(key: Any) -> bool:
    normalized = _normalized_key(key)
    if not normalized:
        return False
    if normalized in _SENSITIVE_SETTINGS_EXACT_KEYS:
        return True
    return any(part in normalized for part in _SENSITIVE_SETTINGS_KEY_PARTS)


def _sanitize_settings_data(value: Any) -> tuple[Any, bool]:
    if isinstance(value, dict):
        changed = False
        sanitized: dict = {}
        for key, item in value.items():
            normalized = _normalized_key(key)
            if normalized == "comfy_instances" and isinstance(item, list):
                sanitized[key] = ["configured" for entry in item if str(entry or "").strip()]
                changed = True
                continue
            if _is_sensitive_settings_key(key):
                changed = True
                continue
            child, child_changed = _sanitize_settings_data(item)
            sanitized[key] = child
            changed = changed or child_changed
        return sanitized, changed
    if isinstance(value, list):
        changed = False
        sanitized_list = []
        for item in value:
            child, child_changed = _sanitize_settings_data(item)
            sanitized_list.append(child)
            changed = changed or child_changed
        return sanitized_list, changed
    return value, False


def _is_runninghub_workflow_detail_get(path: str, method: str) -> bool:
    return (
        method.upper() == "GET"
        and path.startswith("api/runninghub/workflows/")
        and path != "api/runninghub/workflows/fetch"
    )


def _is_workflow_detail_get(path: str, method: str) -> bool:
    return method.upper() == "GET" and path.startswith("api/workflows/")


def _settings_response_should_be_sanitized(user: dict, path: str, method: str) -> bool:
    if _is_admin(user):
        return False
    if path in {"api/config", "api/models"} and method.upper() == "GET":
        return True
    if path == "api/workflows" and method.upper() == "GET":
        return True
    if _is_workflow_detail_get(path, method):
        return True
    if _is_runninghub_workflow_detail_get(path, method):
        return True
    return False


def sanitize_settings_response(user: dict, path: str, method: str, data: Any) -> tuple[Any, bool]:
    if not _settings_response_should_be_sanitized(user, path, method):
        return data, False
    return _sanitize_settings_data(data)


def _settings_denial_for_normal_user(path: str, method: str) -> bool:
    method = method.upper()
    if path == "api/call-sources/adopt" or path == "api/providers" or path.startswith("api/providers/"):
        return True
    if path in {
        "api/codex/status",
        "api/codex/help",
        "api/gemini-cli/status",
        "api/gemini-cli/help",
    }:
        return True
    if path == "api/comfyui/instances":
        return True
    if path in {
        "api/runninghub/app-info",
        "api/runninghub/workflow-info",
        "api/runninghub/workflows",
        "api/runninghub/workflows/fetch",
    }:
        return True
    if path.startswith("api/runninghub/workflows/") and method in {"POST", "PUT", "PATCH", "DELETE"}:
        return True
    if path == "api/workflows":
        return method != "GET"
    if path.startswith("api/workflows/"):
        return method in {"POST", "PUT", "PATCH", "DELETE"}
    if path.startswith("api/jimeng/") and path != "api/jimeng/query-media":
        return True
    return False


def _settings_feature_key(path: str, method: str) -> str:
    if path == "api/call-sources/adopt" or path == "api/providers" or path.startswith("api/providers/"):
        return FEATURE_API_SETTINGS
    if path.startswith("api/codex/") or path.startswith("api/gemini-cli/"):
        return FEATURE_API_SETTINGS
    if path == "api/comfyui/instances":
        return FEATURE_WORKFLOW_SETTINGS
    if path.startswith("api/workflows/") or path == "api/workflows":
        return FEATURE_WORKFLOW_SETTINGS
    if path.startswith("api/runninghub/workflows") or path in {
        "api/runninghub/app-info",
        "api/runninghub/workflow-info",
    }:
        return FEATURE_WORKFLOW_SETTINGS
    if path.startswith("api/jimeng/") and path != "api/jimeng/query-media":
        return FEATURE_WORKFLOW_SETTINGS
    return FEATURE_API_SETTINGS


def _feature_denial(user: dict, feature_key: str) -> Optional[JSONResponse]:
    if edb.can_use_feature(user, feature_key):
        return None
    return _deny_forbidden("该功能已被管理员关闭")


def _is_image_tools_submit(path: str, method: str) -> bool:
    if method.upper() != "POST":
        return False
    return path in {
        "api/online-image",
        "api/angle/generate",
        "api/ms/generate",
        "api/generate",
        "generate",
        "api/character-voice-tasks",
    }


def _is_runninghub_submit(path: str, method: str) -> bool:
    return method.upper() == "POST" and path in {
        "api/runninghub/submit",
        "api/runninghub/workflow-submit",
    }


def _is_video_submit(path: str, method: str) -> bool:
    return method.upper() == "POST" and path in {"api/canvas-video", "api/canvas-video-tasks"}


def _is_local_asset_manage_request(path: str, method: str) -> bool:
    method = method.upper()
    if method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return False
    if path in _LOCAL_ASSET_MANAGE_PATHS:
        return True
    return path == "api/local-assets/import-urls"


def _request_feature_key(path: str, method: str) -> str:
    if path in _FEATURE_GATE_EXEMPT_UPLOAD_PATHS:
        return ""
    if _is_runninghub_submit(path, method):
        return FEATURE_RUNNINGHUB_GENERATION
    if _is_video_submit(path, method):
        return FEATURE_VIDEO_GENERATION
    if _is_image_tools_submit(path, method):
        return FEATURE_IMAGE_TOOLS_GENERATION
    if enterprise_ws.is_asset_library_write(path, method):
        return FEATURE_ASSET_LIBRARY_MANAGE
    if path == "api/history/delete" and method.upper() == "POST":
        return FEATURE_HISTORY_BATCH_DELETE
    if _is_local_asset_manage_request(path, method):
        return FEATURE_LOCAL_ASSET_MANAGE
    return ""


def _settings_audit_action(path: str, method: str) -> str:
    method = method.upper()
    if path == "api/providers" and method in {"POST", "PUT", "PATCH", "DELETE"}:
        return "settings_provider_saved"
    if path == "api/providers/test-connection" and method == "POST":
        return "settings_provider_tested"
    if path == "api/providers/probe-async" and method == "POST":
        return "settings_provider_probed"
    if path == "api/providers/fetch-models" and method == "POST":
        return "settings_provider_models_fetched"
    if path.startswith("api/providers/") and path.endswith("/fetch-models") and method == "GET":
        return "settings_provider_models_fetched"
    if path.startswith("api/providers/") and method in {"POST", "PUT", "PATCH", "DELETE"}:
        return "settings_provider_modified"
    if path in {"api/codex/status", "api/gemini-cli/status"} and method == "GET":
        return "settings_cli_status_checked"
    if path in {"api/codex/help", "api/gemini-cli/help"} and method == "POST":
        return "settings_cli_help_viewed"
    if path == "api/comfyui/instances" and method in {"POST", "PUT", "PATCH", "DELETE"}:
        return "settings_comfy_instances_saved"
    if path == "api/workflows" and method == "POST":
        return "settings_workflow_uploaded"
    if path.startswith("api/workflows/") and path.endswith("/config") and method in {"POST", "PUT", "PATCH"}:
        return "settings_workflow_config_saved"
    if path.startswith("api/workflows/") and method == "DELETE":
        return "settings_workflow_deleted"
    if path.startswith("api/workflows/") and method == "POST":
        return "settings_workflow_tested"
    if path == "api/runninghub/workflows/fetch" and method == "POST":
        return "settings_runninghub_workflow_fetched"
    if path.startswith("api/runninghub/workflows/") and method in {"POST", "PUT", "PATCH"}:
        return "settings_runninghub_workflow_saved"
    if path.startswith("api/runninghub/workflows/") and method == "DELETE":
        return "settings_runninghub_workflow_deleted"
    if path in {"api/runninghub/app-info", "api/runninghub/workflow-info"} and method == "GET":
        return "settings_runninghub_metadata_fetched"
    if path.startswith("api/jimeng/") and path != "api/jimeng/query-media":
        return "settings_jimeng_accessed"
    return ""


def _settings_payload_summary(body: bytes | None) -> dict:
    payload = _json_from_body(body)
    if isinstance(payload, list):
        provider_ids = [
            str(item.get("id") or "")[:80]
            for item in payload
            if isinstance(item, dict) and item.get("id")
        ]
        return {
            "payload_type": "list",
            "item_count": len(payload),
            "provider_ids": provider_ids[:20],
            "contains_sensitive_fields": any(_payload_contains_sensitive_key(item) for item in payload),
        }
    if isinstance(payload, dict):
        keys = sorted(str(key)[:80] for key in payload.keys())[:40]
        return {
            "payload_type": "dict",
            "keys": keys,
            "contains_sensitive_fields": _payload_contains_sensitive_key(payload),
        }
    if payload is None:
        return {"payload_type": "empty"}
    return {"payload_type": type(payload).__name__}


def _payload_contains_sensitive_key(value: Any) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            if _is_sensitive_settings_key(key) or _payload_contains_sensitive_key(item):
                return True
    elif isinstance(value, list):
        return any(_payload_contains_sensitive_key(item) for item in value)
    return False


def audit_settings_operation(user: dict, path: str, method: str, body: bytes | None = None) -> None:
    action = _settings_audit_action(path, method)
    if not action:
        return
    try:
        detail = {
            "path": path,
            "method": method.upper(),
            **_settings_payload_summary(body),
        }
        edb.log_action(_user_id(user), action, json.dumps(detail, ensure_ascii=False))
    except Exception as exc:
        print(f"[enterprise] audit settings operation failed: user={_user_id(user)} path={path} error={exc}")


def _clean_relative_path(value: str) -> str:
    parts = []
    for part in str(value or "").replace("\\", "/").split("/"):
        part = unquote(part).strip()
        if not part or part in {".", ".."}:
            continue
        parts.append(os.path.basename(part))
    return "/".join(parts)


def _local_upload_resource_url(value: Any) -> str:
    rel = _clean_relative_path(str(value or ""))
    return f"/assets/uploads/{rel}" if rel else ""


def _input_resource_url_from_name(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    resource_url = normalize_resource_url(text)
    if _is_protected_resource(resource_url):
        return resource_url
    if re.match(r"^[a-z][a-z0-9+.-]*:", text, re.I) or text.startswith("//"):
        return ""
    rel = _clean_relative_path(text)
    if not rel or not _RUNTIME_MEDIA_EXT_RE.search(rel):
        return ""
    return f"/assets/input/{rel}"


def _looks_like_runtime_media_key(key: Any) -> bool:
    normalized = _normalized_key(key)
    if not normalized:
        return False
    return any(part in normalized for part in _RUNTIME_MEDIA_KEY_PARTS)


def _path_uses_runtime_inputs(path: str) -> bool:
    return path in _INPUT_REUSE_PATHS or any(path.startswith(prefix) for prefix in _INPUT_REUSE_PREFIXES)


def _extract_runtime_input_resource_urls(value: Any, parent_key: str = "", found: Optional[set[str]] = None) -> set[str]:
    found = found if found is not None else set()
    if isinstance(value, dict):
        explicit_resource = _resource_from_comfy_file_fields(value)
        explicit_keys = set()
        if _is_protected_resource(explicit_resource):
            found.add(explicit_resource)
            explicit_keys = {"filename", "subfolder", "type", "file_type"}
        for key, child in value.items():
            if key in explicit_keys:
                continue
            if isinstance(child, str) and _looks_like_runtime_media_key(key):
                resource_url = _input_resource_url_from_name(child)
                if _is_protected_resource(resource_url):
                    found.add(resource_url)
            _extract_runtime_input_resource_urls(child, str(key), found)
    elif isinstance(value, list):
        for child in value:
            _extract_runtime_input_resource_urls(child, parent_key, found)
    elif isinstance(value, str) and _looks_like_runtime_media_key(parent_key):
        resource_url = _input_resource_url_from_name(value)
        if _is_protected_resource(resource_url):
            found.add(resource_url)
    return found


def _local_asset_resource_urls_from_body(path: str, body: bytes | None) -> set[str]:
    data = _json_from_body(body)
    if not isinstance(data, dict):
        return set()
    urls: set[str] = set()

    def add_name(value: Any) -> None:
        resource_url = _local_upload_resource_url(value)
        if resource_url:
            urls.add(resource_url)

    if path in {"api/local-assets/delete", "api/local-assets/move", "api/local-assets/classify"}:
        names = data.get("names")
        if isinstance(names, list):
            for name in names:
                add_name(name)
    elif path == "api/local-assets/items":
        add_name(data.get("path"))
    elif path == "api/local-assets/caption":
        names = data.get("names")
        if isinstance(names, list):
            for name in names:
                add_name(name)
        add_name(data.get("name"))
    return urls


def _can_manage_resource(user: dict, resource_url: str) -> bool:
    normalized = normalize_resource_url(resource_url)
    if not _is_protected_resource(normalized):
        return False
    if _is_admin(user):
        return True
    user_id = _user_id(user)
    if ws_scope.is_v5_ready() and normalized.startswith("/assets/uploads/"):
        rel = normalized[len("/assets/uploads/"):]
        folder_meta = ws_scope.infer_local_path_scope(rel)
        if folder_meta.scope in {"department", "company"}:
            actor = ws_scope.resolve_actor_context(user)
            owner = edb.get_resource_owner(normalized) or folder_meta.contributor_user_id
            effective = ws_scope.ScopeMeta(
                scope=folder_meta.scope,
                department_id=folder_meta.department_id,
                contributor_user_id=owner,
            )
            return ws_scope.can_write(actor, effective, action="edit")
    if edb.get_resource_owner(normalized) == user_id:
        return True
    if edb.get_asset_item_owner_by_resource(normalized) == user_id:
        return True
    return False


def _audit_local_asset_operation(user: dict, path: str, method: str, resources: set[str]) -> None:
    if not _is_admin(user) or path not in _LOCAL_ASSET_MANAGE_PATHS:
        return
    action_map = {
        "api/local-assets/delete": "local_asset_deleted",
        "api/local-assets/move": "local_asset_moved",
        "api/local-assets/items": "local_asset_renamed",
        "api/local-assets/caption": "local_asset_captioned",
        "api/local-assets/classify": "local_asset_classified",
    }
    action = action_map.get(path)
    if not action:
        return
    try:
        edb.log_action(
            _user_id(user),
            action,
            json.dumps({
                "path": path,
                "method": method.upper(),
                "resource_count": len(resources),
                "resources": sorted(resources)[:50],
            }, ensure_ascii=False),
        )
    except Exception as exc:
        print(f"[enterprise] audit local asset operation failed: user={_user_id(user)} path={path} error={exc}")


def _asset_library_data() -> dict:
    data = _load_json_file(_ASSET_LIBRARY_FILE)
    return data if isinstance(data, dict) else {}


def _asset_library_item_resource_url(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    for key in ("url", "src", "path", "output"):
        resource_url = normalize_resource_url(str(item.get(key) or ""))
        if _is_protected_resource(resource_url):
            return resource_url
    return ""


def _asset_library_item_id_from_path(path: str) -> str:
    parts = path.split("/")
    if len(parts) < 4 or parts[:3] != ["api", "asset-library", "items"]:
        return ""
    item_id = parts[3]
    if not item_id or item_id in _ASSET_LIBRARY_ITEM_ACTIONS or item_id == "batch":
        return ""
    return item_id


def _iter_asset_library_items(data: Any):
    if not isinstance(data, dict):
        return
    for library in data.get("libraries") or []:
        if not isinstance(library, dict):
            continue
        library_id = str(library.get("id") or "")
        for category in library.get("categories") or []:
            if not isinstance(category, dict):
                continue
            category_id = str(category.get("id") or "")
            for item in category.get("items") or []:
                if isinstance(item, dict):
                    yield library_id, category_id, item


def _iter_asset_library_categories(data: Any):
    if not isinstance(data, dict):
        return
    for library in data.get("libraries") or []:
        if not isinstance(library, dict):
            continue
        library_id = str(library.get("id") or "")
        for category in library.get("categories") or []:
            if isinstance(category, dict):
                yield library_id, category


def _find_asset_library_library(data: Any, library_id: str) -> Optional[dict]:
    library_id = str(library_id or "").strip()
    if not library_id or not isinstance(data, dict):
        return None
    for library in data.get("libraries") or []:
        if isinstance(library, dict) and str(library.get("id") or "") == library_id:
            return library
    return None


def _find_asset_library_category(data: Any, category_id: str, library_id: str = "") -> tuple[str, Optional[dict]]:
    category_id = str(category_id or "").strip()
    library_id = str(library_id or "").strip()
    if not category_id:
        return "", None
    for lib_id, category in _iter_asset_library_categories(data):
        if library_id and lib_id != library_id:
            continue
        if str(category.get("id") or "") == category_id:
            return lib_id, category
    return "", None


def _find_asset_library_item(data: Any, item_id: str, library_id: str = "") -> tuple[str, str, Optional[dict]]:
    item_id = str(item_id or "").strip()
    library_id = str(library_id or "").strip()
    if not item_id:
        return "", "", None
    for lib_id, category_id, item in _iter_asset_library_items(data):
        if library_id and lib_id != library_id:
            continue
        if str(item.get("id") or "") == item_id:
            return lib_id, category_id, item
    return "", "", None


def _asset_object_owner(kind, identifier, ownership=None):
    return ownership['objects'].get((kind, identifier)) if ownership is not None else edb.get_asset_object_owner(kind, identifier)


def _asset_library_item_owner(item: Any, ownership=None) -> Optional[str]:
    if not isinstance(item, dict):
        return None
    item_id = str(item.get("id") or "").strip()
    if item_id:
        owner = _asset_object_owner("item", item_id, ownership)
        if owner:
            return owner
    resource_url = _asset_library_item_resource_url(item)
    if resource_url:
        owner = ownership['resources'].get(resource_url) if ownership is not None else edb.get_resource_owner(resource_url)
        if owner:
            return owner
        owner = ownership['item_resources'].get(resource_url) if ownership is not None else edb.get_asset_item_owner_by_resource(resource_url)
        if owner:
            return owner
    return None


def _asset_library_object_owned_by_user(object_type: str, object_id: str, user_id: str) -> bool:
    owner = edb.get_asset_object_owner(object_type, object_id)
    return bool(owner and owner == user_id)


def _is_system_asset_library(library_id: str) -> bool:
    return str(library_id or "") in _ASSET_LIBRARY_SYSTEM_LIBRARY_IDS


def _is_system_asset_category(library_id: str, category_id: str, ownership=None) -> bool:
    return (
        _is_system_asset_library(library_id)
        and str(category_id or "") in _ASSET_LIBRARY_SYSTEM_CATEGORY_IDS
        and not _asset_object_owner("category", category_id, ownership)
    )


def _can_use_asset_library_target(user: dict, library_id: str = "", category_id: str = "", *, action: str = "append_archive") -> bool:
    if _is_admin(user):
        return True
    data = _asset_library_data()
    user_id = _user_id(user)
    library_id = str(library_id or "").strip()
    category_id = str(category_id or "").strip()

    if not library_id and not category_id:
        return True

    v5_ready = ws_scope.is_v5_ready()
    actor = ws_scope.resolve_actor_context(user) if v5_ready else None

    if library_id:
        if not _find_asset_library_library(data, library_id):
            return False
        if not (
            _asset_library_object_owned_by_user("library", library_id, user_id)
            or _is_system_asset_library(library_id)
        ):
            if v5_ready and actor is not None:
                lib_meta = ws_scope.get_asset_scope("library", library_id)
                if not ws_scope.can_write(actor, lib_meta, action=action):
                    return False
            else:
                return False

    if category_id:
        cat_library_id, category = _find_asset_library_category(data, category_id, library_id)
        if not category:
            return False
        if not (
            _asset_library_object_owned_by_user("category", category_id, user_id)
            or _is_system_asset_category(cat_library_id, category_id)
        ):
            if v5_ready and actor is not None:
                cat_meta = ws_scope.get_asset_scope("category", category_id)
                if cat_meta.unowned and cat_library_id and not _is_system_asset_library(cat_library_id):
                    cat_meta = ws_scope.get_asset_scope("library", cat_library_id)
                if not ws_scope.can_write(actor, cat_meta, action=action):
                    return False
            else:
                return False

    return True


def _can_manage_asset_library_item(user: dict, item: Any, *, action: str = "edit") -> bool:
    if _is_admin(user):
        return True
    if _asset_library_item_owner(item) == _user_id(user):
        return True
    if ws_scope.is_v5_ready() and isinstance(item, dict):
        item_id = str(item.get("id") or "").strip()
        if item_id:
            actor = ws_scope.resolve_actor_context(user)
            meta = ws_scope.get_asset_scope("item", item_id)
            return ws_scope.can_write(actor, meta, action=action)
    return False


def _asset_library_item_ids_from_payload(payload: Mapping[str, Any]) -> set[str]:
    ids = payload.get("ids")
    if isinstance(ids, list):
        return {str(item).strip() for item in ids if str(item).strip()}
    item_id = str(payload.get("id") or payload.get("item_id") or "").strip()
    return {item_id} if item_id else set()


def _asset_library_items_for_category(data: Any, category_id: str, library_id: str = "") -> list[dict]:
    items = []
    for lib_id, cat_id, item in _iter_asset_library_items(data):
        if library_id and lib_id != library_id:
            continue
        if cat_id == category_id:
            items.append(item)
    return items


def _asset_library_items_for_library(data: Any, library_id: str) -> list[dict]:
    return [item for lib_id, _cat_id, item in _iter_asset_library_items(data) if lib_id == library_id]


def _asset_library_denial_for_user(
    user: dict,
    path: str,
    method: str,
    query_params: Optional[Mapping[str, Any]],
    body: bytes | None,
) -> Optional[JSONResponse]:
    method = method.upper()
    payload = _json_from_body(body)
    payload = payload if isinstance(payload, dict) else {}
    if path.startswith("api/shared-folders"):
        if not _is_admin(user):
            return _deny_forbidden("需要管理员权限才能访问共享文件夹")
        if method != "GET":
            _audit_asset_library_business_operation(user, path, method, payload, set())
        return None

    if not (path.startswith("api/asset-library") or path == "api/canvas-workflows/export-to-library"):
        return None
    if path == "api/asset-library" and method == "GET":
        return None

    data = _asset_library_data()
    library_id = str(payload.get("library_id") or _query_get(query_params, "library_id") or "").strip()
    target_library_id = str(payload.get("target_library_id") or "").strip()
    category_id = str(payload.get("category_id") or _query_get(query_params, "category_id") or "").strip()
    target_category_id = str(payload.get("target_category_id") or "").strip()
    is_admin = _is_admin(user)
    touched_resources: set[str] = set()

    def deny() -> JSONResponse:
        return _deny_not_found("素材不存在或无权限访问")

    def require_target(lib_id: str = "", cat_id: str = "", action: str = "append_archive") -> Optional[JSONResponse]:
        if not _can_use_asset_library_target(user, lib_id, cat_id, action=action):
            return deny()
        return None

    def require_items(ids: set[str], lib_id: str = "", action: str = "edit") -> Optional[JSONResponse]:
        for item_id in ids:
            _lib_id, _cat_id, item = _find_asset_library_item(data, item_id, lib_id)
            if not item or not _can_manage_asset_library_item(user, item, action=action):
                return deny()
            resource_url = _asset_library_item_resource_url(item)
            if resource_url:
                touched_resources.add(resource_url)
        return None

    response: Optional[JSONResponse] = None
    parts = path.split("/")

    if path == "api/canvas-workflows/export-to-library" and method == "POST":
        response = require_target(library_id, category_id, "append_archive")
    elif path == "api/asset-library/libraries" and method == "POST":
        if ws_scope.is_v5_ready():
            req_scope, req_dept = scope_filters._scope_from_request(payload, query_params)
            if req_scope != "personal" or req_dept:
                try:
                    actor = ws_scope.resolve_actor_context(user)
                    ws_scope.resolve_target_scope(actor, req_scope, req_dept, action="manage_structure")
                except ws_scope.WorkspaceScopeError as exc:
                    response = JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)
    elif len(parts) >= 4 and parts[:3] == ["api", "asset-library", "libraries"]:
        object_id = parts[3]
        if method in {"PATCH", "DELETE"}:
            can_struct = is_admin or _asset_library_object_owned_by_user("library", object_id, _user_id(user))
            if not can_struct and ws_scope.is_v5_ready():
                actor = ws_scope.resolve_actor_context(user)
                can_struct = ws_scope.can_write(actor, ws_scope.get_asset_scope("library", object_id), action="manage_structure")
            if not can_struct:
                response = deny()
            elif method == "DELETE":
                response = require_items({str(item.get("id") or "") for item in _asset_library_items_for_library(data, object_id)}, object_id, "delete")
    elif path == "api/asset-library/categories" and method == "POST":
        response = require_target(library_id, "", "manage_structure")
    elif len(parts) >= 4 and parts[:3] == ["api", "asset-library", "categories"]:
        object_id = parts[3]
        cat_library_id, _category = _find_asset_library_category(data, object_id, library_id)
        if method in {"PATCH", "DELETE"}:
            can_struct = is_admin or _asset_library_object_owned_by_user("category", object_id, _user_id(user))
            if not can_struct and ws_scope.is_v5_ready():
                actor = ws_scope.resolve_actor_context(user)
                cmeta = ws_scope.get_asset_scope("category", object_id)
                if cmeta.unowned and cat_library_id and not _is_system_asset_library(cat_library_id):
                    cmeta = ws_scope.get_asset_scope("library", cat_library_id)
                can_struct = ws_scope.can_write(actor, cmeta, action="manage_structure")
            if not can_struct:
                response = deny()
            elif method == "DELETE":
                category_items = _asset_library_items_for_category(data, object_id, cat_library_id)
                if category_items:
                    response = deny()
                else:
                    response = require_items(set(), cat_library_id, "delete")
    elif path in {"api/asset-library/items", "api/asset-library/items/batch"} and method == "POST":
        response = require_target(library_id, category_id, "append_archive")
    elif path == "api/asset-library/workflows/upload" and method == "POST":
        response = require_target(library_id, category_id, "append_archive")
    elif path == "api/asset-library/items/delete" and method == "POST":
        response = require_items(_asset_library_item_ids_from_payload(payload), library_id, "delete")
    elif path == "api/asset-library/items/classify" and method == "POST":
        response = require_items(_asset_library_item_ids_from_payload(payload), library_id, "edit")
    elif path in {"api/asset-library/items/move", "api/asset-library/items/crop"} and method == "POST":
        response = require_items(_asset_library_item_ids_from_payload(payload), library_id, "edit")
        if response is None:
            response = require_target(target_library_id or library_id, target_category_id, "append_archive")
    else:
        item_id = _asset_library_item_id_from_path(path)
        if item_id and method in {"PATCH", "DELETE", "POST"}:
            response = require_items({item_id}, library_id, "delete" if method == "DELETE" else "edit")

    if response is None and is_admin and method != "GET":
        _audit_asset_library_business_operation(user, path, method, payload, touched_resources)
    return response


def _asset_library_urls_for_item_ids(ids: set[str], library_id: str = "") -> set[str]:
    if not ids:
        return set()
    urls: set[str] = set()
    for lib_id, _cat_id, item in _iter_asset_library_items(_asset_library_data()):
        if library_id and lib_id != library_id:
            continue
        if str(item.get("id") or "") in ids:
            resource_url = _asset_library_item_resource_url(item)
            if resource_url:
                urls.add(resource_url)
    return urls


def _asset_library_urls_for_category(category_id: str, library_id: str = "") -> set[str]:
    if not category_id:
        return set()
    urls: set[str] = set()
    for lib_id, cat_id, item in _iter_asset_library_items(_asset_library_data()):
        if library_id and lib_id != library_id:
            continue
        if cat_id == category_id:
            resource_url = _asset_library_item_resource_url(item)
            if resource_url:
                urls.add(resource_url)
    return urls


def _asset_library_urls_for_library(library_id: str) -> set[str]:
    if not library_id:
        return set()
    urls: set[str] = set()
    for lib_id, _cat_id, item in _iter_asset_library_items(_asset_library_data()):
        if lib_id == library_id:
            resource_url = _asset_library_item_resource_url(item)
            if resource_url:
                urls.add(resource_url)
    return urls


def _asset_library_manage_urls_from_request(
    path: str,
    method: str,
    query_params: Optional[Mapping[str, Any]],
    body: bytes | None,
) -> set[str]:
    if not path.startswith("api/asset-library/"):
        return set()
    method = method.upper()
    data = _json_from_body(body)
    payload = data if isinstance(data, dict) else {}
    library_id = str(payload.get("library_id") or _query_get(query_params, "library_id") or "").strip()

    item_id = _asset_library_item_id_from_path(path)
    if item_id and method in {"PATCH", "DELETE", "POST"}:
        return _asset_library_urls_for_item_ids({item_id}, library_id)

    if path in {
        "api/asset-library/items/delete",
        "api/asset-library/items/move",
        "api/asset-library/items/classify",
        "api/asset-library/items/crop",
    } and method == "POST":
        ids = {str(item) for item in (payload.get("ids") or []) if str(item)}
        return _asset_library_urls_for_item_ids(ids, library_id)

    parts = path.split("/")
    if len(parts) >= 4 and parts[:3] == ["api", "asset-library", "categories"] and method == "DELETE":
        return _asset_library_urls_for_category(parts[3], library_id)

    if len(parts) >= 4 and parts[:3] == ["api", "asset-library", "libraries"] and method == "DELETE":
        return _asset_library_urls_for_library(parts[3])

    return set()


def _audit_asset_library_operation(user: dict, path: str, method: str, resources: set[str]) -> None:
    if not _is_admin(user) or not resources:
        return
    action = "asset_library_managed"
    if path.endswith("/delete") or method.upper() == "DELETE":
        action = "asset_library_deleted"
    elif path.endswith("/move"):
        action = "asset_library_moved"
    elif path.endswith("/classify"):
        action = "asset_library_classified"
    elif path.endswith("/crop"):
        action = "asset_library_cropped"
    elif method.upper() == "PATCH":
        action = "asset_library_renamed"
    elif path.endswith("/register-avatar") or path.endswith("/avatar-status"):
        action = "asset_library_avatar_updated"
    try:
        edb.log_action(
            _user_id(user),
            action,
            json.dumps({
                "path": path,
                "method": method.upper(),
                "resource_count": len(resources),
                "resources": sorted(resources)[:50],
            }, ensure_ascii=False),
        )
    except Exception as exc:
        print(f"[enterprise] audit asset library operation failed: user={_user_id(user)} path={path} error={exc}")


def _asset_library_business_action(path: str, method: str) -> str:
    method = method.upper()
    if path.startswith("api/shared-folders"):
        if method == "POST":
            return "asset_library_shared_folder_saved"
        if method == "DELETE":
            return "asset_library_shared_folder_deleted"
        return ""
    if path.endswith("/register-avatar") or path.endswith("/avatar-status"):
        return "asset_library_avatar_updated"
    if path.endswith("/delete") or method == "DELETE":
        return "asset_library_deleted"
    if path.endswith("/move"):
        return "asset_library_moved"
    if path.endswith("/classify"):
        return "asset_library_classified"
    if path.endswith("/crop"):
        return "asset_library_cropped"
    if method == "PATCH":
        return "asset_library_renamed"
    if method == "POST":
        return "asset_library_saved"
    return ""


def _audit_asset_library_business_operation(
    user: dict,
    path: str,
    method: str,
    payload: Mapping[str, Any],
    resources: set[str],
) -> None:
    if not _is_admin(user):
        return
    action = _asset_library_business_action(path, method)
    if not action:
        return
    try:
        ids = payload.get("ids") if isinstance(payload.get("ids"), list) else []
        edb.log_action(
            _user_id(user),
            action,
            json.dumps({
                "path": path,
                "method": method.upper(),
                "library_id": payload.get("library_id") or "",
                "category_id": payload.get("category_id") or "",
                "target_library_id": payload.get("target_library_id") or "",
                "target_category_id": payload.get("target_category_id") or "",
                "affected_count": len(ids) if ids else (len(resources) if resources else 1),
                "ids": [str(item) for item in ids[:50]],
                "resources": sorted(resources)[:50],
            }, ensure_ascii=False),
        )
    except Exception as exc:
        print(f"[enterprise] audit asset library business operation failed: user={_user_id(user)} path={path} error={exc}")


@lru_cache(maxsize=1)
def _local_resource_hosts() -> set[str]:
    hosts = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
    try:
        hostname = socket.gethostname()
        if hostname:
            hosts.add(hostname.lower())
            for info in socket.getaddrinfo(hostname, None):
                if info and info[4]:
                    hosts.add(str(info[4][0]).lower())
    except Exception:
        pass

    sock = None
    try:
        # UDP connect does not send traffic; it only asks the OS for the
        # preferred local address used for outbound LAN access.
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        hosts.add(str(sock.getsockname()[0]).lower())
    except Exception:
        pass
    finally:
        if sock:
            sock.close()

    if os.name == "nt":
        try:
            output = subprocess.run(
                ["ipconfig"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=2,
                check=False,
            ).stdout
            for match in re.finditer(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", output):
                hosts.add(match.group(0).lower())
        except Exception:
            pass

    return {host.strip("[]").lower() for host in hosts if host}


def _is_local_resource_host(hostname: str) -> bool:
    host = str(hostname or "").strip("[]").lower()
    if not host:
        return False
    if host in _local_resource_hosts():
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def _is_local_absolute_resource(parsed) -> bool:
    if parsed.scheme not in {"http", "https"} and not parsed.netloc:
        return True
    if not _is_local_resource_host(parsed.hostname or ""):
        return False
    if parsed.port is None:
        return True
    return parsed.port in {GATEWAY_PORT, UPSTREAM_PORT}


def _resource_from_api_view(query: Mapping[str, Any] | dict[str, Any]) -> str:
    filename = os.path.basename(unquote(str(query.get("filename") or "")))
    media_type = str(query.get("type") or "input").strip().lower()
    subfolder = _clean_relative_path(str(query.get("subfolder") or ""))
    if not filename or media_type not in {"input", "output"}:
        return ""
    if subfolder:
        return f"/assets/{media_type}/{subfolder}/{filename}"
    return f"/assets/{media_type}/{filename}"


def _resource_from_comfy_file_fields(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    media_type = str(value.get("type") or value.get("file_type") or "").strip().lower()
    if media_type not in {"input", "output"}:
        return ""
    filename = str(value.get("filename") or "").strip()
    if not filename:
        return ""
    return _resource_from_api_view({
        "filename": filename,
        "type": media_type,
        "subfolder": value.get("subfolder") or "",
    })


def normalize_resource_url(value: str) -> str:
    """将本地/内网同服务资源 URL 规范化到 /assets/... 或 /output/...，远程、/.blobs/ 与路径别名返回空。"""
    from enterprise.media.paths import normalize_media_logical_url

    return normalize_media_logical_url(
        value,
        allowed_ports={GATEWAY_PORT, UPSTREAM_PORT},
        allow_input_shorthand=False,
    )


def _is_public_resource(resource_url: str) -> bool:
    from enterprise.media.paths import has_unsafe_media_path_segment, is_forbidden_blob_url

    if not resource_url or is_forbidden_blob_url(resource_url) or has_unsafe_media_path_segment(resource_url, check_query=False):
        return False
    return any(resource_url.startswith(prefix) for prefix in _PUBLIC_ASSET_PREFIXES)


def _is_protected_resource(resource_url: str) -> bool:
    if not resource_url or _is_public_resource(resource_url):
        return False
    lowered = resource_url.lower()
    return any(lowered.startswith(prefix) for prefix in _PROTECTED_LOCAL_RESOURCE_PREFIXES)


def _extract_local_resource_urls(value: Any, found: Optional[set[str]] = None) -> set[str]:
    found = found if found is not None else set()
    if isinstance(value, str):
        resource_url = normalize_resource_url(value)
        if _is_protected_resource(resource_url):
            found.add(resource_url)
    elif isinstance(value, dict):
        resource_url = _resource_from_comfy_file_fields(value)
        if _is_protected_resource(resource_url):
            found.add(resource_url)
        for child in value.values():
            _extract_local_resource_urls(child, found)
    elif isinstance(value, list):
        for child in value:
            _extract_local_resource_urls(child, found)
    return found


def _load_json_file(path: Path) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _load_history_records() -> list[dict]:
    try:
        return history_records.read_records(_HISTORY_FILE)
    except history_records.HistoryUnavailable:
        # A generation receipt/resource grant must survive an unavailable
        # history file. Mutating paths use the strict reader directly.
        return []


def _history_timestamp_key(value: Any) -> str:
    if isinstance(value, (int, float)):
        return f"{float(value):.6f}"
    text = str(value or "").strip()
    try:
        return f"{float(text):.6f}"
    except Exception:
        return text


def _history_resource_urls(record: Any, found: Optional[list[str]] = None) -> list[str]:
    found = found if found is not None else []
    if isinstance(record, str):
        resource_url = normalize_resource_url(record)
        if _is_protected_resource(resource_url) and resource_url not in found:
            found.append(resource_url)
    elif isinstance(record, dict):
        for child in record.values():
            _history_resource_urls(child, found)
    elif isinstance(record, list):
        for child in record:
            _history_resource_urls(child, found)
    return found


def history_id_for_record(record: Mapping[str, Any]) -> str:
    """Return a stable enterprise history identifier without rewriting history.json."""
    urls = _history_resource_urls(record)
    identity = {
        "type": str(record.get("type") or "zimage"),
        "timestamp": _history_timestamp_key(record.get("timestamp")),
        "resource_url": urls[0] if urls else "",
        "task_id": str(record.get("task_id") or ""),
        "request_id": str(record.get("request_id") or ""),
        "prompt_id": str(record.get("prompt_id") or ""),
        "prompt": str(record.get("prompt") or ""),
        "model": str(record.get("model") or ""),
    }
    raw = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "hist_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _history_record_type(record: Mapping[str, Any]) -> str:
    return str(record.get("type") or "zimage")


def _history_record_task_id(record: Mapping[str, Any]) -> str:
    return str(record.get("task_id") or record.get("request_id") or record.get("prompt_id") or "").strip()


def _history_record_primary_resource(record: Mapping[str, Any]) -> str:
    urls = _history_resource_urls(record)
    return urls[0] if urls else ""


def _history_delete_timestamp_from_body(body: bytes | None) -> Any:
    data = _json_from_body(body)
    if not isinstance(data, dict):
        return None
    return data.get("timestamp")


def _annotate_history_record(record: dict, owner_map: dict, users: dict, history_id=None) -> dict:
    item = dict(record)
    history_id = history_id or history_id_for_record(item)
    owner_id = owner_map.get(history_id)
    owner = users.get(owner_id or "", {})
    item["enterprise_history_id"] = history_id
    item["enterprise_owner_id"] = owner_id
    item["enterprise_owner_username"] = owner.get("username", "")
    item["enterprise_owner_display_name"] = owner.get("display_name", "")
    item["enterprise_unowned"] = owner_id is None
    return item


def filter_history_list(user: dict, data: Any, history_ids=None, *, owners=None, users=None) -> bool:
    if not isinstance(data, list):
        return False
    owner_map = edb.get_all_history_owner_map() if owners is None else owners
    users = _user_lookup() if users is None else users
    user_id = _user_id(user)
    filtered = []
    for position, record in enumerate(data):
        if not isinstance(record, dict):
            continue
        history_id = history_ids[position] if history_ids is not None else history_id_for_record(record)
        owner_id = owner_map.get(history_id)
        if _is_admin(user) or owner_id == user_id:
            filtered.append(_annotate_history_record(record, owner_map, users, history_id))
    data[:] = filtered
    return True


def handle_collection_query(user, path, params):
    source = 'history' if path == 'api/history' else 'library'
    try:
        if source == 'history':
            owners, users = edb.get_all_history_owner_map(), _user_lookup()
            if _HISTORY_QUERIES is not None:
                indexed = _HISTORY_QUERIES.page(
                    params, user_id=_user_id(user), owners=owners, admin=_is_admin(user),
                    annotate=lambda row, identifier: _annotate_history_record(row, owners, users, identifier),
                )
                if indexed is not None:
                    return JSONResponse(indexed)
        document, revision = _COLLECTION_QUERIES.read(_HISTORY_FILE if source == 'history' else _ASSET_LIBRARY_FILE, source)
        if source == 'history':
            identities = _COLLECTION_QUERIES.history_ids(document, history_id_for_record)
            rows = [dict(row, _query_position=i) for i, row in enumerate(document) if row.get('images')]
            filter_history_list(user, rows, history_ids=[identities[row['_query_position']] for row in rows],
                                owners=owners, users=users)
        else:
            has_scope_param = any(
                k in params for k in ("scope", "view_mode", "department_id", "member_id", "include_public", "unowned", "inactive", "unassigned")
            )
            use_scoped = has_scope_param and ws_scope.is_v5_ready()
            if use_scoped:
                data = {'library': copy.deepcopy(document)}
                try:
                    scope_filters.filter_asset_library_with_scope(user, data, params)
                except ws_scope.WorkspaceScopeError as exc:
                    return JSONResponse({'error': exc.message, 'code': exc.code}, status_code=exc.status_code)
            elif _is_admin(user):
                data = {'library': dict(document)}
            else:
                lookup = _COLLECTION_QUERIES.library_lookup(document, _asset_library_item_resource_url)
                ownership, positions = edb.asset_library_query_snapshot(_user_id(user), lookup)
                data = {'library': lookup.subset(positions)}
                filter_asset_library(user, data, ownership=ownership)
            if 'catalog' in params:
                if str(params['catalog']).lower() not in {'1', 'true'}:
                    raise collection_query.QueryError(400, '目录投影参数无效。')
                catalog = collection_query.library_catalog(data['library'])
                if use_scoped:
                    by_id = {str(lib.get('id') or ''): lib for lib in data['library'].get('libraries', []) if isinstance(lib, dict)}
                    for entry in catalog.get('libraries') or []:
                        src = by_id.get(str(entry.get('id') or ''))
                        if src:
                            for k, v in src.items():
                                if k.startswith(('enterprise_', 'can_')):
                                    entry[k] = v
                return JSONResponse({'library': catalog, 'projection': 'catalog'})
            rows = list(collection_query.library_items(data['library']))
        result = collection_query.page(rows, params, actor=_user_id(user), source=source, revision=revision)
        if source == 'history' and _HISTORY_QUERIES is not None:
            _HISTORY_QUERIES.consider(document, revision)
        return JSONResponse(result)
    except collection_query.QueryError as exc:
        return JSONResponse({'message': str(exc)}, status_code=exc.status)


def _history_records_from_generation_payload(data: Any, *, output_urls: list[str] | None = None) -> list[dict]:
    if not isinstance(data, dict):
        return []
    if output_urls is None and isinstance(data.get("images"), list) and data.get("timestamp"):
        return [data]

    response_urls = set(output_urls if output_urls is not None else _history_resource_urls(data))
    response_task_id = str(data.get("task_id") or data.get("request_id") or data.get("prompt_id") or "").strip()
    matches = []
    for record in _load_history_records():
        if response_task_id and _history_record_task_id(record) == response_task_id:
            matches.append(record)
            break
        stored_urls = (_history_resource_urls(record) if output_urls is None
                       else _canvas_task_output_urls(record, direct=True))
        if response_urls and response_urls.intersection(stored_urls):
            matches.append(record)
            break
    return matches


def _history_records_from_generation_response(path: str, data: Any) -> list[dict]:
    if path not in _HISTORY_GENERATION_PATHS:
        return []
    return _history_records_from_generation_payload(data)


def _record_history_record_for_user_id(user_id: str, record: Mapping[str, Any], source: str, *, record_resources=True) -> None:
    history_id = history_id_for_record(record)
    primary_resource = _history_record_primary_resource(record)
    task_id = _history_record_task_id(record)
    try:
        edb.record_history_owner(
            user_id,
            history_id,
            _history_record_type(record),
            primary_resource,
            task_id,
            source,
        )
    except Exception as exc:
        print(f"[enterprise] record history owner failed: user={user_id} history={history_id} error={exc}")
    if record_resources:
        record_resource_urls_for_user(user_id, f"history:{history_id}", record)


def record_history_payload_for_user_id(user_id: str, source: str, data: Any, *, output_urls: list[str] | None = None) -> None:
    if not user_id:
        return
    for record in _history_records_from_generation_payload(data, output_urls=output_urls):
        _record_history_record_for_user_id(user_id, record, source, record_resources=output_urls is None)


def record_generated_history_for_user(user: dict, path: str, method: str, data: Any) -> None:
    if method.upper() != "POST" or path not in _HISTORY_GENERATION_PATHS:
        return
    user_id = _user_id(user)
    if not user_id:
        return
    for record in _history_records_from_generation_response(path, data):
        _record_history_record_for_user_id(user_id, record, path)


def record_history_resources_for_user(user_id: str, record: Mapping[str, Any], source: str) -> None:
    record_resource_urls_for_user(user_id, source, record)


def find_history_record_by_id(history_id: str) -> Optional[dict]:
    wanted = str(history_id or "").strip()
    if not wanted:
        return None
    for record in _load_history_records():
        if history_id_for_record(record) == wanted:
            return record
    return None


def handle_history_delete(user: dict, body: bytes | None) -> JSONResponse:
    requested_ts = _history_delete_timestamp_from_body(body)
    if requested_ts is None:
        return JSONResponse({"error": "timestamp 不能为空", "code": 400}, status_code=400)
    if not _HISTORY_FILE.exists():
        return JSONResponse({"success": False, "message": "History file not found"})

    is_admin = _is_admin(user)
    user_id = _user_id(user)
    def can_delete(candidates):
        return is_admin or (len(candidates) == 1 and edb.get_history_owner(history_id_for_record(candidates[0])) == user_id)
    try:
        removed = history_records.delete_matching(_HISTORY_FILE, requested_ts, can_delete)
    except history_records.HistoryDeleteDenied:
        return _deny_not_found("历史记录不存在或无权限访问")
    except history_records.HistoryUnavailable as exc:
        return JSONResponse({"success": False, "message": str(exc)}, status_code=503)
    if not removed:
        return JSONResponse({"success": False, "message": "Record not found"})
    candidate_ids = [history_id_for_record(record) for record in removed]
    try:
        for history_id in candidate_ids:
            edb.remove_history_mapping(history_id)
        edb.log_action(
            user_id,
            "history_deleted",
            json.dumps({
                "timestamp": requested_ts,
                "history_ids": candidate_ids,
                "deleted_count": len(candidate_ids),
                "is_admin": is_admin,
            }, ensure_ascii=False),
        )
    except Exception as exc:
        print('[enterprise] history metadata removed; ownership/audit synchronization needs review')
        return JSONResponse({"success": False, "message": "记录已移除，但归属或审计同步未完成；请刷新核对，原素材保留。"}, status_code=500)

    return JSONResponse({"success": True, "deleted_count": len(candidate_ids)})


def _canvas_ids_for_resource(resource_url: str) -> set[str]:
    return _RESOURCE_REFERENCES.matching_ids(
        _CANVAS_DATA_DIR.glob("*.json"), resource_url,
        _load_json_file, _extract_local_resource_urls,
    )


def _conversation_ids_for_resource(resource_url: str) -> set[str]:
    return _RESOURCE_REFERENCES.matching_ids(
        _CONVERSATION_DATA_DIR.glob("*/*.json"), resource_url,
        _load_json_file, _extract_local_resource_urls,
    )


def _resource_in_user_canvas_scope(user_id: str, resource_url: str) -> bool:
    for canvas_id in _canvas_ids_for_resource(resource_url):
        if edb.get_canvas_owner(canvas_id) == user_id:
            edb.record_resource_owner(user_id, resource_url, f"derived_from_canvas:{canvas_id}")
            return True
    return False


def _resource_in_user_conversation_scope(user_id: str, resource_url: str) -> bool:
    for conversation_id in _conversation_ids_for_resource(resource_url):
        if edb.get_conversation_owner(conversation_id) == user_id:
            edb.record_resource_owner(user_id, resource_url, f"derived_from_conversation:{conversation_id}")
            return True
    return False


def _reconcile_canvas_resource_ownership(canvas_id: str, data: Any, source: str) -> None:
    canvas_owner = edb.get_canvas_owner(canvas_id)
    if not canvas_owner:
        return
    canvas = data.get("canvas") if isinstance(data, dict) and isinstance(data.get("canvas"), dict) else data
    if not isinstance(canvas, dict):
        return
    try:
        edb.record_resource_owners(
            canvas_owner,
            (url for url in _extract_local_resource_urls(canvas) if _is_protected_resource(url)),
            source,
        )
    except Exception as exc:
        print(f"[enterprise] reconcile canvas resource owner failed: canvas={canvas_id} error={exc}")


def can_access_resource(user: dict, resource_url: str) -> bool:
    """判断本地资源是否属于当前用户可访问的画布/对话/资源归属（兼容 Schema v6 独立逻辑生命周期与路径别名防护）。"""
    from enterprise.media.paths import (
        has_unsafe_media_path_segment,
        is_forbidden_blob_url,
        is_local_absolute_url,
    )
    from enterprise.media.resolver import lookup_logical_ref

    allowed_ports = {GATEWAY_PORT, UPSTREAM_PORT}
    if is_forbidden_blob_url(resource_url) or has_unsafe_media_path_segment(
        resource_url,
        check_query=True,
        allowed_ports=allowed_ports,
    ):
        return False

    normalized = normalize_resource_url(resource_url)
    if not normalized:
        raw_text = str(resource_url or "").strip()
        if raw_text:
            probe = "/" + raw_text if raw_text.startswith("api/") else raw_text
            parsed = urlparse(probe)
            if (not parsed.scheme and not parsed.netloc) or is_local_absolute_url(parsed, allowed_ports=allowed_ports):
                raw_path_low = unquote(parsed.path or "").replace("\\", "/").lower()
                if raw_path_low.startswith(("/assets/", "/output/", "assets/", "output/")):
                    return False
        return True

    if _is_public_resource(normalized):
        return True
    if not _is_protected_resource(normalized):
        # /assets/ 下除公开白名单与受保护目录外的未登记子目录默认拒绝（Fail-Closed）
        if normalized.lower().startswith(("/assets/", "/output/")):
            return False
        return True

    user_id = _user_id(user)
    logical_ref = lookup_logical_ref(normalized)
    if logical_ref is not None:
        if logical_ref.get("deleted_at") is not None:
            # 原逻辑引用已软删除：不再凭个人原所有权放行，但保留仍持有有效公共授权或个人副本授权成员的只读访问
            if ws_scope.is_v5_ready():
                actor = ws_scope.resolve_actor_context(user)
                if ws_scope.has_explicit_resource_grant(actor, normalized):
                    return True
            return False
        if _is_admin(user):
            return True
        if logical_ref.get("owner_user_id") and logical_ref["owner_user_id"] == user_id:
            return True
        if logical_ref.get("scope") == "company":
            return True
        if logical_ref.get("scope") == "department" and logical_ref.get("department_id"):
            actor = ws_scope.resolve_actor_context(user)
            if actor.is_active and actor.department_id == logical_ref["department_id"]:
                return True

    if _is_admin(user):
        return True

    owner = edb.get_resource_owner(normalized)
    if owner == user_id:
        return True

    if edb.get_asset_item_owner_by_resource(normalized) == user_id:
        return True

    if _resource_in_user_canvas_scope(user_id, normalized):
        return True

    if _resource_in_user_conversation_scope(user_id, normalized):
        return True

    if ws_scope.is_v5_ready():
        actor = ws_scope.resolve_actor_context(user)
        if ws_scope.can_access_resource_via_scope(actor, normalized):
            return True
        for _library_id, _category_id, item in _iter_asset_library_items(_asset_library_data()):
            if item.get("export_mode") != "in_site_reference" or not item.get("id"):
                continue
            referenced_urls = item.get("referenced_urls")
            if not isinstance(referenced_urls, list) or normalized not in referenced_urls:
                continue
            scope = ws_scope.get_asset_scope("item", str(item["id"]))
            if scope.scope in {"department", "company"} and ws_scope.can_read(actor, scope):
                return True

    if owner:
        return False

    return False


def _canvas_task_id_from_path(path: str) -> str:
    parts = path.split("/")
    if (
        len(parts) >= 3
        and parts[0] == "api"
        and parts[1] in {"canvas-image-tasks", "canvas-comfy-tasks", "canvas-video-tasks", "canvas-llm-tasks"}
        and parts[2]
    ):
        return parts[2]
    return ""


def can_access_canvas_image_task(user: dict, task_id: str) -> bool:
    if _is_admin(user):
        return True
    owner = edb.get_canvas_image_task_owner(task_id)
    return bool(owner and owner == _user_id(user))


def _task_ids_from_value(value: Any, found: Optional[list[str]] = None) -> list[str]:
    found = found if found is not None else []
    if isinstance(value, dict):
        for key, child in value.items():
            if key in _TASK_ID_KEYS:
                text = str(child or "").strip()
                if text and text not in found:
                    found.append(text)
            _task_ids_from_value(child, found)
    elif isinstance(value, list):
        for child in value:
            _task_ids_from_value(child, found)
    return found


def _task_ids_from_body(body: bytes | None) -> list[str]:
    data = _json_from_body(body)
    if data is None:
        return []
    return _task_ids_from_value(data)


def _first_task_id_from_body(body: bytes | None) -> str:
    ids = _task_ids_from_body(body)
    return ids[0] if ids else ""


def _workflow_id_from_body(body: bytes | None) -> str:
    data = _json_from_body(body)
    if not isinstance(data, dict):
        return ""
    return str(data.get("workflowId") or data.get("workflow_id") or "").strip()


def _canvas_id_from_body(body: bytes | None) -> str:
    data = _json_from_body(body)
    if not isinstance(data, dict):
        return ""
    canvas_id = data.get("canvas_id") or data.get("canvasId")
    if not canvas_id and isinstance(data.get("canvas"), dict):
        canvas_id = data["canvas"].get("id")
    return str(canvas_id or "").strip()


def _history_owner_for_task_id(task_id: str) -> Optional[str]:
    wanted = str(task_id or "").strip()
    if not wanted:
        return None
    for record in _load_history_records():
        if _history_record_task_id(record) != wanted:
            continue
        owner = edb.get_history_owner(history_id_for_record(record))
        if owner:
            return owner
    return None


def task_owner_for_id(task_id: str, task_types: Optional[list[str] | tuple[str, ...]] = None) -> Optional[str]:
    task_id = str(task_id or "").strip()
    if not task_id:
        return None
    owner = edb.get_task_owner_any(task_id, list(task_types) if task_types else None)
    if owner:
        return owner
    owner = edb.get_canvas_image_task_owner(task_id)
    if owner:
        return owner
    return _history_owner_for_task_id(task_id)


def can_access_task(user: dict, task_type: str, task_id: str) -> bool:
    if _is_admin(user):
        return True
    owner = edb.get_task_owner(task_type, task_id)
    return bool(owner and owner == _user_id(user))


def can_access_any_task(
    user: dict,
    task_id: str,
    task_types: Optional[list[str] | tuple[str, ...]] = None,
) -> bool:
    if _is_admin(user):
        return True
    owner = task_owner_for_id(task_id, task_types)
    return bool(owner and owner == _user_id(user))


def _task_query_denial(
    user: dict,
    task_id: str,
    task_types: Optional[list[str] | tuple[str, ...]] = None,
) -> Optional[JSONResponse]:
    if not task_id:
        return _deny_not_found("task not found or access denied")
    if not can_access_any_task(user, task_id, task_types):
        return _deny_not_found("task not found or access denied")
    return None


def _task_query_denial_for_request(
    path: str,
    method: str,
    user: dict,
    query_params: Optional[Mapping[str, Any]],
    body: bytes | None,
) -> Optional[JSONResponse]:
    method = method.upper()
    if path == "api/runninghub/query" and method == "GET":
        task_id = _query_get(query_params, "taskId") or _query_get(query_params, "task_id")
        return _task_query_denial(user, task_id, [TASK_TYPE_RUNNINGHUB])
    if path == "api/image-task-query" and method == "POST":
        return _task_query_denial(user, _first_task_id_from_body(body), _IMAGE_TASK_QUERY_TYPES)
    if path == "api/angle/poll_status" and method == "POST":
        return _task_query_denial(user, _first_task_id_from_body(body), [TASK_TYPE_ANGLE])
    return None


def _resource_urls_from_request(
    path: str,
    method: str,
    query_params: Optional[Mapping[str, Any]],
    body: bytes | None,
) -> set[str]:
    urls: set[str] = set()
    normalized_path = "/" + path.lstrip("/")

    path_low = path.lstrip("/").lower()
    if path_low.startswith("assets/") or path_low.startswith("output/"):
        resource_url = normalize_resource_url(normalized_path)
        if resource_url and not _is_public_resource(resource_url):
            urls.add(resource_url)
    elif path_low in {"api/download-output", "api/media-preview", "api/image-jpeg"}:
        resource_url = normalize_resource_url(_query_get(query_params, "url"))
        if resource_url and not _is_public_resource(resource_url):
            urls.add(resource_url)
    elif path_low == "api/view":
        query = {
            "filename": _query_get(query_params, "filename"),
            "type": _query_get(query_params, "type"),
            "subfolder": _query_get(query_params, "subfolder"),
        }
        resource_url = _resource_from_api_view(query)
        if _is_protected_resource(resource_url):
            urls.add(resource_url)

    if method.upper() in {"POST", "PUT", "PATCH"} and path.startswith("api/"):
        data = _json_from_body(body)
        if data is not None:
            if path == "api/canvas-workflows/export-to-library":
                from enterprise.media.zip64_stream import collect_archive_media_urls

                urls.update(ref.normalized_url for ref in collect_archive_media_urls(data) if not ref.invalid_reason)
            elif path != "api/canvas-workflows/export":
                urls.update(_extract_local_resource_urls(data))
            if _path_uses_runtime_inputs(path):
                urls.update(_extract_runtime_input_resource_urls(data))

    return urls


def _conversation_id_from_path(path: str) -> str:
    parts = path.split("/")
    if len(parts) >= 3 and parts[0] == "api" and parts[1] == "conversations" and parts[2]:
        return parts[2]
    return ""


def _canvas_id_from_path(path: str) -> str:
    parts = path.split("/")
    if (
        len(parts) >= 3
        and parts[0] == "api"
        and parts[1] == "canvases"
        and parts[2] not in {"", "trash"}
    ):
        return parts[2]
    return ""


def _project_id_from_path(path: str) -> str:
    parts = path.split("/")
    if len(parts) >= 3 and parts[0] == "api" and parts[1] == "projects" and parts[2]:
        return parts[2]
    return ""


def _project_id_from_body(body: bytes | None) -> str:
    data = _json_from_body(body)
    if not isinstance(data, dict):
        return ""
    project_id = data.get("project")
    if not project_id and isinstance(data.get("canvas"), dict):
        project_id = data["canvas"].get("project")
    return str(project_id or "").strip()


def _project_contains_foreign_canvas(user_id: str, project_id: str) -> bool:
    """阻止普通用户删除含其他 owner 或未归属画布的项目。"""
    if not _CANVAS_DATA_DIR.is_dir():
        return False
    for path in _CANVAS_DATA_DIR.glob("*.json"):
        data = _load_json_file(path)
        if not isinstance(data, dict) or str(data.get("project") or DEFAULT_PROJECT_ID) != project_id:
            continue
        canvas_id = str(data.get("id") or path.stem)
        if edb.get_canvas_owner(canvas_id) != user_id:
            return True
    return False


def _conversation_id_from_body(path: str, body: bytes | None) -> str:
    if path not in {"api/chat", "api/chat/agent", "api/chat/stream"}:
        return ""
    data = _json_from_body(body)
    if not isinstance(data, dict):
        return ""
    return str(data.get("conversation_id") or "").strip()


def upstream_conversation_user_id(path: str, body: bytes | None, user: dict) -> Optional[str]:
    """返回访问单个对话时应传给上游的真实文件目录 user_id。"""
    conversation_id = _conversation_id_from_path(path) or _conversation_id_from_body(path, body)
    if not conversation_id:
        return None
    if not can_access_conversation(user, conversation_id):
        return None
    return edb.get_conversation_file_owner(conversation_id) or edb.get_conversation_owner(conversation_id)


def _header_get(headers: Optional[Mapping[str, Any]], name: str) -> str:
    """大小写无关读取请求头值。"""
    if not headers:
        return ""
    target = str(name or "").strip().lower()
    if not target:
        return ""
    for k, v in headers.items():
        if str(k or "").strip().lower() == target:
            return str(v or "").strip()
    return ""


# ── 前置拦截：访问控制 ────────────────────────────────────

async def pre_process(
    path: str,
    method: str,
    user: dict,
    query_params: Optional[Mapping[str, Any]] = None,
    body: bytes | None = None,
    headers: Optional[Mapping[str, str]] = None,
) -> Optional[JSONResponse]:
    # These checks do synchronous SQLite and filesystem/JSON work. Keep that
    # work off the ASGI loop without caching the authorization decision.
    return await run_in_threadpool(_pre_process_sync, path, method, user, query_params, body, headers)


def _pre_process_sync(
    path: str,
    method: str,
    user: dict,
    query_params: Optional[Mapping[str, Any]] = None,
    body: bytes | None = None,
    headers: Optional[Mapping[str, str]] = None,
) -> Optional[JSONResponse]:
    """
    返回 None 表示放行；返回 JSONResponse 表示拒绝并直接响应。
    """
    from enterprise.media.paths import has_unsafe_media_path_segment, is_forbidden_blob_url

    allowed_ports = {GATEWAY_PORT, UPSTREAM_PORT}
    probe_path = "/" + path.lstrip("/")
    path_low = path.lstrip("/").lower()
    if is_forbidden_blob_url(probe_path):
        return _deny_not_found("资源不存在或无权限访问")
    if path_low.startswith(("assets/", "output/")) and has_unsafe_media_path_segment(
        probe_path,
        check_query=False,
        allowed_ports=allowed_ports,
    ):
        return _deny_not_found("资源不存在或无权限访问")
    if query_params:
        for qk in ("url", "filename", "subfolder", "path"):
            qval = _query_get(query_params, qk)
            if is_forbidden_blob_url(qval):
                return _deny_not_found("资源不存在或无权限访问")
            if path_low in {"api/download-output", "api/media-preview", "api/image-jpeg", "api/view"} and qval:
                if has_unsafe_media_path_segment(qval, check_query=True, allowed_ports=allowed_ports):
                    return _deny_not_found("资源不存在或无权限访问")

    is_admin = _is_admin(user)

    # ── 上游原地更新接口：企业版一律禁用 ─────────────────────
    # UPDATE-MVP-1 only permits the detached Manifest v2 Update Center.  The
    # inherited endpoints write the live APP_ROOT and can run an arbitrary Git
    # pull/rollback path, so even an authorized update operator must not bypass
    # the immutable Release activation protocol through them.
    update_paths = {
        "api/check-update",
        "api/update-connectivity",
        "api/update-backups",
        "api/update-from-github",
        "api/update-rollback",
    }
    if path in update_paths or path.startswith("api/update-"):
        return _deny_forbidden("企业版已禁用上游原地更新，请使用受控更新中心")

    if path == "api/config/token" and method.upper() == "GET" and not is_admin:
        return JSONResponse(
            {
                "token": MANAGED_MODELSCOPE_TOKEN,
                "enterprise_managed": True,
            },
            status_code=200,
        )

    if _settings_denial_for_normal_user(path, method):
        settings_feature = _settings_feature_key(path, method)
        if not edb.can_use_feature(user, settings_feature):
            return _deny_forbidden("需要管理员权限才能访问企业高风险设置")
        audit_settings_operation(user, path, method, body)

    if path == "api/history/delete" and method.upper() == "POST":
        feature_denial = _feature_denial(user, FEATURE_HISTORY_BATCH_DELETE)
        if feature_denial is not None:
            return feature_denial
        return handle_history_delete(user, body)

    request_feature = _request_feature_key(path, method)
    if request_feature:
        feature_denial = _feature_denial(user, request_feature)
        if feature_denial is not None:
            return feature_denial

    if enterprise_ws.is_asset_library_write(path, method) and query_params and 'catalog' in query_params:
        if str(query_params['catalog']).lower() not in {'1', 'true'}:
            return JSONResponse({'message': '目录投影参数无效。'}, status_code=400)

    # ── Schema v5 三层空间列表查询参数前置鉴权（Fail-Closed） ──
    if method.upper() == "GET" and path in {
        "api/projects",
        "api/canvases",
        "api/canvases/trash",
        "api/canvas-assets",
        "api/asset-library",
        "api/local-assets",
        "api/prompt-libraries",
    } and query_params and ws_scope.is_v5_ready():
        try:
            actor_for_query = ws_scope.resolve_actor_context(user)
            ws_scope.parse_scope_query(actor_for_query, query_params)
        except ws_scope.WorkspaceScopeError as exc:
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)

    if path == "api/projects" and method.upper() == "POST" and ws_scope.is_v5_ready():
        req_scope, req_dept = scope_filters._scope_from_request(_json_from_body(body), query_params)
        if req_scope != "personal" or req_dept:
            try:
                actor_for_proj = ws_scope.resolve_actor_context(user)
                ws_scope.resolve_target_scope(actor_for_proj, req_scope, req_dept, action="manage_structure")
            except ws_scope.WorkspaceScopeError as exc:
                return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)

    project_id = _project_id_from_path(path)
    if project_id:
        if project_id == DEFAULT_PROJECT_ID and not is_admin:
            return _deny_not_found("项目不存在或无权限访问")
        if not can_access_project(user, project_id):
            return _deny_not_found("项目不存在或无权限访问")
        if method.upper() in {"POST", "PUT", "PATCH", "DELETE"} and ws_scope.is_v5_ready() and project_id != DEFAULT_PROJECT_ID:
            actor_for_proj = ws_scope.resolve_actor_context(user)
            pmeta = ws_scope.get_project_scope(project_id)
            if not ws_scope.can_write(actor_for_proj, pmeta, action="manage_structure"):
                return _deny_forbidden("无权限修改或删除该项目")
        if method.upper() == "DELETE" and not is_admin and _project_contains_foreign_canvas(_user_id(user), project_id):
            return _deny_not_found("项目不存在或无权限访问")

    requested_project_id = _project_id_from_body(body)
    if requested_project_id and not can_access_project(user, requested_project_id):
        return _deny_not_found("项目不存在或无权限访问")

    if path == "api/canvases" and method.upper() == "POST" and ws_scope.is_v5_ready():
        req_scope, req_dept = scope_filters._scope_from_request(_json_from_body(body), query_params)
        if req_scope != "personal" or req_dept:
            try:
                actor_for_canvas = ws_scope.resolve_actor_context(user)
                ws_scope.resolve_target_scope(actor_for_canvas, req_scope, req_dept, action="append_archive")
            except ws_scope.WorkspaceScopeError as exc:
                return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)

    canvas_id = _canvas_id_from_path(path)
    if canvas_id:
        if not can_access_canvas(user, canvas_id):
            return _deny_not_found("画布不存在或无权限访问")
        if method.upper() in {"POST", "PUT", "PATCH", "DELETE"} and ws_scope.is_v5_ready():
            actor_for_canvas = ws_scope.resolve_actor_context(user)
            cmeta = ws_scope.get_canvas_scope(canvas_id)
            is_personal_owner = (
                cmeta.scope == "personal" and cmeta.owner_user_id == actor_for_canvas.user_id
            )
            # 非本人私有画布打开时的 touch 行为静默忽略，避免污染公共模板访问时间或误报 403
            if path == f"api/canvases/{canvas_id}/touch" and method.upper() == "POST" and not is_personal_owner:
                return JSONResponse({"ok": True, "readonly_noop": True}, status_code=200)
            write_action = "delete" if (method.upper() == "DELETE" or path.endswith("/purge")) else "edit"
            if not ws_scope.can_write(actor_for_canvas, cmeta, action=write_action):
                return _deny_forbidden("当前画布为只读模式，请另存为我的副本后编辑")
            # 公共模板或他人私有画布的内容覆盖写入（PUT），即使操作者具备维护/代管权限，也必须显式携带解锁头
            if path == f"api/canvases/{canvas_id}" and method.upper() == "PUT" and not is_personal_owner:
                if _header_get(headers, "x-enterprise-edit-unlock") != "1":
                    return _deny_forbidden("当前画布处于只读保护模式，请点击「一键做同款」创建个人副本后编辑")

    if path == "api/prompt-libraries" or path.startswith("api/prompt-libraries/"):
        prompt_denial = scope_filters.prompt_library_denial(user, path, method, _json_from_body(body), query_params)
        if prompt_denial is not None:
            return JSONResponse({"error": prompt_denial[1], "code": prompt_denial[0]}, status_code=prompt_denial[0])

    if path == "api/local-assets/folders" and method.upper() in {"POST", "PATCH"}:
        feature_denial = _feature_denial(user, FEATURE_LOCAL_ASSET_MANAGE)
        if feature_denial is not None:
            return feature_denial
        folder_denial = scope_filters.local_folder_denial(user, path, method, _json_from_body(body), query_params)
        if folder_denial is not None:
            return JSONResponse({"error": folder_denial[1], "code": folder_denial[0]}, status_code=folder_denial[0])

    conversation_id = _conversation_id_from_path(path) or _conversation_id_from_body(path, body)
    if conversation_id and not can_access_conversation(user, conversation_id):
        return _deny_not_found("对话不存在或无权限访问")

    canvas_task_id = _canvas_task_id_from_path(path)
    if canvas_task_id and not can_access_canvas_image_task(user, canvas_task_id):
        return _deny_not_found("生成任务不存在或无权限访问")

    task_query_denial = _task_query_denial_for_request(path, method, user, query_params, body)
    if task_query_denial is not None:
        return task_query_denial

    local_asset_manage_urls = _local_asset_resource_urls_from_body(path, body)
    for resource_url in local_asset_manage_urls:
        if not _can_manage_resource(user, resource_url):
            return _deny_not_found("资源不存在或无权限访问")
    if local_asset_manage_urls:
        _audit_local_asset_operation(user, path, method, local_asset_manage_urls)

    asset_library_denial = _asset_library_denial_for_user(user, path, method, query_params, body)
    if asset_library_denial is not None:
        return asset_library_denial

    asset_library_manage_urls = _asset_library_manage_urls_from_request(path, method, query_params, body)
    for resource_url in asset_library_manage_urls:
        if not _can_manage_resource(user, resource_url):
            return _deny_not_found("资源不存在或无权限访问")
    if asset_library_manage_urls:
        _audit_asset_library_operation(user, path, method, asset_library_manage_urls)

    for resource_url in _resource_urls_from_request(path, method, query_params, body):
        if not can_access_resource(user, resource_url):
            return _deny_not_found("资源不存在或无权限访问")

    if method.upper() == 'GET' and path == 'api/local-assets' and query_params and ('page_size' in query_params or 'cursor' in query_params):
        try:
            options = collection_query.query_options(query_params, actor=_user_id(user), source='uploads')
            collection_query.cursor_position(query_params.get('cursor'), options, ['uploads-live-v1'])
        except collection_query.QueryError as exc:
            return JSONResponse({'message': str(exc)}, status_code=exc.status)

    if method.upper() == 'GET' and path in {'api/history', 'api/asset-library'} and query_params and (
            'page_size' in query_params or 'cursor' in query_params or path == 'api/asset-library' and 'catalog' in query_params):
        return handle_collection_query(user, path, query_params)

    return None


# ── 后置拦截：响应过滤 & 数据记录 ────────────────────────

def filter_canvas_list(user: dict, data: dict) -> bool:
    canvas_list = data.get("canvases") if isinstance(data, dict) else None
    if not isinstance(canvas_list, list):
        return False
    admin = _is_admin(user)
    owned = set() if admin else edb.get_user_canvas_ids(_user_id(user))
    modified = False

    if 'unreadable_canvas_ids' in data:
        unreadable = data.pop('unreadable_canvas_ids')
        data['unreadable_canvas_count'] = sum(1 for cid in unreadable if admin or cid in owned)
        modified = True
    if admin:
        return modified
    filtered = []
    for canvas in canvas_list:
        if not isinstance(canvas, dict) or canvas.get("id") not in owned:
            continue
        item = dict(canvas)
        project_id = str(item.get("project") or DEFAULT_PROJECT_ID)
        if not can_access_project(user, project_id):
            # 旧画布可能引用未归属的全局项目。把它安全地呈现为当前用户的默认项目，
            # 直到管理员完成项目归属分配或用户下一次保存时迁回默认项目。
            item["project"] = DEFAULT_PROJECT_ID
        filtered.append(item)
    data["canvases"] = filtered
    return modified or len(filtered) != len(canvas_list) or filtered != canvas_list


def _owned_canvas_counts_by_project(user_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    if not _CANVAS_DATA_DIR.is_dir():
        return counts
    for path in _CANVAS_DATA_DIR.glob("*.json"):
        data = _load_json_file(path)
        if not isinstance(data, dict):
            continue
        canvas_id = str(data.get("id") or path.stem)
        if data.get("deleted_at"):
            continue
        if edb.get_canvas_owner(canvas_id) != user_id:
            continue
        project_id = str(data.get("project") or DEFAULT_PROJECT_ID)
        if edb.get_project_owner(project_id) != user_id and project_id != DEFAULT_PROJECT_ID:
            project_id = DEFAULT_PROJECT_ID
        counts[project_id] = counts.get(project_id, 0) + 1
    return counts


def filter_project_list(user: dict, data: dict) -> bool:
    """普通用户只看到自己的项目和按本人画布计数的虚拟默认项目。"""
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, list) or _is_admin(user):
        return False
    user_id = _user_id(user)
    owned_projects = edb.get_user_project_ids(user_id)
    include_counts = data.get("counts_included", True) is not False
    counts = _owned_canvas_counts_by_project(user_id) if include_counts else {}
    filtered: list[dict] = []
    has_default = False
    for project in projects:
        if not isinstance(project, dict):
            continue
        project_id = str(project.get("id") or "")
        if project_id == DEFAULT_PROJECT_ID:
            item = dict(project)
            if include_counts:
                item["canvas_count"] = counts.get(DEFAULT_PROJECT_ID, 0)
            else:
                item.pop("canvas_count", None)
            filtered.append(item)
            has_default = True
        elif project_id in owned_projects:
            item = dict(project)
            if include_counts:
                item["canvas_count"] = counts.get(project_id, 0)
            else:
                item.pop("canvas_count", None)
            filtered.append(item)
    if not has_default:
        default = {
            "id": DEFAULT_PROJECT_ID,
            "name": "默认项目",
            "order": 0,
            "created_at": 0,
            "updated_at": 0,
        }
        if include_counts:
            default["canvas_count"] = counts.get(DEFAULT_PROJECT_ID, 0)
        filtered.insert(0, default)
    data["projects"] = filtered
    return True


def _normalize_canvas_project_for_user(user: dict, data: Any) -> bool:
    if _is_admin(user) or not isinstance(data, dict):
        return False
    canvas = data.get("canvas") if isinstance(data.get("canvas"), dict) else None
    if not canvas:
        return False
    project_id = str(canvas.get("project") or DEFAULT_PROJECT_ID)
    if can_access_project(user, project_id):
        return False
    canvas["project"] = DEFAULT_PROJECT_ID
    return True


def _sync_admin_canvas_owner_from_persisted_project(
    user: dict,
    path: str,
    method: str,
) -> None:
    """管理员成功操作单个画布后，以落盘 JSON 的最终 project 同步 canvas owner。"""
    if not _is_admin(user) or method not in {"POST", "PUT"}:
        return
    canvas_id = _canvas_id_from_path(path)
    if not canvas_id:
        return
    if path not in {f"api/canvases/{canvas_id}/meta", f"api/canvases/{canvas_id}"}:
        return
    persisted_project_id = edb.get_canvas_project(canvas_id) or DEFAULT_PROJECT_ID
    if persisted_project_id == DEFAULT_PROJECT_ID:
        return
    target_owner = edb.get_project_owner(persisted_project_id)
    if not target_owner:
        return
    old_owner = edb.get_canvas_owner(canvas_id)
    if old_owner == target_owner:
        return
    try:
        edb.set_canvas_owner(canvas_id, target_owner)
        edb.log_action(
            _user_id(user),
            "admin_canvas_owner_synced_from_project",
            json.dumps({
                "canvas_id": canvas_id,
                "project_id": persisted_project_id,
                "old_owner": old_owner,
                "new_owner": target_owner,
            }, ensure_ascii=False),
        )
    except Exception as exc:
        print(
            "[enterprise] sync canvas owner to project failed: "
            f"canvas={canvas_id} project={persisted_project_id} error={exc}"
        )


def _user_lookup() -> dict[str, dict]:
    return {u["id"]: u for u in edb.list_users()}


def _conversation_record_for_response(record: dict, owner_map: dict, users: dict) -> dict:
    owner_id = owner_map.get(record["id"])
    owner_user = users.get(owner_id or "", {})
    item = {
        "id": record["id"],
        "title": record.get("title") or "新对话",
        "created_at": record.get("created_at") or 0,
        "updated_at": record.get("updated_at") or 0,
        "messages": [],
        "message_count": record.get("message_count") or 0,
        "enterprise_owner_id": owner_id,
        "enterprise_owner_username": owner_user.get("username", ""),
        "enterprise_owner_display_name": owner_user.get("display_name", ""),
        "enterprise_unowned": owner_id is None,
    }
    return item


def conversation_list_for_user(user: dict) -> list[dict]:
    owner_map = edb.get_all_conversation_owner_map()
    users = _user_lookup()
    records = edb.list_conversation_records()
    if _is_admin(user):
        return [_conversation_record_for_response(record, owner_map, users) for record in records]
    user_id = _user_id(user)
    return [
        _conversation_record_for_response(record, owner_map, users)
        for record in records
        if owner_map.get(record["id"]) == user_id
    ]


def filter_conversation_list(user: dict, data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    data["user_id"] = _user_id(user)
    data["conversations"] = conversation_list_for_user(user)
    return True


def _filter_resource_item_list(user: dict, items: list) -> tuple[list, bool]:
    filtered = []
    changed = False
    for item in items:
        if isinstance(item, dict):
            url = item.get("url") or item.get("src") or item.get("path") or item.get("output")
            resource_url = normalize_resource_url(str(url or ""))
            if _is_protected_resource(resource_url) and not can_access_resource(user, resource_url):
                changed = True
                continue
        filtered.append(item)
    return filtered, changed


def _is_owned_local_asset_item(user: dict, item: Any) -> bool:
    if _is_admin(user):
        return True
    if not isinstance(item, dict):
        return True
    url = item.get("url") or item.get("src") or item.get("path") or item.get("file")
    resource_url = normalize_resource_url(str(url or ""))
    if not resource_url:
        resource_url = _local_upload_resource_url(item.get("file") or item.get("path") or "")
    if not _is_protected_resource(resource_url):
        return True
    return edb.get_resource_owner(resource_url) == _user_id(user)


def _filter_local_asset_tree(user: dict, node: Any, keep_root: bool = False) -> tuple[Any, bool, int]:
    if not isinstance(node, dict):
        return node, False, 0
    changed = False
    source_items = node.get("items") if isinstance(node.get("items"), list) else []
    items = [item for item in source_items if _is_owned_local_asset_item(user, item)]
    changed = changed or len(items) != len(source_items)

    source_children = node.get("children") if isinstance(node.get("children"), list) else []
    children = []
    total = len(items)
    for child in source_children:
        filtered_child, child_changed, child_count = _filter_local_asset_tree(user, child, False)
        changed = changed or child_changed
        if child_count > 0:
            children.append(filtered_child)
            total += child_count
        else:
            changed = True

    next_node = dict(node)
    next_node["items"] = items
    next_node["children"] = children
    if next_node.get("count") != total:
        changed = True
    next_node["count"] = total
    if keep_root or total > 0:
        return next_node, changed, total
    return None, True, 0


def filter_local_assets(user: dict, data: Any) -> bool:
    if _is_admin(user) or not isinstance(data, dict):
        return False
    changed = False
    for key in ("items", "files", "assets", "results", "data"):
        value = data.get(key)
        if isinstance(value, list):
            filtered = [item for item in value if _is_owned_local_asset_item(user, item)]
            if len(filtered) != len(value):
                data[key] = filtered
                changed = True
    if isinstance(data.get("tree"), dict):
        filtered_tree, tree_changed, _count = _filter_local_asset_tree(user, data["tree"], True)
        data["tree"] = filtered_tree
        changed = changed or tree_changed
    return changed


def _recount_canvas_asset_categories(data: dict) -> None:
    items = data.get("items") if isinstance(data.get("items"), list) else []
    canvases = data.get("canvases") if isinstance(data.get("canvases"), list) else []
    by_kind_items: dict[str, int] = {"all": len(items)}
    by_kind_canvases: dict[str, int] = {"all": len(canvases)}
    for item in items:
        kind = str(item.get("canvas_kind") or "classic") if isinstance(item, dict) else "classic"
        by_kind_items[kind] = by_kind_items.get(kind, 0) + 1
    for canvas in canvases:
        kind = str(canvas.get("kind") or "classic") if isinstance(canvas, dict) else "classic"
        by_kind_canvases[kind] = by_kind_canvases.get(kind, 0) + 1
    for category in data.get("categories") or []:
        if not isinstance(category, dict):
            continue
        cid = str(category.get("id") or "all")
        category["count"] = by_kind_items.get(cid, 0)
        category["canvas_count"] = by_kind_canvases.get(cid, 0)


def filter_canvas_assets(user: dict, data: dict) -> bool:
    if not isinstance(data, dict) or _is_admin(user):
        return False
    owned = edb.get_user_canvas_ids(_user_id(user))
    changed = False
    canvases = data.get("canvases")
    if isinstance(canvases, list):
        filtered = [c for c in canvases if isinstance(c, dict) and c.get("id") in owned]
        changed = changed or len(filtered) != len(canvases)
        data["canvases"] = filtered
    items = data.get("items")
    if isinstance(items, list):
        filtered = [
            item for item in items
            if isinstance(item, dict) and item.get("canvas_id") in owned
        ]
        changed = changed or len(filtered) != len(items)
        data["items"] = filtered
    if changed:
        _recount_canvas_asset_categories(data)
    return changed


def filter_resource_collections(user: dict, data: Any) -> bool:
    if _is_admin(user) or not isinstance(data, dict):
        return False
    changed = False
    for key in ("items", "assets", "files", "results", "data"):
        value = data.get(key)
        if isinstance(value, list):
            filtered, did_change = _filter_resource_item_list(user, value)
            if did_change:
                data[key] = filtered
                changed = True
    return changed


def _is_owned_asset_library_item(user: dict, item: Any, ownership=None) -> bool:
    if _is_admin(user):
        return True
    return _asset_library_item_owner(item, ownership) == _user_id(user)


def _asset_library_category_visible(user: dict, library_id: str, library_owner: Optional[str], category: dict, ownership=None) -> bool:
    if _is_admin(user):
        return True
    category_id = str(category.get("id") or "")
    user_id = _user_id(user)
    category_owner = _asset_object_owner("category", category_id, ownership)
    if category_owner == user_id:
        return True
    if library_owner == user_id and not category_owner:
        return True
    return _is_system_asset_category(library_id, category_id, ownership)


def _filter_asset_library_category_for_user(
    user: dict,
    library_id: str,
    library_owner: Optional[str],
    category: Any,
    ownership=None,
) -> Optional[dict]:
    if not isinstance(category, dict):
        return None
    visible = _asset_library_category_visible(user, library_id, library_owner, category, ownership)
    source_items = category.get("items") if isinstance(category.get("items"), list) else []
    items = [item for item in source_items if _is_owned_asset_library_item(user, item, ownership)]
    if not visible and not items:
        return None
    if not visible:
        return None
    next_category = dict(category)
    next_category["items"] = items
    return next_category


def _default_asset_library_shell(root: dict, user: dict, ownership=None) -> dict:
    default = _find_asset_library_library(root, "default")
    categories = []
    if isinstance(default, dict):
        for category in default.get("categories") or []:
            if not isinstance(category, dict):
                continue
            if not _is_system_asset_category("default", str(category.get("id") or ""), ownership):
                continue
            filtered = _filter_asset_library_category_for_user(user, "default", None, category, ownership)
            if filtered:
                categories.append(filtered)
    if not categories:
        categories = [
            {"id": "characters", "name": "角色", "type": "image", "items": []},
            {"id": "scenes", "name": "场景", "type": "image", "items": []},
            {"id": "workflows", "name": "工作流", "type": "workflow", "items": []},
        ]
    return {
        "id": "default",
        "name": str((default or {}).get("name") or "默认资产库"),
        "type": "asset",
        "categories": categories,
    }


def _filter_asset_library_library_for_user(user: dict, library: Any, ownership=None) -> Optional[dict]:
    if not isinstance(library, dict):
        return None
    library_id = str(library.get("id") or "")
    user_id = _user_id(user)
    library_owner = _asset_object_owner("library", library_id, ownership)
    library_visible = library_owner == user_id or _is_system_asset_library(library_id)
    categories = []
    for category in library.get("categories") or []:
        filtered = _filter_asset_library_category_for_user(user, library_id, library_owner, category, ownership)
        if filtered is not None:
            categories.append(filtered)
    if not library_visible and not categories:
        return None
    if not library_visible:
        return None
    next_library = dict(library)
    next_library["categories"] = categories
    return next_library


def filter_asset_library(user: dict, data: Any, ownership=None) -> bool:
    if _is_admin(user) or not isinstance(data, dict):
        return False
    if ownership is None:
        ownership = edb.asset_library_ownership_snapshot()
    root = data.get("library") if isinstance(data.get("library"), dict) else data
    if not isinstance(root, dict):
        return False
    libraries = root.get("libraries")
    if isinstance(libraries, list):
        filtered_libraries = []
        for library in libraries:
            filtered = _filter_asset_library_library_for_user(user, library, ownership)
            if filtered is not None:
                filtered_libraries.append(filtered)
        if not filtered_libraries:
            filtered_libraries.append(_default_asset_library_shell(root, user, ownership))
        active_library_id = str(root.get("active_library_id") or "")
        if not any(str(lib.get("id") or "") == active_library_id for lib in filtered_libraries):
            active_library_id = str(filtered_libraries[0].get("id") or "default")
        root["libraries"] = filtered_libraries
        root["active_library_id"] = active_library_id
        active = next((lib for lib in filtered_libraries if str(lib.get("id") or "") == active_library_id), filtered_libraries[0])
        root["categories"] = active.get("categories") if isinstance(active.get("categories"), list) else []
        return True
    if isinstance(root.get("categories"), list):
        shell = _default_asset_library_shell({"libraries": [{"id": "default", "categories": root.get("categories")}]}, user, ownership)
        root["categories"] = shell["categories"]
        return True
    return False


def record_resource_urls_for_user(user_id: str, source: str, data: Any) -> None:
    if not user_id:
        return
    try:
        edb.record_resource_owners(user_id, _extract_local_resource_urls(data), source)
    except Exception as exc:
        print(f"[企业版] 批量记录资源归属失败: user={user_id} error={exc}")


def _record_resource_owner_safe(user_id: str, resource_url: str, source: str) -> None:
    if not user_id:
        return
    normalized = normalize_resource_url(resource_url)
    if not _is_protected_resource(normalized):
        return
    try:
        edb.record_resource_owner(user_id, normalized, source)
    except Exception as exc:
        print(f"[enterprise] record resource owner failed: user={user_id} resource={normalized} error={exc}")


def _comfy_input_names_from_response(path: str, data: Any) -> set[str]:
    names: set[str] = set()
    if path == "api/upload" and isinstance(data, dict):
        files = data.get("files")
        if isinstance(files, list):
            for item in files:
                if isinstance(item, dict):
                    name = str(item.get("comfy_name") or item.get("name") or "").strip()
                    if name:
                        names.add(name)
    elif path == "api/comfyui/upload-base64" and isinstance(data, dict):
        name = str(data.get("name") or data.get("comfy_name") or "").strip()
        if name:
            names.add(name)
    return names


def _record_comfy_input_response_resources(user_id: str, path: str, data: Any) -> bool:
    if path not in _COMFY_INPUT_RESPONSE_PATHS:
        return False
    for name in _comfy_input_names_from_response(path, data):
        resource_url = _input_resource_url_from_name(name)
        _record_resource_owner_safe(user_id, resource_url, f"{path}:comfy_input")
    return True


def _owner_for_existing_resource(user: dict, resource_url: str) -> str:
    owner = edb.get_resource_owner(normalize_resource_url(resource_url))
    if owner:
        return owner
    return "" if _is_admin(user) else _user_id(user)


def _record_local_asset_response_resources(user: dict, path: str, body: bytes | None, data: Any) -> bool:
    if path not in _LOCAL_ASSET_RESPONSE_PATHS and not path.startswith("api/local-assets/"):
        return False
    user_id = _user_id(user)
    if path in {"api/local-assets/upload", "api/local-assets/import-urls"}:
        record_resource_urls_for_user(user_id, path, data)
        return True

    payload = _json_from_body(body)
    if not isinstance(payload, dict):
        return True

    if path == "api/local-assets/items":
        old_url = _local_upload_resource_url(payload.get("path"))
        owner = _owner_for_existing_resource(user, old_url)
        if owner and isinstance(data, dict):
            item = data.get("item")
            new_url = normalize_resource_url(str((item or {}).get("url") or "")) if isinstance(item, dict) else ""
            _record_resource_owner_safe(owner, new_url, f"{path}:rename")
        return True

    if path == "api/local-assets/move":
        names = payload.get("names")
        folder = _clean_relative_path(str(payload.get("folder") or ""))
        if isinstance(names, list):
            for name in names:
                old_url = _local_upload_resource_url(name)
                owner = _owner_for_existing_resource(user, old_url)
                if not owner:
                    continue
                base = os.path.basename(_clean_relative_path(str(name or "")))
                if not base:
                    continue
                new_rel = f"{folder}/{base}".lstrip("/") if folder else base
                _record_resource_owner_safe(owner, _local_upload_resource_url(new_rel), f"{path}:move")
        return True

    return True


def _asset_library_new_items_from_response(path: str, data: Any) -> list[dict]:
    if path not in _ASSET_LIBRARY_NEW_ITEM_PATHS or not isinstance(data, dict):
        return []
    if path in {"api/asset-library/items", "api/canvas-workflows/export-to-library"}:
        item = data.get("item")
        return [item] if isinstance(item, dict) else []
    items = data.get("items")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _asset_library_parent_for_item(data: Any, item_id: str) -> tuple[str, str]:
    library_id, category_id, _item = _find_asset_library_item(data, item_id)
    return library_id, category_id


def _asset_library_updated_at(data: Any) -> int:
    if isinstance(data, dict):
        for candidate in (
            data.get("updated_at"),
            (data.get("library") or {}).get("updated_at") if isinstance(data.get("library"), dict) else None,
        ):
            try:
                value = int(float(candidate or 0))
            except Exception:
                value = 0
            if value:
                return value
    return 0


def _record_asset_library_category_owner_safe(
    user_id: str,
    category: Any,
    library_id: str,
    source: str,
) -> None:
    if not isinstance(category, dict):
        return
    category_id = str(category.get("id") or "").strip()
    if not category_id:
        return
    try:
        edb.record_asset_object_owner(
            user_id,
            "category",
            category_id,
            parent_library_id=library_id,
            source=source,
        )
    except Exception as exc:
        print(f"[enterprise] record asset category owner failed: user={user_id} category={category_id} error={exc}")


def _record_asset_library_item_owner_safe(
    user_id: str,
    item: Any,
    library_id: str,
    category_id: str,
    source: str,
) -> None:
    if not isinstance(item, dict):
        return
    item_id = str(item.get("id") or "").strip()
    if not item_id:
        return
    resource_url = _asset_library_item_resource_url(item)
    try:
        edb.record_asset_object_owner(
            user_id,
            "item",
            item_id,
            parent_library_id=library_id,
            parent_category_id=category_id,
            resource_url=resource_url,
            source=source,
        )
    except Exception as exc:
        print(f"[enterprise] record asset item owner failed: user={user_id} item={item_id} error={exc}")
    _record_resource_owner_safe(user_id, resource_url, f"{source}:asset_library")


def _record_asset_library_object_owners_from_response(
    user: dict,
    path: str,
    method: str,
    body: bytes | None,
    data: Any,
) -> None:
    if not isinstance(data, dict):
        return
    user_id = _user_id(user)
    payload = _json_from_body(body)
    payload = payload if isinstance(payload, dict) else {}
    library_data = data.get("library") if isinstance(data.get("library"), dict) else data
    source = f"{path}:{method.lower()}"

    v5_ready = ws_scope.is_v5_ready()
    actor = ws_scope.resolve_actor_context(user) if v5_ready else None

    if path == "api/asset-library/libraries" and method.upper() == "POST":
        library = data.get("asset_library")
        if isinstance(library, dict):
            library_id = str(library.get("id") or "").strip()
            if library_id:
                req_scope, req_dept = scope_filters._scope_from_request(payload, None)
                if req_scope == "department" and not req_dept and actor is not None:
                    req_dept = actor.department_id
                if req_scope == "personal":
                    edb.record_asset_object_owner(user_id, "library", library_id, source=source)
                    for category in library.get("categories") or []:
                        _record_asset_library_category_owner_safe(user_id, category, library_id, source)
                if v5_ready:
                    ws_scope.set_asset_scope(
                        "library",
                        library_id,
                        scope=req_scope,
                        department_id=req_dept,
                        owner_user_id=user_id if req_scope == "personal" else "",
                        contributor_user_id=user_id,
                        source=source,
                    )
                    for category in library.get("categories") or []:
                        if isinstance(category, dict) and category.get("id"):
                            ws_scope.set_asset_scope(
                                "category",
                                str(category["id"]),
                                scope=req_scope,
                                department_id=req_dept,
                                owner_user_id=user_id if req_scope == "personal" else "",
                                contributor_user_id=user_id,
                                parent_library_id=library_id,
                                source=source,
                            )
        return

    if path == "api/asset-library/categories" and method.upper() == "POST":
        category = data.get("category")
        library_id = str(payload.get("library_id") or "").strip()
        if not library_id and isinstance(category, dict):
            library_id, _category = _find_asset_library_category(library_data, str(category.get("id") or ""))
        lib_meta = ws_scope.get_asset_scope("library", library_id) if (v5_ready and library_id and not _is_system_asset_library(library_id)) else ws_scope.ScopeMeta(scope="personal", owner_user_id=user_id)
        if lib_meta.scope == "personal":
            _record_asset_library_category_owner_safe(user_id, category, library_id, source)
        if v5_ready and isinstance(category, dict) and category.get("id"):
            ws_scope.set_asset_scope(
                "category",
                str(category["id"]),
                scope=lib_meta.scope,
                department_id=lib_meta.department_id,
                owner_user_id=lib_meta.owner_user_id if lib_meta.scope == "personal" else "",
                contributor_user_id=user_id,
                parent_library_id=library_id,
                source=source,
            )
        return

    if path == "api/asset-library/items/move" and method.upper() == "POST":
        target_library_id = str(payload.get("target_library_id") or payload.get("library_id") or "").strip()
        target_category_id = str(payload.get("target_category_id") or "").strip()
        target_lib_meta = ws_scope.get_asset_scope("library", target_library_id) if (v5_ready and target_library_id and not _is_system_asset_library(target_library_id)) else ws_scope.ScopeMeta(scope="personal", owner_user_id=user_id)
        for item_id in _asset_library_item_ids_from_payload(payload):
            library_id = target_library_id
            category_id = target_category_id
            if not library_id or not category_id:
                found_library, found_category = _asset_library_parent_for_item(library_data, item_id)
                library_id = library_id or found_library
                category_id = category_id or found_category
            edb.update_asset_object_parent(
                "item",
                item_id,
                parent_library_id=library_id,
                parent_category_id=category_id,
            )
            if v5_ready:
                ws_scope.set_asset_scope(
                    "item",
                    item_id,
                    scope=target_lib_meta.scope,
                    department_id=target_lib_meta.department_id,
                    owner_user_id=user_id if target_lib_meta.scope == "personal" else "",
                    contributor_user_id=user_id,
                    parent_library_id=library_id,
                    parent_category_id=category_id,
                    source=source,
                )
        return

    if path in {"api/asset-library/items/delete"} and method.upper() == "POST":
        for item_id in _asset_library_item_ids_from_payload(payload):
            edb.remove_asset_object_mapping("item", item_id)
            if v5_ready:
                ws_scope.delete_asset_scope("item", item_id)
        return

    item_id = _asset_library_item_id_from_path(path)
    if item_id and method.upper() == "DELETE":
        edb.remove_asset_object_mapping("item", item_id)
        if v5_ready:
            ws_scope.delete_asset_scope("item", item_id)
        return

    parts = path.split("/")
    if len(parts) >= 4 and parts[:3] == ["api", "asset-library", "categories"] and method.upper() == "DELETE":
        edb.remove_asset_object_mapping("category", parts[3])
        if v5_ready:
            ws_scope.delete_asset_scope("category", parts[3])
        return
    if len(parts) >= 4 and parts[:3] == ["api", "asset-library", "libraries"] and method.upper() == "DELETE":
        edb.remove_asset_object_mapping("library", parts[3])
        if v5_ready:
            ws_scope.delete_asset_scope("library", parts[3])
        return

    for item in _asset_library_new_items_from_response(path, data):
        item_id = str(item.get("id") or "").strip()
        library_id = str(payload.get("library_id") or "").strip()
        category_id = str(payload.get("category_id") or "").strip()
        if item_id and (not library_id or not category_id):
            found_library, found_category = _asset_library_parent_for_item(library_data, item_id)
            library_id = library_id or found_library
            category_id = category_id or found_category
        target_meta = ws_scope.get_asset_scope("library", library_id) if (v5_ready and library_id and not _is_system_asset_library(library_id)) else ws_scope.ScopeMeta(scope="personal", owner_user_id=user_id)
        if target_meta.scope == "personal":
            _record_asset_library_item_owner_safe(user_id, item, library_id, category_id, source)
        if v5_ready and item_id:
            res_url = _asset_library_item_resource_url(item)
            ws_scope.set_asset_scope(
                "item",
                item_id,
                scope=target_meta.scope,
                department_id=target_meta.department_id,
                owner_user_id=user_id if target_meta.scope == "personal" else "",
                contributor_user_id=user_id,
                parent_library_id=library_id,
                parent_category_id=category_id,
                resource_url=res_url,
                source=source,
            )
            if target_meta.scope in {"department", "company"} and res_url:
                ws_scope.grant_resource_scope([res_url], target_meta.scope, department_id=target_meta.department_id, granted_by=user_id)


def _record_asset_library_response_resources(user: dict, path: str, method: str, body: bytes | None, data: Any) -> bool:
    if not (
        path.startswith("api/asset-library/")
        or path in {"api/shared-folders/import", "api/canvas-workflows/export-to-library"}
    ):
        return False
    _record_asset_library_object_owners_from_response(user, path, method, body, data)
    return True


def _task_status_from_data(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("status", "task_status", "taskStatus"):
        value = data.get(key)
        if value:
            return str(value)
    nested = data.get("data")
    if isinstance(nested, dict):
        for key in ("status", "task_status", "taskStatus"):
            value = nested.get(key)
            if value:
                return str(value)
    return ""


def _record_task_owner_safe(
    user_id: str,
    task_type: str,
    task_id: str,
    source: str,
    canvas_id: str = "",
    workflow_id: str = "",
    upstream_task_id: str = "",
    resource_url: str = "",
    status: str = "",
) -> None:
    try:
        edb.record_task_owner(
            user_id,
            task_type,
            task_id,
            source=source,
            canvas_id=canvas_id,
            workflow_id=workflow_id,
            upstream_task_id=upstream_task_id,
            resource_url=resource_url,
            status=status,
        )
    except Exception as exc:
        print(f"[enterprise] record task owner failed: user={user_id} type={task_type} task={task_id} error={exc}")


def _canvas_task_output_urls(data: Any, *, direct=False) -> list[str]:
    from enterprise.generation_tasks import result_items
    if not isinstance(data, dict):
        return []
    record = {"result": data} if direct and "result" not in data else data
    return [item["url"] for item in result_items(record, normalize_url=normalize_resource_url)]


def _record_task_response_resources(
    user: dict,
    path: str,
    task_type: str,
    task_id: str,
    data: Any,
    *,
    output_urls: list[str] | None = None,
) -> None:
    task_id = str(task_id or "").strip()
    if not task_id:
        return
    if output_urls is not None:
        owner = edb.get_canvas_image_task_owner(task_id)
    else:
        owner = edb.get_task_owner(task_type, task_id)
        if not owner and task_type != TASK_TYPE_PROVIDER_IMAGE:
            owner = task_owner_for_id(task_id)
        if not owner and not _is_admin(user):
            owner = _user_id(user)
    if not owner:
        return
    urls = output_urls if output_urls is not None else list(_extract_local_resource_urls(data))
    record_resource_urls_for_user(owner, f"task:{task_type}:{path}", urls)
    for resource_url in urls:
        _record_task_owner_safe(
            owner,
            task_type,
            task_id,
            path,
            resource_url=resource_url,
            status=_task_status_from_data(data),
        )
    if output_urls is None or (output_urls and task_type != TASK_TYPE_CANVAS_LLM):
        record_history_payload_for_user_id(owner, path, data, output_urls=output_urls)


def _record_generic_task_owners_from_response(
    user: dict,
    path: str,
    method: str,
    data: Any,
    request_body: bytes | None,
) -> None:
    if method.upper() not in {"POST", "GET"} or not isinstance(data, dict):
        return
    user_id = _user_id(user)
    if not user_id:
        return
    status = _task_status_from_data(data)
    canvas_id = _canvas_id_from_body(request_body)
    workflow_id = _workflow_id_from_body(request_body)
    task_ids = _task_ids_from_value(data)
    body_task_id = _first_task_id_from_body(request_body)

    def record_all(task_type: str, source: str, ids: list[str], owner_id: str = "") -> None:
        target_user_id = owner_id or user_id
        for task_id in ids:
            _record_task_owner_safe(
                target_user_id,
                task_type,
                task_id,
                source,
                canvas_id=canvas_id,
                workflow_id=workflow_id,
                status=status,
            )

    if path == "api/runninghub/submit" and method.upper() == "POST":
        record_all(TASK_TYPE_RUNNINGHUB, path, task_ids)
        return
    if path == "api/runninghub/workflow-submit" and method.upper() == "POST":
        record_all(TASK_TYPE_RUNNINGHUB, path, task_ids)
        return
    if path == "api/canvas-video" and method.upper() == "POST":
        record_all(TASK_TYPE_CANVAS_VIDEO, path, task_ids)
        return
    if path == "api/angle/generate" and method.upper() == "POST":
        record_all(TASK_TYPE_ANGLE, path, task_ids)
        return
    if path == "api/angle/poll_status" and method.upper() == "POST" and body_task_id:
        owner = task_owner_for_id(body_task_id, [TASK_TYPE_ANGLE]) or ("" if _is_admin(user) else user_id)
        if owner:
            _record_task_owner_safe(owner, TASK_TYPE_ANGLE, body_task_id, path, status=status)
        return
    if path == "api/ms/generate" and method.upper() == "POST":
        record_all(TASK_TYPE_MODELSCOPE, path, task_ids)
        return
    if path in {"api/generate", "generate"} and method.upper() == "POST":
        record_all(TASK_TYPE_COMFY_GENERATE, path, task_ids)
        return
    if path == "api/online-image" and method.upper() == "POST":
        record_all(TASK_TYPE_PROVIDER_IMAGE, path, task_ids)
        return
    if path == "api/image-task-query" and method.upper() == "POST" and body_task_id:
        owner = task_owner_for_id(body_task_id, _IMAGE_TASK_QUERY_TYPES) or ("" if _is_admin(user) else user_id)
        if owner:
            _record_task_owner_safe(owner, TASK_TYPE_PROVIDER_IMAGE, body_task_id, path, status=status)


def _record_query_task_response_resources(
    user: dict,
    path: str,
    method: str,
    data: Any,
    query_params: Optional[Mapping[str, Any]],
    request_body: bytes | None,
) -> None:
    method = method.upper()
    if path == "api/runninghub/query" and method == "GET":
        task_id = _query_get(query_params, "taskId") or _query_get(query_params, "task_id")
        _record_task_response_resources(user, path, TASK_TYPE_RUNNINGHUB, task_id, data)
        return
    if path == "api/image-task-query" and method == "POST":
        task_id = _first_task_id_from_body(request_body)
        _record_task_response_resources(user, path, TASK_TYPE_PROVIDER_IMAGE, task_id, data)
        return
    if path == "api/angle/poll_status" and method == "POST":
        task_id = _first_task_id_from_body(request_body)
        _record_task_response_resources(user, path, TASK_TYPE_ANGLE, task_id, data)


def record_resources_from_data(user: dict, path: str, method: str, data: Any, request_body: bytes | None = None) -> None:
    if method.upper() == "POST" and path.endswith("/reconcile"):
        task_type = {"api/canvas-llm-tasks": TASK_TYPE_CANVAS_LLM, "api/canvas-image-tasks": TASK_TYPE_CANVAS_IMAGE,
                     "api/canvas-video-tasks": TASK_TYPE_CANVAS_VIDEO}.get(path.rsplit("/", 2)[0])
        if task_type:
            # A reconcile response can be the result itself instead of a receipt envelope.
            _record_task_response_resources(user, path, task_type, _canvas_task_id_from_path(path), data,
                                            output_urls=_canvas_task_output_urls(data, direct=True))
            return
    if (
        method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
        and _record_asset_library_response_resources(user, path, method, request_body, data)
    ):
        return
    if method.upper() not in {"POST", "PUT", "PATCH"}:
        return
    if _record_comfy_input_response_resources(_user_id(user), path, data):
        return
    if _record_local_asset_response_resources(user, path, request_body, data):
        return
    record_resource_urls_for_user(_user_id(user), path, data)


def record_event_stream_ownership(user: dict, path: str, method: str, response_body: bytes) -> None:
    """从上游 SSE 响应中提取新建对话归属；不修改响应体。"""
    if path != "api/chat/stream" or method.upper() != "POST":
        return
    try:
        text = response_body.decode("utf-8", errors="ignore")
    except Exception:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except Exception:
            continue
        conv_obj = event.get("conversation") if isinstance(event, dict) else None
        if isinstance(conv_obj, dict) and conv_obj.get("id"):
            try:
                edb.record_conversation_owner(_user_id(user), conv_obj["id"])
            except Exception as exc:
                print(f"[企业版] 记录流式对话归属失败: user={_user_id(user)} conversation={conv_obj.get('id')} error={exc}")
        record_resources_from_data(user, path, method, event)


async def post_process(
    path: str,
    method: str,
    status_code: int,
    response_body: bytes,
    content_type: str,
    user: dict,
    request_body: bytes | None = None,
    query_params: Optional[Mapping[str, Any]] = None,
) -> Tuple[bytes, dict]:
    notifications = []
    result = await run_in_threadpool(
        _post_process_sync, path, method, status_code, response_body,
        content_type, user, request_body, query_params, notifications,
    )
    # WebSocket sends belong to the original ASGI loop, not the worker thread.
    for kind, payload in notifications:
        if kind == "asset_library":
            if isinstance(payload, tuple):
                updated_at_val, b_scope, b_dept = payload
                await enterprise_ws.broadcast_asset_library_updated(user, updated_at_val, scope=b_scope, department_id=b_dept)
            else:
                await enterprise_ws.broadcast_asset_library_updated(user, payload)
        elif kind == "workspace_event":
            ev_type, b_scope, b_dept = payload
            await enterprise_ws.broadcast_workspace_event(ev_type, user=user, scope=b_scope, department_id=b_dept)
        else:
            await enterprise_ws.broadcast_new_image(user, payload)
    return result


def _post_process_sync(
    path: str,
    method: str,
    status_code: int,
    response_body: bytes,
    content_type: str,
    user: dict,
    request_body: bytes | None,
    query_params: Optional[Mapping[str, Any]],
    notifications: list,
) -> Tuple[bytes, dict]:
    """
    返回 (处理后的 body bytes, 需要覆盖的响应头 dict)
    """
    is_admin = _is_admin(user)
    is_success = 200 <= status_code < 300

    # SSE 响应不改体，但仍可记录新建对话归属。
    if "text/event-stream" in content_type:
        if is_success:
            record_event_stream_ownership(user, path, method, response_body)
        return response_body, {}

    # 非 JSON 响应直接透传
    if "application/json" not in content_type:
        return response_body, {}

    # 解析 JSON
    try:
        data = json.loads(response_body)
    except Exception:
        return response_body, {}

    if not is_success:
        return response_body, {}

    if path == 'api/canvas-assets/context' and method == 'POST':
        # Read-only association lookup: never register task/resource ownership.
        filter_canvas_assets(user, data)
        encoded = json.dumps(data, ensure_ascii=False).encode('utf-8')
        return encoded, {'content-length': str(len(encoded))}

    modified = False
    data, sanitized_settings = sanitize_settings_response(user, path, method, data)
    modified = sanitized_settings or modified

    # ── 企业首页项目信息治理 ───────────────────────────────
    # 上游 app-info 的 repo_url 指向上游仓库；企业版首页应默认指向企业仓库。
    # 普通用户不应获得上游更新源信息，避免前端兜底检测显示上游更新入口。
    if path == "api/app-info" and isinstance(data, dict):
        can_update = bool(ENTERPRISE_UPDATE_ENABLED and edb.can_use_feature(user, FEATURE_SYSTEM_UPDATE))
        data["repo_url"] = ENTERPRISE_REPO_URL
        data["enterprise"] = {
            "repo_url": ENTERPRISE_REPO_URL,
            "update_enabled": can_update,
            "hide_upstream_author": bool(ENTERPRISE_HIDE_UPSTREAM_AUTHOR or not is_admin),
            "is_admin": is_admin,
        }
        if not can_update:
            data["version_url"] = ""
            data["tree_url"] = ""
            data["sources"] = {}
            data["update_notes"] = {}
        modified = True

    # ── 记录新画布的归属 ──────────────────────────────────
    # POST /api/canvases → {"canvas": {"id": "..."}}
    if path == "api/canvases" and method == "POST" and status_code in (200, 201):
        canvas_obj = data.get("canvas") if isinstance(data, dict) else None
        if isinstance(canvas_obj, dict) and "id" in canvas_obj:
            try:
                req_payload = _json_from_body(request_body)
                req_scope, req_dept = scope_filters._scope_from_request(req_payload, query_params)
                cid = str(canvas_obj["id"])
                if ws_scope.is_v5_ready():
                    actor = ws_scope.resolve_actor_context(user)
                    if req_scope == "personal":
                        proj_id = str(canvas_obj.get("project") or "")
                        if proj_id and proj_id != DEFAULT_PROJECT_ID:
                            pmeta = ws_scope.get_project_scope(proj_id)
                            if pmeta.scope in {"department", "company"}:
                                req_scope, req_dept = pmeta.scope, pmeta.department_id
                    if req_scope == "department" and not req_dept:
                        req_dept = actor.department_id
                    ws_scope.set_canvas_scope(
                        cid,
                        scope=req_scope,
                        department_id=req_dept,
                        owner_user_id=_user_id(user) if req_scope == "personal" else "",
                        contributor_user_id=_user_id(user),
                    )
                else:
                    edb.record_canvas_owner(_user_id(user), cid)
                edb.log_action(_user_id(user), "create_canvas", cid)
            except Exception as exc:
                print(f"[企业版] 记录画布归属失败: user={_user_id(user)} canvas={canvas_obj.get('id')} error={exc}")

    if path == "api/projects" and method == "POST" and status_code in (200, 201):
        project_obj = data.get("project") if isinstance(data, dict) else None
        if isinstance(project_obj, dict) and project_obj.get("id"):
            try:
                pid = str(project_obj["id"])
                req_payload = _json_from_body(request_body)
                req_scope, req_dept = scope_filters._scope_from_request(req_payload, query_params)
                if ws_scope.is_v5_ready():
                    actor = ws_scope.resolve_actor_context(user)
                    if req_scope == "department" and not req_dept:
                        req_dept = actor.department_id
                    ws_scope.set_project_scope(
                        pid,
                        scope=req_scope,
                        department_id=req_dept,
                        owner_user_id=_user_id(user) if req_scope == "personal" else "",
                        contributor_user_id=_user_id(user),
                    )
                else:
                    edb.record_project_owner(_user_id(user), pid)
                edb.log_action(_user_id(user), "project_created", pid)
            except Exception as exc:
                print(f"[enterprise] record project owner failed: user={_user_id(user)} project={project_obj.get('id')} error={exc}")

    deleted_project_id = _project_id_from_path(path)
    if deleted_project_id and method == "DELETE" and status_code in (200, 201, 204):
        ws_scope.delete_project_scope(deleted_project_id)

    purged_canvas_id = _canvas_id_from_path(path)
    if purged_canvas_id and path.endswith("/purge") and method == "DELETE" and status_code in (200, 201, 204):
        ws_scope.delete_canvas_scope(purged_canvas_id)

    # ── 记录新对话的归属 ──────────────────────────────────
    # POST /api/conversations / api/chat* → {"conversation": {"id": "..."}}
    if path in {"api/conversations", "api/chat", "api/chat/agent"} and method == "POST" and status_code in (200, 201):
        conv_obj = data.get("conversation") if isinstance(data, dict) else None
        if isinstance(conv_obj, dict) and conv_obj.get("id"):
            try:
                edb.record_conversation_owner(_user_id(user), conv_obj["id"])
            except Exception as exc:
                print(f"[企业版] 记录对话归属失败: user={_user_id(user)} conversation={conv_obj.get('id')} error={exc}")

    if path in {"api/canvas-image-tasks", "api/canvas-comfy-tasks", "api/canvas-video-tasks", "api/canvas-llm-tasks"} and method == "POST" and status_code in (200, 201):
        task_id = str(data.get("task_id") or "") if isinstance(data, dict) else ""
        if task_id:
            task_type = {"api/canvas-image-tasks": TASK_TYPE_CANVAS_IMAGE, "api/canvas-comfy-tasks": TASK_TYPE_CANVAS_COMFY, "api/canvas-video-tasks": TASK_TYPE_CANVAS_VIDEO, "api/canvas-llm-tasks": TASK_TYPE_CANVAS_LLM}[path]
            try:
                edb.record_canvas_image_task_owner(_user_id(user), task_id)
                _record_task_owner_safe(
                    _user_id(user),
                    task_type,
                    task_id,
                    path,
                    canvas_id=_canvas_id_from_body(request_body),
                    status=str(data.get("status") or ""),
                )
            except Exception as exc:
                print(f"[enterprise] record canvas image task owner failed: user={_user_id(user)} task={task_id} error={exc}")

    canvas_task_id = _canvas_task_id_from_path(path)
    if canvas_task_id and method == "GET" and status_code == 200:
        task_owner = edb.get_canvas_image_task_owner(canvas_task_id)
        if task_owner:
            output_urls = _canvas_task_output_urls(data)
            record_resource_urls_for_user(task_owner, path, output_urls)
            upstream_task_id = str(data.get("upstream_task_id") or "") if isinstance(data, dict) else ""
            if upstream_task_id and not path.startswith(("api/canvas-video-tasks/", "api/canvas-llm-tasks/")):
                _record_task_owner_safe(
                    task_owner,
                    TASK_TYPE_PROVIDER_IMAGE,
                    upstream_task_id,
                    path,
                    upstream_task_id=upstream_task_id,
                    status=str(data.get("status") or ""),
                )
            if output_urls and not path.startswith("api/canvas-llm-tasks/") and str(data.get("status") or "").lower() == "succeeded":
                record_history_payload_for_user_id(task_owner, path, data, output_urls=output_urls)

    if status_code in (200, 201):
        _record_generic_task_owners_from_response(user, path, method, data, request_body)
        _record_query_task_response_resources(user, path, method, data, query_params, request_body)
        record_resources_from_data(user, path, method, data, request_body)
        record_generated_history_for_user(user, path, method, data)
        if enterprise_ws.is_asset_library_write(path, method):
            b_scope, b_dept = "personal", ""
            if ws_scope.is_v5_ready():
                req_payload = _json_from_body(request_body)
                b_scope, b_dept = scope_filters._scope_from_request(req_payload, query_params)
                if b_scope == "personal" and isinstance(req_payload, dict):
                    lib_ref = str(req_payload.get("target_library_id") or req_payload.get("library_id") or "")
                    if lib_ref and not _is_system_asset_library(lib_ref):
                        lmeta = ws_scope.get_asset_scope("library", lib_ref)
                        b_scope, b_dept = lmeta.scope, lmeta.department_id
            notifications.append(("asset_library", (_asset_library_updated_at(data), b_scope, b_dept)))
        if (path == "api/prompt-libraries" or path.startswith("api/prompt-libraries/")) and method in {"POST", "PATCH", "DELETE"}:
            p_scope, p_dept = scope_filters.record_prompt_library_write(user, path, method, _json_from_body(request_body), query_params, data)
            notifications.append(("workspace_event", ("prompt_library_updated", p_scope, p_dept)))
        if path == "api/local-assets/folders" and method in {"POST", "PATCH"} and ws_scope.is_v5_ready():
            req_payload = _json_from_body(request_body) or {}
            if method == "POST":
                created_path = str(data.get("path") or data.get("folder") or req_payload.get("path") or "")
                if not created_path and isinstance(req_payload, dict):
                    parent = ws_scope.normalize_local_folder_path(str(req_payload.get("parent") or ""))
                    fname = str(req_payload.get("name") or "").strip("/")
                    created_path = f"{parent}/{fname}".strip("/") if fname else parent
                f_scope, f_dept = scope_filters._scope_from_request(req_payload, query_params)
                actor_f = ws_scope.resolve_actor_context(user)
                if created_path:
                    inferred = ws_scope.infer_local_path_scope(created_path)
                    if inferred.scope in {"department", "company"}:
                        f_scope, f_dept = inferred.scope, inferred.department_id
                    elif f_scope == "department" and not f_dept:
                        f_dept = actor_f.department_id
                    ws_scope.set_local_folder_scope(
                        created_path,
                        scope=f_scope,
                        department_id=f_dept,
                        owner_user_id=_user_id(user) if f_scope == "personal" else "",
                        contributor_user_id=_user_id(user),
                    )
                notifications.append(("workspace_event", ("local_assets_updated", f_scope, f_dept)))
            else:
                old_p = str(req_payload.get("path") or req_payload.get("folder") or "")
                new_p = str(data.get("path") or data.get("new_path") or "")
                if old_p and new_p:
                    ws_scope.rename_local_folder_scope(old_p, new_p)
                inferred = ws_scope.infer_local_path_scope(new_p or old_p)
                notifications.append(("workspace_event", ("local_assets_updated", inferred.scope, inferred.department_id)))
        if path in {"api/local-assets/upload", "api/local-assets/import-urls", "api/local-assets/delete", "api/local-assets/move", "api/local-assets/items"} and method in {"POST", "PATCH"} and ws_scope.is_v5_ready():
            urls = [u for u in _extract_local_resource_urls(data) if u.startswith("/assets/uploads/")]
            b_scope, b_dept = "personal", ""
            for u in urls:
                im = ws_scope.infer_local_path_scope(u[len("/assets/uploads/"):])
                if im.scope in {"department", "company"}:
                    ws_scope.grant_resource_scope([u], im.scope, department_id=im.department_id, granted_by=_user_id(user))
                    b_scope, b_dept = im.scope, im.department_id
            notifications.append(("workspace_event", ("local_assets_updated", b_scope, b_dept)))
        if enterprise_ws.is_generation_response(path, method, data):
            notifications.append(("generation", copy.deepcopy(data)))

    _sync_admin_canvas_owner_from_persisted_project(user, path, method)

    canvas_id_for_reconcile = _canvas_id_from_path(path)
    if canvas_id_for_reconcile and path == f"api/canvases/{canvas_id_for_reconcile}" and method in {"GET", "PUT"}:
        _reconcile_canvas_resource_ownership(canvas_id_for_reconcile, data, f"{path}:{method.lower()}")

    # ── 过滤画布列表 ──────────────────────────────────────
    # GET /api/canvases → {"canvases": [...]}
    if path == "api/canvases" and method == "GET":
        scoped_result = scope_filters.filter_canvases_with_scope(user, data, query_params)
        modified = (filter_canvas_list(user, data) if scoped_result is None else scoped_result) or modified

    # ── 过滤项目列表及项目下画布计数 ───────────────────────
    elif path == "api/projects" and method == "GET":
        scoped_result = scope_filters.filter_projects_with_scope(user, data, query_params, canvas_dir=_CANVAS_DATA_DIR)
        modified = (filter_project_list(user, data) if scoped_result is None else scoped_result) or modified

    # ── 过滤回收站画布列表 ────────────────────────────────
    # GET /api/canvases/trash → {"canvases": [...], "retention_days": 30}
    elif path == "api/canvases/trash" and method == "GET":
        scoped_result = scope_filters.filter_canvases_with_scope(user, data, query_params)
        modified = (filter_canvas_list(user, data) if scoped_result is None else scoped_result) or modified

    elif path.startswith("api/canvases/") and method in {"GET", "POST", "PUT"}:
        modified = _normalize_canvas_project_for_user(user, data) or modified
        if method == "GET" and canvas_id_for_reconcile and path == f"api/canvases/{canvas_id_for_reconcile}" and ws_scope.is_v5_ready() and isinstance(data, dict):
            actor_c = ws_scope.resolve_actor_context(user)
            users_c, udept_c, dnames_c = ws_scope.load_directory_maps()
            cmeta = ws_scope.get_canvas_scope(canvas_id_for_reconcile)
            data["enterprise_access"] = {
                **ws_scope.build_enterprise_metadata(actor_c, cmeta, users=users_c, user_dept=udept_c, dept_names=dnames_c, is_canvas=True),
                **ws_scope.canvas_access_profile(actor_c, cmeta),
            }
            modified = True

    # ── 过滤画布资产索引 ──────────────────────────────────
    elif path == "api/canvas-assets" and method == "GET":
        scoped_result = scope_filters.filter_canvas_assets_with_scope(user, data, query_params)
        modified = (filter_canvas_assets(user, data) if scoped_result is None else scoped_result) or modified

    # ── 过滤提示词库（Schema v5 三层隔离） ────────────────
    elif path == "api/prompt-libraries" or path.startswith("api/prompt-libraries/"):
        modified = scope_filters.filter_prompt_libraries_with_scope(user, data, query_params) or modified

    # ── 过滤对话列表 ──────────────────────────────────────
    elif path == "api/conversations" and method == "GET":
        modified = filter_conversation_list(user, data) or modified

    # ── 过滤生成历史列表 ──────────────────────────────────
    elif path == "api/history" and method == "GET":
        modified = filter_history_list(user, data) or modified

    # ── 过滤本地上传资源集合 ──────────────────────────────
    elif path == 'api/local-assets' and method == 'GET' and data.get('projection') == 'upload-picker':
        use_public_uploads = ws_scope.is_v5_ready() and query_params and any(
            k in query_params for k in ("scope", "include_public", "department_id")
        )
        owned_urls = None if (_is_admin(user) or use_public_uploads) else edb.get_user_resource_urls(_user_id(user))
        if data.get('source') == 'canvas-inputs-v1':
            try:
                uploads = local_uploads.metadata_items(PATH_ROOTS.UPLOAD_ROOT / 'assets' / 'uploads', owned_urls)
            except OSError as exc:
                raise HTTPException(503, '上传素材暂时无法读取，请重试；原文件保留。') from exc
            data['items'] = uploads + data['items']
        if use_public_uploads:
            scope_filters.filter_local_assets_with_scope(user, data, query_params)
        elif not _is_admin(user):
            owned_canvases = edb.get_user_canvas_ids(_user_id(user))
            data['items'] = [row for row in data['items'] if
                             (row.get('canvas_id') in owned_canvases if row.get('canvas_id') else
                              normalize_resource_url(row.get('url', '')) in owned_urls)]
        data = collection_query.page(data['items'], query_params or {}, actor=_user_id(user), source='uploads', revision=['uploads-live-v1'])
        modified = True
    elif path == "api/local-assets" or path.startswith("api/local-assets/"):
        scoped_result = scope_filters.filter_local_assets_with_scope(user, data, query_params)
        modified = (filter_local_assets(user, data) if scoped_result is None else scoped_result) or modified

    # ── 过滤通用素材集合 ──────────────────────────────────
    elif (
        path == "api/asset-library"
        or path.startswith("api/asset-library/")
        or path in {"api/shared-folders/import", "api/canvas-workflows/export-to-library"}
    ):
        scoped_result = scope_filters.filter_asset_library_with_scope(user, data, query_params)
        modified = (filter_asset_library(user, data) if scoped_result is None else scoped_result) or modified

    if enterprise_ws.is_asset_library_write(path, method) and query_params and str(query_params.get('catalog', '')).lower() in {'1', 'true'}:
        if isinstance(data, dict) and isinstance(data.get('library'), dict):
            # Ownership recording/filtering above must see the original full result.
            data['library'] = collection_query.library_catalog(data['library'])
            libraries = data['library']['libraries']
            if isinstance(data.get('asset_library'), dict):
                selected = next((row for row in libraries if row.get('id') == data['asset_library'].get('id')), None)
                if selected is not None:
                    data['asset_library'] = selected
                else:
                    data.pop('asset_library')
            if isinstance(data.get('category'), dict):
                selected = next((category for row in libraries for category in row.get('categories', [])
                                 if category.get('id') == data['category'].get('id')), None)
                if selected is not None:
                    data['category'] = selected
                else:
                    data.pop('category')
            data['projection'] = 'catalog'
            modified = True

    if modified:
        new_body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        return new_body, {"content-length": str(len(new_body))}

    return response_body, {}
