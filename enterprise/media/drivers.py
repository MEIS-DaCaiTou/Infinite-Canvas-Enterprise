"""不可变媒体内容寻址存储驱动抽象（LocalCasDriver 与预留 S3 协议接口）。

核心安全与并发契约：
1. 所有共享物理块强制落盘在只追加、不可变的 `UPLOAD_ROOT/assets/.blobs/h01/h23/<sha256><ext>`；
2. 写入全程流式经 `.blobs/.tmp/<uuid>.part` 边写边算 SHA-256，完成后 `flush + fsync`；
3. Windows NTFS 并发安全发布：按 `sha256` 分片锁 + 创建型原子硬链接 `os.link`（`FileExistsError`
   视为并发去重命中，绝不覆盖或冲突正在读取的读者句柄），`finally` 保证 0 `.part` 残留；
4. 驱动层仅暴露写入与只读路径解析，不提供任何自动物理删除业务媒体接口。
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

from enterprise.media.paths import BLOBS_DIR_NAME, normalize_extension, safe_join_under

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_LOCK_STRIPES = 64
_PUBLISH_LOCKS: tuple[threading.RLock, ...] = tuple(threading.RLock() for _ in range(_LOCK_STRIPES))
_STREAM_CHUNK_BYTES = 256 * 1024


def stripe_lock(sha256_hex: str) -> threading.RLock:
    """返回按 SHA-256 前缀分片的可重入互斥锁，用于串行化同内容查重、物理发布与入库。"""
    digest = str(sha256_hex or "").strip().lower()
    if not _SHA256_RE.fullmatch(digest):
        raise ValueError("MEDIA_CAS_SHA256_INVALID")
    return _PUBLISH_LOCKS[int(digest[:4], 16) % _LOCK_STRIPES]


_stripe_lock = stripe_lock


@dataclass(frozen=True)
class BlobObject:
    """不可变物理 Blob 描述记录。"""

    sha256: str
    storage_driver: str
    storage_key: str
    size_bytes: int
    ext: str
    mime_type: str = ""
    immutability_verified: int = 1


class BlobStorageDriver(Protocol):
    """内容寻址对象存储抽象协议（本地不可变 CAS 与未来 S3/OSS 共用）。"""

    driver_name: str

    def storage_key_for(self, sha256_hex: str, ext: str) -> str: ...

    def exists(self, storage_key: str) -> bool: ...

    def resolve_local_path(self, storage_key: str) -> Path | None: ...


class LocalCasDriver:
    """基于本地不可变目录 `UPLOAD_ROOT/assets/.blobs/` 的内容寻址驱动。"""

    driver_name: str = "local"

    def __init__(self, upload_root: Path | str) -> None:
        self.upload_root = Path(upload_root).resolve()
        self.blobs_root = self.upload_root / "assets" / BLOBS_DIR_NAME
        self.tmp_root = self.blobs_root / ".tmp"

    def storage_key_for(self, sha256_hex: str, ext: str) -> str:
        digest = str(sha256_hex or "").strip().lower()
        if not _SHA256_RE.fullmatch(digest):
            raise ValueError("MEDIA_CAS_SHA256_INVALID")
        norm_ext = normalize_extension(ext, ".bin")
        return f"{digest[:2]}/{digest[2:4]}/{digest}{norm_ext}"

    def resolve_local_path(self, storage_key: str) -> Path | None:
        """安全解析 `storage_key` 对应的本地物理路径（严格限制在 `.blobs/` 内部）。"""
        key = str(storage_key or "").strip().replace("\\", "/").lstrip("/")
        if not key or key.startswith(".tmp/") or "/.tmp/" in key:
            return None
        candidate = safe_join_under(self.blobs_root, key)
        if candidate is None:
            return None
        try:
            if not candidate.is_file():
                return None
        except OSError:
            return None
        return candidate

    def exists(self, storage_key: str) -> bool:
        return self.resolve_local_path(storage_key) is not None

    def find_existing_blob_by_sha256(
        self,
        sha256_hex: str,
        *,
        size_bytes: int | None = None,
        mime_type: str = "",
    ) -> BlobObject | None:
        """扫描分片目录下是否已存在同一 SHA-256 的任意后缀不可变物理块。

        配合按哈希分片锁与 SQLite `BEGIN IMMEDIATE`，避免不同后缀并发上传或崩溃后重传产生孤立副本。
        """
        digest = str(sha256_hex or "").strip().lower()
        if not _SHA256_RE.fullmatch(digest):
            return None
        bucket_dir = self.blobs_root / digest[:2] / digest[2:4]
        if not bucket_dir.is_dir():
            return None
        prefix = f"{digest}."
        try:
            entries = sorted(bucket_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return None
        for entry in entries:
            if not entry.name.startswith(prefix):
                continue
            try:
                if not entry.is_file():
                    continue
                actual_size = entry.stat().st_size
                if size_bytes is not None and actual_size != size_bytes:
                    continue
            except OSError:
                continue
            ext = normalize_extension(entry.suffix, ".bin")
            storage_key = f"{digest[:2]}/{digest[2:4]}/{entry.name}"
            return BlobObject(
                sha256=digest,
                storage_driver=self.driver_name,
                storage_key=storage_key,
                size_bytes=actual_size,
                ext=ext,
                mime_type=mime_type,
                immutability_verified=1,
            )
        return None

    def stage_stream(
        self,
        stream: BinaryIO,
        *,
        max_bytes: int | None = None,
    ) -> tuple[Path, str, int]:
        """流式写入隔离临时文件 `.blobs/.tmp/<uuid>.part`，同时计算 SHA-256 与字节长度。"""
        self.tmp_root.mkdir(parents=True, exist_ok=True)
        part_path = self.tmp_root / f"{uuid.uuid4().hex}.part"
        hasher = hashlib.sha256()
        total = 0
        try:
            with part_path.open("wb") as handle:
                while True:
                    chunk = stream.read(_STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if max_bytes is not None and total > max_bytes:
                        raise ValueError("MEDIA_CAS_PAYLOAD_TOO_LARGE")
                    hasher.update(chunk)
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            return part_path, hasher.hexdigest(), total
        except Exception:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def publish_staged(
        self,
        part_path: Path,
        *,
        sha256_hex: str,
        size_bytes: int,
        ext: str,
        mime_type: str = "",
        existing_storage_key: str = "",
    ) -> tuple[BlobObject, bool]:
        """将已落盘并 fsync 的 `.part` 文件并发安全地发布到不可变 `.blobs/`。

        若目标 Blob 已存在（包括数据库已登记的 `existing_storage_key` 或同哈希并发抢先发布），
        直接丢弃 `.part` 并返回 `(blob, created_new=False)`，绝不覆写既有不可变文件。
        """
        digest = str(sha256_hex or "").strip().lower()
        if not _SHA256_RE.fullmatch(digest):
            raise ValueError("MEDIA_CAS_SHA256_INVALID")
        norm_ext = normalize_extension(ext, ".bin")

        try:
            with _stripe_lock(digest):
                if existing_storage_key:
                    existing_path = self.resolve_local_path(existing_storage_key)
                    if existing_path is not None:
                        try:
                            if existing_path.stat().st_size == size_bytes:
                                return (
                                    BlobObject(
                                        sha256=digest,
                                        storage_driver=self.driver_name,
                                        storage_key=existing_storage_key,
                                        size_bytes=size_bytes,
                                        ext=normalize_extension(existing_path.suffix, norm_ext),
                                        mime_type=mime_type,
                                        immutability_verified=1,
                                    ),
                                    False,
                                )
                        except OSError:
                            pass

                # 即使请求扩展名与既有物理块不同，也优先复用同 SHA-256 已有不可变物理块（0 孤立副本）
                existing_disk_blob = self.find_existing_blob_by_sha256(
                    digest,
                    size_bytes=size_bytes,
                    mime_type=mime_type,
                )
                if existing_disk_blob is not None:
                    return existing_disk_blob, False

                storage_key = self.storage_key_for(digest, norm_ext)
                target_path = safe_join_under(self.blobs_root, storage_key)
                if target_path is None:
                    raise ValueError("MEDIA_CAS_STORAGE_KEY_INVALID")
                target_path.parent.mkdir(parents=True, exist_ok=True)

                # 已存在且字节数吻合：直接去重复用，不执行任何重命名/覆写
                if target_path.is_file():
                    try:
                        if target_path.stat().st_size == size_bytes:
                            return (
                                BlobObject(
                                    sha256=digest,
                                    storage_driver=self.driver_name,
                                    storage_key=storage_key,
                                    size_bytes=size_bytes,
                                    ext=norm_ext,
                                    mime_type=mime_type,
                                    immutability_verified=1,
                                ),
                                False,
                            )
                    except OSError:
                        pass

                # 优先采用创建型原子硬链接 os.link：Windows NTFS 下绝不与并发读者冲突
                created_new = False
                try:
                    os.link(part_path, target_path)
                    created_new = True
                except FileExistsError:
                    created_new = False
                except OSError:
                    # 少数不支持硬链接的文件系统回落为原子替换（若并发导致 PermissionError 且目标已存在则视为去重命中）
                    try:
                        os.replace(part_path, target_path)
                        created_new = True
                    except PermissionError:
                        if target_path.is_file() and target_path.stat().st_size == size_bytes:
                            created_new = False
                        else:
                            raise

                if not target_path.is_file() or target_path.stat().st_size != size_bytes:
                    raise OSError("MEDIA_CAS_PUBLISH_VERIFICATION_FAILED")

                return (
                    BlobObject(
                        sha256=digest,
                        storage_driver=self.driver_name,
                        storage_key=storage_key,
                        size_bytes=size_bytes,
                        ext=norm_ext,
                        mime_type=mime_type,
                        immutability_verified=1,
                    ),
                    created_new,
                )
        finally:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass
