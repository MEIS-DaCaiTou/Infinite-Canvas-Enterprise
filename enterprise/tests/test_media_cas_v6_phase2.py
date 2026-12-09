"""Schema v6 第二阶段全项验收与故障演练测试（D1–D3、E1–E4）。

覆盖范围：
- D1：站内引用（轻量 JSON）vs 跨环境流式 ZIP64 完整导出（1,350 处引用 0 截断、包内 SHA-256 折叠去重、
      ZIP64 `testzip() is None`、二次导入 0 新增物理占盘、历史旧 ZIP 工作流向下兼容）；
- D2：兼容历史旧版 `canvas.json + resources-manifest.json` ZIP 与 `workflow.json` ZIP，
      以及 `append_workflow` 幂等防重复追加；
- D3：8 GiB 静态上限、双分区动态磁盘封顶（507）、全局暂存配额（507）、并发会话配额（429）、
      Idempotency-Key 复用与冲突（409）、X-Chunk-SHA256 与分片长度精确校验（400）、
      Zip-Slip／加密条目／压缩比炸弹拦截；
- E1：缺失或无权资源导出硬失败（409 `ARCHIVE_EXPORT_MISSING_RESOURCES`），严禁静默丢图；
- E2：流式导出中途断连自动释放全部源文件句柄、零异常泄露；
- E3：上传完成至 `commit` 期间权限变动（账号停用、调离部门、画布转为只读公共模板）二次实时鉴权拦截并清暂存；
- E4：提交前后崩溃与取消演练（画布写完未标 `completed` 崩溃走 Finalize-Only 0 重复画布；
      进入 `finalizing`／画布已写入后取消一律返 409 且不写 `cancel_requested_at`；
      `committing` 中途取消协作排空转 `aborted`；`cancelling` 途中崩溃重启保留取消意图收敛 `aborted`；
      并发重复 `commit` 与 `committing` 崩溃降级 `interrupted` 复用原 `result_canvas_id` 重试）。
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import os
import sqlite3
import struct
import threading
import time
import zipfile
import zlib
from collections import namedtuple
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from enterprise import db as edb
from enterprise import gateway, interceptors
from enterprise.media.archive_stream import (
    ArchiveExportError,
    ArchiveImportError,
    EXPORT_MODE_IN_SITE_REFERENCE,
    EXPORT_MODE_PORTABLE_FULL,
    IN_SITE_REFERENCE_LABEL,
    cancel_import_session,
    commit_import_session,
    get_import_session,
    init_import_session,
    prepare_portable_canvas_archive,
    recover_archive_import_sessions_on_startup,
    write_import_chunk,
)
from enterprise.media.ingest import ingest_media_bytes
from enterprise.media.resolver import resolve_readable_file
from enterprise.migrations.media_cas_v6 import release_registry as v6_registry
from enterprise.migrations.versioned import initialize_current_schema_in_transaction
from enterprise.paths import derive_development_path_roots
from enterprise.policies import workspace_scope as ws_scope


@pytest.mark.parametrize("archive_format", ["json", "zip"])
@pytest.mark.parametrize("target_scope", ["personal", "department"])
def test_import_checks_current_read_access_for_unbundled_media(env_v6_p2, archive_format, target_scope):
    env = env_v6_p2
    users, roots = env["users"], env["roots"]
    private = ingest_media_bytes(
        _make_png(12, 12, (30, 90, 140)), logical_url="/assets/input/member_b_reference.png",
        ext=".png", media_kind="image", owner_user_id="u_b", upload_root=roots.UPLOAD_ROOT,
    ).logical_url
    assert not interceptors.can_access_resource(users["a"], private)
    document = {"title": "站内引用校验", "kind": "smart", "nodes": [{"id": "ref", "url": private}]}
    payload = json.dumps(document).encode()
    if archive_format == "zip":
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("canvas.json", payload)
        payload = archive.getvalue()
    session = _upload_bytes_via_chunks(
        users["a"], payload, filename=f"reference.{archive_format}",
        target_scope=target_scope, target_department_id="dept_design" if target_scope == "department" else "",
    )
    before = set((roots.DATA_ROOT / "canvases").iterdir())
    with pytest.raises(ArchiveImportError):
        commit_import_session(users["a"], session_id=session["session_id"], wait_seconds=5)
    assert get_import_session(users["a"], session_id=session["session_id"])["status"] == "failed"
    assert set((roots.DATA_ROOT / "canvases").iterdir()) == before
    assert not interceptors.can_access_resource(users["a"], private)


def test_finalizing_io_failure_keeps_published_canvas_recoverable(env_v6_p2, monkeypatch):
    users, roots = env_v6_p2["users"], env_v6_p2["roots"]
    payload = json.dumps({"title": "收尾重试", "nodes": [], "connections": []}).encode()
    session = _upload_bytes_via_chunks(users["a"], payload, filename="recover.json")

    def fail_after_write(*_):
        raise OSError("temporary finalize failure")

    try:
        commit_import_session(users["a"], session_id=session["session_id"], wait_seconds=5,
                              test_hooks={"on_after_canvas_write_before_complete": fail_after_write})
    except ArchiveImportError:
        pass
    state = get_import_session(users["a"], session_id=session["session_id"])
    assert state["status"] == "finalizing"
    from enterprise.media import archive_stream as archive

    def unavailable_canvas(_path):
        raise OSError("temporary canvas read failure")

    with monkeypatch.context() as recovery:
        recovery.setattr(archive, "read_json", unavailable_canvas)
        assert recover_archive_import_sessions_on_startup()["downgraded_to_interrupted"] == 0
        assert get_import_session(users["a"], session_id=session["session_id"])["status"] == "finalizing"
    with pytest.raises(ArchiveImportError) as cancellation:
        cancel_import_session(users["a"], session_id=session["session_id"])
    assert cancellation.value.status_code == 409
    assert recover_archive_import_sessions_on_startup()["finalized_completed"] == 1
    done = get_import_session(users["a"], session_id=session["session_id"])
    assert done["status"] == "completed"
    assert interceptors.can_access_canvas(users["a"], done["result_canvas_id"])
    assert len(list((roots.DATA_ROOT / "canvases").glob("canvas_imp_*.json"))) == 1


def test_append_workflow_only_grants_new_public_media(env_v6_p2):
    users, roots = env_v6_p2["users"], env_v6_p2["roots"]
    image = ingest_media_bytes(
        _make_png(12, 12, (80, 120, 160)), logical_url="/assets/input/shared_append_reference.png",
        ext=".png", media_kind="image", owner_user_id="u_sys", upload_root=roots.UPLOAD_ROOT,
    ).logical_url
    _seed_canvas(roots, "append_public", "u_sys", {"nodes": [{"id": "original", "url": image}]}, scope="company")
    ws_scope.sync_resource_scope_diff([], [image], scope="company")
    assert ws_scope.resource_public_ref_count(image) == 1
    payload = json.dumps({"nodes": [{"id": "another", "url": image}], "connections": []}).encode()
    session = _upload_bytes_via_chunks(users["sys"], payload, filename="append.json",
                                      mode="append_workflow", target_canvas_id="append_public")
    code, done = commit_import_session(users["sys"], session_id=session["session_id"], wait_seconds=5)
    assert code == 200 and done["status"] == "completed"
    assert ws_scope.resource_public_ref_count(image) == 1


def test_site_reference_access_tracks_current_workflow_scope(env_v6_p2):
    users, roots = env_v6_p2["users"], env_v6_p2["roots"]
    image = ingest_media_bytes(
        b"workflow-reference", logical_url="/assets/input/workflow_reference.png",
        ext=".png", media_kind="image", owner_user_id="u_a", upload_root=roots.UPLOAD_ROOT,
    ).logical_url
    ws_scope.set_asset_scope("item", "workflow_item", scope="department", department_id="dept_design", contributor_user_id="u_a")
    asset_library = roots.DATA_ROOT / "asset_library.json"
    item = {"id": "workflow_item", "export_mode": "in_site_reference", "referenced_urls": [image]}
    document = {"libraries": [{"id": "team", "categories": [{"id": "workflows", "items": [item]}]}]}
    asset_library.write_text(json.dumps(document), encoding="utf-8")
    assert interceptors.can_access_resource(users["b"], image)
    assert not interceptors.can_access_resource(users["c"], image)

    document["libraries"][0]["categories"][0]["items"].clear()
    asset_library.write_text(json.dumps(document), encoding="utf-8")
    assert not interceptors.can_access_resource(users["b"], image)
    assert interceptors.can_access_resource(users["a"], image)


def test_append_nested_workflow_remaps_group_references_and_rejects_wrong_canvas_kind(env_v6_p2):
    users, roots = env_v6_p2["users"], env_v6_p2["roots"]
    path = _seed_canvas(roots, "append_private", "u_a", {"kind": "classic", "nodes": [], "connections": []})
    document = {"canvas_kind": "smart", "workflow": {
        "nodes": [{"id": "group", "type": "group", "items": ["image"]}, {"id": "image", "type": "image"}],
        "connections": [{"id": "old", "from": "group", "to": "image"}],
    }}
    def upload():
        return _upload_bytes_via_chunks(users["a"], json.dumps(document).encode(), filename="nested.json",
                                        mode="append_workflow", target_canvas_id="append_private")
    before = path.read_bytes()
    with pytest.raises(ArchiveImportError) as rejected:
        commit_import_session(users["a"], session_id=upload()["session_id"], wait_seconds=5)
    assert rejected.value.code == "ARCHIVE_IMPORT_CANVAS_KIND_MISMATCH"
    assert path.read_bytes() == before

    document["canvas_kind"] = "classic"
    status, done = commit_import_session(users["a"], session_id=upload()["session_id"], wait_seconds=5)
    assert status == 200 and done["status"] == "completed"
    persisted = json.loads(path.read_text(encoding="utf-8"))
    group, image = persisted["nodes"]
    connection, = persisted["connections"]
    assert group["items"] == [image["id"]]
    assert (connection["from"], connection["to"]) == (group["id"], image["id"])
    assert connection["id"] != "old"

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _make_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    r, g, b = rgb
    raw = b"".join(b"\x00" + bytes([r, g, b]) * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _upload_bytes_via_chunks(
    user: dict,
    archive_bytes: bytes,
    *,
    filename: str = "archive.zip",
    mode: str = "new_canvas",
    target_project_id: str = "default",
    target_canvas_id: str = "",
    target_scope: str = "personal",
    target_department_id: str = "",
    chunk_size: int = 1024 * 1024,
    idempotency_key: str = "",
    include_whole_sha: bool = True,
) -> dict:
    session = init_import_session(
        user,
        filename=filename,
        total_size=len(archive_bytes),
        mode=mode,
        target_project_id=target_project_id,
        target_canvas_id=target_canvas_id,
        target_scope=target_scope,
        target_department_id=target_department_id,
        expected_archive_sha256=_sha256(archive_bytes) if include_whole_sha else "",
        chunk_size=chunk_size,
        idempotency_key=idempotency_key,
    )
    sid = session["session_id"]
    total_chunks = session["total_chunks"]
    for idx in range(total_chunks):
        part = archive_bytes[idx * chunk_size : (idx + 1) * chunk_size]
        session = write_import_chunk(
            user,
            session_id=sid,
            chunk_index=idx,
            chunk_bytes=part,
            chunk_sha256=_sha256(part),
        )
    return session


@pytest.fixture
def env_v6_p2(tmp_path: Path, monkeypatch):
    """构建隔离的 Schema v6 运行环境（含多角色、部门、独立磁盘与零生产触碰）。"""
    from enterprise import paths as process_paths

    roots = derive_development_path_roots(tmp_path)
    monkeypatch.setattr(process_paths, "_installed_roots", None)
    process_paths.install_path_roots_for_process(roots)
    (roots.APP_ROOT / "static").mkdir(exist_ok=True)
    import main as app_main
    for d in (
        roots.DATA_ROOT / "canvases",
        roots.DATA_ROOT / "conversations",
        roots.UPLOAD_ROOT / "assets" / "input",
        roots.UPLOAD_ROOT / "assets" / "output",
        roots.UPLOAD_ROOT / "assets" / "library",
        roots.UPLOAD_ROOT / "assets" / "uploads",
        roots.UPLOAD_ROOT / "output",
        roots.CACHE_ROOT / "archive_imports",
    ):
        d.mkdir(parents=True, exist_ok=True)

    db_path = roots.DATA_ROOT / "enterprise.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        edb.ensure_db_schema_in_connection(conn)
        conn.execute("BEGIN IMMEDIATE")
        initialize_current_schema_in_transaction(conn, registry=v6_registry())
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_sys", "sysadmin", "h", "系统管理员", 1, "super_admin", 1, 1, 100),
        )
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_a", "member_a", "h", "设计成员A", 0, "user", 1, 1, 100),
        )
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_b", "member_b", "h", "设计成员B", 0, "user", 1, 1, 100),
        )
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_c", "member_c", "h", "市场成员C", 0, "user", 1, 1, 100),
        )
        conn.execute("INSERT INTO departments(id,name,active) VALUES ('dept_design','设计部',1)")
        conn.execute("INSERT INTO departments(id,name,active) VALUES ('dept_mkt','市场部',1)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_a','dept_design',0)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_b','dept_design',0)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_c','dept_mkt',0)")
        conn.commit()

    monkeypatch.setattr(edb, "PATH_ROOTS", roots)
    monkeypatch.setattr(edb, "DB_PATH", str(db_path))
    monkeypatch.setattr(interceptors, "PATH_ROOTS", roots)
    monkeypatch.setattr(interceptors, "_CANVAS_DATA_DIR", roots.DATA_ROOT / "canvases")
    monkeypatch.setattr(interceptors, "_ASSET_LIBRARY_FILE", roots.DATA_ROOT / "asset_library.json")
    monkeypatch.setattr(app_main, "ASSETS_DIR", str(roots.UPLOAD_ROOT / "assets"))
    monkeypatch.setattr(app_main, "OUTPUT_DIR", str(roots.UPLOAD_ROOT / "output"))
    monkeypatch.setattr(app_main, "OUTPUT_INPUT_DIR", str(roots.UPLOAD_ROOT / "assets" / "input"))
    monkeypatch.setattr(app_main, "OUTPUT_OUTPUT_DIR", str(roots.UPLOAD_ROOT / "assets" / "output"))
    monkeypatch.setattr(app_main, "ASSET_LIBRARY_DIR", str(roots.UPLOAD_ROOT / "assets" / "library"))
    monkeypatch.setattr(app_main, "ASSET_LIBRARY_PATH", str(roots.DATA_ROOT / "asset_library.json"))
    # 测试环境放宽最小磁盘预留为 64 MiB，避免受宿主机瞬时空间波动影响（D3 专项测试会显式注入小盘模拟）
    monkeypatch.setenv("ICE_MIN_DISK_RESERVE_BYTES", str(64 * 1024 * 1024))

    users = {
        "sys": {"id": "u_sys", "user_id": "u_sys", "username": "sysadmin", "is_admin": True, "role": "super_admin", "auth_version": 1},
        "a": {"id": "u_a", "user_id": "u_a", "username": "member_a", "is_admin": False, "role": "user", "auth_version": 1},
        "b": {"id": "u_b", "user_id": "u_b", "username": "member_b", "is_admin": False, "role": "user", "auth_version": 1},
        "c": {"id": "u_c", "user_id": "u_c", "username": "member_c", "is_admin": False, "role": "user", "auth_version": 1},
    }
    return {"roots": roots, "db_path": db_path, "users": users, "main": app_main}


def _seed_canvas(roots, canvas_id: str, owner_user_id: str, doc: dict, *, scope: str = "personal", department_id: str = "") -> Path:
    path = roots.DATA_ROOT / "canvases" / f"{canvas_id}.json"
    doc_copy = dict(doc)
    doc_copy.setdefault("id", canvas_id)
    doc_copy.setdefault("project", "default")
    path.write_text(json.dumps(doc_copy, ensure_ascii=False, indent=2), encoding="utf-8")
    edb.record_canvas_owner(owner_user_id, canvas_id)
    ws_scope.set_canvas_scope(
        canvas_id,
        scope=scope,
        department_id=department_id,
        owner_user_id=owner_user_id if scope == "personal" else "",
        contributor_user_id=owner_user_id,
    )
    return path


# ── D1：站内引用 vs 跨环境流式 ZIP64 导出（>1,300 资源 0 截断 + 去重 + 历史兼容） ──


def test_d1_in_site_reference_vs_portable_export_over_1300_resources_no_truncation_and_legacy_zip_compat(env_v6_p2, monkeypatch):
    """D1：验证站内引用标示、历史旧 ZIP 兼容、1,350 资源 0 截断流式 ZIP64 导出、包内去重与二次导入 0 新增占盘。"""
    roots = env_v6_p2["roots"]
    app_main = env_v6_p2["main"]
    u = env_v6_p2["users"]

    # 1. 准备 40 张不同图片（一半存 CAS .blobs，一半存旧目录 assets/output），再构造 1,350 处引用（含大量重复）
    unique_urls: list[str] = []
    for idx in range(20):
        img = _make_png(24, 24, ((idx * 11) % 255, (idx * 29) % 255, (idx * 47) % 255))
        ing = ingest_media_bytes(
            img,
            logical_url=f"/assets/input/d1_cas_{idx:03d}.png",
            ext=".png",
            original_name=f"cas_{idx:03d}.png",
            media_kind="image",
            mime_type="image/png",
            owner_user_id="u_a",
            source="test_d1",
            upload_root=roots.UPLOAD_ROOT,
        )
        unique_urls.append(ing.logical_url)
    for idx in range(20):
        img = _make_png(24, 24, (200 - idx * 5, 40 + idx * 7, 120 + idx * 3))
        rel_url = f"/assets/output/d1_legacy_{idx:03d}.png"
        (roots.UPLOAD_ROOT / "assets" / "output" / f"d1_legacy_{idx:03d}.png").write_bytes(img)
        edb.record_resource_owner("u_a", rel_url, "test_d1")
        unique_urls.append(rel_url)

    # 构造 1,350 个独立 logical_url（通过 1,310 个指向同内容的新 CAS logical_url + 40 个基础 URL），突破 1,000 截断线！
    all_1350_urls = list(unique_urls)
    dup_payload = _make_png(24, 24, (11, 22, 33))
    dup_sha = _sha256(dup_payload)
    # 写入 1 份物理 blob，并批量登记 1,310 条独立 logical_url 指向该同一 blob
    ing_first = ingest_media_bytes(
        dup_payload,
        logical_url="/assets/input/d1_bulk_0000.png",
        ext=".png",
        original_name="bulk_0000.png",
        media_kind="image",
        mime_type="image/png",
        owner_user_id="u_a",
        source="test_d1",
        upload_root=roots.UPLOAD_ROOT,
    )
    all_1350_urls.append(ing_first.logical_url)
    with closing(sqlite3.connect(env_v6_p2["db_path"])) as conn:
        now = int(time.time())
        rows_ref = []
        rows_map = []
        for idx in range(1, 1310):
            lurl = f"/assets/input/d1_bulk_{idx:04d}.png"
            all_1350_urls.append(lurl)
            rows_ref.append((lurl, dup_sha, "u_a", "personal", "", f"bulk_{idx:04d}.png", "image", "test_d1", now, now))
            rows_map.append((lurl, "u_a", "test_d1", now))
        conn.executemany(
            """INSERT INTO media_logical_refs
               (logical_url, blob_sha256, owner_user_id, scope, department_id, original_name, media_kind, source, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            rows_ref,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO user_resource_map(resource_url, user_id, source, created_at) VALUES (?,?,?,?)",
            rows_map,
        )
        conn.commit()

    assert len(all_1350_urls) == 1350
    nodes = [
        {"id": f"n_{i}", "type": "smart", "images": [{"url": url}], "submittedRunInputRefs": [url]}
        for i, url in enumerate(all_1350_urls)
    ]
    _seed_canvas(roots, "cv_1350", "u_a", {"title": "超千图测试画布", "kind": "smart", "nodes": nodes, "connections": []})

    # 2. 通过真实网关路由执行 preflight=1 与完整流式 ZIP64 导出
    async def _http_export():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://test") as client:
            # 注入登录态验证（用真实 JWT token）
            from enterprise.auth import create_token

            token_a = create_token("u_a")
            headers_a = {"Authorization": f"Bearer {token_a}"}

            r_pre = await client.get("/api/canvases/cv_1350/export-archive?preflight=1", headers=headers_a)
            assert r_pre.status_code == 200, r_pre.text
            pre_data = r_pre.json()
            assert pre_data["export_mode"] == EXPORT_MODE_PORTABLE_FULL
            assert pre_data["resource_count"] == 1350
            # 包内按 SHA-256 去重折叠：20 CAS + 20 legacy + 1 bulk = 41 个唯一物理块！
            assert pre_data["unique_blob_count"] == 41

            r_zip = await client.get("/api/canvases/cv_1350/export-archive", headers=headers_a)
            assert r_zip.status_code == 200
            assert r_zip.headers["x-archive-export-mode"] == EXPORT_MODE_PORTABLE_FULL
            assert r_zip.headers["x-archive-resource-count"] == "1350"
            assert r_zip.headers["x-archive-unique-blob-count"] == "41"
            return r_zip.content

    zip_bytes = asyncio.run(_http_export())

    # 校验 ZIP64 严格有效且包含 41 个去重物理块 + 3 个清单 JSON
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert "archive-manifest.json" in names
        assert "canvas.json" in names
        assert "resources-manifest.json" in names
        blob_entries = [n for n in names if n.startswith("blobs/")]
        assert len(blob_entries) == 41
        manifest = json.loads(zf.read("archive-manifest.json").decode("utf-8"))
        assert manifest["resource_count"] == 1350
        assert manifest["unique_blob_count"] == 41

    # 3. 通过分片导入把该 1,350 资源大包导入给用户 B，验证全部引用改写可读；再次导入验证 0 新增占盘！
    blobs_dir = roots.UPLOAD_ROOT / "assets" / ".blobs"
    sess_1 = _upload_bytes_via_chunks(u["b"], zip_bytes, filename="portable_1350.zip", mode="new_canvas")
    code1, res1 = commit_import_session(u["b"], session_id=sess_1["session_id"], wait_seconds=5.0)
    assert code1 == 200 and res1["status"] == "completed"
    cid1 = res1["result_canvas_id"]
    doc1 = json.loads((roots.DATA_ROOT / "canvases" / f"{cid1}.json").read_text(encoding="utf-8"))
    assert len(doc1["nodes"]) == 1350
    sample_url_first = doc1["nodes"][0]["images"][0]["url"]
    sample_url_last = doc1["nodes"][-1]["images"][0]["url"]
    assert sample_url_first.startswith("/assets/input/archive_imp_")
    assert sample_url_last.startswith("/assets/input/archive_imp_")
    assert resolve_readable_file(sample_url_first, upload_root=roots.UPLOAD_ROOT) is not None
    assert resolve_readable_file(sample_url_last, upload_root=roots.UPLOAD_ROOT) is not None
    assert interceptors.can_access_resource(u["b"], sample_url_first) is True
    assert interceptors.can_access_resource(u["c"], sample_url_first) is False

    # 记录首次导入后 .blobs 物理总字节与文件数，再二次导入同一归档，
    # 断言：① .blobs 新增占盘精确为 0 B；② 走纯内存流式 SHA-256 核验零临时盘快路径（stage_stream 调用 0 次、0 .part 写盘）！
    from enterprise.media.drivers import LocalCasDriver

    blobs_after_1 = {p.name: p.stat().st_size for p in blobs_dir.rglob("*") if p.is_file()}
    stage_calls: list[int] = []
    orig_stage_stream = LocalCasDriver.stage_stream

    def _spy_stage_stream(self, stream, *, max_bytes=None):
        stage_calls.append(1)
        return orig_stage_stream(self, stream, max_bytes=max_bytes)

    monkeypatch.setattr(LocalCasDriver, "stage_stream", _spy_stage_stream)
    sess_2 = _upload_bytes_via_chunks(u["b"], zip_bytes, filename="portable_1350_again.zip", mode="new_canvas")
    code2, res2 = commit_import_session(u["b"], session_id=sess_2["session_id"], wait_seconds=5.0)
    assert code2 == 200 and res2["status"] == "completed"
    assert res2["result"]["new_blob_bytes"] == 0
    assert res2["result"]["deduplicated_resources"] == 41
    assert len(stage_calls) == 0, f"已有 CAS 块二次导入不应落 .blobs/.tmp/*.part，实际调用了 {len(stage_calls)} 次"
    blobs_after_2 = {p.name: p.stat().st_size for p in blobs_dir.rglob("*") if p.is_file()}
    assert blobs_after_2 == blobs_after_1

    # 校验防篡改：若清单声明已有 sha256 但 ZIP 实际字节已被改写，严禁误复用旧块，必须回落按真实内容入库
    fake_same_len_bytes = b"X" * len(dup_payload)
    assert fake_same_len_bytes != dup_payload
    tampered_buf = io.BytesIO()
    with zipfile.ZipFile(tampered_buf, "w") as tzf:
        tzf.writestr("blobs/aa/bb/spoofed.png", fake_same_len_bytes)
        tzf.writestr(
            "archive-manifest.json",
            json.dumps(
                {
                    "format": "infinite-canvas-archive",
                    "version": 2,
                    "export_mode": EXPORT_MODE_PORTABLE_FULL,
                    "resources": [
                        {
                            "url": "/assets/input/spoof.png",
                            "raw_urls": ["/assets/input/spoof.png"],
                            "archive": "blobs/aa/bb/spoofed.png",
                            "sha256": dup_sha,
                            "size": len(dup_payload),
                            "name": "spoofed.png",
                        }
                    ],
                }
            ),
        )
        tzf.writestr(
            "canvas.json",
            json.dumps({"title": "防篡改核验画布", "kind": "classic", "nodes": [{"id": "t1", "image": "/assets/input/spoof.png"}], "connections": []}),
        )
    sess_t = _upload_bytes_via_chunks(u["b"], tampered_buf.getvalue(), filename="tampered.zip", mode="new_canvas")
    codet, rest = commit_import_session(u["b"], session_id=sess_t["session_id"], wait_seconds=5.0)
    assert codet == 200 and rest["status"] == "completed"
    assert len(stage_calls) == 1
    assert rest["result"]["new_blob_bytes"] == len(fake_same_len_bytes)
    t_doc = json.loads((roots.DATA_ROOT / "canvases" / f"{rest['result_canvas_id']}.json").read_text(encoding="utf-8"))
    t_resolved = Path(resolve_readable_file(t_doc["nodes"][0]["image"], upload_root=roots.UPLOAD_ROOT))
    assert t_resolved.read_bytes() == fake_same_len_bytes
    monkeypatch.setattr(LocalCasDriver, "stage_stream", orig_stage_stream)

    # 4. 验证「导出到资产库」默认使用轻量 JSON 站内引用（显式标示「站内引用」，不二次拷贝图片）且兼容历史旧 .zip 工作流
    async def _workflow_library_checks():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_main.app), base_url="http://test") as client:
            r_lib = await client.post(
                "/api/canvas-workflows/export-to-library",
                json={
                    "nodes": [{"id": "n1", "type": "smart", "images": [{"url": unique_urls[0]}]}],
                    "connections": [],
                    "filename": "smart-ref.zip",
                    "name": "站内轻模板",
                    "canvas_kind": "smart",
                },
            )
            assert r_lib.status_code == 200, r_lib.text
            item = r_lib.json()["item"]
            assert item["export_mode"] == EXPORT_MODE_IN_SITE_REFERENCE
            assert item["export_mode_label"] == IN_SITE_REFERENCE_LABEL
            assert item["format"] == "json"
            assert item["url"].endswith(".json")
            assert unique_urls[0] in item["referenced_urls"]
            # 读取磁盘轻量 JSON，确认零二进制图片嵌入且保留站内引用标示
            saved_path = roots.UPLOAD_ROOT / item["url"].lstrip("/")
            saved_doc = json.loads(saved_path.read_text(encoding="utf-8"))
            assert saved_doc["export_mode"] == EXPORT_MODE_IN_SITE_REFERENCE
            assert saved_doc["export_mode_label"] == IN_SITE_REFERENCE_LABEL

            # 验证历史旧版 .zip 工作流包仍可正常通过 /api/canvas-workflows/import 导入
            legacy_wf_buf = io.BytesIO()
            with zipfile.ZipFile(legacy_wf_buf, "w") as lzf:
                lzf.writestr("resources/legacy_img.png", dup_payload)
                lzf.writestr(
                    "workflow.json",
                    json.dumps(
                        {
                            "format": "infinite-canvas-workflow",
                            "version": 1,
                            "nodes": [{"id": "old1", "type": "smart", "images": [{"url": "/assets/input/old_legacy.png"}]}],
                            "connections": [],
                            "resources": [{"url": "/assets/input/old_legacy.png", "archive": "resources/legacy_img.png", "name": "legacy_img.png"}],
                        }
                    ),
                )
            r_imp = await client.post(
                "/api/canvas-workflows/import",
                headers={"x-enterprise-user-id": "u_b"},
                files={"file": ("legacy_old.zip", legacy_wf_buf.getvalue(), "application/zip")},
            )
            assert r_imp.status_code == 200, r_imp.text
            assert r_imp.json()["nodes"][0]["images"][0]["url"].startswith("/assets/input/")

    asyncio.run(_workflow_library_checks())


# ── D2：历史旧版画布 ZIP / 工作流 ZIP 兼容与 append_workflow 防重复追加 ──


def test_d2_compat_legacy_canvas_zip_and_legacy_workflow_zip_and_append_workflow_idempotent(env_v6_p2):
    """D2：兼容导入历史旧版 `canvas.json + resources-manifest.json` ZIP 与 `workflow.json` ZIP，且追加模式防重复追加。"""
    roots = env_v6_p2["roots"]
    u = env_v6_p2["users"]
    img1 = _make_png(30, 30, (250, 90, 20))
    img2 = _make_png(30, 30, (20, 190, 240))

    # 1. 历史旧版整画布包（无 archive-manifest.json，仅 canvas.json + resources-manifest.json + 散落图）
    legacy_canvas_buf = io.BytesIO()
    with zipfile.ZipFile(legacy_canvas_buf, "w") as zf:
        zf.writestr("canvas.json", json.dumps({"title": "旧版导出画布", "kind": "classic", "nodes": [{"id": "n1", "image": "/assets/output/old_pic.png"}], "connections": []}))
        zf.writestr("resources-manifest.json", json.dumps({"canvas_id": "old_c", "resources": [{"url": "/assets/output/old_pic.png", "file": "resource-001.png", "size": len(img1)}]}))
        zf.writestr("resource-001.png", img1)

    sess_c = _upload_bytes_via_chunks(u["a"], legacy_canvas_buf.getvalue(), filename="legacy_canvas.zip", mode="new_canvas")
    code_c, res_c = commit_import_session(u["a"], session_id=sess_c["session_id"], wait_seconds=5.0)
    assert code_c == 200 and res_c["status"] == "completed"
    cid = res_c["result_canvas_id"]
    loaded = json.loads((roots.DATA_ROOT / "canvases" / f"{cid}.json").read_text(encoding="utf-8"))
    assert loaded["title"] == "旧版导出画布"
    new_img_url = loaded["nodes"][0]["image"]
    assert new_img_url.startswith("/assets/input/archive_imp_")
    assert Path(resolve_readable_file(new_img_url, upload_root=roots.UPLOAD_ROOT)).read_bytes() == img1

    # 2. 历史旧版工作流包以 append_workflow 追加到刚创建的画布，并验证重复 commit 幂等不二次追加
    legacy_wf_buf = io.BytesIO()
    with zipfile.ZipFile(legacy_wf_buf, "w") as zf:
        zf.writestr("resources/wf_img.png", img2)
        zf.writestr(
            "workflow.json",
            json.dumps(
                {
                    "format": "infinite-canvas-workflow",
                    "version": 1,
                    "nodes": [{"id": "w1", "type": "image", "image": "/assets/input/wf_old.png"}, {"id": "w2", "type": "text", "text": "hello"}],
                    "connections": [{"from": "w1", "to": "w2"}],
                    "resources": [{"url": "/assets/input/wf_old.png", "archive": "resources/wf_img.png", "name": "wf_img.png"}],
                }
            ),
        )

    sess_w = _upload_bytes_via_chunks(
        u["a"],
        legacy_wf_buf.getvalue(),
        filename="legacy_wf.zip",
        mode="append_workflow",
        target_canvas_id=cid,
    )
    code_w, res_w = commit_import_session(u["a"], session_id=sess_w["session_id"], wait_seconds=5.0)
    assert code_w == 200 and res_w["status"] == "completed"
    assert res_w["result"]["appended_node_count"] == 2
    after_append = json.loads((roots.DATA_ROOT / "canvases" / f"{cid}.json").read_text(encoding="utf-8"))
    assert len(after_append["nodes"]) == 3
    assert len(after_append["connections"]) == 1
    assert sess_w["session_id"] in after_append["enterprise_applied_import_batches"]

    # 重复 commit 幂等返回原结果，节点数严格保持 3
    code_w2, res_w2 = commit_import_session(u["a"], session_id=sess_w["session_id"], wait_seconds=5.0)
    assert code_w2 == 200 and res_w2["status"] == "completed"
    assert len(json.loads((roots.DATA_ROOT / "canvases" / f"{cid}.json").read_text(encoding="utf-8"))["nodes"]) == 3


