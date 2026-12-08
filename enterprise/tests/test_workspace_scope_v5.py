"""阶段 1 自动化测试：Schema v5 迁移恢复、五角色三层空间权限、独立快照沉淀与 WS 扇出。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request

from enterprise import db as edb
from enterprise import interceptors
from enterprise import ws as enterprise_ws
from enterprise.character_api import create_router as create_character_router
from enterprise.character_repository import CharacterRepository
from enterprise.characters import Characters
from enterprise.migrations.canvas_workspace import release_registry as v4_registry
from enterprise.migrations.versioned import (
    apply_versioned_migrations,
    inspect_schema_metadata,
    restore_database_backup,
)
from enterprise.migrations.workspace_scope_v5 import (
    is_workspace_scope_schema_ready,
    release_registry as v5_registry,
)
from enterprise.policies import workspace_scope as ws_scope
from enterprise.release.release_builder_v2 import _versioned_database_snapshot
from enterprise.tests.test_department_governance import baseline
from enterprise.workspace_api import create_router as create_workspace_router


@pytest.fixture
def env_v5(tmp_path: Path, monkeypatch):
    """构建已迁移至 Schema v5 的隔离测试环境及五类测试角色账号。"""
    data_root = tmp_path / "data"
    data_root.mkdir(parents=True)
    (data_root / "canvases").mkdir()
    db_path = data_root / "enterprise.db"

    baseline(db_path)
    repo = Path(__file__).resolve().parents[2]
    snap_v5 = json.loads(_versioned_database_snapshot(repo, tmp_path / "snap-v5.json", schema_version=5))

    # 预埋 11.3 存量个人归属记录，用于验证 v4 -> v5 平滑回填
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_sys", "sysadmin", "h", "系统管理员", 1, "super_admin", 1, 1, 100),
        )
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_mgr", "deptmgr", "h", "设计部负责人", 0, "user", 1, 1, 100),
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
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_off", "former_emp", "h", "已离职员工", 0, "user", 1, 0, 100),
        )
        conn.execute("INSERT INTO user_project_map(user_id,project_id,created_at) VALUES ('u_a','proj_legacy_a',100)")
        conn.execute("INSERT INTO user_canvas_map(user_id,canvas_id,created_at) VALUES ('u_a','canvas_legacy_a',100)")
        conn.execute("INSERT INTO user_canvas_map(user_id,canvas_id,created_at) VALUES ('u_off','canvas_off_1',100)")
        conn.execute(
            "INSERT INTO user_asset_object_map(object_type,object_id,user_id,created_at,updated_at) VALUES ('library','lib_legacy_a','u_a',100,100)"
        )
        conn.execute(
            "INSERT INTO user_resource_map(user_id,resource_url,source,created_at) VALUES ('u_a','/assets/output/a_secret.png','test',100)"
        )
        conn.commit()

    apply_versioned_migrations(
        db_path,
        tmp_path / "backups",
        operation_id="migrate-to-v5",
        target_version=5,
        expected_target_schema_sha256=snap_v5["schema_objects_sha256"],
        registry=v5_registry(),
    )

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("INSERT INTO departments(id,name,active) VALUES ('dept_design','设计部',1)")
        conn.execute("INSERT INTO departments(id,name,active) VALUES ('dept_mkt','市场部',1)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_mgr','dept_design',1)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_a','dept_design',0)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_b','dept_design',0)")
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_c','dept_mkt',0)")
        conn.commit()

    from enterprise.paths import derive_development_path_roots

    fake_roots = derive_development_path_roots(tmp_path)
    monkeypatch.setattr(edb, "DB_PATH", str(db_path))
    monkeypatch.setattr(edb, "PATH_ROOTS", fake_roots)
    monkeypatch.setattr(interceptors, "PATH_ROOTS", fake_roots)
    monkeypatch.setattr(interceptors, "_CANVAS_DATA_DIR", data_root / "canvases")
    monkeypatch.setattr(interceptors, "_ASSET_LIBRARY_FILE", data_root / "asset_library.json")
    import enterprise.workspace_api as wapi

    monkeypatch.setattr(wapi, "PATH_ROOTS", fake_roots)

    principals = {
        "sys": {"user_id": "u_sys", "username": "sysadmin", "role": "super_admin", "is_admin": True, "auth_version": 1},
        "mgr": {"user_id": "u_mgr", "username": "deptmgr", "role": "user", "is_admin": False, "auth_version": 1},
        "a": {"user_id": "u_a", "username": "member_a", "role": "user", "is_admin": False, "auth_version": 1},
        "b": {"user_id": "u_b", "username": "member_b", "role": "user", "is_admin": False, "auth_version": 1},
        "c": {"user_id": "u_c", "username": "member_c", "role": "user", "is_admin": False, "auth_version": 1},
    }
    return {"tmp": tmp_path, "data_root": data_root, "db_path": db_path, "users": principals}


def test_schema_v5_migration_backfill_and_rollback(tmp_path: Path):
    """验证 v2 -> v4 -> v5 迁移、存量回填与失败备份回滚完整性。"""
    db_path = baseline(tmp_path / "enterprise.db")
    repo = Path(__file__).resolve().parents[2]
    snap_v4 = json.loads(_versioned_database_snapshot(repo, tmp_path / "snap-v4.json", schema_version=4))
    snap_v5 = json.loads(_versioned_database_snapshot(repo, tmp_path / "snap-v5.json", schema_version=5))

    apply_versioned_migrations(
        db_path,
        tmp_path / "backups-v4",
        operation_id="to-v4",
        target_version=4,
        expected_target_schema_sha256=snap_v4["schema_objects_sha256"],
        registry=v4_registry(),
    )
    assert inspect_schema_metadata(db_path)["schema_version"] == 4

    res_v5 = apply_versioned_migrations(
        db_path,
        tmp_path / "backups-v5",
        operation_id="to-v5",
        target_version=5,
        expected_target_schema_sha256=snap_v5["schema_objects_sha256"],
        registry=v5_registry(),
    )
    assert inspect_schema_metadata(db_path)["schema_version"] == 5
    with closing(sqlite3.connect(db_path)) as conn:
        assert is_workspace_scope_schema_ready(conn) is True

    # 验证可从 v5 备份完整回滚至 v4
    restored = restore_database_backup(
        db_path,
        res_v5.backup.manifest_path,
        expected_current_database_sha256=res_v5.post_migration_database_sha256,
        expected_backup_manifest_sha256=res_v5.backup.manifest_sha256,
    )
    assert restored.restored_schema_version == 4
    with closing(sqlite3.connect(db_path)) as conn:
        assert is_workspace_scope_schema_ready(conn) is False


def test_five_role_permission_matrix_and_backfill(env_v5):
    """验证五类角色在个人、部门公共、公司公共与成员空间上的精确读写矩阵。"""
    u = env_v5["users"]
    sys_actor = ws_scope.resolve_actor_context(u["sys"])
    mgr_actor = ws_scope.resolve_actor_context(u["mgr"])
    a_actor = ws_scope.resolve_actor_context(u["a"])
    b_actor = ws_scope.resolve_actor_context(u["b"])
    c_actor = ws_scope.resolve_actor_context(u["c"])

    # 1. 存量项目/画布已自动回填为 member_a 个人空间
    p_meta = ws_scope.get_project_scope("proj_legacy_a")
    assert p_meta.scope == "personal" and p_meta.owner_user_id == "u_a"
    assert ws_scope.can_read(a_actor, p_meta) is True
    assert ws_scope.can_read(b_actor, p_meta) is False
    assert ws_scope.can_read(c_actor, p_meta) is False
    assert ws_scope.can_read(mgr_actor, p_meta) is True
    assert ws_scope.can_write(mgr_actor, p_meta, action="edit") is False
    assert ws_scope.can_write(mgr_actor, p_meta, action="delete") is False
    assert ws_scope.can_read(sys_actor, p_meta) is True
    assert ws_scope.can_write(sys_actor, p_meta, action="edit") is True

    # 2. 画布访问模式：系统管理员对成员私人画布默认只读 + 可显式开启代管编辑
    c_meta = ws_scope.get_canvas_scope("canvas_legacy_a")
    sys_profile = ws_scope.canvas_access_profile(sys_actor, c_meta)
    assert sys_profile["default_read_only"] is True and sys_profile["can_custody_edit"] is True
    mgr_profile = ws_scope.canvas_access_profile(mgr_actor, c_meta)
    assert mgr_profile["default_read_only"] is True and mgr_profile["can_custody_edit"] is False

    # 3. 部门公共空间：同部门普通员工可追加归档并仅改删本人项，不能建删结构；跨部门成员 C 完全拒绝
    dept_struct = ws_scope.ScopeMeta(scope="department", department_id="dept_design")
    assert ws_scope.can_write(a_actor, dept_struct, action="append_archive") is True
    assert ws_scope.can_write(a_actor, dept_struct, action="manage_structure") is False
    assert ws_scope.can_write(mgr_actor, dept_struct, action="manage_structure") is True
    assert ws_scope.can_read(c_actor, dept_struct) is False
    assert ws_scope.can_write(c_actor, dept_struct, action="append_archive") is False

    dept_item_by_a = ws_scope.ScopeMeta(scope="department", department_id="dept_design", contributor_user_id="u_a")
    assert ws_scope.can_write(a_actor, dept_item_by_a, action="edit") is True
    assert ws_scope.can_write(a_actor, dept_item_by_a, action="delete") is True
    assert ws_scope.can_write(b_actor, dept_item_by_a, action="edit") is False
    assert ws_scope.can_write(b_actor, dept_item_by_a, action="delete") is False
    assert ws_scope.can_write(mgr_actor, dept_item_by_a, action="delete") is True

    # 4. 公司公共空间：全员只读，仅系统管理员可写
    comp_meta = ws_scope.ScopeMeta(scope="company")
    for actor in (a_actor, b_actor, c_actor, mgr_actor):
        assert ws_scope.can_read(actor, comp_meta) is True
        assert ws_scope.can_write(actor, comp_meta, action="append_archive") is False
    assert ws_scope.can_write(sys_actor, comp_meta, action="manage_structure") is True

    # 5. 公共画布即梦式默认只读策略：即使部门管理员/系统管理员也默认进入只读预览，另附 can_maintain_template 显式解锁标志
    dept_pub_canvas = ws_scope.ScopeMeta(scope="department", department_id="dept_design", contributor_user_id="u_a")
    assert ws_scope.canvas_access_profile(a_actor, dept_pub_canvas)["default_read_only"] is True
    assert ws_scope.canvas_access_profile(a_actor, dept_pub_canvas)["can_maintain_template"] is False
    mgr_pub_profile = ws_scope.canvas_access_profile(mgr_actor, dept_pub_canvas)
    assert mgr_pub_profile["default_read_only"] is True and mgr_pub_profile["can_maintain_template"] is True
    sys_dept_profile = ws_scope.canvas_access_profile(sys_actor, dept_pub_canvas)
    assert sys_dept_profile["default_read_only"] is True and sys_dept_profile["can_maintain_template"] is True

    comp_pub_canvas = ws_scope.ScopeMeta(scope="company", contributor_user_id="u_mgr")
    assert ws_scope.canvas_access_profile(mgr_actor, comp_pub_canvas)["default_read_only"] is True
    assert ws_scope.canvas_access_profile(mgr_actor, comp_pub_canvas)["can_maintain_template"] is False
    sys_comp_profile = ws_scope.canvas_access_profile(sys_actor, comp_pub_canvas)
    assert sys_comp_profile["default_read_only"] is True and sys_comp_profile["can_maintain_template"] is True


def test_canvas_snapshot_clone_asset_promote_and_anti_broken_media(env_v5):
    """验证独立画布快照归档/另存副本、跨空间防裂图授权、提示词平滑回填与离职交接。"""
    data_root = env_v5["data_root"]
    u = env_v5["users"]

    # 创建成员 A 的经典画布（含运行态任务与私有图片引用）
    canvas_file = data_root / "canvases" / "canvas_legacy_a.json"
    canvas_file.write_text(
        json.dumps(
            {
                "id": "canvas_legacy_a",
                "title": "A的创意方案",
                "kind": "smart",
                "project": "proj_legacy_a",
                "logs": [{"msg": "private log"}],
                "nodes": [
                    {
                        "id": "n1",
                        "type": "image",
                        "url": "/assets/output/a_secret.png",
                        "pendingTaskId": "task_secret_1",
                        "credentialRevision": "rev_1",
                        "status": "running",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 预置 11.3 存量自定义提示词库（无 owner 记录）
    (data_root / "prompt_libraries.json").write_text(
        json.dumps(
            {
                "active_library_id": "system",
                "libraries": [
                    {"id": "system", "name": "系统提示词库", "categories": [{"id": "sys_c1", "name": "视角", "items": [{"id": "sp1", "name": "仰拍", "positive": "low angle"}]}]},
                    {"id": "legacy_custom", "name": "11.3历史词库", "categories": [{"id": "lc1", "name": "常用", "items": [{"id": "lp1", "name": "电影感", "positive": "cinematic"}]}]},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    app = FastAPI()

    @app.middleware("http")
    async def _auth(request: Request, call_next):
        role_key = request.headers.get("x-test-user")
        request.state.user = u.get(role_key)
        return await call_next(request)

    app.include_router(create_workspace_router(), prefix="/enterprise")
    char_service = Characters(CharacterRepository(data_root), interceptors.normalize_resource_url, interceptors.can_access_resource)
    app.include_router(create_character_router(char_service), prefix="/enterprise")

    async def _scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # 1. 成员 A 将画布归档独立快照到设计部公共区
            r = await client.post(
                "/enterprise/api/workspace/canvases/canvas_legacy_a/clone",
                headers={"x-test-user": "a"},
                json={"target_scope": "department", "title": "设计部规范模板"},
            )
            assert r.status_code == 200, r.text
            dept_cid = r.json()["canvas"]["id"]

            # 校验快照已剥离运行态任务与日志，且为独立文件
            dept_canvas = json.loads((data_root / "canvases" / f"{dept_cid}.json").read_text(encoding="utf-8"))
            assert dept_canvas["logs"] == []
            assert "pendingTaskId" not in dept_canvas["nodes"][0]
            assert dept_canvas["nodes"][0]["status"] == "idle"

            # 2. 同部门成员 B 现在可以访问该公共画布及引用的媒体，且默认只读；跨部门 C 无权访问
            assert interceptors.can_access_canvas(u["b"], dept_cid) is True
            assert interceptors.can_access_resource(u["b"], "/assets/output/a_secret.png") is True
            assert interceptors.can_access_canvas(u["c"], dept_cid) is False
            assert interceptors.can_access_resource(u["c"], "/assets/output/a_secret.png") is False
            assert ws_scope.resource_public_ref_count("/assets/output/a_secret.png") >= 1

            # 3. 成员 B 对部门公共画布点「另存为我的私有副本」
            r_copy = await client.post(
                f"/enterprise/api/workspace/canvases/{dept_cid}/clone",
                headers={"x-test-user": "b"},
                json={"target_scope": "personal"},
            )
            assert r_copy.status_code == 200, r_copy.text
            b_copy_id = r_copy.json()["canvas"]["id"]
            assert ws_scope.get_canvas_scope(b_copy_id).owner_user_id == "u_b"

            # 4. 成员 B 尝试直接覆盖编辑部门公共画布被拒绝（403）
            denied_edit = await interceptors.pre_process(f"api/canvases/{dept_cid}", "PUT", u["b"])
            assert denied_edit is not None and denied_edit.status_code == 403

            # 4b. 部门管理员即使可维护本部门公共模板，未显式携带解锁头直接 PUT 仍被拒绝（403），显式携带 X-Enterprise-Edit-Unlock: 1 时放行；
            # 无权限成员 B 伪造该头依然被拒绝（403）；公共画布 touch 静默返回 200 readonly_noop
            mgr_no_unlock = await interceptors.pre_process(f"api/canvases/{dept_cid}", "PUT", u["mgr"])
            assert mgr_no_unlock is not None and mgr_no_unlock.status_code == 403
            mgr_unlocked = await interceptors.pre_process(
                f"api/canvases/{dept_cid}", "PUT", u["mgr"], headers={"X-Enterprise-Edit-Unlock": "1"}
            )
            assert mgr_unlocked is None
            b_forged_unlock = await interceptors.pre_process(
                f"api/canvases/{dept_cid}", "PUT", u["b"], headers={"X-Enterprise-Edit-Unlock": "1"}
            )
            assert b_forged_unlock is not None and b_forged_unlock.status_code == 403
            touch_noop = await interceptors.pre_process(f"api/canvases/{dept_cid}/touch", "POST", u["b"])
            assert touch_noop is not None and touch_noop.status_code == 200
            assert json.loads(touch_noop.body.decode("utf-8")).get("readonly_noop") is True

            # 5. 成员 A 将私有图片沉淀到设计部公共资产库（成员 A 试图沉淀到公司公共被拒绝 403）
            r_comp_deny = await client.post(
                "/enterprise/api/workspace/assets/promote",
                headers={"x-test-user": "a"},
                json={"url": "/assets/output/a_secret.png", "name": "规范图", "target_scope": "company"},
            )
            assert r_comp_deny.status_code == 403

            r_dept_asset = await client.post(
                "/enterprise/api/workspace/assets/promote",
                headers={"x-test-user": "a"},
                json={"url": "/assets/output/a_secret.png", "name": "规范图", "target_scope": "department"},
            )
            assert r_dept_asset.status_code == 200, r_dept_asset.text

            # 6. 角色三层共享：成员 A 创建个人角色并沉淀到部门公共角色库，成员 B 可读不可删，部门管理员可删
            r_char = await client.post(
                "/enterprise/api/me/characters",
                headers={"x-test-user": "a"},
                json={"name": "品牌模特小美", "images": ["/assets/output/a_secret.png"]},
            )
            assert r_char.status_code == 200, r_char.text
            char_id = r_char.json()["id"]

            r_char_prom = await client.post(
                f"/enterprise/api/me/characters/{char_id}/promote",
                headers={"x-test-user": "a"},
                json={"source_scope": "personal", "target_scope": "department"},
            )
            assert r_char_prom.status_code == 200, r_char_prom.text
            dept_char_id = r_char_prom.json()["id"]

            r_b_chars = await client.get("/enterprise/api/me/characters?scope=department", headers={"x-test-user": "b"})
            assert r_b_chars.status_code == 200
            assert any(ch["id"] == dept_char_id and ch["can_delete"] is False for ch in r_b_chars.json()["characters"])

            r_c_chars = await client.get("/enterprise/api/me/characters?scope=department&department_id=dept_design", headers={"x-test-user": "c"})
            assert r_c_chars.status_code == 403

            # 7. 组织树摘要接口：部门管理员仅看本部门，普通员工 403，系统管理员看全公司 + 已停用成员
            assert (await client.get("/enterprise/api/workspace/org-tree?domain=canvas", headers={"x-test-user": "a"})).status_code == 403
            r_mgr_tree = await client.get("/enterprise/api/workspace/org-tree?domain=canvas", headers={"x-test-user": "mgr"})
            assert r_mgr_tree.status_code == 200
            assert [d["id"] for d in r_mgr_tree.json()["departments"]] == ["dept_design"]

            r_sys_tree = await client.get("/enterprise/api/workspace/org-tree?domain=canvas", headers={"x-test-user": "sys"})
            assert r_sys_tree.status_code == 200
            assert len(r_sys_tree.json()["departments"]) == 2
            assert any(m["user_id"] == "u_off" for m in r_sys_tree.json()["inactive_members"])

            # 8. 离职交接：系统管理员将 u_off 个人画布交接给 u_b；已归档部门资产不受影响
            r_ho = await client.post(
                "/enterprise/api/workspace/admin/handover-user",
                headers={"x-test-user": "sys"},
                json={"from_user_id": "u_off", "to_user_id": "u_b"},
            )
            assert r_ho.status_code == 200 and r_ho.json()["summary"]["canvases"] == 1
            assert ws_scope.get_canvas_scope("canvas_off_1").owner_user_id == "u_b"

            # 9. 11.3 历史自定义提示词平滑归入公司公共（全员可读，普通员工修改/删除返回 403）
            prompt_payload = json.loads((data_root / "prompt_libraries.json").read_text(encoding="utf-8"))
            from enterprise.policies import scope_filters

            assert scope_filters.filter_prompt_libraries_with_scope(u["a"], prompt_payload, {"scope": "company"}) is True
            assert len(prompt_payload["libraries"]) == 2
            deny_prompt = await interceptors.pre_process("api/prompt-libraries/legacy_custom", "DELETE", u["a"])
            assert deny_prompt is not None and deny_prompt.status_code == 403

    asyncio.run(_scenario())


def test_websocket_scope_fanout_and_department_transfer(env_v5):
    """验证 WebSocket 事件按三层空间精准扇出，且调部门后部门公共资产永久留存原部门。"""
    u = env_v5["users"]
    enterprise_ws.reset_for_tests()
    sent: dict[str, list[dict]] = {"sys": [], "mgr": [], "a": [], "b": [], "c": []}

    class FakeWS:
        def __init__(self, key: str):
            self.key = key

        async def send_text(self, text: str):
            sent[self.key].append(json.loads(text))

    for key in sent:
        enterprise_ws.register_connection(FakeWS(key), u[key], "stats", f"client_{key}")

    async def _run():
        # 部门公共事件仅推送给设计部成员（mgr/a/b）与系统管理员，不推给市场部 c
        await enterprise_ws.broadcast_workspace_event(
            "asset_library_updated",
            user=u["a"],
            scope="department",
            department_id="dept_design",
        )
        assert len(sent["sys"]) == 1 and len(sent["mgr"]) == 1 and len(sent["a"]) == 1 and len(sent["b"]) == 1
        assert len(sent["c"]) == 0

        # 公司公共事件推送给全员
        await enterprise_ws.broadcast_workspace_event(
            "prompt_library_updated",
            user=u["sys"],
            scope="company",
        )
        assert len(sent["c"]) == 1

    asyncio.run(_run())
    enterprise_ws.reset_for_tests()

    # 模拟成员 A 从设计部调至市场部：已归档在设计部的公共对象仍留在设计部，个人对象随人切至市场部管理树
    ws_scope.set_asset_scope("item", "dept_archived_1", scope="department", department_id="dept_design", contributor_user_id="u_a")
    with closing(sqlite3.connect(env_v5["db_path"])) as conn:
        conn.execute("UPDATE department_members SET department_id = 'dept_mkt' WHERE user_id = 'u_a'")
        conn.commit()
    a_after = ws_scope.resolve_actor_context(u["a"])
    b_after = ws_scope.resolve_actor_context(u["b"])
    archived_meta = ws_scope.get_asset_scope("item", "dept_archived_1")
    assert archived_meta.department_id == "dept_design"
    assert ws_scope.can_read(b_after, archived_meta) is True
    assert ws_scope.can_read(a_after, archived_meta) is False


def test_external_plugin_compatibility_and_admin_unowned_claim(env_v5):
    """验证 Chrome/PS 外置插件默认向后兼容与可选 scope 参数，以及后台历史未归属认领闭环。"""
    data_root = env_v5["data_root"]
    u = env_v5["users"]

    # 1. Chrome 采集插件 / PS 连接器：无 scope 参数写入本地素材默认放行并落入个人空间
    allow_chrome_default = asyncio.run(
        interceptors.pre_process(
            "api/local-assets/import-urls",
            "POST",
            u["a"],
            body=json.dumps({"folder": "ref", "items": [{"url": "https://example.com/a.png"}]}).encode(),
        )
    )
    assert allow_chrome_default is None

    # 2. 外置插件可选传 scope=department：同部门允许，跨部门或普通员工写 company 返回 403
    allow_dept_folder = asyncio.run(
        interceptors.pre_process(
            "api/local-assets/folders",
            "POST",
            u["mgr"],
            body=json.dumps({"parent": "", "name": "设计规范", "scope": "department", "department_id": "dept_design"}).encode(),
        )
    )
    assert allow_dept_folder is None
    deny_member_struct = asyncio.run(
        interceptors.pre_process(
            "api/local-assets/folders",
            "POST",
            u["a"],
            body=json.dumps({"parent": "", "name": "越权顶层目录", "scope": "department", "department_id": "dept_design"}).encode(),
        )
    )
    assert deny_member_struct is not None and deny_member_struct.status_code == 403
    deny_cross_dept = asyncio.run(
        interceptors.pre_process(
            "api/local-assets/folders",
            "POST",
            u["c"],
            body=json.dumps({"parent": "", "name": "跨部门目录", "scope": "department", "department_id": "dept_design"}).encode(),
        )
    )
    assert deny_cross_dept is not None and deny_cross_dept.status_code == 403

    # 3. PS 连接器读取 include_public=1 时可见个人 + 本部门公共 + 公司公共，不可见其他成员私人库
    ws_scope.set_asset_scope("library", "lib_dept_pub", scope="department", department_id="dept_design", contributor_user_id="u_mgr")
    ws_scope.set_asset_scope("library", "lib_comp_pub", scope="company", contributor_user_id="u_sys")
    ws_scope.set_asset_scope("library", "lib_b_priv", scope="personal", owner_user_id="u_b")
    from enterprise.policies import scope_filters

    ps_payload = {
        "library": {
            "libraries": [
                {"id": "lib_legacy_a", "name": "A私有库", "categories": []},
                {"id": "lib_dept_pub", "name": "设计部公共库", "categories": []},
                {"id": "lib_comp_pub", "name": "公司公共库", "categories": []},
                {"id": "lib_b_priv", "name": "B私有库", "categories": []},
            ]
        }
    }
    assert scope_filters.filter_asset_library_with_scope(u["a"], ps_payload, {"include_public": "1"}) is True
    visible_ids = {lib["id"] for lib in ps_payload["library"]["libraries"]}
    assert visible_ids == {"lib_legacy_a", "lib_dept_pub", "lib_comp_pub"}

    # 4. 后台历史未归属认领接口闭环
    (data_root / "projects.json").write_text(
        json.dumps({"projects": [{"id": "proj_orphan_1", "name": "无主老项目"}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    (data_root / "canvases" / "canvas_orphan_1.json").write_text(
        json.dumps({"id": "canvas_orphan_1", "title": "无主老画布", "kind": "classic", "project": "default"}, ensure_ascii=False),
        encoding="utf-8",
    )

    app = FastAPI()

    @app.middleware("http")
    async def _auth(request: Request, call_next):
        request.state.user = u.get(request.headers.get("x-test-user"))
        return await call_next(request)

    app.include_router(create_workspace_router(), prefix="/enterprise")

    async def _claim_flow():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get("/enterprise/api/workspace/admin/unowned", headers={"x-test-user": "a"})).status_code == 403
            r_list = await client.get("/enterprise/api/workspace/admin/unowned", headers={"x-test-user": "sys"})
            assert r_list.status_code == 200
            body = r_list.json()
            assert any(p["id"] == "proj_orphan_1" for p in body["unowned_projects"])
            assert any(c["id"] == "canvas_orphan_1" for c in body["unowned_canvases"])

            r_assign_proj = await client.post(
                "/enterprise/api/workspace/admin/assign-owner",
                headers={"x-test-user": "sys"},
                json={"domain": "project", "object_id": "proj_orphan_1", "target_scope": "department", "target_department_id": "dept_design"},
            )
            assert r_assign_proj.status_code == 200
            assert ws_scope.get_project_scope("proj_orphan_1").scope == "department"

            r_assign_canvas = await client.post(
                "/enterprise/api/workspace/admin/assign-owner",
                headers={"x-test-user": "sys"},
                json={"domain": "canvas", "object_id": "canvas_orphan_1", "target_scope": "company"},
            )
            assert r_assign_canvas.status_code == 200
            assert ws_scope.get_canvas_scope("canvas_orphan_1").scope == "company"

            r_after = await client.get("/enterprise/api/workspace/admin/unowned", headers={"x-test-user": "sys"})
            assert not any(p["id"] == "proj_orphan_1" for p in r_after.json()["unowned_projects"])
            assert not any(c["id"] == "canvas_orphan_1" for c in r_after.json()["unowned_canvases"])

    asyncio.run(_claim_flow())


def test_canvas_gallery_cover_and_custom_cover_api(env_v5):
    """验证画布列表自动封面提取（含音频/压缩包过滤）与自定义封面设置接口及权限授权。"""
    from enterprise.policies import scope_filters

    data_root = env_v5["data_root"]
    u = env_v5["users"]
    canvases_dir = data_root / "canvases"

    # 创建包含音频、输入图、成品输出与提示词的智能画布，检验优先级与去重
    (canvases_dir / "canvas_a_gallery.json").write_text(
        json.dumps({
            "id": "canvas_a_gallery",
            "title": "画廊主图测试",
            "kind": "smart",
            "project": "default",
            "updated_at": 1796400001000,
            "nodes": [
                {"id": "n_aud", "type": "image", "url": "/assets/input/bgm.mp3", "mediaKind": "audio"},
                {"id": "n_zip", "type": "image", "url": "/assets/library/flow.zip"},
                {"id": "n_prompt", "type": "prompt", "text": "日落海边时装大片，胶片颗粒质感"},
                {"id": "n_in", "type": "image", "images": [{"url": "/assets/output/a_secret.png"}]},
                {
                    "id": "n_out",
                    "type": "smart-group",
                    "runs": [{"outputs": [{"url": "/assets/output/a_final_01.png"}, {"url": "/assets/output/a_final_02.png"}]}],
                },
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    ws_scope.set_canvas_scope("canvas_a_gallery", scope="personal", owner_user_id="u_a")

    # 在个人数据库记录资源归属，用于测试跨用户引用越权校验
    edb.record_resource_owners("u_a", ["/assets/output/a_final_01.png"], "test")
    edb.record_resource_owners("u_b", ["/assets/output/b_only.png"], "test")

    # 创建设计部公共画布与全公司公共画布
    (canvases_dir / "canvas_dept_pub_1.json").write_text(
        json.dumps({
            "id": "canvas_dept_pub_1",
            "title": "设计部视频规范",
            "kind": "classic",
            "project": "default",
            "updated_at": 1796400002000,
            "nodes": [{"id": "nv_1", "type": "video", "url": "/assets/output/dept_demo.mp4", "mediaKind": "video"}],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    ws_scope.set_canvas_scope("canvas_dept_pub_1", scope="department", department_id="dept_design", contributor_user_id="u_mgr")

    payload = {
        "canvases": [
            {"id": "canvas_a_gallery", "title": "画廊主图测试", "kind": "smart", "project": "default", "node_count": 5},
        ]
    }
    assert scope_filters.filter_canvases_with_scope(u["a"], payload, {"scope": "personal"}) is True
    row_a = payload["canvases"][0]
    assert row_a["cover_url"] == "/assets/output/a_final_02.png"
    assert row_a["cover_kind"] == "image"
    assert row_a["has_custom_cover"] is False
    assert row_a["media_count"] == 3
    assert row_a["preview_prompt"].startswith("日落海边时装大片")

    dept_payload = {
        "canvases": [
            {"id": "canvas_dept_pub_1", "title": "设计部视频规范", "kind": "classic", "project": "default", "node_count": 1},
        ]
    }
    assert scope_filters.filter_canvases_with_scope(u["b"], dept_payload, {"scope": "department", "view_mode": "public"}) is True
    assert dept_payload["canvases"][0]["cover_kind"] == "video"

    app = FastAPI()

    @app.middleware("http")
    async def _auth(request: Request, call_next):
        request.state.user = u.get(request.headers.get("x-test-user"))
        return await call_next(request)

    app.include_router(create_workspace_router(), prefix="/enterprise")

    async def _cover_flow():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # 1. 作者本人设置自定义封面，updated_at 保持完全不变
            r_set = await client.post(
                "/enterprise/api/workspace/canvases/canvas_a_gallery/cover",
                headers={"x-test-user": "a"},
                json={"cover_url": "/assets/output/a_final_01.png"},
            )
            assert r_set.status_code == 200, r_set.text
            assert r_set.json()["cover_url"] == "/assets/output/a_final_01.png"
            assert r_set.json()["has_custom_cover"] is True
            saved_doc = json.loads((canvases_dir / "canvas_a_gallery.json").read_text(encoding="utf-8"))
            assert saved_doc["updated_at"] == 1796400001000
            assert saved_doc["enterprise_cover_url"] == "/assets/output/a_final_01.png"

            # 2. 同组其他成员不可读该私人画布返回 404；部门管理员可读但不可写私人画布封面返回 403
            r_deny_other = await client.post(
                "/enterprise/api/workspace/canvases/canvas_a_gallery/cover",
                headers={"x-test-user": "b"},
                json={"cover_url": "/assets/output/b_only.png"},
            )
            assert r_deny_other.status_code == 404
            r_deny_mgr_priv = await client.post(
                "/enterprise/api/workspace/canvases/canvas_a_gallery/cover",
                headers={"x-test-user": "mgr"},
                json={"cover_url": "/assets/output/a_final_01.png"},
            )
            assert r_deny_mgr_priv.status_code == 403

            # 3. 尝试引用他人私有资源作为自己画布封面被拒绝（403）
            r_deny_res = await client.post(
                "/enterprise/api/workspace/canvases/canvas_a_gallery/cover",
                headers={"x-test-user": "a"},
                json={"cover_url": "/assets/output/b_only.png"},
            )
            assert r_deny_res.status_code == 403

            # 4. 非法封面（音频包）返回 400
            r_bad_ext = await client.post(
                "/enterprise/api/workspace/canvases/canvas_a_gallery/cover",
                headers={"x-test-user": "a"},
                json={"cover_url": "/assets/input/bgm.mp3"},
            )
            assert r_bad_ext.status_code == 400

            # 5. 普通成员修改部门公共画布封面被拒绝（403）；部门管理员可修改并自动授权部门成员可读该封面
            assert (await client.post(
                "/enterprise/api/workspace/canvases/canvas_dept_pub_1/cover",
                headers={"x-test-user": "b"},
                json={"cover_url": "/assets/output/b_only.png"},
            )).status_code == 403

            edb.record_resource_owners("u_mgr", ["/assets/output/mgr_dept_cover.png"], "test")
            r_mgr_set = await client.post(
                "/enterprise/api/workspace/canvases/canvas_dept_pub_1/cover",
                headers={"x-test-user": "mgr"},
                json={"cover_url": "/assets/output/mgr_dept_cover.png"},
            )
            assert r_mgr_set.status_code == 200, r_mgr_set.text
            assert interceptors.can_access_resource(u["b"], "/assets/output/mgr_dept_cover.png") is True
            assert interceptors.can_access_resource(u["c"], "/assets/output/mgr_dept_cover.png") is False

            # 6. 清空自定义封面后恢复自动提取
            r_clear = await client.post(
                "/enterprise/api/workspace/canvases/canvas_a_gallery/cover",
                headers={"x-test-user": "a"},
                json={"cover_url": ""},
            )
            assert r_clear.status_code == 200
            assert r_clear.json()["has_custom_cover"] is False
            assert r_clear.json()["cover_url"] == "/assets/output/a_final_02.png"

    asyncio.run(_cover_flow())


def test_personal_character_copy_retains_independent_media_access_after_source_revoked_or_author_changed(env_v5):
    """复现并验证问题 1：公共角色另存为个人副本后，原件撤下、作者停用或调部门均不破坏副本图片访问。"""
    data_root = env_v5["data_root"]
    db_path = env_v5["db_path"]
    u = env_v5["users"]
    chars = Characters(
        CharacterRepository(data_root),
        interceptors.normalize_resource_url,
        interceptors.can_access_resource,
    )

    img_front = "/assets/output/hero_a_front.png"
    img_sheet = "/assets/output/hero_a_sheet.png"
    edb.record_resource_owners("u_a", [img_front, img_sheet], "test")

    # A 发布部门公共角色
    pub_char = chars.save(
        u["a"],
        {
            "name": "主视觉模特 A",
            "description": "公共参考角色",
            "images": [img_front, img_sheet],
            "cover_url": img_front,
            "scope": "department",
            "department_id": "dept_design",
        },
    )

    # B 制作个人副本
    personal_copy = chars.promote(
        u["b"],
        pub_char["id"],
        source_scope="department",
        source_department_id="dept_design",
        target_scope="personal",
        new_name="B 的个人副本",
    )
    assert personal_copy["id"] != pub_char["id"]
    assert interceptors.can_access_resource(u["b"], img_front) is True
    assert interceptors.can_access_resource(u["b"], img_sheet) is True
    assert interceptors.can_access_resource(u["c"], img_front) is False

    # 校验原媒体所有者未被篡改
    with closing(sqlite3.connect(db_path)) as conn:
        owners = dict(
            conn.execute(
                "SELECT resource_url, user_id FROM user_resource_map WHERE resource_url IN (?, ?)",
                (img_front, img_sheet),
            ).fetchall()
        )
    assert owners == {img_front: "u_a", img_sheet: "u_a"}

    # 原公共角色撤下 + 原作者 A 调部门且停用
    chars.remove(u["a"], pub_char["id"], pub_char["revision"], scope="department", department_id="dept_design")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE department_members SET department_id = 'dept_mkt' WHERE user_id = 'u_a'")
        conn.execute("UPDATE users SET is_active = 0 WHERE id = 'u_a'")
        conn.commit()

    # B 的个人副本记录仍在，且图片与封面均可独立持久访问（unavailable_images == 0）；原媒体所有者未变；跨部门成员 C 仍无权访问
    b_rows = chars.list(u["b"])
    b_copy_row = next((row for row in b_rows if row["id"] == personal_copy["id"]), None)
    assert b_copy_row is not None
    assert b_copy_row["unavailable_images"] == 0
    assert b_copy_row["images"] == [img_front, img_sheet]
    assert b_copy_row["cover_url"] == img_front
    assert interceptors.can_access_resource(u["b"], img_front) is True
    assert interceptors.can_access_resource(u["b"], img_sheet) is True
    assert interceptors.can_access_resource(u["mgr"], img_front) is True
    assert interceptors.can_access_resource(u["c"], img_front) is False
    assert interceptors.can_access_resource(u["c"], img_sheet) is False
    assert ws_scope.resource_public_ref_count(img_front) == 0

    with closing(sqlite3.connect(db_path)) as conn:
        owners_after = dict(
            conn.execute(
                "SELECT resource_url, user_id FROM user_resource_map WHERE resource_url IN (?, ?)",
                (img_front, img_sheet),
            ).fetchall()
        )
    assert owners_after == {img_front: "u_a", img_sheet: "u_a"}

    # B 自己移除个人副本后，B 对应的个人媒体授权回收
    chars.remove(u["b"], personal_copy["id"], personal_copy["revision"], scope="personal")
    assert interceptors.can_access_resource(u["b"], img_front) is False
    assert interceptors.can_access_resource(u["b"], img_sheet) is False


@pytest.mark.parametrize("scope,publisher", [("department", "a"), ("company", "sys")])
def test_withdrawn_public_character_cannot_create_new_personal_grants(env_v5, scope, publisher):
    """撤下公共角色后禁止新复制，既有个人副本保留到主动删除为止。"""
    from enterprise.character_repository import CharacterError

    users = env_v5["users"]
    repo = CharacterRepository(env_v5["data_root"])
    chars = Characters(repo, interceptors.normalize_resource_url, interceptors.can_access_resource)
    image = f"/assets/output/withdrawn_{scope}_character.png"
    edb.record_resource_owner(users[publisher]["user_id"], image, "test")
    department = "dept_design" if scope == "department" else ""
    shared = chars.save(users[publisher], {
        "name": "可撤下公共角色", "images": [image], "cover_url": image,
        "scope": scope, "department_id": department,
    })
    clone_args = dict(source_scope=scope, source_department_id=department, target_scope="personal")
    existing_copy = chars.promote(users["b"], shared["id"], **clone_args)
    chars.remove(users[publisher], shared["id"], shared["revision"],
                 scope=scope, department_id=department)

    assert interceptors.can_access_resource(users["b"], image) is True
    assert ws_scope.resource_public_ref_count(image) == 0
    before = repo.list("u_b")
    with pytest.raises(CharacterError) as error:
        chars.promote(users["b"], shared["id"], **clone_args)
    assert error.value.status == 404
    assert repo.list("u_b") == before

    chars.remove(users["b"], existing_copy["id"], existing_copy["revision"], scope="personal")
    assert interceptors.can_access_resource(users["b"], image) is False
    with pytest.raises(CharacterError) as error:
        chars.promote(users["b"], shared["id"], **clone_args)
    assert error.value.status == 404
    assert interceptors.can_access_resource(users["b"], image) is False
    assert edb.get_resource_owner(image) == users[publisher]["user_id"]


@pytest.mark.parametrize("scope", ["department", "company"])
def test_withdrawn_public_canvas_cannot_create_new_snapshot(env_v5, scope):
    """回收站中的公共画布不再可复制，撤下前的个人快照保持独立可读。"""
    users = env_v5["users"]
    image = f"/assets/output/withdrawn_{scope}_canvas.png"
    edb.record_resource_owner("u_a", image, "test")
    department = "dept_design" if scope == "department" else ""
    canvas_id = f"withdrawn_{scope}_canvas"
    source_path = env_v5["data_root"] / "canvases" / f"{canvas_id}.json"
    document = {"id": canvas_id, "title": "可撤下公共画布", "kind": "smart", "project": "default",
                "nodes": [{"id": "image", "type": "image", "url": image}]}
    source_path.write_text(json.dumps(document), encoding="utf-8")
    ws_scope.set_canvas_scope(canvas_id, scope=scope, department_id=department, contributor_user_id="u_a")
    ws_scope.sync_resource_scope_diff([], [image], scope, department_id=department)
    app = FastAPI()

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.user = users["b"]
        return await call_next(request)

    app.include_router(create_workspace_router(), prefix="/enterprise")

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            endpoint = f"/enterprise/api/workspace/canvases/{canvas_id}/clone"
            original_copy = await client.post(endpoint, json={"target_scope": "personal"})
            assert original_copy.status_code == 200, original_copy.text
            copy_id = original_copy.json()["canvas"]["id"]
            copy_path = source_path.with_name(f"{copy_id}.json")
            copy_bytes = copy_path.read_bytes()
            document["deleted_at"] = 1796715000000
            source_path.write_text(json.dumps(document), encoding="utf-8")
            ws_scope.sync_resource_scope_diff([image], [], scope, department_id=department)
            before = set(source_path.parent.iterdir())
            denied = await client.post(endpoint, json={"target_scope": "personal"})
            assert denied.status_code == 404, denied.text
            assert set(source_path.parent.iterdir()) == before
            assert copy_path.read_bytes() == copy_bytes
            assert interceptors.can_access_resource(users["b"], image) is True

    asyncio.run(check())


def test_character_copy_rechecks_current_media_access_before_creating_grants(env_v5):
    """历史角色仍在但素材已撤权时，复制失败且不创建目标记录或个人授权。"""
    from enterprise.character_repository import CharacterError

    users = env_v5["users"]
    repo = CharacterRepository(env_v5["data_root"])
    chars = Characters(repo, interceptors.normalize_resource_url, interceptors.can_access_resource)
    image = "/assets/output/character_media_no_longer_shared.png"
    edb.record_resource_owner("u_a", image, "test")
    shared = chars.save(users["a"], {
        "name": "历史公共角色", "images": [image], "cover_url": image,
        "scope": "department", "department_id": "dept_design",
    })
    ws_scope.sync_resource_scope_diff([image], [], "department", department_id="dept_design")
    assert interceptors.can_access_resource(users["b"], image) is False
    before = repo.list("u_b")
    with pytest.raises(CharacterError) as error:
        chars.promote(users["b"], shared["id"], source_scope="department",
                      source_department_id="dept_design", target_scope="personal")
    assert error.value.status == 403
    assert repo.list("u_b") == before
    assert interceptors.can_access_resource(users["b"], image) is False


def test_public_character_save_and_revoke_uses_idempotent_diff_grants(env_v5):
    """复现并验证问题 2：公共角色多次保存/换图/重放均按差量幂等计次，撤下后非副本成员失权、副本成员保留、物理文件不删。"""
    data_root = env_v5["data_root"]
    db_path = env_v5["db_path"]
    u = env_v5["users"]

    # 新增同部门无副本成员 u_d，用于严格检验撤下后同部门普通成员不再可读
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO users(id,username,password_hash,display_name,is_admin,role,auth_version,is_active,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("u_d", "member_d", "h", "设计成员D", 0, "user", 1, 1, 100),
        )
        conn.execute("INSERT INTO department_members(user_id,department_id,manager) VALUES ('u_d','dept_design',0)")
        conn.commit()
    u_d = {"user_id": "u_d", "username": "member_d", "role": "user", "is_admin": False, "auth_version": 1}

    chars = Characters(
        CharacterRepository(data_root),
        interceptors.normalize_resource_url,
        interceptors.can_access_resource,
    )
    img_v1 = "/assets/output/pub_char_v1.png"
    img_v2 = "/assets/output/pub_char_v2.png"
    img_extra = "/assets/output/pub_char_extra.png"
    edb.record_resource_owners("u_a", [img_v1, img_v2, img_extra], "test")

    # 准备真实物理文件，验证撤下授权绝不删除物理媒体
    phys_dir = env_v5["tmp"] / "assets" / "output"
    phys_dir.mkdir(parents=True, exist_ok=True)
    phys_v2 = phys_dir / "pub_char_v2.png"
    phys_v2.write_bytes(b"PNG-PLACEHOLDER-V2")

    # 1. 创建公共角色并验证 create_request_id 幂等重放不累加 ref_count
    create_payload = {
        "name": "品牌主形象",
        "description": "v1 版本",
        "images": [img_v1, img_extra],
        "cover_url": img_v1,
        "scope": "department",
        "department_id": "dept_design",
        "create_request_id": "0123456789abcdef0123456789abcdef",
    }
    pub1 = chars.save(u["a"], create_payload)
    pub1_replay = chars.save(u["a"], create_payload)
    assert pub1_replay["id"] == pub1["id"]
    assert ws_scope.resource_public_ref_count(img_v1) == 1
    assert ws_scope.resource_public_ref_count(img_extra) == 1

    # 2. 连续保存改名/改文案（未改图），ref_count 必须保持 1 不累加；非贡献者普通成员编辑被拒绝（403）
    from enterprise.character_repository import CharacterError

    with pytest.raises(CharacterError) as exc_info:
        chars.save(
            u["b"],
            {
                "name": "越权修改他人公共角色",
                "images": [img_v1, img_extra],
                "cover_url": img_v1,
                "scope": "department",
                "department_id": "dept_design",
                "expected_revision": pub1["revision"],
            },
            character_id=pub1["id"],
        )
    assert exc_info.value.status == 403

    pub1 = chars.save(
        u["a"],
        {
            "name": "品牌主形象（修订1）",
            "description": "只改文案",
            "images": [img_v1, img_extra],
            "cover_url": img_v1,
            "scope": "department",
            "department_id": "dept_design",
            "expected_revision": pub1["revision"],
        },
        character_id=pub1["id"],
    )
    assert ws_scope.resource_public_ref_count(img_v1) == 1
    assert ws_scope.resource_public_ref_count(img_extra) == 1

    # 3. 替换参考图 img_v1 -> img_v2：差量收回 img_v1、授予 img_v2、保持 img_extra 为 1
    pub1 = chars.save(
        u["a"],
        {
            "name": "品牌主形象（修订2）",
            "description": "换了主参考图",
            "images": [img_v2, img_extra],
            "cover_url": img_v2,
            "scope": "department",
            "department_id": "dept_design",
            "expected_revision": pub1["revision"],
        },
        character_id=pub1["id"],
    )
    assert ws_scope.resource_public_ref_count(img_v1) == 0
    assert ws_scope.resource_public_ref_count(img_v2) == 1
    assert ws_scope.resource_public_ref_count(img_extra) == 1
    assert interceptors.can_access_resource(u_d, img_v1) is False
    assert interceptors.can_access_resource(u_d, img_v2) is True

    # 4. 再次保存（不改图），验证依然不会累加
    pub1 = chars.save(
        u["a"],
        {
            "name": "品牌主形象（定稿）",
            "description": "定稿文案",
            "images": [img_v2, img_extra],
            "cover_url": img_v2,
            "scope": "department",
            "department_id": "dept_design",
            "expected_revision": pub1["revision"],
        },
        character_id=pub1["id"],
    )
    assert ws_scope.resource_public_ref_count(img_v2) == 1
    assert ws_scope.resource_public_ref_count(img_extra) == 1

    # 5. B 创建个人副本；A 再发布第二个共用 img_extra 的公共角色
    b_copy = chars.promote(
        u["b"],
        pub1["id"],
        source_scope="department",
        source_department_id="dept_design",
        target_scope="personal",
        new_name="B 留存副本",
    )
    pub2 = chars.save(
        u["a"],
        {
            "name": "第二公共角色",
            "images": [img_extra],
            "cover_url": img_extra,
            "scope": "department",
            "department_id": "dept_design",
        },
    )
    assert ws_scope.resource_public_ref_count(img_v2) == 1
    assert ws_scope.resource_public_ref_count(img_extra) == 2

    # 6. 撤下第一个公共角色：u_d 对 img_v2 立即失权，但对仍被 pub2 引用的 img_extra 仍可读；B 副本两者均可读；物理文件保留
    chars.remove(u["a"], pub1["id"], pub1["revision"], scope="department", department_id="dept_design")
    assert ws_scope.resource_public_ref_count(img_v2) == 0
    assert ws_scope.resource_public_ref_count(img_extra) == 1
    assert interceptors.can_access_resource(u_d, img_v2) is False
    assert interceptors.can_access_resource(u_d, img_extra) is True
    assert interceptors.can_access_resource(u["b"], img_v2) is True
    assert interceptors.can_access_resource(u["b"], img_extra) is True
    assert phys_v2.is_file() and phys_v2.read_bytes() == b"PNG-PLACEHOLDER-V2"

    # 7. 撤下第二个公共角色：u_d 对 img_extra 也失权；B 个人副本依旧可用
    chars.remove(u["a"], pub2["id"], pub2["revision"], scope="department", department_id="dept_design")
    assert ws_scope.resource_public_ref_count(img_extra) == 0
    assert interceptors.can_access_resource(u_d, img_extra) is False
    assert interceptors.can_access_resource(u["b"], img_extra) is True
    assert b_copy["id"] in {row["id"] for row in chars.list(u["b"])}


def test_public_canvas_cover_changes_sync_whole_canvas_media_grants(env_v5):
    """复现并验证公共画布封面共图、替换封面与重复清空按整张画布有效引用差量同步授权。"""
    data_root = env_v5["data_root"]
    u = env_v5["users"]
    canvases_dir = data_root / "canvases"

    img_body_shared = "/assets/output/canvas_shared_body_cover.png"
    img_body_run = "/assets/output/canvas_smart_run_cover.png"
    img_ext_z = "/assets/output/canvas_ext_cover_z.png"
    img_ext_w = "/assets/output/canvas_ext_cover_w.png"
    img_comp_body = "/assets/output/canvas_company_body_cover.png"
    img_comp_ext = "/assets/output/canvas_company_ext_cover.png"

    edb.record_resource_owners("u_a", [img_body_shared, img_body_run], "test")
    edb.record_resource_owners("u_mgr", [img_ext_z, img_ext_w], "test")
    edb.record_resource_owners("u_sys", [img_comp_body, img_comp_ext], "test")

    # 准备物理文件，验证授权回收绝不删除物理文件
    phys_dir = edb.PATH_ROOTS.UPLOAD_ROOT / "assets" / "output"
    phys_dir.mkdir(parents=True, exist_ok=True)
    phys_shared = phys_dir / "canvas_shared_body_cover.png"
    phys_ext_z = phys_dir / "canvas_ext_cover_z.png"
    phys_shared.write_bytes(b"PNG-SHARED-BODY-COVER")
    phys_ext_z.write_bytes(b"PNG-EXT-COVER-Z")

    # 1. 作者 A 准备私有画布：正文节点同时包含普通图片与 smart-group runs 产物，且直接以正文图片作为自定义封面
    (canvases_dir / "canvas_a_shared_cover.json").write_text(
        json.dumps(
            {
                "id": "canvas_a_shared_cover",
                "title": "正文图作封面画布",
                "kind": "smart",
                "project": "default",
                "updated_at": 1796500001000,
                "enterprise_cover_url": img_body_shared,
                "nodes": [
                    {"id": "n_img", "type": "image", "url": img_body_shared},
                    {
                        "id": "n_group",
                        "type": "smart-group",
                        "runs": [{"outputs": [{"url": img_body_run}]}],
                    },
                ],
                # 瞬态日志中出现未在正文使用的图片路径，不应被当成有效引用
                "logs": [{"msg": f"old log {img_ext_z}"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ws_scope.set_canvas_scope("canvas_a_shared_cover", scope="personal", owner_user_id="u_a")

    # 2. 系统管理员准备用于全公司公开的画布（正文图片同时用作封面）
    (canvases_dir / "canvas_sys_company_src.json").write_text(
        json.dumps(
            {
                "id": "canvas_sys_company_src",
                "title": "公司共图封面画布",
                "kind": "classic",
                "project": "default",
                "updated_at": 1796500002000,
                "enterprise_cover_url": img_comp_body,
                "nodes": [{"id": "n_c1", "type": "image", "url": img_comp_body}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ws_scope.set_canvas_scope("canvas_sys_company_src", scope="personal", owner_user_id="u_sys")

    app = FastAPI()

    @app.middleware("http")
    async def _auth(request: Request, call_next):
        request.state.user = u.get(request.headers.get("x-test-user"))
        return await call_next(request)

    app.include_router(create_workspace_router(), prefix="/enterprise")

    async def _flow():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # ── 场景 A：部门公共画布「正文图同时用作封面」公开后再清空封面，不得误撤正文图访问权 ──
            r_pub = await client.post(
                "/enterprise/api/workspace/canvases/canvas_a_shared_cover/clone",
                headers={"x-test-user": "a"},
                json={"target_scope": "department", "target_department_id": "dept_design"},
            )
            assert r_pub.status_code == 200, r_pub.text
            dept_cid = r_pub.json()["canvas"]["id"]

            assert ws_scope.resource_public_ref_count(img_body_shared) == 1
            assert ws_scope.resource_public_ref_count(img_body_run) == 1
            assert interceptors.can_access_resource(u["b"], img_body_shared) is True
            assert interceptors.can_access_resource(u["c"], img_body_shared) is False

            # 清空封面：正文仍引用 img_body_shared，引用计数必须保持 1，成员 B 仍可读（不裂图）
            r_clear1 = await client.post(
                f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                headers={"x-test-user": "mgr"},
                json={"cover_url": ""},
            )
            assert r_clear1.status_code == 200, r_clear1.text
            assert r_clear1.json()["has_custom_cover"] is False
            assert ws_scope.resource_public_ref_count(img_body_shared) == 1
            assert interceptors.can_access_resource(u["b"], img_body_shared) is True
            assert interceptors.can_access_resource(u["c"], img_body_shared) is False

            # ── 场景 B：重复清空封面保持幂等，不误减引用计数 ──
            for _ in range(2):
                r_clear_again = await client.post(
                    f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                    headers={"x-test-user": "mgr"},
                    json={"cover_url": ""},
                )
                assert r_clear_again.status_code == 200
            assert ws_scope.resource_public_ref_count(img_body_shared) == 1
            assert interceptors.can_access_resource(u["b"], img_body_shared) is True

            # ── 场景 C：将正文图（含 query 变体与 smart-group 产物图）重新设为封面再清空，不累加也不误撤 ──
            r_set_query = await client.post(
                f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                headers={"x-test-user": "mgr"},
                json={"cover_url": f"{img_body_shared}?v=2"},
            )
            assert r_set_query.status_code == 200
            assert ws_scope.resource_public_ref_count(img_body_shared) == 1

            r_set_run = await client.post(
                f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                headers={"x-test-user": "mgr"},
                json={"cover_url": img_body_run},
            )
            assert r_set_run.status_code == 200
            assert ws_scope.resource_public_ref_count(img_body_shared) == 1
            assert ws_scope.resource_public_ref_count(img_body_run) == 1

            r_clear_run = await client.post(
                f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                headers={"x-test-user": "mgr"},
                json={"cover_url": ""},
            )
            assert r_clear_run.status_code == 200
            assert ws_scope.resource_public_ref_count(img_body_run) == 1
            assert interceptors.can_access_resource(u["b"], img_body_run) is True

            # ── 场景 D：替换非正文外部封面（正文图 -> Z -> 重复 Z -> W -> 换回正文图 -> Z -> 重复清空） ──
            r_set_z = await client.post(
                f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                headers={"x-test-user": "mgr"},
                json={"cover_url": img_ext_z},
            )
            assert r_set_z.status_code == 200
            assert ws_scope.resource_public_ref_count(img_body_shared) == 1
            assert ws_scope.resource_public_ref_count(img_ext_z) == 1
            assert interceptors.can_access_resource(u["b"], img_ext_z) is True
            assert interceptors.can_access_resource(u["c"], img_ext_z) is False

            # 重复设置同一外部封面不累加
            r_set_z_dup = await client.post(
                f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                headers={"x-test-user": "mgr"},
                json={"cover_url": img_ext_z},
            )
            assert r_set_z_dup.status_code == 200
            assert ws_scope.resource_public_ref_count(img_ext_z) == 1

            # 替换外部封面 Z -> 另一外部封面 W：Z 应回收，W 应授权，正文图保持 1
            r_set_w = await client.post(
                f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                headers={"x-test-user": "mgr"},
                json={"cover_url": img_ext_w},
            )
            assert r_set_w.status_code == 200
            assert ws_scope.resource_public_ref_count(img_body_shared) == 1
            assert ws_scope.resource_public_ref_count(img_ext_z) == 0
            assert ws_scope.resource_public_ref_count(img_ext_w) == 1
            assert interceptors.can_access_resource(u["b"], img_ext_z) is False
            assert interceptors.can_access_resource(u["b"], img_ext_w) is True

            # 将外部封面 W 换回正文图片：W 应回收，正文图保持 1（不累加）
            r_back_body = await client.post(
                f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                headers={"x-test-user": "mgr"},
                json={"cover_url": img_body_shared},
            )
            assert r_back_body.status_code == 200
            assert ws_scope.resource_public_ref_count(img_body_shared) == 1
            assert ws_scope.resource_public_ref_count(img_ext_w) == 0
            assert interceptors.can_access_resource(u["b"], img_ext_w) is False
            assert interceptors.can_access_resource(u["b"], img_body_shared) is True

            # 重新设为外部封面 Z，并叠加另一公共对象对 Z 的独立引用（ref_count=2），随后重复清空两次：
            # 第一次清空降为 1，第二次重复清空必须保持 1，不得误扣其他公共对象的引用计数
            assert (
                await client.post(
                    f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                    headers={"x-test-user": "mgr"},
                    json={"cover_url": img_ext_z},
                )
            ).status_code == 200
            ws_scope.sync_resource_scope_diff(set(), {img_ext_z}, "department", department_id="dept_design", granted_by="u_mgr")
            assert ws_scope.resource_public_ref_count(img_ext_z) == 2

            assert (
                await client.post(
                    f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                    headers={"x-test-user": "mgr"},
                    json={"cover_url": ""},
                )
            ).status_code == 200
            assert ws_scope.resource_public_ref_count(img_ext_z) == 1
            assert interceptors.can_access_resource(u["b"], img_ext_z) is True

            assert (
                await client.post(
                    f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                    headers={"x-test-user": "mgr"},
                    json={"cover_url": ""},
                )
            ).status_code == 200
            assert ws_scope.resource_public_ref_count(img_ext_z) == 1

            # 另一公共对象也撤下后 Z 才归零，且物理文件完整保留
            ws_scope.sync_resource_scope_diff({img_ext_z}, set(), "department", department_id="dept_design")
            assert ws_scope.resource_public_ref_count(img_ext_z) == 0
            assert interceptors.can_access_resource(u["b"], img_ext_z) is False
            assert phys_shared.is_file() and phys_ext_z.is_file()

            # 即使画布 JSON 中残留未剥离的瞬态 logs 引用了 img_ext_z，设为外部封面后再替换为外链封面，仍应正确回收 img_ext_z
            dept_canvas_path = canvases_dir / f"{dept_cid}.json"
            raw_dept_doc = json.loads(dept_canvas_path.read_text(encoding="utf-8"))
            raw_dept_doc["logs"] = [{"msg": img_ext_z, "url": img_ext_z}]
            dept_canvas_path.write_text(json.dumps(raw_dept_doc, ensure_ascii=False), encoding="utf-8")
            assert (
                await client.post(
                    f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                    headers={"x-test-user": "mgr"},
                    json={"cover_url": img_ext_z},
                )
            ).status_code == 200
            assert ws_scope.resource_public_ref_count(img_ext_z) == 1
            assert (
                await client.post(
                    f"/enterprise/api/workspace/canvases/{dept_cid}/cover",
                    headers={"x-test-user": "mgr"},
                    json={"cover_url": "https://cdn.example.com/public-cover.png"},
                )
            ).status_code == 200
            assert ws_scope.resource_public_ref_count(img_ext_z) == 0
            assert interceptors.can_access_resource(u["b"], img_ext_z) is False
            assert ws_scope.resource_public_ref_count(img_body_shared) == 1
            assert interceptors.can_access_resource(u["b"], img_body_shared) is True

            # ── 场景 E：全公司公共画布同样遵守整张画布有效引用差量授权 ──
            r_pub_comp = await client.post(
                "/enterprise/api/workspace/canvases/canvas_sys_company_src/clone",
                headers={"x-test-user": "sys"},
                json={"target_scope": "company"},
            )
            assert r_pub_comp.status_code == 200, r_pub_comp.text
            comp_cid = r_pub_comp.json()["canvas"]["id"]
            assert ws_scope.resource_public_ref_count(img_comp_body) == 1
            assert interceptors.can_access_resource(u["b"], img_comp_body) is True
            assert interceptors.can_access_resource(u["c"], img_comp_body) is True

            # 清空与正文共图的公司画布封面 -> 不误撤，所有成员仍可读
            r_comp_clear = await client.post(
                f"/enterprise/api/workspace/canvases/{comp_cid}/cover",
                headers={"x-test-user": "sys"},
                json={"cover_url": ""},
            )
            assert r_comp_clear.status_code == 200
            assert ws_scope.resource_public_ref_count(img_comp_body) == 1
            assert interceptors.can_access_resource(u["b"], img_comp_body) is True
            assert interceptors.can_access_resource(u["c"], img_comp_body) is True

            # 替换为外部公司封面再重复清空 -> 外部封面收回，正文图继续保留
            assert (
                await client.post(
                    f"/enterprise/api/workspace/canvases/{comp_cid}/cover",
                    headers={"x-test-user": "sys"},
                    json={"cover_url": img_comp_ext},
                )
            ).status_code == 200
            assert ws_scope.resource_public_ref_count(img_comp_ext) == 1
            assert interceptors.can_access_resource(u["c"], img_comp_ext) is True

            for _ in range(2):
                assert (
                    await client.post(
                        f"/enterprise/api/workspace/canvases/{comp_cid}/cover",
                        headers={"x-test-user": "sys"},
                        json={"cover_url": ""},
                    )
                ).status_code == 200
            assert ws_scope.resource_public_ref_count(img_comp_ext) == 0
            assert interceptors.can_access_resource(u["c"], img_comp_ext) is False
            assert ws_scope.resource_public_ref_count(img_comp_body) == 1
            assert interceptors.can_access_resource(u["c"], img_comp_body) is True

    asyncio.run(_flow())
