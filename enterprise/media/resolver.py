"""双栈只读媒体解析器与静态服务适配器（CAS 优先 + 存量目录无缝回落）。

核心规则：
1. 一律先拦截 `/.blobs/` 直接访问与目录穿越；
2. Schema v6 就绪时先查 `media_logical_refs JOIN media_blobs`：
   - 命中且未软删（`deleted_at IS NULL`）→ 经 `LocalCasDriver` 返回 `.blobs/` 只读路径；
   - 命中且已软删（`deleted_at IS NOT NULL`）→ 返回 `None`（404），绝不回落或泄露；
   - 未命中（存量历史文件 / AI 生成产物 / 可变素材库）→ 安全回落既有 `UPLOAD_ROOT` 目录；
3. Schema v6 未迁移时（例如存量 v4/v5 数据库或纯上游单测），只读回落既有目录，绝不静默建表。
"""
from __future__ import annotations

import mimetypes
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from starlette.responses import PlainTextResponse, Response
from starlette.staticfiles import StaticFiles

from enterprise import db as edb
from enterprise.media.drivers import LocalCasDriver
from enterprise.media.paths import (
    _is_blob_segment,
    _split_clean_segments,
    has_unsafe_media_path_segment,
    is_forbidden_blob_url,
    is_path_inside_blobs,
    normalize_media_logical_url,
    safe_join_under,
)
from enterprise.migrations.media_cas_v6 import is_media_cas_schema_ready


@dataclass(frozen=True)
class ResolvedMedia:
    """双栈解析得到的只读物理媒体结果。"""

    logical_url: str
    physical_path: Path
    source: str  # "cas" | "legacy"
    blob_sha256: str = ""
    original_name: str = ""
    size_bytes: int | None = None
    mime_type: str = ""


def _default_upload_root() -> Path:
    return Path(edb.PATH_ROOTS.UPLOAD_ROOT).resolve()


def _open_readonly_db_if_exists(eff_upload_root: Path | None = None) -> sqlite3.Connection | None:
    """仅当企业数据库文件已存在且属于当前 upload_root 时以只读方式连接，绝不触发建库或改表。"""
    if eff_upload_root is not None:
        try:
            if eff_upload_root.resolve() != _default_upload_root():
                return None
        except OSError:
            return None
    try:
        db_path = Path(edb.resolve_database_path(edb.PATH_ROOTS, edb.DB_PATH))
    except Exception:
        try:
            db_path = Path(edb.DB_PATH)
        except Exception:
            return None
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def lookup_logical_ref(
    logical_url: str,
    *,
    conn: sqlite3.Connection | None = None,
    upload_root: Path | str | None = None,
) -> dict | None:
    """只读查询 `media_logical_refs`（含已软删记录），供解析器与网关鉴权层共用。"""
    if is_forbidden_blob_url(logical_url) or has_unsafe_media_path_segment(logical_url):
        return None
    normalized = normalize_media_logical_url(logical_url)
    if not normalized:
        return None
    eff_root = Path(upload_root).resolve() if upload_root is not None else None
    own_conn = conn is None
    db_conn = _open_readonly_db_if_exists(eff_root) if own_conn else conn
    if db_conn is None:
        return None
    try:
        if not is_media_cas_schema_ready(db_conn):
            return None
        row = db_conn.execute(
            """
            SELECT r.logical_url, r.blob_sha256, r.owner_user_id, r.scope, r.department_id,
                   r.original_name, r.media_kind, r.source, r.deleted_at,
                   b.storage_driver, b.storage_key, b.size_bytes, b.mime_type, b.ext, b.immutability_verified
            FROM media_logical_refs r
            JOIN media_blobs b ON b.sha256 = r.blob_sha256
            WHERE r.logical_url = ?
            """,
            (normalized,),
        ).fetchone()
        return dict(row) if row is not None else None
    except sqlite3.Error:
        return None
    finally:
        if own_conn and db_conn is not None:
            db_conn.close()