# ── D3：配额护栏、动态封顶 507、并发 429、分片精确校验与畸形 ZIP 拦截 ──


def test_d3_quota_dynamic_cap_507_concurrency_429_chunk_sha_and_zip_security_guards(env_v6_p2, monkeypatch):
    """D3：验证 8 GiB 上限、小盘动态封顶 507、并发会话 429、幂等键、分片 SHA/长度校验及恶意 ZIP 拦截。"""
    roots = env_v6_p2["roots"]
    u = env_v6_p2["users"]

    # 1. 超过默认 8 GiB 上限 -> 413
    with pytest.raises(ArchiveImportError) as e_big:
        init_import_session(u["a"], filename="too_big.zip", total_size=9 * 1024**3)
    assert e_big.value.status_code == 413 and e_big.value.code == "ARCHIVE_IMPORT_TOO_LARGE"

    # 2. 模拟小盘剩余空间不足（总 50 GiB、剩 12 GiB，预留 10 GiB -> 动态封顶仅 1 GiB）-> 传 2 GiB 返 507
    from enterprise.media.archive_stream import evaluate_storage_quota

    monkeypatch.delenv("ICE_MIN_DISK_RESERVE_BYTES", raising=False)
    small_disk = lambda _p: _DiskUsage(total=50 * 1024**3, used=38 * 1024**3, free=12 * 1024**3)
    with pytest.raises(ArchiveImportError) as e_507:
        init_import_session(u["a"], filename="big_on_small_disk.zip", total_size=2 * 1024**3, disk_usage_fn=small_disk)
    assert e_507.value.status_code == 507 and e_507.value.code == "ARCHIVE_IMPORT_INSUFFICIENT_STORAGE"

    # 2b. 提交期（already_staged=True）不再对已写入暂存的 5 GiB 重复扣减双倍空间，但仍强守 1× 解包 + 20 GiB 保底线
    disk_476g_init = lambda _p: _DiskUsage(total=476 * 1024**3, used=445 * 1024**3, free=31 * 1024**3)
    disk_476g_after_stage = lambda _p: _DiskUsage(total=476 * 1024**3, used=450 * 1024**3, free=26 * 1024**3)
    disk_476g_too_tight = lambda _p: _DiskUsage(total=476 * 1024**3, used=452 * 1024**3, free=24 * 1024**3)
    evaluate_storage_quota(5 * 1024**3, cache_root=roots.CACHE_ROOT, upload_root=roots.UPLOAD_ROOT, disk_usage_fn=disk_476g_init)
    evaluate_storage_quota(
        5 * 1024**3,
        cache_root=roots.CACHE_ROOT,
        upload_root=roots.UPLOAD_ROOT,
        already_staged=True,
        disk_usage_fn=disk_476g_after_stage,
    )
    with pytest.raises(ArchiveImportError) as e_commit_tight:
        evaluate_storage_quota(
            5 * 1024**3,
            cache_root=roots.CACHE_ROOT,
            upload_root=roots.UPLOAD_ROOT,
            already_staged=True,
            disk_usage_fn=disk_476g_too_tight,
        )
    assert e_commit_tight.value.status_code == 507
    monkeypatch.setenv("ICE_MIN_DISK_RESERVE_BYTES", str(64 * 1024 * 1024))

    # 3. 幂等键复用与冲突校验
    s1 = init_import_session(u["a"], filename="idem.zip", total_size=4096, chunk_size=1024 * 1024, idempotency_key="idem_key_1")
    s1_dup = init_import_session(u["a"], filename="idem.zip", total_size=4096, chunk_size=1024 * 1024, idempotency_key="idem_key_1")
    assert s1_dup["session_id"] == s1["session_id"]
    with pytest.raises(ArchiveImportError) as e_idem:
        init_import_session(u["a"], filename="idem.zip", total_size=8192, chunk_size=1024 * 1024, idempotency_key="idem_key_1")
    assert e_idem.value.status_code == 409 and e_idem.value.code == "ARCHIVE_IMPORT_IDEMPOTENCY_CONFLICT"

    # 4. 单用户并发配额（默认 1）与全站并发配额（设 2）
    with pytest.raises(ArchiveImportError) as e_uconc:
        init_import_session(u["a"], filename="second.zip", total_size=1024)
    assert e_uconc.value.status_code == 429 and e_uconc.value.code == "ARCHIVE_IMPORT_USER_CONCURRENCY_LIMIT"

    monkeypatch.setenv("ICE_MAX_CONCURRENT_IMPORTS_GLOBAL", "2")
    s2 = init_import_session(u["b"], filename="b_one.zip", total_size=1024)
    with pytest.raises(ArchiveImportError) as e_gconc:
        init_import_session(u["c"], filename="c_one.zip", total_size=1024)
    assert e_gconc.value.status_code == 429 and e_gconc.value.code == "ARCHIVE_IMPORT_GLOBAL_CONCURRENCY_LIMIT"

    # 5. 分片精确长度与 X-Chunk-SHA256 校验
    with pytest.raises(ArchiveImportError) as e_badsha:
        write_import_chunk(u["a"], session_id=s1["session_id"], chunk_index=0, chunk_bytes=b"x" * 4096, chunk_sha256="0" * 64)
    assert e_badsha.value.status_code == 400 and e_badsha.value.code == "ARCHIVE_CHUNK_CHECKSUM_MISMATCH"

    wrong_len = b"y" * 2048
    with pytest.raises(ArchiveImportError) as e_badlen:
        write_import_chunk(u["a"], session_id=s1["session_id"], chunk_index=0, chunk_bytes=wrong_len, chunk_sha256=_sha256(wrong_len))
    assert e_badlen.value.status_code == 400 and e_badlen.value.code == "ARCHIVE_CHUNK_SIZE_MISMATCH"

    cancel_import_session(u["a"], session_id=s1["session_id"])
    cancel_import_session(u["b"], session_id=s2["session_id"])

    # 6. 畸形 ZIP 拦截：Zip-Slip、加密条目、压缩比炸弹
    def _assert_malicious_zip_rejected(zip_payload: bytes, expected_code: str):
        sess = _upload_bytes_via_chunks(u["a"], zip_payload, filename="bad.zip")
        with pytest.raises(ArchiveImportError) as exc_info:
            commit_import_session(u["a"], session_id=sess["session_id"], wait_seconds=5.0)
        assert exc_info.value.code == expected_code
        final = get_import_session(u["a"], session_id=sess["session_id"])
        assert final["status"] == "failed"
        assert not (roots.CACHE_ROOT / "archive_imports" / sess["session_id"]).exists()

    # Zip-Slip
    slip_buf = io.BytesIO()
    with zipfile.ZipFile(slip_buf, "w") as zf:
        zf.writestr("../escape.png", b"evil")
        zf.writestr("canvas.json", "{}")
    _assert_malicious_zip_rejected(slip_buf.getvalue(), "ARCHIVE_UNSAFE_ENTRY_PATH")

    # 加密条目（在真实 ZIP 字节流中的 Local Header 与 Central Directory Header 置加密位 bit 0）
    enc_buf = io.BytesIO()
    with zipfile.ZipFile(enc_buf, "w") as zf:
        zf.writestr("secret.png", b"locked")
        zf.writestr("canvas.json", "{}")
    enc_raw = bytearray(enc_buf.getvalue())
    # Local File Header flags 位于 offset 6..8
    enc_raw[6] |= 0x01
    # Central Directory Header flags 位于签名 PK\x01\x02 后 +8 字节
    cd_pos = enc_raw.find(b"PK\x01\x02")
    assert cd_pos > 0
    enc_raw[cd_pos + 8] |= 0x01
    _assert_malicious_zip_rejected(bytes(enc_raw), "ARCHIVE_ENCRYPTED_ENTRY")

    # 压缩比炸弹（2 MiB 全 0 被 DEFLATE 压成几 KB，> 100x）
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("blobs/aa/bb/bomb.png", b"\x00" * (2 * 1024 * 1024))
        zf.writestr("canvas.json", "{}")
    _assert_malicious_zip_rejected(bomb_buf.getvalue(), "ARCHIVE_COMPRESSION_BOMB")


