"""企业级共享媒体核心层（Schema v6 CAS 去重与双栈只读解析）。

`main.py` 与 `enterprise/gateway.py` 仅作薄装配调用本包，保持单向无循环依赖。
"""
from enterprise.media.drivers import BlobObject, BlobStorageDriver, LocalCasDriver, stripe_lock
from enterprise.media.ingest import (
    IngestResult,
    ingest_media_bytes,
    ingest_media_file,
    ingest_media_stream,
    restore_logical_ref,
    soft_delete_logical_ref,
)
from enterprise.media.paths import (
    BLOBS_DIR_NAME,
    BLOBS_RELATIVE_PREFIX,
    has_unsafe_media_path_segment,
    is_forbidden_blob_url,
    is_local_absolute_url,
    is_local_resource_host,
    is_path_inside_blobs,
    normalize_extension,
    normalize_media_logical_url,
    safe_join_under,
)
from enterprise.media.resolver import (
    CasFallbackStaticFiles,
    ResolvedMedia,
    lookup_logical_ref,
    resolve_readable_file,
    resolve_readable_media,
)

__all__ = [
    "BLOBS_DIR_NAME",
    "BLOBS_RELATIVE_PREFIX",
    "BlobObject",
    "BlobStorageDriver",
    "CasFallbackStaticFiles",
    "IngestResult",
    "LocalCasDriver",
    "ResolvedMedia",
    "has_unsafe_media_path_segment",
    "ingest_media_bytes",
    "ingest_media_file",
    "ingest_media_stream",
    "is_forbidden_blob_url",
    "is_local_absolute_url",
    "is_local_resource_host",
    "is_path_inside_blobs",
    "lookup_logical_ref",
    "normalize_extension",
    "normalize_media_logical_url",
    "resolve_readable_file",
    "resolve_readable_media",
    "restore_logical_ref",
    "safe_join_under",
    "soft_delete_logical_ref",
    "stripe_lock",
]