def _has_active_scope_grant(
    logical_url: str,
    *,
    conn: sqlite3.Connection | None = None,
    upload_root: Path | str | None = None,
) -> bool:
    """检查指定逻辑 URL 是否仍被有效的公共空间或个人副本授权引用（防止原件软删破坏合法副本）。"""
    eff_root = Path(upload_root).resolve() if upload_root is not None else None
    own_conn = conn is None
    db_conn = _open_readonly_db_if_exists(eff_root) if own_conn else conn
    if db_conn is None:
        return False
    try:
        tbl = db_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='resource_scope_grants'"
        ).fetchone()
        if tbl is None:
            return False
        row = db_conn.execute(
            "SELECT 1 FROM resource_scope_grants WHERE resource_url = ? AND ref_count > 0 LIMIT 1",
            (logical_url,),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        if own_conn and db_conn is not None:
            db_conn.close()


def _resolve_legacy_file(
    normalized_url: str,
    *,
    upload_root: Path,
    assets_dir: Path | None = None,
    output_dir: Path | None = None,
) -> Path | None:
    if normalized_url.startswith("/assets/"):
        root = Path(assets_dir).resolve() if assets_dir is not None else (upload_root / "assets").resolve()
        rel = normalized_url[len("/assets/"):]
    elif normalized_url.startswith("/output/"):
        root = Path(output_dir).resolve() if output_dir is not None else (upload_root / "output").resolve()
        rel = normalized_url[len("/output/"):]
    else:
        return None
    expected_parts = _split_clean_segments(rel)
    if not expected_parts:
        return None
    candidate = safe_join_under(root, *expected_parts)
    if candidate is None:
        return None
    if is_path_inside_blobs(candidate, upload_root):
        return None
    try:
        real_root = root.resolve(strict=True)
        real_candidate = candidate.resolve(strict=True)
        if not real_candidate.is_file() or real_candidate == real_root:
            return None
        if is_path_inside_blobs(real_candidate, upload_root):
            return None
        actual_parts = real_candidate.relative_to(real_root).parts
    except (OSError, ValueError):
        return None

    # 真实落盘路径校验：彻底阻断 Windows 8.3 短文件名别名、NTFS 尾点/尾空格别名与符号链接跳转
    if any(_is_blob_segment(seg) for seg in actual_parts):
        return None
    if normalized_url.startswith("/assets/images/"):
        if tuple(seg.lower() for seg in actual_parts) != tuple(seg.lower() for seg in expected_parts):
            return None
    else:
        if actual_parts != tuple(expected_parts):
            return None
    return real_candidate


def resolve_readable_media(
    url: str | dict | None,
    *,
    upload_root: Path | str | None = None,
    assets_dir: Path | str | None = None,
    output_dir: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
    include_deleted: bool = False,
) -> ResolvedMedia | None:
    """统一双栈只读媒体解析入口：先查 CAS 逻辑表，未命中则安全回落原物理目录。"""
    raw = url.get("url", "") if isinstance(url, dict) else url
    if not isinstance(raw, str) or not raw.strip():
        return None
    if is_forbidden_blob_url(raw) or has_unsafe_media_path_segment(raw):
        return None
    normalized = normalize_media_logical_url(raw)
    if not normalized:
        return None

    eff_upload_root = Path(upload_root).resolve() if upload_root is not None else _default_upload_root()
    eff_assets_dir = Path(assets_dir).resolve() if assets_dir is not None else None
    eff_output_dir = Path(output_dir).resolve() if output_dir is not None else None

    # 若调用方显式覆写了 assets_dir（如单元测试 monkeypatch main.ASSETS_DIR），同步推导其对应的 upload_root
    if upload_root is None and eff_assets_dir is not None and eff_assets_dir.name.lower() == "assets":
        eff_upload_root = eff_assets_dir.parent
    elif upload_root is None and eff_output_dir is not None and eff_output_dir.name.lower() == "output":
        eff_upload_root = eff_output_dir.parent

    ref = lookup_logical_ref(normalized, conn=conn, upload_root=eff_upload_root)
    if ref is not None:
        if not include_deleted and ref.get("deleted_at") is not None:
            if not _has_active_scope_grant(normalized, conn=conn, upload_root=eff_upload_root):
                return None
        if ref.get("storage_driver") == "local" and int(ref.get("immutability_verified") or 0) == 1:
            driver = LocalCasDriver(eff_upload_root)
            blob_path = driver.resolve_local_path(str(ref.get("storage_key") or ""))
            if blob_path is not None:
                return ResolvedMedia(
                    logical_url=normalized,
                    physical_path=blob_path,
                    source="cas",
                    blob_sha256=str(ref.get("blob_sha256") or ""),
                    original_name=str(ref.get("original_name") or ""),
                    size_bytes=int(ref["size_bytes"]) if ref.get("size_bytes") is not None else None,
                    mime_type=str(ref.get("mime_type") or ""),
                )
        # 逻辑表已登记但物理块丢失时绝不错误回落到其他文件
        return None

    legacy_path = _resolve_legacy_file(
        normalized,
        upload_root=eff_upload_root,
        assets_dir=eff_assets_dir,
        output_dir=eff_output_dir,
    )
    if legacy_path is None:
        return None
    try:
        size_bytes = legacy_path.stat().st_size
    except OSError:
        size_bytes = None
    return ResolvedMedia(
        logical_url=normalized,
        physical_path=legacy_path,
        source="legacy",
        blob_sha256="",
        original_name=legacy_path.name,
        size_bytes=size_bytes,
        mime_type=mimetypes.guess_type(legacy_path.name)[0] or "",
    )


def resolve_readable_file(
    url: str | dict | None,
    *,
    upload_root: Path | str | None = None,
    assets_dir: Path | str | None = None,
    output_dir: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
) -> str | None:
    """薄包装：返回可供读取的本地物理路径字符串，不存在或被拦截返回 None。"""
    resolved = resolve_readable_media(
        url,
        upload_root=upload_root,
        assets_dir=assets_dir,
        output_dir=output_dir,
        conn=conn,
    )
    return str(resolved.physical_path) if resolved is not None else None


class CasFallbackStaticFiles(StaticFiles):
    """支持 CAS 双栈解析、Windows 路径别名阻断与 `/.blobs/` 硬拦截的静态文件挂载组件。

    完整保留 Starlette `StaticFiles` 原生的 `Range`（视频分段播放 206）、`HEAD`、
    `ETag`、`Last-Modified` 与条件缓存协商能力。
    """

    def __init__(
        self,
        *,
        url_prefix: str,
        directory: str | os.PathLike[str],
        upload_root_getter: Callable[[], Path] | None = None,
        check_dir: bool = False,
    ) -> None:
        super().__init__(directory=directory, check_dir=check_dir)
        self.url_prefix = "/" + url_prefix.strip("/")
        self._upload_root_getter = upload_root_getter

    async def get_response(self, path: str, scope) -> Response:
        if scope.get("method", "GET").upper() not in ("GET", "HEAD"):
            return PlainTextResponse("Method Not Allowed", status_code=405)

        # 先校验 ASGI 原始请求路径（raw_path / path），避免 Starlette get_path 在 Windows 上用
        # os.path.normpath 提前转换分隔符或折叠路径段别名
        raw_path_bytes = scope.get("raw_path")
        raw_scope_path = (
            raw_path_bytes.decode("latin-1", errors="ignore")
            if isinstance(raw_path_bytes, (bytes, bytearray)) and raw_path_bytes
            else str(scope.get("path") or "")
        )
        if raw_scope_path and (
            is_forbidden_blob_url(raw_scope_path)
            or has_unsafe_media_path_segment(raw_scope_path, check_query=False)
        ):
            return PlainTextResponse("Not Found", status_code=404)

        # Starlette StaticFiles.get_path 在 Windows 上会用 os.path.join 生成反斜杠分隔符，还原为 POSIX 逻辑路径
        rel = str(path or "").replace("\\", "/").lstrip("/")
        logical_url = f"{self.url_prefix}/{rel}" if rel else self.url_prefix
        if is_forbidden_blob_url(logical_url) or has_unsafe_media_path_segment(logical_url, check_query=False):
            return PlainTextResponse("Not Found", status_code=404)

        upload_root = self._upload_root_getter() if self._upload_root_getter else _default_upload_root()
        assets_dir = Path(self.directory) if self.url_prefix == "/assets" and self.directory else None
        output_dir = Path(self.directory) if self.url_prefix == "/output" and self.directory else None
        resolved = resolve_readable_media(
            logical_url,
            upload_root=upload_root,
            assets_dir=assets_dir,
            output_dir=output_dir,
        )
        if resolved is None:
            return PlainTextResponse("Not Found", status_code=404)

        try:
            stat_result = os.stat(resolved.physical_path)
        except OSError:
            return PlainTextResponse("Not Found", status_code=404)
        response = self.file_response(str(resolved.physical_path), stat_result, scope)
        if resolved.source == "cas":
            preferred_mime = resolved.mime_type or mimetypes.guess_type(resolved.logical_url)[0] or ""
            if preferred_mime and response.status_code == 200:
                response.headers["content-type"] = preferred_mime
        return response