# ── E1 & E2：缺失资源 409 硬失败 + 导出中途断连自动释放句柄 ──


def test_e1_and_e2_missing_resource_409_hard_fail_and_midway_abort_releases_handles(env_v6_p2):
    """E1 & E2：缺失或无权资源硬返 409 清单禁静默丢图；流式导出半途断开立即释放源文件句柄。"""
    roots = env_v6_p2["roots"]
    app_main = env_v6_p2["main"]
    u = env_v6_p2["users"]

    # 准备 1 张有效图（归 A 并授部门权）、1 张物理缺失图（已授部门权故精准报 file_missing）、1 张 A 未授权私图（由 B 导出精准报 access_denied）
    ok_png = _make_png(32, 32, (60, 120, 200))
    ok_path = roots.UPLOAD_ROOT / "assets" / "output" / "e1_ok_a.png"
    ok_path.write_bytes(ok_png)
    edb.record_resource_owner("u_a", "/assets/output/e1_ok_a.png", "test_e1")

    priv_path = roots.UPLOAD_ROOT / "assets" / "output" / "e1_private_a_only.png"
    priv_path.write_bytes(ok_png)
    edb.record_resource_owner("u_a", "/assets/output/e1_private_a_only.png", "test_e1")

    ws_scope.grant_resource_scope(
        ["/assets/output/e1_ok_a.png", "/assets/output/does_not_exist.png"],
        "department",
        department_id="dept_design",
        granted_by="u_a",
    )

    doc_missing = {
        "title": "缺失资源演练画布",
        "kind": "smart",
        "nodes": [
            {"id": "n_ok", "images": [{"url": "/assets/output/e1_ok_a.png"}]},
            {"id": "n_miss", "images": [{"url": "/assets/output/does_not_exist.png"}]},
            {"id": "n_denied", "images": [{"url": "/assets/output/e1_private_a_only.png"}]},
        ],
        "connections": [],
    }
    _seed_canvas(roots, "cv_e1_missing", "u_a", doc_missing, scope="department", department_id="dept_design")

    # E1：同部门成员 B 导出部门公共画布，必须硬失败返回 409 + 精确缺失与无权清单
    with pytest.raises(ArchiveExportError) as exc_e1:
        prepare_portable_canvas_archive(
            doc_missing,
            canvas_id="cv_e1_missing",
            user=u["b"],
            access_checker=interceptors.can_access_resource,
            upload_root=roots.UPLOAD_ROOT,
        )
    assert exc_e1.value.status_code == 409
    assert exc_e1.value.code == "ARCHIVE_EXPORT_MISSING_RESOURCES"
    by_url = {item["url"]: item for item in exc_e1.value.missing_resources}
    assert by_url["/assets/output/does_not_exist.png"]["reason"] == "file_missing"
    assert by_url["/assets/output/does_not_exist.png"]["node_id"] == "n_miss"
    assert by_url["/assets/output/e1_private_a_only.png"]["reason"] == "access_denied"

    async def _http_e1():
        from enterprise.auth import create_token

        headers_b = {"Authorization": f"Bearer {create_token('u_b')}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://test") as gw:
            r_gw = await gw.get("/api/canvases/cv_e1_missing/export-archive", headers=headers_b)
            assert r_gw.status_code == 409
            body = r_gw.json()
            assert body["code"] == "ARCHIVE_EXPORT_MISSING_RESOURCES"
            assert len(body["missing_resources"]) == 2

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_main.app), base_url="http://test") as up:
            r_wf = await up.post(
                "/api/canvas-workflows/export",
                json={"nodes": [{"id": "n_miss", "images": [{"url": "/assets/output/does_not_exist.png"}]}], "connections": [], "include_resources": True},
            )
            assert r_wf.status_code == 409
            assert r_wf.json()["code"] == "ARCHIVE_EXPORT_MISSING_RESOURCES"

    asyncio.run(_http_e1())

    # E2：导出大文件流传输至半途断开 -> 生成器 close 后 Windows 文件句柄立即释放（可直接重命名）
    big_file = roots.UPLOAD_ROOT / "assets" / "output" / "e2_big_source.bin"
    big_file.write_bytes(b"Z" * (4 * 1024 * 1024))
    edb.record_resource_owner("u_a", "/assets/output/e2_big_source.bin", "test_e2")
    doc_e2 = {"title": "E2半途断开", "nodes": [{"id": "n_big", "video": "/assets/output/e2_big_source.bin"}], "connections": []}
    prepared = prepare_portable_canvas_archive(
        doc_e2,
        canvas_id="cv_e2",
        user=u["a"],
        access_checker=interceptors.can_access_resource,
        upload_root=roots.UPLOAD_ROOT,
    )
    gen = prepared.iter_bytes()
    read_bytes = 0
    for chunk in gen:
        read_bytes += len(chunk)
        if read_bytes >= 1500 * 1024:
            break
    gen.close()  # 模拟客户端中途断连
    # 若句柄未释放，Windows NTFS 重命名正在打开的文件会立即抛 PermissionError
    renamed = roots.UPLOAD_ROOT / "assets" / "output" / "e2_big_source_renamed.bin"
    big_file.rename(renamed)
    assert renamed.is_file()


