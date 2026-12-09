"""跨环境流式 ZIP64 全量导出器、资源完整性预检与站内引用构造模块。

核心保证：
1. 零 1000 张资源截断、零整包内存堆积、零导出磁盘临时副本（直接边读边算 CRC32 边流式输出 ZIP64）；
2. 支持单包与单文件均超过 4 GiB（兼容 Python `zipfile.ZipFile.testzip() is None` 及主流解压软件）；
3. 导出前严格执行权限与物理可读性预检：缺失或无权访问任意本地资源即抛出 409
   `ARCHIVE_EXPORT_MISSING_RESOURCES` 并返回完整缺失清单，绝不静默跳过；
4. 包内按 SHA-256 折叠字节重复资源（`blobs/h01/h23/<sha256><ext>`），显著压缩重复占盘；
5. 导出中途客户端断开连接时，生成器 `finally` 立即关闭在途源文件句柄，零资源泄漏。
"""
from __future__ import annotations

import copy
import datetime
import hashlib
import json
import os
import re
import sqlite3
import struct
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from enterprise.media.paths import (
    has_unsafe_media_path_segment,
    is_forbidden_blob_url,
    normalize_extension,
    normalize_media_logical_url,
)
from enterprise.media.resolver import ResolvedMedia, resolve_readable_media

EXPORT_MODE_IN_SITE_REFERENCE = "in_site_reference"
EXPORT_MODE_PORTABLE_FULL = "portable_full_archive"

IN_SITE_REFERENCE_LABEL = "站内引用"
IN_SITE_REFERENCE_NOTICE = "仅限本平台内复用；跨环境迁移请使用「导出完整归档（含全部资源）」"

_ZIP64_LIMIT_32 = 0xFFFFFFFF
_ZIP64_LIMIT_16 = 0xFFFF
_STREAM_READ_BYTES = 1024 * 1024  # 1 MiB 稳定流块

_CANVAS_TRANSIENT_ROOT_KEYS = frozenset({"logs", "active_tasks", "pending_tasks"})
_TRANSIENT_NODE_KEYS = frozenset(
    {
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
    }
)
_SAFE_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


