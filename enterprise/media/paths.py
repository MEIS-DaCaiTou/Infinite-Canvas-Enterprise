"""企业级共享媒体路径安全与逻辑 URL 规范化模块。

负责：
1. 统一规范化 `/assets/...`、`/output/...` 以及 `/api/view`、`/api/media-preview`、
   `/api/image-jpeg`、`/api/download-output` 中的本地媒体引用；
2. 拦截目录穿越（`..`、反斜杠、空段、Windows 设备名）及一切指向 `/.blobs/` 的直接或间接访问；
3. 识别物理路径是否位于不可变 CAS 目录 `.blobs/` 内，避免外部逻辑对其做原地改写。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

BLOBS_DIR_NAME = ".blobs"
BLOBS_RELATIVE_PREFIX = f"assets/{BLOBS_DIR_NAME}"
_LOCAL_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_WINDOWS_DEVICE_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$", re.IGNORECASE)
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,12}$")


def _unquote_twice(value: str) -> str:
    """解码单次与二次 URL 编码，防止 `%2eblobs` / `%252eblobs` 绕过拦截。"""
    once = unquote(value)
    return unquote(once)


def _split_clean_segments(raw_path: str) -> list[str] | None:
    """拆解并校验路径段，发现 `..`、`.` 或非法控制字符返回 None。"""
    if "\x00" in raw_path:
        return None
    normalized = raw_path.replace("\\", "/")
    parts: list[str] = []
    for seg in normalized.split("/"):
        if seg == "":
            continue
        if seg in {".", ".."}:
            return None
        if _WINDOWS_DEVICE_RE.fullmatch(seg):
            return None
        parts.append(seg)
    return parts


def is_forbidden_blob_url(raw_url: str | None) -> bool:
    """判定任意 URL 或相对路径是否试图访问不可变 `.blobs` 目录（含编码与查询参数变体）。"""
    text = str(raw_url or "").strip()
    if not text:
        return False
    decoded = _unquote_twice(text).replace("\\", "/")
    parsed = urlparse(decoded)

    # 检查路径段中是否包含 `.blobs`
    for seg in parsed.path.split("/"):
        if seg.strip().lower() == BLOBS_DIR_NAME:
            return True

    # 检查代理端点查询参数中是否嵌套指向 `.blobs`
    if parsed.query:
        qs = parse_qs(parsed.query, keep_blank_values=False)
        for key in ("url", "filename", "subfolder", "path"):
            for val in qs.get(key, []):
                if is_forbidden_blob_url(val):
                    return True
    return False


def is_path_inside_blobs(path: Path | str, upload_root: Path | str) -> bool:
    """判定物理路径是否落在不可变 `UPLOAD_ROOT/assets/.blobs` 目录内。"""
    try:
        candidate = Path(path).resolve()
        blobs_root = (Path(upload_root) / "assets" / BLOBS_DIR_NAME).resolve()
        return candidate == blobs_root or blobs_root in candidate.parents
    except (OSError, ValueError):
        return False


def _is_local_http_url(parsed) -> bool:
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in _LOCAL_LOOPBACK_HOSTS


def _resource_from_api_view_query(simple_query: dict[str, str]) -> str:
    filename = str(simple_query.get("filename") or "").strip()
    if not filename:
        return ""
    media_type = str(simple_query.get("type") or "output").strip().lower()
    subfolder = str(simple_query.get("subfolder") or "").strip().replace("\\", "/").strip("/")
    prefix = "/assets/input" if media_type == "input" else "/assets/output"
    joined = f"{prefix}/{subfolder}/{filename}" if subfolder else f"{prefix}/{filename}"
    return normalize_media_logical_url(joined)


def normalize_media_logical_url(raw_url: str | None) -> str:
    """将本地逻辑媒体引用规范化为 `/assets/...` 或 `/output/...`，非法、远程或 `.blobs` 返回空串。"""
    text = str(raw_url or "").strip()
    if not text or is_forbidden_blob_url(text):
        return ""
    if text.startswith("api/"):
        text = "/" + text
    parsed = urlparse(text)
    if (parsed.scheme in {"http", "https"} or parsed.netloc) and not _is_local_http_url(parsed):
        return ""

    raw_path = _unquote_twice(parsed.path or text.split("?", 1)[0]).replace("\\", "/")
    qs = parse_qs(parsed.query or "")
    simple_query = {k: vals[-1] if vals else "" for k, vals in qs.items()}

    if raw_path in {"/api/download-output", "/api/media-preview", "/api/image-jpeg"}:
        return normalize_media_logical_url(simple_query.get("url", ""))
    if raw_path == "/api/view":
        return _resource_from_api_view_query(simple_query)

    if raw_path.startswith("/input/"):
        raw_path = "/assets" + raw_path

    if not (raw_path.startswith("/assets/") or raw_path.startswith("/output/")):
        return ""

    segments = _split_clean_segments(raw_path)
    if not segments or len(segments) < 2:
        return ""
    if any(seg.lower() == BLOBS_DIR_NAME for seg in segments):
        return ""
    return "/" + "/".join(segments)


def normalize_extension(ext: str | None, fallback: str = ".bin") -> str:
    """规范化物理 Blob 后缀为安全小写扩展名（防止注入非法文件名字符）。"""
    raw = str(ext or "").strip().lower()
    if raw and not raw.startswith("."):
        raw = "." + raw
    if _SAFE_EXT_RE.fullmatch(raw):
        return raw
    fb = str(fallback or ".bin").strip().lower()
    if fb and not fb.startswith("."):
        fb = "." + fb
    return fb if _SAFE_EXT_RE.fullmatch(fb) else ".bin"


def safe_join_under(root: Path, *relative_parts: str) -> Path | None:
    """安全拼接相对路径并保证严格位于 `root` 内（拒绝目录穿越与 `.blobs` 误入）。"""
    cleaned: list[str] = []
    for part in relative_parts:
        segs = _split_clean_segments(str(part or ""))
        if segs is None:
            return None
        cleaned.extend(segs)
    if not cleaned:
        return None
    try:
        root_abs = root.resolve()
        candidate = root_abs.joinpath(*cleaned).resolve()
        if os.path.commonpath([str(root_abs), str(candidate)]) != str(root_abs):
            return None
        if candidate == root_abs:
            return None
        return candidate
    except (OSError, ValueError):
        return None