# ── E3：上传后至 commit 期间权限变动二次鉴权演练 ──


def test_e3_permission_revoked_between_init_and_commit_blocks_write_and_cleans_staging(env_v6_p2):
    """E3：init 与分片上传通过后，commit 前发生账号停用、调离部门或画布转只读公共，commit 均实时拦截并清暂存。"""
    roots = env_v6_p2["roots"]
    db_path = env_v6_p2["db_path"]
    u = env_v6_p2["users"]

    sample_zip_buf = io.BytesIO()
    with zipfile.ZipFile(sample_zip_buf, "w") as zf:
        zf.writestr("canvas.json", json.dumps({"title": "E3权限演练", "nodes": [{"id": "n1", "type": "text"}], "connections": []}))
    sample_zip = sample_zip_buf.getvalue()

    # E3a：账号停用
    sess_a = _upload_bytes_via_chunks(u["a"], sample_zip, filename="e3a.zip", mode="new_canvas")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE users SET is_active = 0 WHERE id = 'u_a'")
        conn.commit()
    with pytest.raises(ArchiveImportError) as exc_a:
        commit_import_session(u["a"], session_id=sess_a["session_id"], wait_seconds=5.0)
    assert exc_a.value.status_code == 401 and exc_a.value.code == "ARCHIVE_IMPORT_USER_INACTIVE"
    assert not (roots.CACHE_ROOT / "archive_imports" / sess_a["session_id"]).exists()
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE users SET is_active = 1 WHERE id = 'u_a'")
        conn.commit()

    # E3b：调离目标部门
    sess_b = _upload_bytes_via_chunks(
        u["a"],
        sample_zip,
        filename="e3b.zip",
        mode="new_canvas",
        target_scope="department",
        target_department_id="dept_design",
    )
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE department_members SET department_id = 'dept_mkt' WHERE user_id = 'u_a'")
        conn.commit()
    with pytest.raises(ArchiveImportError) as exc_b:
        commit_import_session(u["a"], session_id=sess_b["session_id"], wait_seconds=5.0)
    assert exc_b.value.status_code == 403
    assert not (roots.CACHE_ROOT / "archive_imports" / sess_b["session_id"]).exists()
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE department_members SET department_id = 'dept_design' WHERE user_id = 'u_a'")
        conn.commit()

    # E3c：append_workflow 目标画布在上传后被切换为公司公共只读画布
    target_path = _seed_canvas(roots, "cv_e3c_target", "u_a", {"title": "E3c目标画布", "nodes": [], "connections": []})
    sess_c = _upload_bytes_via_chunks(
        u["a"],
        sample_zip,
        filename="e3c.zip",
        mode="append_workflow",
        target_canvas_id="cv_e3c_target",
    )
    ws_scope.set_canvas_scope("cv_e3c_target", scope="company", department_id="", owner_user_id="", contributor_user_id="u_sys")
    with pytest.raises(ArchiveImportError) as exc_c:
        commit_import_session(u["a"], session_id=sess_c["session_id"], wait_seconds=5.0)
    assert exc_c.value.status_code == 403 and exc_c.value.code == "ARCHIVE_IMPORT_CANVAS_READONLY"
    assert json.loads(target_path.read_text(encoding="utf-8"))["nodes"] == []
    assert not (roots.CACHE_ROOT / "archive_imports" / sess_c["session_id"]).exists()


