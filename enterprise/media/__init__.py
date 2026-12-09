"""企业级共享媒体核心层（Schema v6 CAS 去重与双栈只读解析）。

`main.py` 与 `enterprise/gateway.py` 仅作薄装配调用本包，保持单向无循环依赖。
"""
from enterprise.media.archive_stream import (
    ArchiveExportError,
    ArchiveImportError,
    EXPORT_MODE_IN_SITE_REFERENCE,
    EXPORT_MODE_PORTABLE_FULL,
    IN_SITE_REFERENCE_LABEL,
    IN_SITE_REFERENCE_NOTICE,
    PreparedArchiveExport,
    build_in_site_reference_workflow,
    cancel_import_session,
    collect_archive_media_urls,
    commit_import_session,
    evaluate_storage_quota,
    get_import_session,
    init_import_session,
    iter_zip64_stream,
    preflight_export_resources,
    prepare_portable_canvas_archive,
    prepare_portable_workflow_archive,
    recover_archive_import_sessions_on_startup,
    write_import_chunk,
)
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