class ArchiveExportError(Exception):
    """跨环境导出错误（携带 HTTP 状态码、稳定错误码与缺失明细）。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        missing_resources: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)
        self.missing_resources = list(missing_resources or [])

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": self.message,
            "code": self.code,
        }
        if self.missing_resources:
            payload["missing_resources"] = self.missing_resources
        return payload


@dataclass
class CollectedResourceRef:
    """从画布或工作流结构中收集到的本地媒体引用。"""

    normalized_url: str
    raw_urls: list[str] = field(default_factory=list)
    node_id: str = ""
    field: str = ""
    invalid_reason: str = ""


@dataclass(frozen=True)
class ExportResourceEntry:
    """预检通过的可导出本地媒体条目（已计算 SHA-256 与包内去重归档路径）。"""

    normalized_url: str
    raw_urls: tuple[str, ...]
    physical_path: Path
    sha256: str
    size_bytes: int
    archive_path: str
    display_name: str
    mime_type: str
    source: str  # "cas" | "legacy"


@dataclass(frozen=True)
class Zip64StreamEntry:
    """流式 ZIP64 条目描述（支持内存字节或磁盘文件路径二选一）。"""

    arcname: str
    data: bytes | None = None
    file_path: Path | None = None
    size_bytes: int = 0
    compress: bool = False
    mtime: float | None = None


def sanitize_archive_filename(name: str, fallback: str = "canvas-archive.zip") -> str:
    """清理导出文件名中的非法路径字符。"""
    cleaned = _SAFE_NAME_RE.sub("_", str(name or "").strip()).strip(". ")
    if not cleaned:
        return fallback
    return cleaned[:120]


def strip_ephemeral_export_state(doc: Mapping[str, Any]) -> dict[str, Any]:
    """清理跨环境导出快照中的私人日志、在途任务与渠道凭据字段，保留全部创作结构。"""
    cloned = copy.deepcopy(dict(doc))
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


def _looks_like_local_media_reference(raw: str) -> bool:
    """判定字符串是否试图指向本平台受保护本地媒体（含非法别名或编码形式）。"""
    text = str(raw or "")
    if not text:
        return False
    low = text.strip().lower()
    if low.startswith(("/assets/", "/output/", "assets/", "output/", "/input/", "/api/view", "/api/media-preview", "/api/image-jpeg", "/api/download-output", "api/view", "api/media-preview", "api/image-jpeg", "api/download-output")):
        return True
    if "://" in low or low.startswith("//"):
        from urllib.parse import urlparse

        from enterprise.media.paths import is_local_absolute_url

        parsed = urlparse(text)
        if is_local_absolute_url(parsed):
            p = (parsed.path or "").lower()
            return p.startswith(("/assets/", "/output/", "/input/", "/api/view", "/api/media-preview", "/api/image-jpeg", "/api/download-output"))
    return False


def _comfy_file_dict_to_url(obj: Mapping[str, Any]) -> str:
    media_type = str(obj.get("type") or obj.get("file_type") or "").strip().lower()
    if media_type not in {"input", "output"}:
        return ""
    filename = str(obj.get("filename") or "").strip()
    if not filename:
        return ""
    subfolder = str(obj.get("subfolder") or "").strip().replace("\\", "/").strip("/")
    if subfolder:
        return f"/assets/{media_type}/{subfolder}/{filename}"
    return f"/assets/{media_type}/{filename}"


def replace_archive_media_references(value: Any, mapping: Mapping[str, str]) -> Any:
    """重写资源 URL 及 Comfy 文件元组，保持两种归档导入入口使用相同规则。"""
    if isinstance(value, dict):
        rewritten = {k: replace_archive_media_references(v, mapping) for k, v in value.items()}
        source_url = _comfy_file_dict_to_url(value)
        normalized = normalize_media_logical_url(source_url) if source_url else ""
        replacement = mapping.get(source_url) or (mapping.get(normalized) if normalized else None)
        if replacement:
            target_url = normalize_media_logical_url(replacement)
            for prefix, media_type in (("/assets/input/", "input"), ("/assets/output/", "output"), ("/output/", "output")):
                if target_url.startswith(prefix):
                    relative = target_url[len(prefix):]
                    subfolder, _, filename = relative.rpartition("/")
                    rewritten["filename"] = filename
                    rewritten["subfolder"] = subfolder
                    for type_key in ("type", "file_type"):
                        if type_key in value:
                            rewritten[type_key] = media_type
                    break
        return rewritten
    if isinstance(value, list):
        return [replace_archive_media_references(item, mapping) for item in value]
    if isinstance(value, str):
        direct = mapping.get(value)
        if direct is not None:
            return direct
        normalized = normalize_media_logical_url(value)
        return mapping.get(normalized, value) if normalized else value
    return value


def _is_public_static_asset_url(normalized_url: str) -> bool:
    return normalized_url.startswith("/assets/images/")


def collect_archive_media_urls(
    document: Any,
    *,
    exclude_transient: bool = True,
) -> list[CollectedResourceRef]:
    """零截断枚举画布或工作流中全部本地媒体引用（保留节点与字段来源定位）。"""
    by_key: dict[str, CollectedResourceRef] = {}
    order: list[str] = []

    def _record(raw_val: str, node_id: str, field_path: str) -> None:
        if not _looks_like_local_media_reference(raw_val):
            return
        if is_forbidden_blob_url(raw_val) or has_unsafe_media_path_segment(raw_val):
            key = f"__invalid__:{raw_val}"
            if key not in by_key:
                by_key[key] = CollectedResourceRef(
                    normalized_url=raw_val,
                    raw_urls=[raw_val],
                    node_id=node_id,
                    field=field_path,
                    invalid_reason="forbidden_path",
                )
                order.append(key)
            return
        norm = normalize_media_logical_url(raw_val)
        if not norm:
            key = f"__invalid__:{raw_val}"
            if key not in by_key:
                by_key[key] = CollectedResourceRef(raw_val, [raw_val], node_id, field_path, "invalid_url")
                order.append(key)
            return
        if _is_public_static_asset_url(norm):
            return
        if norm not in by_key:
            by_key[norm] = CollectedResourceRef(
                normalized_url=norm,
                raw_urls=[raw_val],
                node_id=node_id,
                field=field_path,
            )
            order.append(norm)
        else:
            ref = by_key[norm]
            if raw_val not in ref.raw_urls:
                ref.raw_urls.append(raw_val)

    def _walk(val: Any, node_id: str, field_path: str, *, is_root: bool = False) -> None:
        if isinstance(val, str):
            _record(val, node_id, field_path)
            return
        if isinstance(val, list):
            for idx, item in enumerate(val):
                child_node = node_id
                if field_path == "nodes" and isinstance(item, dict):
                    child_node = str(item.get("id") or f"node_{idx}")
                _walk(item, child_node, f"{field_path}[{idx}]" if field_path else f"[{idx}]")
            return
        if isinstance(val, dict):
            comfy_url = _comfy_file_dict_to_url(val)
            if comfy_url:
                _record(comfy_url, node_id, f"{field_path}.filename" if field_path else "filename")
            for k, v in val.items():
                if is_root and exclude_transient and k in _CANVAS_TRANSIENT_ROOT_KEYS:
                    continue
                next_field = f"{field_path}.{k}" if field_path else str(k)
                _walk(v, node_id, next_field)

    _walk(document, "", "", is_root=True)
    return [by_key[k] for k in order]


def _sha256_file_streaming(path: Path) -> tuple[str, int]:
    """流式计算本地文件 SHA-256 与精确字节数（不加载进内存）。"""
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_STREAM_READ_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest(), total


def preflight_export_resources(
    document: Any,
    *,
    user: dict[str, Any] | None = None,
    access_checker: Callable[[dict[str, Any], str], bool] | None = None,
    upload_root: Path | str | None = None,
    assets_dir: Path | str | None = None,
    output_dir: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
    exclude_transient: bool = True,
) -> tuple[list[ExportResourceEntry], list[dict[str, Any]]]:
    """跨环境导出前执行全量资源完整性与权限预检，并按 SHA-256 分配去重包内归档路径。"""
    refs = collect_archive_media_urls(document, exclude_transient=exclude_transient)
    entries: list[ExportResourceEntry] = []
    missing: list[dict[str, Any]] = []
    sha_to_archive: dict[str, str] = {}
    path_sha_cache: dict[Path, tuple[str, int]] = {}
    readable_cas: set[Path] = set()

    for ref in refs:
        if ref.invalid_reason:
            missing.append(
                {
                    "url": ref.normalized_url,
                    "node_id": ref.node_id,
                    "field": ref.field,
                    "reason": ref.invalid_reason,
                }
            )
            continue

        if user is not None and access_checker is not None:
            try:
                allowed = bool(access_checker(user, ref.normalized_url))
            except Exception:
                allowed = False
            if not allowed:
                missing.append(
                    {
                        "url": ref.normalized_url,
                        "node_id": ref.node_id,
                        "field": ref.field,
                        "reason": "access_denied",
                    }
                )
                continue

        resolved: ResolvedMedia | None = resolve_readable_media(
            ref.normalized_url,
            upload_root=upload_root,
            assets_dir=assets_dir,
            output_dir=output_dir,
            conn=conn,
        )
        if resolved is None or not resolved.physical_path.is_file():
            missing.append(
                {
                    "url": ref.normalized_url,
                    "node_id": ref.node_id,
                    "field": ref.field,
                    "reason": "file_missing",
                }
            )
            continue

        try:
            actual_size = resolved.physical_path.stat().st_size
            if resolved.source == "cas" and resolved.physical_path not in readable_cas:
                with resolved.physical_path.open("rb") as source:
                    source.read(1)
                readable_cas.add(resolved.physical_path)
        except OSError:
            missing.append(
                {
                    "url": ref.normalized_url,
                    "node_id": ref.node_id,
                    "field": ref.field,
                    "reason": "file_unreadable",
                }
            )
            continue

        if resolved.source == "cas" and resolved.size_bytes is not None and actual_size != resolved.size_bytes:
            missing.append(
                {
                    "url": ref.normalized_url,
                    "node_id": ref.node_id,
                    "field": ref.field,
                    "reason": "size_mismatch",
                }
            )
            continue

        if resolved.source == "cas" and resolved.blob_sha256:
            digest = resolved.blob_sha256.lower()
            size_bytes = actual_size
        else:
            cached = path_sha_cache.get(resolved.physical_path)
            if cached is None:
                try:
                    cached = _sha256_file_streaming(resolved.physical_path)
                except OSError:
                    missing.append(
                        {
                            "url": ref.normalized_url,
                            "node_id": ref.node_id,
                            "field": ref.field,
                            "reason": "file_unreadable",
                        }
                    )
                    continue
                path_sha_cache[resolved.physical_path] = cached
            digest, size_bytes = cached

        ext = normalize_extension(
            Path(ref.normalized_url).suffix or resolved.physical_path.suffix,
            ".bin",
        )
        archive_path = sha_to_archive.get(digest)
        if not archive_path:
            archive_path = f"blobs/{digest[:2]}/{digest[2:4]}/{digest}{ext}"
            sha_to_archive[digest] = archive_path

        display_name = sanitize_archive_filename(
            resolved.original_name or Path(ref.normalized_url).name,
            f"resource{ext}",
        )
        entries.append(
            ExportResourceEntry(
                normalized_url=ref.normalized_url,
                raw_urls=tuple(ref.raw_urls),
                physical_path=resolved.physical_path,
                sha256=digest,
                size_bytes=size_bytes,
                archive_path=archive_path,
                display_name=display_name,
                mime_type=resolved.mime_type or "",
                source=resolved.source,
            )
        )

    return entries, missing


def _dos_datetime(timestamp: float | None) -> tuple[int, int]:
    dt = datetime.datetime.fromtimestamp(timestamp if timestamp is not None else time.time())
    year = max(1980, min(2107, dt.year))
    dos_time = (dt.hour << 11) | (dt.minute << 5) | (dt.second // 2)
    dos_date = ((year - 1980) << 9) | (dt.month << 5) | dt.day
    return dos_time, dos_date


def iter_zip64_stream(entries: Sequence[Zip64StreamEntry]) -> Iterator[bytes]:
    """零磁盘临时文件、低内存占用的标准 PKWARE ZIP64 流式生成器。

    对每个条目按 1 MiB 块流式读取并计算 CRC32；支持任意 > 4 GiB 归档体积、> 4 GiB 单文件与 > 65,535 条目，
    产出字节流与 Python `zipfile.ZipFile.testzip()` 100% 兼容。
    """
    central_records: list[bytes] = []
    offset = 0

    for entry in entries:
        arcname_bytes = entry.arcname.replace("\\", "/").lstrip("/").encode("utf-8")
        dos_time, dos_date = _dos_datetime(entry.mtime)
        method = 8 if entry.compress else 0
        # bit 3 (0x0008): Data Descriptor 跟随数据；bit 11 (0x0800): UTF-8 文件名
        flags = 0x0808
        local_offset = offset

        if entry.data is not None:
            expected_size = len(entry.data)
        else:
            expected_size = int(entry.size_bytes or 0)
            if expected_size <= 0 and entry.file_path is not None:
                expected_size = entry.file_path.stat().st_size

        # 单文件 >= 4 GiB 时在 Local Header 显式附加 ZIP64 Extra Field，并采用 24 字节 ZIP64 Data Descriptor
        use_zip64_dd = expected_size >= _ZIP64_LIMIT_32
        if use_zip64_dd:
            local_extra = struct.pack("<HHQQ", 0x0001, 16, 0, 0)
            local_comp = _ZIP64_LIMIT_32
            local_uncomp = _ZIP64_LIMIT_32
        else:
            local_extra = b""
            local_comp = 0
            local_uncomp = 0

        local_header = (
            struct.pack(
                "<IHHHHHIIIHH",
                0x04034B50,
                45,  # version needed 4.5 (ZIP64)
                flags,
                method,
                dos_time,
                dos_date,
                0,
                local_comp,
                local_uncomp,
                len(arcname_bytes),
                len(local_extra),
            )
            + arcname_bytes
            + local_extra
        )
        yield local_header
        offset += len(local_header)

        crc = 0
        uncomp_size = 0
        comp_size = 0
        compressor = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-zlib.MAX_WBITS) if entry.compress else None

        if entry.data is not None:
            raw = entry.data
            crc = zlib.crc32(raw, crc) & 0xFFFFFFFF
            uncomp_size = len(raw)
            if compressor is not None:
                c1 = compressor.compress(raw)
                c2 = compressor.flush()
                payload = c1 + c2
                comp_size = len(payload)
                if payload:
                    yield payload
                    offset += len(payload)
            else:
                comp_size = uncomp_size
                if raw:
                    yield raw
                    offset += len(raw)
        elif entry.file_path is not None:
            with entry.file_path.open("rb") as fh:
                while True:
                    chunk = fh.read(_STREAM_READ_BYTES)
                    if not chunk:
                        break
                    crc = zlib.crc32(chunk, crc) & 0xFFFFFFFF
                    uncomp_size += len(chunk)
                    if compressor is not None:
                        out = compressor.compress(chunk)
                        if out:
                            comp_size += len(out)
                            yield out
                            offset += len(out)
                    else:
                        comp_size += len(chunk)
                        yield chunk
                        offset += len(chunk)
            if compressor is not None:
                tail = compressor.flush()
                if tail:
                    comp_size += len(tail)
                    yield tail
                    offset += len(tail)

        if use_zip64_dd:
            dd = struct.pack("<IIQQ", 0x08074B50, crc, comp_size, uncomp_size)
        else:
            dd = struct.pack("<IIII", 0x08074B50, crc, comp_size, uncomp_size)
        yield dd
        offset += len(dd)

        # Central Directory Header（仅对超 32 位字段附加标准 ZIP64 Extra Field，严格保持字段顺序）
        cd_extra_vals: list[int] = []
        if uncomp_size >= _ZIP64_LIMIT_32:
            cd_uncomp = _ZIP64_LIMIT_32
            cd_extra_vals.append(uncomp_size)
        else:
            cd_uncomp = uncomp_size
        if comp_size >= _ZIP64_LIMIT_32:
            cd_comp = _ZIP64_LIMIT_32
            cd_extra_vals.append(comp_size)
        else:
            cd_comp = comp_size
        if local_offset >= _ZIP64_LIMIT_32:
            cd_offset = _ZIP64_LIMIT_32
            cd_extra_vals.append(local_offset)
        else:
            cd_offset = local_offset

        if cd_extra_vals:
            cd_extra = struct.pack(
                "<HH" + ("Q" * len(cd_extra_vals)),
                0x0001,
                8 * len(cd_extra_vals),
                *cd_extra_vals,
            )
        else:
            cd_extra = b""

        cd_header = (
            struct.pack(
                "<IHHHHHHIIIHHHHHII",
                0x02014B50,
                45,  # version made by
                45,  # version needed
                flags,
                method,
                dos_time,
                dos_date,
                crc,
                cd_comp,
                cd_uncomp,
                len(arcname_bytes),
                len(cd_extra),
                0,  # comment len
                0,  # disk number start
                0,  # internal attrs
                0,  # external attrs
                cd_offset,
            )
            + arcname_bytes
            + cd_extra
        )
        central_records.append(cd_header)

    cd_start = offset
    cd_size = 0
    for rec in central_records:
        yield rec
        cd_size += len(rec)
    offset += cd_size

    entry_count = len(central_records)
    # 始终附加标准 ZIP64 End of Central Directory Record + Locator + Standard EOCD
    zip64_eocd_offset = offset
    zip64_eocd = struct.pack(
        "<IQHHIIQQQQ",
        0x06064B50,
        44,  # size of remaining record
        45,  # version made by
        45,  # version needed
        0,  # disk number
        0,  # disk with CD start
        entry_count,
        entry_count,
        cd_size,
        cd_start,
    )
    yield zip64_eocd
    offset += len(zip64_eocd)

    zip64_locator = struct.pack(
        "<IIQI",
        0x07064B50,
        0,  # disk with ZIP64 EOCD
        zip64_eocd_offset,
        1,  # total disks
    )
    yield zip64_locator
    offset += len(zip64_locator)

    std_eocd = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        min(entry_count, _ZIP64_LIMIT_16),
        min(entry_count, _ZIP64_LIMIT_16),
        min(cd_size, _ZIP64_LIMIT_32),
        min(cd_start, _ZIP64_LIMIT_32),
        0,
    )
    yield std_eocd


@dataclass(frozen=True)
class PreparedArchiveExport:
    """预检完成、随时可流式输出的跨环境归档计划。"""

    filename: str
    export_mode: str
    resource_count: int
    unique_blob_count: int
    total_resource_bytes: int
    entries: tuple[Zip64StreamEntry, ...]

    def iter_bytes(self) -> Iterator[bytes]:
        return iter_zip64_stream(self.entries)


class ArchiveStreamingResponse(StreamingResponse):
    """在完成、取消或客户端断开时显式关闭 ZIP 源迭代器。"""

    def __init__(self, content: Iterator[bytes], **kwargs: Any) -> None:
        self._archive_iterator = content
        super().__init__(content, **kwargs)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Starlette 的线程池适配器不负责关闭同步迭代器；close 不含资源读取，
            # 可在取消作用域中同步执行，确保源文件句柄立即退出 with 块。
            close = getattr(self._archive_iterator, "close", None)
            if close is not None:
                close()


def prepare_portable_canvas_archive(
    canvas_doc: Mapping[str, Any],
    *,
    canvas_id: str,
    user: dict[str, Any] | None = None,
    access_checker: Callable[[dict[str, Any], str], bool] | None = None,
    upload_root: Path | str | None = None,
    assets_dir: Path | str | None = None,
    output_dir: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
) -> PreparedArchiveExport:
    """预检整张画布并构造流式 ZIP64 跨环境完整归档（缺失任意本地资源立即抛 409）。"""
    clean_doc = strip_ephemeral_export_state(canvas_doc)
    resources, missing = preflight_export_resources(
        clean_doc,
        user=user,
        access_checker=access_checker,
        upload_root=upload_root,
        assets_dir=assets_dir,
        output_dir=output_dir,
        conn=conn,
        exclude_transient=True,
    )
    if missing:
        raise ArchiveExportError(
            409,
            "ARCHIVE_EXPORT_MISSING_RESOURCES",
            f"画布存在 {len(missing)} 个缺失、损坏或无权限的本地资源，已中止完整导出。",
            missing_resources=missing,
        )

    now_ms = int(time.time() * 1000)
    unique_blobs: dict[str, ExportResourceEntry] = {}
    manifest_resources: list[dict[str, Any]] = []
    legacy_manifest_resources: list[dict[str, Any]] = []

    for item in resources:
        if item.sha256 not in unique_blobs:
            unique_blobs[item.sha256] = item
        manifest_resources.append(
            {
                "url": item.normalized_url,
                "raw_urls": list(item.raw_urls),
                "archive": item.archive_path,
                "sha256": item.sha256,
                "size": item.size_bytes,
                "name": item.display_name,
                "mime_type": item.mime_type,
            }
        )
        legacy_manifest_resources.append(
            {
                "url": item.normalized_url,
                "file": item.archive_path,
                "archive": item.archive_path,
                "sha256": item.sha256,
                "size": item.size_bytes,
                "name": item.display_name,
            }
        )

    total_unique_bytes = sum(b.size_bytes for b in unique_blobs.values())
    archive_manifest = {
        "format": "infinite-canvas-archive",
        "version": 2,
        "export_mode": EXPORT_MODE_PORTABLE_FULL,
        "canvas_id": str(canvas_id or clean_doc.get("id") or ""),
        "canvas_title": str(clean_doc.get("title") or "未命名画布"),
        "canvas_kind": str(clean_doc.get("kind") or "classic"),
        "exported_at": now_ms,
        "resource_count": len(resources),
        "unique_blob_count": len(unique_blobs),
        "total_resource_bytes": total_unique_bytes,
        "resources": manifest_resources,
    }
    legacy_manifest = {
        "canvas_id": str(canvas_id or clean_doc.get("id") or ""),
        "export_mode": EXPORT_MODE_PORTABLE_FULL,
        "resources": legacy_manifest_resources,
    }

    canvas_bytes = json.dumps(clean_doc, ensure_ascii=False, indent=2).encode("utf-8")
    manifest_bytes = json.dumps(archive_manifest, ensure_ascii=False, indent=2).encode("utf-8")
    legacy_manifest_bytes = json.dumps(legacy_manifest, ensure_ascii=False, indent=2).encode("utf-8")

    zip_entries: list[Zip64StreamEntry] = [
        Zip64StreamEntry(arcname="archive-manifest.json", data=manifest_bytes, size_bytes=len(manifest_bytes), compress=True),
        Zip64StreamEntry(arcname="canvas.json", data=canvas_bytes, size_bytes=len(canvas_bytes), compress=True),
        Zip64StreamEntry(arcname="resources-manifest.json", data=legacy_manifest_bytes, size_bytes=len(legacy_manifest_bytes), compress=True),
    ]
    for blob_entry in unique_blobs.values():
        zip_entries.append(
            Zip64StreamEntry(
                arcname=blob_entry.archive_path,
                file_path=blob_entry.physical_path,
                size_bytes=blob_entry.size_bytes,
                compress=False,
            )
        )

    base = sanitize_archive_filename(str(clean_doc.get("title") or canvas_id or "canvas"), "canvas")
    filename = base if base.lower().endswith(".zip") else f"{base}.zip"
    return PreparedArchiveExport(
        filename=filename,
        export_mode=EXPORT_MODE_PORTABLE_FULL,
        resource_count=len(resources),
        unique_blob_count=len(unique_blobs),
        total_resource_bytes=total_unique_bytes,
        entries=tuple(zip_entries),
    )


def prepare_portable_workflow_archive(
    nodes_payload: list[Any],
    connections_payload: list[Any],
    *,
    include_resources: bool = True,
    filename: str = "canvas-workflow.zip",
    canvas_kind: str = "",
    user: dict[str, Any] | None = None,
    access_checker: Callable[[dict[str, Any], str], bool] | None = None,
    upload_root: Path | str | None = None,
    assets_dir: Path | str | None = None,
    output_dir: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
) -> PreparedArchiveExport:
    """预检工作流节点并构造流式 ZIP64 跨环境工作流包（缺失任意本地资源立即抛 409）。"""
    if not nodes_payload:
        raise ArchiveExportError(400, "ARCHIVE_EXPORT_EMPTY_NODES", "没有可导出的节点")

    resources: list[ExportResourceEntry] = []
    if include_resources:
        resources, missing = preflight_export_resources(
            {"nodes": nodes_payload, "connections": connections_payload or []},
            user=user,
            access_checker=access_checker,
            upload_root=upload_root,
            assets_dir=assets_dir,
            output_dir=output_dir,
            conn=conn,
            exclude_transient=False,
        )
        if missing:
            raise ArchiveExportError(
                409,
                "ARCHIVE_EXPORT_MISSING_RESOURCES",
                f"工作流存在 {len(missing)} 个缺失、损坏或无权限的本地资源，已中止完整导出。",
                missing_resources=missing,
            )

    now_ms = int(time.time() * 1000)
    unique_blobs: dict[str, ExportResourceEntry] = {}
    wf_resources: list[dict[str, Any]] = []
    for item in resources:
        if item.sha256 not in unique_blobs:
            unique_blobs[item.sha256] = item
        wf_resources.append(
            {
                "url": item.normalized_url,
                "raw_urls": list(item.raw_urls),
                "archive": item.archive_path,
                "sha256": item.sha256,
                "name": item.display_name,
                "size": item.size_bytes,
                "mime_type": item.mime_type,
            }
        )

    workflow_doc: dict[str, Any] = {
        "format": "infinite-canvas-workflow",
        "version": 2,
        "export_mode": EXPORT_MODE_PORTABLE_FULL if include_resources else EXPORT_MODE_IN_SITE_REFERENCE,
        "exported_at": now_ms,
        "nodes": nodes_payload,
        "connections": connections_payload or [],
        "resources": wf_resources,
    }
    if canvas_kind:
        workflow_doc["canvas_kind"] = canvas_kind

    total_unique_bytes = sum(b.size_bytes for b in unique_blobs.values())
    archive_manifest = {
        "format": "infinite-canvas-archive",
        "version": 2,
        "export_mode": EXPORT_MODE_PORTABLE_FULL if include_resources else EXPORT_MODE_IN_SITE_REFERENCE,
        "kind": "workflow",
        "canvas_kind": canvas_kind,
        "exported_at": now_ms,
        "resource_count": len(resources),
        "unique_blob_count": len(unique_blobs),
        "total_resource_bytes": total_unique_bytes,
        "resources": wf_resources,
    }

    wf_bytes = json.dumps(workflow_doc, ensure_ascii=False, indent=2).encode("utf-8")
    manifest_bytes = json.dumps(archive_manifest, ensure_ascii=False, indent=2).encode("utf-8")

    zip_entries: list[Zip64StreamEntry] = [
        Zip64StreamEntry(arcname="archive-manifest.json", data=manifest_bytes, size_bytes=len(manifest_bytes), compress=True),
        Zip64StreamEntry(arcname="workflow.json", data=wf_bytes, size_bytes=len(wf_bytes), compress=True),
    ]
    for blob_entry in unique_blobs.values():
        zip_entries.append(
            Zip64StreamEntry(
                arcname=blob_entry.archive_path,
                file_path=blob_entry.physical_path,
                size_bytes=blob_entry.size_bytes,
                compress=False,
            )
        )

    safe_fn = sanitize_archive_filename(filename or "canvas-workflow.zip", "canvas-workflow.zip")
    if not safe_fn.lower().endswith(".zip"):
        safe_fn += ".zip"
    return PreparedArchiveExport(
        filename=safe_fn,
        export_mode=EXPORT_MODE_PORTABLE_FULL if include_resources else EXPORT_MODE_IN_SITE_REFERENCE,
        resource_count=len(resources),
        unique_blob_count=len(unique_blobs),
        total_resource_bytes=total_unique_bytes,
        entries=tuple(zip_entries),
    )


def build_in_site_reference_workflow(
    nodes_payload: list[Any],
    connections_payload: list[Any],
    *,
    canvas_kind: str = "",
) -> tuple[bytes, dict[str, Any]]:
    """构造「站内引用」轻量工作流 JSON（不二次拷贝大媒体，显式标示站内复用边界）。"""
    if not nodes_payload:
        raise ArchiveExportError(400, "ARCHIVE_EXPORT_EMPTY_NODES", "没有可导出的节点")
    refs = collect_archive_media_urls(
        {"nodes": nodes_payload, "connections": connections_payload or []},
        exclude_transient=False,
    )
    local_urls = [ref.normalized_url for ref in refs if not ref.invalid_reason]
    doc: dict[str, Any] = {
        "format": "infinite-canvas-workflow",
        "version": 2,
        "export_mode": EXPORT_MODE_IN_SITE_REFERENCE,
        "export_mode_label": IN_SITE_REFERENCE_LABEL,
        "portable_notice": IN_SITE_REFERENCE_NOTICE,
        "exported_at": int(time.time() * 1000),
        "nodes": nodes_payload,
        "connections": connections_payload or [],
        "resources": [{"url": u, "reference_only": True} for u in local_urls],
    }
    if canvas_kind:
        doc["canvas_kind"] = canvas_kind
    raw = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
    meta = {
        "export_mode": EXPORT_MODE_IN_SITE_REFERENCE,
        "export_mode_label": IN_SITE_REFERENCE_LABEL,
        "portable_notice": IN_SITE_REFERENCE_NOTICE,
        "node_count": len(nodes_payload),
        "connection_count": len(connections_payload or []),
        "resource_count": len(local_urls),
        "referenced_urls": local_urls,
    }
    return raw, meta