# ── E4：提交前后崩溃、finalizing 取消拒绝、取消意图持久化与并发重复提交 ──


def test_e4_crash_recovery_finalizing_barrier_cancelling_intent_and_duplicate_commit(env_v6_p2):
    """E4：完整演练 v2.2 四类临界崩溃、取消屏障与并发重复提交协议。"""
    roots = env_v6_p2["roots"]
    db_path = env_v6_p2["db_path"]
    u = env_v6_p2["users"]

    img_a = _make_png(20, 20, (120, 200, 90))
    img_b = _make_png(20, 20, (200, 80, 140))
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("blobs/aa/bb/img_a.png", img_a)
        zf.writestr("blobs/cc/dd/img_b.png", img_b)
        zf.writestr(
            "canvas.json",
            json.dumps(
                {
                    "title": "E4故障演练画布",
                    "kind": "smart",
                    "nodes": [
                        {"id": "n1", "images": [{"url": "/assets/input/e4_a.png"}]},
                        {"id": "n2", "images": [{"url": "/assets/input/e4_b.png"}]},
                    ],
                    "connections": [],
                }
            ),
        )
        zf.writestr(
            "archive-manifest.json",
            json.dumps(
                {
                    "format": "infinite-canvas-archive",
                    "version": 2,
                    "resources": [
                        {"url": "/assets/input/e4_a.png", "archive": "blobs/aa/bb/img_a.png", "name": "img_a.png"},
                        {"url": "/assets/input/e4_b.png", "archive": "blobs/cc/dd/img_b.png", "name": "img_b.png"},
                    ],
                }
            ),
        )
    archive_bytes = zbuf.getvalue()

    # ── E4-1 & E4-2：进入 finalizing 屏障后（写画布前 & 画布已写完未标 completed）发起取消一律返 409，
    #    不写 cancel_requested_at；紧接着崩溃重启走 Finalize-Only 收敛 completed 且 0 重复建画布！──
    sess_fin = _upload_bytes_via_chunks(u["a"], archive_bytes, filename="e4_fin.zip")
    sid_fin = sess_fin["session_id"]

    at_barrier = threading.Event()
    release_barrier = threading.Event()
    at_after_write = threading.Event()
    release_after_write = threading.Event()

    def _hook_after_finalizing(_sid):
        at_barrier.set()
        release_barrier.wait(timeout=5.0)

    def _hook_after_write(_sid, _cpath):
        at_after_write.set()
        release_after_write.wait(timeout=5.0)
        raise RuntimeError("__SIMULATED_CRASH__:after_canvas_write")

    code_start, _ = commit_import_session(
        u["a"],
        session_id=sid_fin,
        wait_seconds=0.0,
        test_hooks={
            "on_after_finalizing_before_write": _hook_after_finalizing,
            "on_after_canvas_write_before_complete": _hook_after_write,
        },
    )
    assert code_start == 202
    assert at_barrier.wait(timeout=5.0)

    # 并发重复 commit 必须返回 409 ARCHIVE_IMPORT_IN_PROGRESS
    with pytest.raises(ArchiveImportError) as exc_dup_commit:
        commit_import_session(u["a"], session_id=sid_fin, wait_seconds=0.0)
    assert exc_dup_commit.value.status_code == 409 and exc_dup_commit.value.code == "ARCHIVE_IMPORT_IN_PROGRESS"

    # 在 finalizing（写画布前）发起取消 -> 409 NON_CANCELLABLE 且 cancel_requested_at 仍为 NULL
    with pytest.raises(ArchiveImportError) as exc_c1:
        cancel_import_session(u["a"], session_id=sid_fin, drain_timeout=0.05)
    assert exc_c1.value.status_code == 409 and exc_c1.value.code == "ARCHIVE_IMPORT_FINALIZING_NON_CANCELLABLE"
    assert get_import_session(u["a"], session_id=sid_fin)["cancel_requested_at"] is None

    # 放行写入画布，并在“画布已写完、尚未标 completed”瞬间再次发起取消 -> 仍返回 409 且 cancel_requested_at 为 NULL
    release_barrier.set()
    assert at_after_write.wait(timeout=5.0)
    with pytest.raises(ArchiveImportError) as exc_c2:
        cancel_import_session(u["a"], session_id=sid_fin, drain_timeout=0.05)
    assert exc_c2.value.status_code == 409 and exc_c2.value.code == "ARCHIVE_IMPORT_FINALIZING_NON_CANCELLABLE"
    st_mid = get_import_session(u["a"], session_id=sid_fin)
    assert st_mid["status"] == "finalizing" and st_mid["cancel_requested_at"] is None
    result_cid = st_mid["result_canvas_id"]
    assert (roots.DATA_ROOT / "canvases" / f"{result_cid}.json").is_file()

    # 放行触发模拟崩溃，随后执行启动恢复器 -> Finalize-Only 收敛 completed，0 重复建画布
    release_after_write.set()
    time.sleep(0.15)
    rec1 = recover_archive_import_sessions_on_startup()
    assert rec1["finalized_completed"] == 1
    st_done = get_import_session(u["a"], session_id=sid_fin)
    assert st_done["status"] == "completed" and st_done["result_canvas_id"] == result_cid
    assert st_done["result"]["recovered_finalize_only"] is True
    assert not (roots.CACHE_ROOT / "archive_imports" / sid_fin).exists()

    # 再次重提 commit 幂等返回原 result_canvas_id；再次取消返 409 ALREADY_COMPLETED 且不删画布
    code_re, st_re = commit_import_session(u["a"], session_id=sid_fin, wait_seconds=0.0)
    assert code_re == 200 and st_re["result_canvas_id"] == result_cid
    with pytest.raises(ArchiveImportError) as exc_c3:
        cancel_import_session(u["a"], session_id=sid_fin)
    assert exc_c3.value.status_code == 409 and exc_c3.value.code == "ARCHIVE_IMPORT_ALREADY_COMPLETED"
    canvas_files = list((roots.DATA_ROOT / "canvases").glob("canvas_imp_*.json"))
    assert len(canvas_files) == 1 and canvas_files[0].stem == result_cid

    # ── E4-3a：committing 解压中途发起取消 -> 协作停机、先关句柄后清暂存、无半成品画布 ──
    sess_can = _upload_bytes_via_chunks(u["a"], archive_bytes, filename="e4_cancel.zip")
    sid_can = sess_can["session_id"]
    in_extract = threading.Event()
    resume_extract = threading.Event()

    def _hook_entry(idx, _arc):
        if idx == 1:
            in_extract.set()
            resume_extract.wait(timeout=5.0)

    commit_import_session(u["a"], session_id=sid_can, wait_seconds=0.0, test_hooks={"on_before_blob_entry": _hook_entry})
    assert in_extract.wait(timeout=5.0)
    # 后台发起取消后立即唤醒检查点，等待排空转 aborted
    def _unblock_soon():
        time.sleep(0.08)
        resume_extract.set()

    threading.Thread(target=_unblock_soon, daemon=True).start()
    del_code, del_st = cancel_import_session(u["a"], session_id=sid_can, drain_timeout=3.0)
    assert del_code == 200 and del_st["status"] == "aborted"
    assert del_st["cancel_requested_at"] is not None
    assert not (roots.CACHE_ROOT / "archive_imports" / sid_can).exists()
    assert not (roots.DATA_ROOT / "canvases" / f"{del_st['result_canvas_id']}.json").exists()

    # ── E4-3b：cancelling 排空途中崩溃 -> 重启恢复保留 cancel_requested_at 直接收敛 aborted（绝不转 interrupted / completed） ──
    sess_cc = _upload_bytes_via_chunks(u["a"], archive_bytes, filename="e4_cancel_crash.zip")
    sid_cc = sess_cc["session_id"]
    in_extract_2 = threading.Event()
    resume_extract_2 = threading.Event()

    def _hook_entry_2(idx, _arc):
        if idx == 1:
            in_extract_2.set()
            resume_extract_2.wait(timeout=5.0)

    def _hook_crash_before_abort(_sid):
        raise RuntimeError("__SIMULATED_CRASH__:during_cancelling_drain")

    commit_import_session(
        u["a"],
        session_id=sid_cc,
        wait_seconds=0.0,
        test_hooks={
            "on_before_blob_entry": _hook_entry_2,
            "on_before_cancelling_abort": _hook_crash_before_abort,
        },
    )
    assert in_extract_2.wait(timeout=5.0)
    # 先发 DELETE 置 cancelling 并写入 cancel_requested_at（短等 0.02s 返 202），再唤醒 worker 触发崩溃
    del_code_2, del_st_2 = cancel_import_session(u["a"], session_id=sid_cc, drain_timeout=0.02)
    assert del_code_2 == 202 and del_st_2["status"] == "cancelling"
    orig_cancel_ts = del_st_2["cancel_requested_at"]
    assert orig_cancel_ts is not None
    resume_extract_2.set()
    time.sleep(0.15)

    # 崩溃后 DB 停留在 cancelling 且暂存仍在；执行重启恢复器 -> 直接收敛 aborted 且保留原 cancel_requested_at
    rec2 = recover_archive_import_sessions_on_startup()
    assert rec2["aborted_from_cancelling"] == 1
    st_cc = get_import_session(u["a"], session_id=sid_cc)
    assert st_cc["status"] == "aborted"
    assert st_cc["cancel_requested_at"] == orig_cancel_ts
    assert not (roots.CACHE_ROOT / "archive_imports" / sid_cc).exists()
    with pytest.raises(ArchiveImportError) as exc_revive:
        commit_import_session(u["a"], session_id=sid_cc)
    assert exc_revive.value.status_code == 409 and exc_revive.value.code == "ARCHIVE_IMPORT_CANCELLED"

    # 数据库级 CHECK 约束硬阻断任何将带 cancel_requested_at 的会话改写为 finalizing 或 completed
    with closing(sqlite3.connect(db_path)) as conn:
        for bad_target in ("finalizing", "completed"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE archive_import_sessions SET status = ? WHERE session_id = ?",
                    (bad_target, sid_cc),
                )

    # ── E4-4：committing（未跨过 finalizing）中途崩溃 -> 降级 interrupted 保留分片，复用原 result_canvas_id 重试成功 ──
    sess_int = _upload_bytes_via_chunks(u["a"], archive_bytes, filename="e4_interrupt.zip")
    sid_int = sess_int["session_id"]

    def _hook_crash_in_committing(idx, _arc):
        if idx == 0:
            raise RuntimeError("__SIMULATED_CRASH__:in_committing")

    commit_import_session(u["a"], session_id=sid_int, wait_seconds=0.5, test_hooks={"on_before_blob_entry": _hook_crash_in_committing})
    time.sleep(0.15)
    orig_res_cid = get_import_session(u["a"], session_id=sid_int)["result_canvas_id"]
    rec3 = recover_archive_import_sessions_on_startup()
    assert rec3["downgraded_to_interrupted"] == 1
    st_int = get_import_session(u["a"], session_id=sid_int)
    assert st_int["status"] == "interrupted" and st_int["cancel_requested_at"] is None
    assert (roots.CACHE_ROOT / "archive_imports" / sid_int / "archive.zip").is_file()

    # 复用同一 result_canvas_id 重试 commit 一次成功
    code_retry, st_retry = commit_import_session(u["a"], session_id=sid_int, wait_seconds=5.0)
    assert code_retry == 200 and st_retry["status"] == "completed"
    assert st_retry["result_canvas_id"] == orig_res_cid
    assert (roots.DATA_ROOT / "canvases" / f"{orig_res_cid}.json").is_file()
