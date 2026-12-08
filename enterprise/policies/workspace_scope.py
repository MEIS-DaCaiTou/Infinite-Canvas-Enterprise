"""三层空间（我的 / 本部门 / 全公司）统一授权策略与范围仓储。

本模块集中维护五类角色（普通成员、同部门成员、跨部门成员、部门管理员、系统管理员）
在项目、画布、图片/工作流资产、提示词库、本地素材目录、角色库与跨空间媒体引用上的
一致读写边界，供网关拦截器、领域 API 与 WebSocket 扇出共用。
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from enterprise import db as edb
from enterprise.migrations.workspace_scope_v5 import is_workspace_scope_schema_ready
from enterprise.roles import ROLE_ADMIN, ROLE_SUPER_ADMIN, is_admin_role


VALID_SCOPES = frozenset({"personal", "department", "company"})
VALID_VIEW_MODES = frozenset({"public", "member", "all"})


class WorkspaceScopeError(RuntimeError):
    """空间权限或查询参数校验失败错误。"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)
        super().__init__(message)


@dataclass(frozen=True)
class ActorContext:
    """当前请求操作者的实时组织与角色上下文。"""

    user_id: str
    username: str
    display_name: str
    role: str
    is_system_admin: bool
    department_id: str
    department_name: str
    is_dept_manager: bool
    is_active: bool
    departments_ready: bool
    schema_v5_ready: bool

    def available_scopes(self) -> list[str]:
        scopes = ["personal"]
        if self.department_id or self.is_system_admin:
            scopes.append("department")
        scopes.append("company")
        return scopes

    def writable_public_scopes(self) -> list[str]:
        result: list[str] = []
        if self.department_id or self.is_system_admin:
            result.append("department")
        if self.is_system_admin:
            result.append("company")
        return result

    def manageable_public_scopes(self) -> list[str]:
        result: list[str] = []
        if self.is_system_admin or (self.is_dept_manager and self.department_id):
            result.append("department")
        if self.is_system_admin:
            result.append("company")
        return result

    def public_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
            "is_system_admin": self.is_system_admin,
            "department_id": self.department_id,
            "department_name": self.department_name,
            "is_dept_manager": self.is_dept_manager,
            "can_inspect_dept_members": bool(self.is_system_admin or (self.is_dept_manager and self.department_id)),
            "can_inspect_company_members": bool(self.is_system_admin),
            "available_scopes": self.available_scopes(),
            "writable_public_scopes": self.writable_public_scopes(),
            "manageable_public_scopes": self.manageable_public_scopes(),
            "departments_ready": self.departments_ready,
            "schema_v5_ready": self.schema_v5_ready,
        }


@dataclass(frozen=True)
class ScopeMeta:
    """单个业务对象的三层空间归属元数据。"""

    scope: str = "personal"
    department_id: str = ""
    owner_user_id: str = ""
    contributor_user_id: str = ""
    owner_department_id: str = ""
    source_id: str = ""

    @property
    def unowned(self) -> bool:
        return self.scope == "personal" and not self.owner_user_id


@dataclass(frozen=True)
class ScopeFilter:
    """列表接口经过权限校验后的空间筛选条件。"""

    scope: str = "personal"
    view_mode: str = "public"
    department_id: str = ""
    member_id: str = ""
    unowned: bool = False
    inactive_only: bool = False
    unassigned_only: bool = False
    explicit: bool = False


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def is_v5_ready(conn: sqlite3.Connection | None = None) -> bool:
    """检查当前企业数据库是否已完成 Schema v5 迁移。"""
    if conn is not None:
        return is_workspace_scope_schema_ready(conn)
    try:
        c = edb.get_db()
    except Exception:
        return False
    try:
        return is_workspace_scope_schema_ready(c)
    finally:
        c.close()


def _user_id_from_principal(principal: Mapping[str, Any] | None) -> str:
    return str((principal or {}).get("user_id") or (principal or {}).get("id") or "").strip()


def _principal_is_system_admin(principal: Mapping[str, Any] | None) -> bool:
    if not isinstance(principal, Mapping):
        return False
    role = principal.get("role")
    if role is not None:
        return is_admin_role(str(role))
    return bool(principal.get("is_admin"))


def resolve_actor_context(
    principal: Mapping[str, Any] | None,
    *,
    conn: sqlite3.Connection | None = None,
) -> ActorContext:
    """基于数据库最新状态解析当前操作者的角色、部门与管理能力。"""
    user_id = _user_id_from_principal(principal)
    username = str((principal or {}).get("username") or "").strip()
    fallback_admin = _principal_is_system_admin(principal)
    fallback_role = str((principal or {}).get("role") or (ROLE_ADMIN if fallback_admin else "user"))
    if not user_id:
        return ActorContext(
            user_id="",
            username="",
            display_name="",
            role="user",
            is_system_admin=False,
            department_id="",
            department_name="",
            is_dept_manager=False,
            is_active=False,
            departments_ready=False,
            schema_v5_ready=False,
        )

    own_conn = conn is None
    try:
        db_conn = edb.get_db() if own_conn else conn
    except Exception:
        return ActorContext(
            user_id=user_id,
            username=username,
            display_name=str((principal or {}).get("display_name") or username),
            role=fallback_role,
            is_system_admin=fallback_admin,
            department_id="",
            department_name="",
            is_dept_manager=False,
            is_active=True,
            departments_ready=False,
            schema_v5_ready=False,
        )
    try:
        v5_ready = is_workspace_scope_schema_ready(db_conn)
        depts_ready = _table_exists(db_conn, "departments") and _table_exists(db_conn, "department_members")
        user_row = (
            db_conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if _table_exists(db_conn, "users")
            else None
        )
        if user_row is not None:
            record = dict(user_row)
            role_val = str(record.get("role") or (ROLE_ADMIN if record.get("is_admin") else "user"))
            sys_admin = role_val in {ROLE_ADMIN, ROLE_SUPER_ADMIN} or bool(record.get("is_admin"))
            username = str(record.get("username") or username)
            display_name = str(record.get("display_name") or username)
            is_active = bool(record.get("is_active", 1))
        else:
            role_val = fallback_role
            sys_admin = fallback_admin
            display_name = str((principal or {}).get("display_name") or username)
            is_active = True

        dept_id = ""
        dept_name = ""
        is_mgr = False
        if depts_ready:
            row = db_conn.execute(
                """
                SELECT m.department_id, m.manager, d.name AS department_name
                FROM department_members m
                JOIN departments d ON d.id = m.department_id
                WHERE m.user_id = ? AND d.active = 1
                """,
                (user_id,),
            ).fetchone()
            if row is not None:
                dept_id = str(row["department_id"] or "")
                dept_name = str(row["department_name"] or "")
                is_mgr = bool(row["manager"])

        return ActorContext(
            user_id=user_id,
            username=username,
            display_name=display_name,
            role=role_val,
            is_system_admin=sys_admin,
            department_id=dept_id,
            department_name=dept_name,
            is_dept_manager=is_mgr,
            is_active=is_active,
            departments_ready=depts_ready,
            schema_v5_ready=v5_ready,
        )
    finally:
        if own_conn:
            db_conn.close()


def load_directory_maps(
    conn: sqlite3.Connection | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, str]]:
    """一次性加载用户字典、用户当前部门映射与部门名称映射。"""
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        users: dict[str, dict[str, Any]] = {}
        for row in db_conn.execute("SELECT id, username, display_name, is_active, role, is_admin FROM users"):
            item = dict(row)
            users[str(item["id"])] = item
        user_dept: dict[str, str] = {}
        dept_names: dict[str, str] = {}
        if _table_exists(db_conn, "departments") and _table_exists(db_conn, "department_members"):
            for row in db_conn.execute("SELECT id, name FROM departments WHERE active = 1"):
                dept_names[str(row["id"])] = str(row["name"] or "")
            for row in db_conn.execute(
                """
                SELECT m.user_id, m.department_id
                FROM department_members m
                JOIN departments d ON d.id = m.department_id
                WHERE d.active = 1
                """
            ):
                user_dept[str(row["user_id"])] = str(row["department_id"] or "")
        return users, user_dept, dept_names
    finally:
        if own_conn:
            db_conn.close()


def get_user_department_id(user_id: str, *, conn: sqlite3.Connection | None = None) -> str:
    """获取指定用户当前所属的有效部门 ID，未分配返回空串。"""
    uid = str(user_id or "").strip()
    if not uid:
        return ""
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not (_table_exists(db_conn, "departments") and _table_exists(db_conn, "department_members")):
            return ""
        row = db_conn.execute(
            """
            SELECT m.department_id
            FROM department_members m
            JOIN departments d ON d.id = m.department_id
            WHERE m.user_id = ? AND d.active = 1
            """,
            (uid,),
        ).fetchone()
        return str(row["department_id"] or "") if row else ""
    finally:
        if own_conn:
            db_conn.close()


def list_department_member_ids(department_id: str, *, conn: sqlite3.Connection | None = None) -> set[str]:
    """返回指定有效部门下的所有成员 user_id 集合。"""
    dept_id = str(department_id or "").strip()
    if not dept_id:
        return set()
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not (_table_exists(db_conn, "departments") and _table_exists(db_conn, "department_members")):
            return set()
        rows = db_conn.execute(
            """
            SELECT m.user_id
            FROM department_members m
            JOIN departments d ON d.id = m.department_id
            WHERE m.department_id = ? AND d.active = 1
            """,
            (dept_id,),
        ).fetchall()
        return {str(row["user_id"]) for row in rows if row["user_id"]}
    finally:
        if own_conn:
            db_conn.close()


def department_exists(department_id: str, *, conn: sqlite3.Connection | None = None) -> bool:
    dept_id = str(department_id or "").strip()
    if not dept_id:
        return False
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not _table_exists(db_conn, "departments"):
            return False
        row = db_conn.execute("SELECT 1 FROM departments WHERE id = ? AND active = 1", (dept_id,)).fetchone()
        return row is not None
    finally:
        if own_conn:
            db_conn.close()


# ── 五角色统一权限判定 ──────────────────────────────────────────

def can_read(actor: ActorContext, meta: ScopeMeta) -> bool:
    """判定操作者是否有权读取目标对象。"""
    if not actor.user_id or not actor.is_active:
        return False
    if meta.scope == "company":
        return True
    if meta.scope == "department":
        if actor.is_system_admin:
            return True
        return bool(actor.department_id and meta.department_id and actor.department_id == meta.department_id)
    # personal
    if meta.unowned:
        return actor.is_system_admin
    if meta.owner_user_id == actor.user_id:
        return True
    if actor.is_system_admin:
        return True
    if actor.is_dept_manager and actor.department_id:
        owner_dept = meta.owner_department_id or get_user_department_id(meta.owner_user_id)
        if owner_dept and owner_dept == actor.department_id:
            return True
    return False


def can_write(
    actor: ActorContext,
    meta: ScopeMeta,
    *,
    action: str = "edit",
    custody_mode: bool = False,
) -> bool:
    """判定操作者是否有权对目标对象执行写操作。

    action 取值：
    - 'edit'：编辑/重命名条目或画布内容
    - 'delete'：删除/撤回条目或画布
    - 'manage_structure'：新建/重命名/删除库、项目文件夹或顶层分组目录
    - 'append_archive'：向目标空间/库/项目追加归档新条目或画布快照副本
    """
    if not actor.user_id or not actor.is_active:
        return False
    if meta.scope == "company":
        return actor.is_system_admin
    if meta.scope == "department":
        if actor.is_system_admin:
            return True
        same_dept = bool(actor.department_id and meta.department_id and actor.department_id == meta.department_id)
        if not same_dept:
            return False
        if actor.is_dept_manager:
            return True
        if action == "append_archive":
            return True
        if action in {"edit", "delete"}:
            return bool(meta.contributor_user_id and meta.contributor_user_id == actor.user_id)
        return False
    # personal
    if meta.unowned:
        return actor.is_system_admin
    if meta.owner_user_id == actor.user_id:
        return True
    if actor.is_system_admin:
        return True
    # 部门管理员对下属成员的私人内容严格只读 + 沉淀副本，禁止直接修改/删除
    return False


def can_promote_to(actor: ActorContext, target_scope: str, target_department_id: str = "") -> bool:
    """判定操作者是否有权向目标空间沉淀/归档快照副本。"""
    if not actor.user_id or not actor.is_active:
        return False
    scope = str(target_scope or "personal").strip().lower()
    if scope == "personal":
        return True
    if scope == "company":
        return actor.is_system_admin
    if scope == "department":
        dept_id = str(target_department_id or actor.department_id or "").strip()
        if not dept_id:
            return False
        if actor.is_system_admin:
            return department_exists(dept_id)
        return bool(actor.department_id and dept_id == actor.department_id)
    return False


def resolve_target_scope(
    actor: ActorContext,
    requested_scope: str | None = None,
    requested_department_id: str | None = None,
    *,
    action: str = "append_archive",
) -> tuple[str, str]:
    """解析并校验新建/归档目标空间，返回 (scope, department_id)。"""
    scope = str(requested_scope or "personal").strip().lower() or "personal"
    if scope not in VALID_SCOPES:
        raise WorkspaceScopeError(400, "INVALID_SCOPE", "空间类型无效")
    if scope == "personal":
        return "personal", ""
    if scope == "company":
        if not actor.is_system_admin:
            raise WorkspaceScopeError(403, "COMPANY_SCOPE_FORBIDDEN", "仅系统管理员可维护公司公共空间")
        return "company", ""
    # department
    dept_id = str(requested_department_id or actor.department_id or "").strip()
    if not dept_id or not department_exists(dept_id):
        raise WorkspaceScopeError(400, "DEPARTMENT_REQUIRED", "请指定有效部门或先加入部门")
    meta = ScopeMeta(scope="department", department_id=dept_id)
    if not can_write(actor, meta, action=action):
        raise WorkspaceScopeError(403, "DEPARTMENT_SCOPE_FORBIDDEN", "无权限在目标部门公共空间执行此操作")
    return "department", dept_id


def canvas_access_profile(actor: ActorContext, meta: ScopeMeta) -> dict[str, Any]:
    """计算画布在前端编辑器中的访问模式（可编辑 / 只读 / 可显式代管 / 可维护母版 / 可另存副本）。"""
    readable = can_read(actor, meta)
    if not readable:
        return {
            "can_read": False,
            "can_edit": False,
            "can_custody_edit": False,
            "can_maintain_template": False,
            "default_read_only": True,
            "read_only_reason": "无权限访问该画布",
            "can_delete": False,
            "can_save_copy": False,
            "can_archive_to_dept": False,
            "can_promote_to_company": False,
        }
    is_owner = meta.scope == "personal" and meta.owner_user_id == actor.user_id
    can_manage_dept = (
        meta.scope == "department"
        and (actor.is_system_admin or (actor.is_dept_manager and actor.department_id == meta.department_id))
    )
    can_manage_company = meta.scope == "company" and actor.is_system_admin
    can_maintain_template = bool(can_manage_dept or can_manage_company)

    # 公共画布（部门/公司）对齐即梦作品浏览模式：全员默认只读，避免误改原模板；
    # 对应空间管理员需显式开启维护模式方可改写母版。
    if is_owner:
        can_edit = True
        default_read_only = False
        can_custody = False
        reason = ""
    elif meta.scope == "personal" and actor.is_system_admin:
        # 系统管理员查看他人私人画布时默认只读，可显式开启代管编辑
        can_edit = False
        default_read_only = True
        can_custody = True
        reason = "成员私人画布（系统管理员默认只读，可开启代管编辑）"
    elif meta.scope == "personal":
        can_edit = False
        default_read_only = True
        can_custody = False
        reason = "成员私人画布（部门管理员只读查看，可沉淀副本至部门公共）"
    elif meta.scope == "department":
        can_edit = bool(can_manage_dept)
        default_read_only = True
        can_custody = False
        reason = "部门公共画布（只读预览，点击「一键做同款」克隆到个人画布继续创作）"
    else:
        can_edit = bool(can_manage_company)
        default_read_only = True
        can_custody = False
        reason = "公司公共画布（只读预览，点击「一键做同款」克隆到个人画布继续创作）"

    can_del = can_write(actor, meta, action="delete")
    return {
        "can_read": True,
        "can_edit": can_edit,
        "can_custody_edit": can_custody,
        "can_maintain_template": can_maintain_template,
        "default_read_only": default_read_only,
        "read_only_reason": reason,
        "can_delete": can_del,
        "can_save_copy": True,
        "can_archive_to_dept": bool(actor.department_id or actor.is_system_admin),
        "can_promote_to_company": actor.is_system_admin,
    }


def parse_scope_query(
    actor: ActorContext,
    query_params: Mapping[str, Any] | None,
) -> ScopeFilter:
    """解析并强制鉴权列表查询参数（scope / view_mode / department_id / member_id / unowned）。"""
    params = query_params or {}
    explicit = any(
        key in params and str(params.get(key) or "").strip() != ""
        for key in ("scope", "view_mode", "department_id", "member_id", "unowned", "inactive", "unassigned")
    )
    if not explicit:
        return ScopeFilter(scope="personal", view_mode="public", explicit=False)

    scope = str(params.get("scope") or "personal").strip().lower()
    if scope not in VALID_SCOPES:
        raise WorkspaceScopeError(400, "INVALID_SCOPE", "空间视角参数无效")

    view_mode = str(params.get("view_mode") or "public").strip().lower()
    if view_mode not in VALID_VIEW_MODES:
        raise WorkspaceScopeError(400, "INVALID_VIEW_MODE", "视图模式参数无效")

    department_id = str(params.get("department_id") or "").strip()
    member_id = str(params.get("member_id") or "").strip()
    unowned = str(params.get("unowned") or "").strip().lower() in {"1", "true", "yes"}
    inactive_only = str(params.get("inactive") or "").strip().lower() in {"1", "true", "yes"}
    unassigned_only = str(params.get("unassigned") or "").strip().lower() in {"1", "true", "yes"}

    if unowned or inactive_only or unassigned_only:
        if not actor.is_system_admin:
            raise WorkspaceScopeError(403, "ADMIN_ONLY_FILTER", "仅系统管理员可查看未归属或特殊成员分组")
        view_mode = "member"

    if scope == "personal":
        if member_id and member_id != actor.user_id:
            if not actor.is_system_admin:
                owner_dept = get_user_department_id(member_id)
                if not (actor.is_dept_manager and actor.department_id and owner_dept == actor.department_id):
                    raise WorkspaceScopeError(403, "MEMBER_VIEW_FORBIDDEN", "无权限查看该成员个人空间")
        return ScopeFilter(
            scope="personal",
            view_mode="member" if (member_id and member_id != actor.user_id) else "public",
            member_id=member_id or actor.user_id,
            explicit=True,
        )

    if scope == "department":
        target_dept = department_id or actor.department_id
        if not actor.is_system_admin:
            if not actor.department_id:
                raise WorkspaceScopeError(403, "DEPARTMENT_MEMBERSHIP_REQUIRED", "当前账号尚未分配部门")
            if department_id and department_id != actor.department_id:
                raise WorkspaceScopeError(403, "CROSS_DEPARTMENT_FORBIDDEN", "无权限访问其他部门空间")
            target_dept = actor.department_id
        if view_mode in {"member", "all"} or member_id:
            if not actor.is_system_admin and not (actor.is_dept_manager and target_dept == actor.department_id):
                raise WorkspaceScopeError(403, "DEPT_MEMBER_INSPECT_FORBIDDEN", "仅部门管理员或系统管理员可巡检成员空间")
            if member_id and target_dept:
                member_dept = get_user_department_id(member_id)
                if member_dept != target_dept and not actor.is_system_admin:
                    raise WorkspaceScopeError(403, "CROSS_DEPARTMENT_MEMBER_FORBIDDEN", "该成员不属于本部门")
        return ScopeFilter(
            scope="department",
            view_mode="member" if member_id else view_mode,
            department_id=target_dept,
            member_id=member_id,
            explicit=True,
        )

    # scope == "company"
    if view_mode in {"member", "all"} or member_id or department_id:
        if not actor.is_system_admin:
            raise WorkspaceScopeError(403, "COMPANY_INSPECT_FORBIDDEN", "仅系统管理员可按组织树浏览成员空间")
    return ScopeFilter(
        scope="company",
        view_mode="member" if (member_id or department_id or unowned or inactive_only or unassigned_only) else view_mode,
        department_id=department_id,
        member_id=member_id,
        unowned=unowned,
        inactive_only=inactive_only,
        unassigned_only=unassigned_only,
        explicit=True,
    )


def matches_scope_filter(
    actor: ActorContext,
    meta: ScopeMeta,
    scope_filter: ScopeFilter,
    *,
    users: Mapping[str, Mapping[str, Any]] | None = None,
    user_dept: Mapping[str, str] | None = None,
) -> bool:
    """判断一条已具备读权限的记录是否命中当前前端筛选条件。"""
    if not can_read(actor, meta):
        return False

    owner_dept = meta.owner_department_id
    if not owner_dept and meta.owner_user_id and user_dept is not None:
        owner_dept = str(user_dept.get(meta.owner_user_id) or "")
    owner_active = True
    if meta.owner_user_id and users is not None and meta.owner_user_id in users:
        owner_active = bool(users[meta.owner_user_id].get("is_active", 1))

    if scope_filter.scope == "personal":
        if meta.scope != "personal":
            return False
        target_uid = scope_filter.member_id or actor.user_id
        return meta.owner_user_id == target_uid

    if scope_filter.scope == "department":
        if scope_filter.view_mode == "public":
            if meta.scope != "department":
                return False
            if scope_filter.department_id:
                return meta.department_id == scope_filter.department_id
            return True
        if scope_filter.view_mode == "member":
            if meta.scope != "personal" or meta.unowned:
                return False
            if scope_filter.member_id:
                return meta.owner_user_id == scope_filter.member_id
            if scope_filter.department_id:
                return owner_dept == scope_filter.department_id
            return False
        # view_mode == "all"
        if meta.scope == "department":
            return not scope_filter.department_id or meta.department_id == scope_filter.department_id
        if meta.scope == "personal" and not meta.unowned:
            return bool(scope_filter.department_id and owner_dept == scope_filter.department_id)
        return False

    # scope == "company"
    if scope_filter.unowned:
        return meta.unowned
    if scope_filter.inactive_only:
        return meta.scope == "personal" and bool(meta.owner_user_id) and not owner_active
    if scope_filter.unassigned_only:
        return meta.scope == "personal" and bool(meta.owner_user_id) and owner_active and not owner_dept
    if scope_filter.view_mode == "public":
        return meta.scope == "company"
    if scope_filter.view_mode == "member":
        if scope_filter.member_id:
            return meta.scope == "personal" and meta.owner_user_id == scope_filter.member_id
        if scope_filter.department_id:
            return meta.scope == "personal" and owner_dept == scope_filter.department_id
        return meta.scope == "personal"
    # view_mode == "all"
    return True


def build_enterprise_metadata(
    actor: ActorContext,
    meta: ScopeMeta,
    *,
    users: Mapping[str, Mapping[str, Any]],
    user_dept: Mapping[str, str],
    dept_names: Mapping[str, str],
    is_canvas: bool = False,
) -> dict[str, Any]:
    """构造返回给前端的标准企业空间与权限元信息字段。"""
    owner_rec = users.get(meta.owner_user_id, {}) if meta.owner_user_id else {}
    contrib_rec = users.get(meta.contributor_user_id, {}) if meta.contributor_user_id else {}
    effective_dept_id = meta.department_id
    if meta.scope == "personal" and meta.owner_user_id and not effective_dept_id:
        effective_dept_id = str(user_dept.get(meta.owner_user_id) or "")

    payload: dict[str, Any] = {
        "enterprise_scope": meta.scope,
        "enterprise_department_id": effective_dept_id,
        "enterprise_department_name": str(dept_names.get(effective_dept_id) or ""),
        "enterprise_owner_id": meta.owner_user_id,
        "enterprise_owner_username": str(owner_rec.get("username") or ""),
        "enterprise_owner_name": str(owner_rec.get("display_name") or owner_rec.get("username") or ""),
        "enterprise_owner_active": bool(owner_rec.get("is_active", 1)) if meta.owner_user_id else True,
        "enterprise_contributor_id": meta.contributor_user_id,
        "enterprise_contributor_name": str(contrib_rec.get("display_name") or contrib_rec.get("username") or ""),
        "enterprise_unowned": meta.unowned,
        "enterprise_source_id": meta.source_id,
        "can_edit": can_write(actor, meta, action="edit"),
        "can_delete": can_write(actor, meta, action="delete"),
        "can_manage_structure": can_write(actor, meta, action="manage_structure"),
        "can_append_archive": can_write(actor, meta, action="append_archive"),
        "can_archive_to": actor.writable_public_scopes(),
    }
    if is_canvas:
        profile = canvas_access_profile(actor, meta)
        payload["can_edit"] = profile["can_edit"]
        payload["can_custody_edit"] = profile["can_custody_edit"]
        payload["can_maintain_template"] = profile["can_maintain_template"]
        payload["default_read_only"] = profile["default_read_only"]
        payload["read_only_reason"] = profile["read_only_reason"]
        payload["can_save_copy"] = profile["can_save_copy"]
    return payload


# ── SQLite Scope 仓储读写（全部经由 edb.get_db） ──────────────────

def _row_to_meta(row: Mapping[str, Any] | None, *, fallback_owner: str = "", user_dept: Mapping[str, str] | None = None) -> ScopeMeta:
    if row is None:
        owner = str(fallback_owner or "")
        owner_dept = str((user_dept or {}).get(owner) or "") if owner else ""
        return ScopeMeta(
            scope="personal",
            department_id="",
            owner_user_id=owner,
            contributor_user_id=owner,
            owner_department_id=owner_dept,
        )
    scope = str(row["scope"] or "personal")
    owner = str(row["owner_user_id"] or "")
    dept_id = str(row["department_id"] or "")
    contrib = str(row["contributor_user_id"] or owner)
    source_id = ""
    if "source_canvas_id" in row.keys():
        source_id = str(row["source_canvas_id"] or "")
    elif "source_item_id" in row.keys():
        source_id = str(row["source_item_id"] or "")
    elif "source_character_id" in row.keys():
        source_id = str(row["source_character_id"] or "")
    owner_dept = str((user_dept or {}).get(owner) or "") if owner else ""
    return ScopeMeta(
        scope=scope,
        department_id=dept_id,
        owner_user_id=owner,
        contributor_user_id=contrib,
        owner_department_id=owner_dept,
        source_id=source_id,
    )


def get_project_scope(project_id: str, *, conn: sqlite3.Connection | None = None) -> ScopeMeta:
    pid = str(project_id or "").strip()
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        _, user_dept, _ = load_directory_maps(db_conn)
        if is_workspace_scope_schema_ready(db_conn):
            row = db_conn.execute(
                "SELECT * FROM workspace_project_scopes WHERE project_id = ?",
                (pid,),
            ).fetchone()
            if row is not None:
                return _row_to_meta(row, user_dept=user_dept)
        owner_row = db_conn.execute(
            "SELECT user_id FROM user_project_map WHERE project_id = ?",
            (pid,),
        ).fetchone()
        fallback = str(owner_row["user_id"] or "") if owner_row else ""
        return _row_to_meta(None, fallback_owner=fallback, user_dept=user_dept)
    finally:
        if own_conn:
            db_conn.close()


def set_project_scope(
    project_id: str,
    *,
    scope: str = "personal",
    department_id: str = "",
    owner_user_id: str = "",
    contributor_user_id: str = "",
    conn: sqlite3.Connection | None = None,
) -> None:
    pid = str(project_id or "").strip()
    if not pid:
        return
    now = int(time.time())
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if scope == "personal" and owner_user_id:
            db_conn.execute(
                """
                INSERT INTO user_project_map (user_id, project_id, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET user_id = excluded.user_id
                """,
                (owner_user_id, pid, now),
            )
        elif scope in {"department", "company"}:
            db_conn.execute("DELETE FROM user_project_map WHERE project_id = ?", (pid,))
        if is_workspace_scope_schema_ready(db_conn):
            db_conn.execute(
                """
                INSERT INTO workspace_project_scopes
                    (project_id, scope, department_id, owner_user_id, contributor_user_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    scope = excluded.scope,
                    department_id = excluded.department_id,
                    owner_user_id = excluded.owner_user_id,
                    contributor_user_id = COALESCE(NULLIF(excluded.contributor_user_id, ''), workspace_project_scopes.contributor_user_id),
                    updated_at = excluded.updated_at
                """,
                (pid, scope, department_id if scope == "department" else "", owner_user_id if scope == "personal" else "", contributor_user_id or owner_user_id, now, now),
            )
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


def delete_project_scope(project_id: str, *, conn: sqlite3.Connection | None = None) -> None:
    pid = str(project_id or "").strip()
    if not pid:
        return
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        db_conn.execute("DELETE FROM user_project_map WHERE project_id = ?", (pid,))
        if is_workspace_scope_schema_ready(db_conn):
            db_conn.execute("DELETE FROM workspace_project_scopes WHERE project_id = ?", (pid,))
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


def list_project_scopes(
    *,
    conn: sqlite3.Connection | None = None,
    user_dept: Mapping[str, str] | None = None,
) -> dict[str, ScopeMeta]:
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if user_dept is None:
            _, user_dept, _ = load_directory_maps(db_conn)
        result: dict[str, ScopeMeta] = {}
        for row in db_conn.execute("SELECT project_id, user_id FROM user_project_map"):
            pid = str(row["project_id"] or "")
            if pid:
                result[pid] = _row_to_meta(None, fallback_owner=str(row["user_id"] or ""), user_dept=user_dept)
        if is_workspace_scope_schema_ready(db_conn):
            for row in db_conn.execute("SELECT * FROM workspace_project_scopes"):
                pid = str(row["project_id"] or "")
                if pid:
                    result[pid] = _row_to_meta(row, user_dept=user_dept)
        return result
    finally:
        if own_conn:
            db_conn.close()


def get_canvas_scope(canvas_id: str, *, conn: sqlite3.Connection | None = None) -> ScopeMeta:
    cid = str(canvas_id or "").strip()
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        _, user_dept, _ = load_directory_maps(db_conn)
        if is_workspace_scope_schema_ready(db_conn):
            row = db_conn.execute(
                "SELECT * FROM workspace_canvas_scopes WHERE canvas_id = ?",
                (cid,),
            ).fetchone()
            if row is not None:
                return _row_to_meta(row, user_dept=user_dept)
        owner_row = db_conn.execute(
            "SELECT user_id FROM user_canvas_map WHERE canvas_id = ?",
            (cid,),
        ).fetchone()
        fallback = str(owner_row["user_id"] or "") if owner_row else ""
        return _row_to_meta(None, fallback_owner=fallback, user_dept=user_dept)
    finally:
        if own_conn:
            db_conn.close()


def set_canvas_scope(
    canvas_id: str,
    *,
    scope: str = "personal",
    department_id: str = "",
    owner_user_id: str = "",
    contributor_user_id: str = "",
    source_canvas_id: str = "",
    conn: sqlite3.Connection | None = None,
) -> None:
    cid = str(canvas_id or "").strip()
    if not cid:
        return
    now = int(time.time())
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if scope == "personal" and owner_user_id:
            db_conn.execute(
                """
                INSERT INTO user_canvas_map (user_id, canvas_id, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(canvas_id) DO UPDATE SET user_id = excluded.user_id
                """,
                (owner_user_id, cid, now),
            )
        elif scope in {"department", "company"}:
            db_conn.execute("DELETE FROM user_canvas_map WHERE canvas_id = ?", (cid,))
        if is_workspace_scope_schema_ready(db_conn):
            db_conn.execute(
                """
                INSERT INTO workspace_canvas_scopes
                    (canvas_id, scope, department_id, owner_user_id, contributor_user_id, source_canvas_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(canvas_id) DO UPDATE SET
                    scope = excluded.scope,
                    department_id = excluded.department_id,
                    owner_user_id = excluded.owner_user_id,
                    contributor_user_id = COALESCE(NULLIF(excluded.contributor_user_id, ''), workspace_canvas_scopes.contributor_user_id),
                    source_canvas_id = COALESCE(NULLIF(excluded.source_canvas_id, ''), workspace_canvas_scopes.source_canvas_id),
                    updated_at = excluded.updated_at
                """,
                (
                    cid,
                    scope,
                    department_id if scope == "department" else "",
                    owner_user_id if scope == "personal" else "",
                    contributor_user_id or owner_user_id,
                    source_canvas_id,
                    now,
                    now,
                ),
            )
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


def delete_canvas_scope(canvas_id: str, *, conn: sqlite3.Connection | None = None) -> None:
    cid = str(canvas_id or "").strip()
    if not cid:
        return
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        db_conn.execute("DELETE FROM user_canvas_map WHERE canvas_id = ?", (cid,))
        if is_workspace_scope_schema_ready(db_conn):
            db_conn.execute("DELETE FROM workspace_canvas_scopes WHERE canvas_id = ?", (cid,))
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


def list_canvas_scopes(
    *,
    conn: sqlite3.Connection | None = None,
    user_dept: Mapping[str, str] | None = None,
) -> dict[str, ScopeMeta]:
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if user_dept is None:
            _, user_dept, _ = load_directory_maps(db_conn)
        result: dict[str, ScopeMeta] = {}
        for row in db_conn.execute("SELECT canvas_id, user_id FROM user_canvas_map"):
            cid = str(row["canvas_id"] or "")
            if cid:
                result[cid] = _row_to_meta(None, fallback_owner=str(row["user_id"] or ""), user_dept=user_dept)
        if is_workspace_scope_schema_ready(db_conn):
            for row in db_conn.execute("SELECT * FROM workspace_canvas_scopes"):
                cid = str(row["canvas_id"] or "")
                if cid:
                    result[cid] = _row_to_meta(row, user_dept=user_dept)
        return result
    finally:
        if own_conn:
            db_conn.close()


def get_asset_scope(object_type: str, object_id: str, *, conn: sqlite3.Connection | None = None) -> ScopeMeta:
    otype = str(object_type or "").strip()
    oid = str(object_id or "").strip()
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        _, user_dept, _ = load_directory_maps(db_conn)
        if is_workspace_scope_schema_ready(db_conn):
            row = db_conn.execute(
                "SELECT * FROM workspace_asset_scopes WHERE object_type = ? AND object_id = ?",
                (otype, oid),
            ).fetchone()
            if row is not None:
                return _row_to_meta(row, user_dept=user_dept)
        owner_row = db_conn.execute(
            "SELECT user_id FROM user_asset_object_map WHERE object_type = ? AND object_id = ?",
            (otype, oid),
        ).fetchone()
        fallback = str(owner_row["user_id"] or "") if owner_row else ""
        return _row_to_meta(None, fallback_owner=fallback, user_dept=user_dept)
    finally:
        if own_conn:
            db_conn.close()


def set_asset_scope(
    object_type: str,
    object_id: str,
    *,
    scope: str = "personal",
    department_id: str = "",
    owner_user_id: str = "",
    contributor_user_id: str = "",
    parent_library_id: str = "",
    parent_category_id: str = "",
    source_item_id: str = "",
    resource_url: str = "",
    source: str = "workspace_scope",
    conn: sqlite3.Connection | None = None,
) -> None:
    otype = str(object_type or "").strip()
    oid = str(object_id or "").strip()
    if otype not in {"library", "category", "item"} or not oid:
        return
    now = int(time.time())
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if scope == "personal" and owner_user_id:
            db_conn.execute(
                """
                INSERT INTO user_asset_object_map
                    (object_type, object_id, user_id, parent_library_id, parent_category_id, resource_url, source, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(object_type, object_id) DO UPDATE SET
                    user_id = excluded.user_id,
                    parent_library_id = COALESCE(NULLIF(excluded.parent_library_id, ''), user_asset_object_map.parent_library_id),
                    parent_category_id = COALESCE(NULLIF(excluded.parent_category_id, ''), user_asset_object_map.parent_category_id),
                    resource_url = COALESCE(NULLIF(excluded.resource_url, ''), user_asset_object_map.resource_url),
                    updated_at = excluded.updated_at
                """,
                (otype, oid, owner_user_id, parent_library_id or None, parent_category_id or None, resource_url or None, source, now, now),
            )
        elif scope in {"department", "company"}:
            db_conn.execute(
                "DELETE FROM user_asset_object_map WHERE object_type = ? AND object_id = ?",
                (otype, oid),
            )
        if is_workspace_scope_schema_ready(db_conn):
            db_conn.execute(
                """
                INSERT INTO workspace_asset_scopes
                    (object_type, object_id, scope, department_id, owner_user_id, contributor_user_id,
                     parent_library_id, parent_category_id, source_item_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(object_type, object_id) DO UPDATE SET
                    scope = excluded.scope,
                    department_id = excluded.department_id,
                    owner_user_id = excluded.owner_user_id,
                    contributor_user_id = COALESCE(NULLIF(excluded.contributor_user_id, ''), workspace_asset_scopes.contributor_user_id),
                    parent_library_id = COALESCE(NULLIF(excluded.parent_library_id, ''), workspace_asset_scopes.parent_library_id),
                    parent_category_id = COALESCE(NULLIF(excluded.parent_category_id, ''), workspace_asset_scopes.parent_category_id),
                    source_item_id = COALESCE(NULLIF(excluded.source_item_id, ''), workspace_asset_scopes.source_item_id),
                    updated_at = excluded.updated_at
                """,
                (
                    otype,
                    oid,
                    scope,
                    department_id if scope == "department" else "",
                    owner_user_id if scope == "personal" else "",
                    contributor_user_id or owner_user_id,
                    parent_library_id,
                    parent_category_id,
                    source_item_id,
                    now,
                    now,
                ),
            )
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


def delete_asset_scope(object_type: str, object_id: str, *, conn: sqlite3.Connection | None = None) -> None:
    otype = str(object_type or "").strip()
    oid = str(object_id or "").strip()
    if not otype or not oid:
        return
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        db_conn.execute("DELETE FROM user_asset_object_map WHERE object_type = ? AND object_id = ?", (otype, oid))
        if is_workspace_scope_schema_ready(db_conn):
            db_conn.execute("DELETE FROM workspace_asset_scopes WHERE object_type = ? AND object_id = ?", (otype, oid))
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


def list_asset_scopes(
    *,
    conn: sqlite3.Connection | None = None,
    user_dept: Mapping[str, str] | None = None,
) -> dict[tuple[str, str], ScopeMeta]:
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if user_dept is None:
            _, user_dept, _ = load_directory_maps(db_conn)
        result: dict[tuple[str, str], ScopeMeta] = {}
        for row in db_conn.execute("SELECT object_type, object_id, user_id FROM user_asset_object_map"):
            key = (str(row["object_type"] or ""), str(row["object_id"] or ""))
            if key[0] and key[1]:
                result[key] = _row_to_meta(None, fallback_owner=str(row["user_id"] or ""), user_dept=user_dept)
        if is_workspace_scope_schema_ready(db_conn):
            for row in db_conn.execute("SELECT * FROM workspace_asset_scopes"):
                key = (str(row["object_type"] or ""), str(row["object_id"] or ""))
                if key[0] and key[1]:
                    result[key] = _row_to_meta(row, user_dept=user_dept)
        return result
    finally:
        if own_conn:
            db_conn.close()


# ── 提示词库空间仓储 ────────────────────────────────────────────

def get_prompt_scope(object_type: str, object_id: str, *, conn: sqlite3.Connection | None = None) -> ScopeMeta | None:
    otype = str(object_type or "").strip()
    oid = str(object_id or "").strip()
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return None
        _, user_dept, _ = load_directory_maps(db_conn)
        row = db_conn.execute(
            "SELECT * FROM workspace_prompt_scopes WHERE object_type = ? AND object_id = ?",
            (otype, oid),
        ).fetchone()
        return _row_to_meta(row, user_dept=user_dept) if row is not None else None
    finally:
        if own_conn:
            db_conn.close()


def set_prompt_scope(
    object_type: str,
    object_id: str,
    *,
    scope: str = "personal",
    department_id: str = "",
    owner_user_id: str = "",
    contributor_user_id: str = "",
    parent_library_id: str = "",
    parent_category_id: str = "",
    conn: sqlite3.Connection | None = None,
) -> None:
    otype = str(object_type or "").strip()
    oid = str(object_id or "").strip()
    if otype not in {"library", "category", "item"} or not oid:
        return
    now = int(time.time())
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return
        db_conn.execute(
            """
            INSERT INTO workspace_prompt_scopes
                (object_type, object_id, scope, department_id, owner_user_id, contributor_user_id,
                 parent_library_id, parent_category_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(object_type, object_id) DO UPDATE SET
                scope = excluded.scope,
                department_id = excluded.department_id,
                owner_user_id = excluded.owner_user_id,
                contributor_user_id = COALESCE(NULLIF(excluded.contributor_user_id, ''), workspace_prompt_scopes.contributor_user_id),
                parent_library_id = COALESCE(NULLIF(excluded.parent_library_id, ''), workspace_prompt_scopes.parent_library_id),
                parent_category_id = COALESCE(NULLIF(excluded.parent_category_id, ''), workspace_prompt_scopes.parent_category_id),
                updated_at = excluded.updated_at
            """,
            (
                otype,
                oid,
                scope,
                department_id if scope == "department" else "",
                owner_user_id if scope == "personal" else "",
                contributor_user_id or owner_user_id,
                parent_library_id,
                parent_category_id,
                now,
                now,
            ),
        )
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


def delete_prompt_scope(object_type: str, object_id: str, *, conn: sqlite3.Connection | None = None) -> None:
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return
        db_conn.execute(
            "DELETE FROM workspace_prompt_scopes WHERE object_type = ? AND object_id = ?",
            (str(object_type or "").strip(), str(object_id or "").strip()),
        )
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


def list_prompt_scopes(
    *,
    conn: sqlite3.Connection | None = None,
    user_dept: Mapping[str, str] | None = None,
) -> dict[tuple[str, str], ScopeMeta]:
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return {}
        if user_dept is None:
            _, user_dept, _ = load_directory_maps(db_conn)
        result: dict[tuple[str, str], ScopeMeta] = {}
        for row in db_conn.execute("SELECT * FROM workspace_prompt_scopes"):
            key = (str(row["object_type"] or ""), str(row["object_id"] or ""))
            if key[0] and key[1]:
                result[key] = _row_to_meta(row, user_dept=user_dept)
        return result
    finally:
        if own_conn:
            db_conn.close()


def ensure_legacy_prompts_scoped(prompt_root: Mapping[str, Any] | None, *, conn: sqlite3.Connection | None = None) -> None:
    """将 11.3 存量无归属提示词库（含内置 system 与历史自定义词库）平滑登记为 company 公共只读。"""
    if not isinstance(prompt_root, Mapping):
        return
    libraries = prompt_root.get("libraries")
    if not isinstance(libraries, list):
        return
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return
        now = int(time.time())
        for lib in libraries:
            if not isinstance(lib, Mapping):
                continue
            lib_id = str(lib.get("id") or "").strip()
            if not lib_id:
                continue
            db_conn.execute(
                """
                INSERT OR IGNORE INTO workspace_prompt_scopes
                    (object_type, object_id, scope, department_id, owner_user_id, contributor_user_id,
                     parent_library_id, parent_category_id, created_at, updated_at)
                VALUES ('library', ?, 'company', '', '', '', '', '', ?, ?)
                """,
                (lib_id, now, now),
            )
            lib_row = db_conn.execute(
                "SELECT scope, department_id, owner_user_id, contributor_user_id FROM workspace_prompt_scopes WHERE object_type='library' AND object_id=?",
                (lib_id,),
            ).fetchone()
            lib_scope = str(lib_row["scope"]) if lib_row else "company"
            lib_dept = str(lib_row["department_id"]) if lib_row else ""
            lib_owner = str(lib_row["owner_user_id"]) if lib_row else ""
            lib_contrib = str(lib_row["contributor_user_id"]) if lib_row else ""
            for cat in lib.get("categories") or []:
                if not isinstance(cat, Mapping):
                    continue
                cat_id = str(cat.get("id") or "").strip()
                if not cat_id:
                    continue
                db_conn.execute(
                    """
                    INSERT OR IGNORE INTO workspace_prompt_scopes
                        (object_type, object_id, scope, department_id, owner_user_id, contributor_user_id,
                         parent_library_id, parent_category_id, created_at, updated_at)
                    VALUES ('category', ?, ?, ?, ?, ?, ?, '', ?, ?)
                    """,
                    (cat_id, lib_scope, lib_dept, lib_owner, lib_contrib, lib_id, now, now),
                )
                for item in cat.get("items") or []:
                    if not isinstance(item, Mapping):
                        continue
                    item_id = str(item.get("id") or "").strip()
                    if not item_id:
                        continue
                    db_conn.execute(
                        """
                        INSERT OR IGNORE INTO workspace_prompt_scopes
                            (object_type, object_id, scope, department_id, owner_user_id, contributor_user_id,
                             parent_library_id, parent_category_id, created_at, updated_at)
                        VALUES ('item', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (item_id, lib_scope, lib_dept, lib_owner, lib_contrib, lib_id, cat_id, now, now),
                    )
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


# ── 本地素材目录空间仓储 ────────────────────────────────────────

def normalize_local_folder_path(folder_path: str) -> str:
    text = str(folder_path or "").replace("\\", "/").strip().strip("/")
    parts = [part for part in text.split("/") if part and part not in {".", ".."}]
    return "/".join(parts)


def infer_local_path_scope(
    folder_or_rel_path: str,
    *,
    conn: sqlite3.Connection | None = None,
    user_dept: Mapping[str, str] | None = None,
) -> ScopeMeta:
    """结合显式目录归属表与三层物理前缀推断本地素材目录/文件的空间归属。"""
    rel = normalize_local_folder_path(folder_or_rel_path)
    if rel.startswith("assets/uploads/"):
        rel = rel[len("assets/uploads/"):]
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if user_dept is None:
            _, user_dept, _ = load_directory_maps(db_conn)
        if is_workspace_scope_schema_ready(db_conn) and rel:
            # 自下而上匹配精确路径或最近父目录归属
            parts = rel.split("/")
            for idx in range(len(parts), 0, -1):
                candidate = "/".join(parts[:idx])
                row = db_conn.execute(
                    "SELECT * FROM workspace_local_folder_scopes WHERE folder_path = ?",
                    (candidate,),
                ).fetchone()
                if row is not None:
                    return _row_to_meta(row, user_dept=user_dept)
        parts = rel.split("/") if rel else []
        if len(parts) >= 1 and parts[0] == "company":
            return ScopeMeta(scope="company")
        if len(parts) >= 2 and parts[0] == "departments":
            return ScopeMeta(scope="department", department_id=parts[1])
        if len(parts) >= 2 and parts[0] == "users":
            uid = parts[1]
            return ScopeMeta(
                scope="personal",
                owner_user_id=uid,
                contributor_user_id=uid,
                owner_department_id=str(user_dept.get(uid) or ""),
            )
        return ScopeMeta(scope="personal")
    finally:
        if own_conn:
            db_conn.close()


def set_local_folder_scope(
    folder_path: str,
    *,
    scope: str = "personal",
    department_id: str = "",
    owner_user_id: str = "",
    contributor_user_id: str = "",
    conn: sqlite3.Connection | None = None,
) -> None:
    rel = normalize_local_folder_path(folder_path)
    if not rel:
        return
    now = int(time.time())
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return
        db_conn.execute(
            """
            INSERT INTO workspace_local_folder_scopes
                (folder_path, scope, department_id, owner_user_id, contributor_user_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(folder_path) DO UPDATE SET
                scope = excluded.scope,
                department_id = excluded.department_id,
                owner_user_id = excluded.owner_user_id,
                contributor_user_id = COALESCE(NULLIF(excluded.contributor_user_id, ''), workspace_local_folder_scopes.contributor_user_id),
                updated_at = excluded.updated_at
            """,
            (
                rel,
                scope,
                department_id if scope == "department" else "",
                owner_user_id if scope == "personal" else "",
                contributor_user_id or owner_user_id,
                now,
                now,
            ),
        )
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


def rename_local_folder_scope(old_path: str, new_path: str, *, conn: sqlite3.Connection | None = None) -> None:
    old_rel = normalize_local_folder_path(old_path)
    new_rel = normalize_local_folder_path(new_path)
    if not old_rel or not new_rel or old_rel == new_rel:
        return
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return
        rows = db_conn.execute(
            "SELECT * FROM workspace_local_folder_scopes WHERE folder_path = ? OR folder_path LIKE ?",
            (old_rel, f"{old_rel}/%"),
        ).fetchall()
        now = int(time.time())
        for row in rows:
            current = str(row["folder_path"])
            updated = new_rel + current[len(old_rel):]
            db_conn.execute("DELETE FROM workspace_local_folder_scopes WHERE folder_path = ?", (current,))
            db_conn.execute(
                """
                INSERT OR REPLACE INTO workspace_local_folder_scopes
                    (folder_path, scope, department_id, owner_user_id, contributor_user_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    updated,
                    row["scope"],
                    row["department_id"],
                    row["owner_user_id"],
                    row["contributor_user_id"],
                    row["created_at"],
                    now,
                ),
            )
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


def scope_upload_prefix(actor: ActorContext, scope: str, department_id: str = "") -> str:
    """计算指定空间在 assets/uploads/ 下的标准物理目录前缀。"""
    if scope == "company":
        return "company"
    if scope == "department":
        dept = str(department_id or actor.department_id or "").strip()
        return f"departments/{dept}" if dept else ""
    return f"users/{actor.user_id}"


# ── 角色资产空间仓储 ────────────────────────────────────────────

def get_character_scope(character_id: str, *, conn: sqlite3.Connection | None = None) -> ScopeMeta | None:
    cid = str(character_id or "").strip()
    if not cid:
        return None
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return None
        _, user_dept, _ = load_directory_maps(db_conn)
        row = db_conn.execute(
            "SELECT * FROM workspace_character_scopes WHERE character_id = ?",
            (cid,),
        ).fetchone()
        return _row_to_meta(row, user_dept=user_dept) if row is not None else None
    finally:
        if own_conn:
            db_conn.close()


def set_character_scope(
    character_id: str,
    *,
    scope: str = "personal",
    department_id: str = "",
    owner_user_id: str = "",
    contributor_user_id: str = "",
    storage_path: str = "",
    source_character_id: str = "",
    conn: sqlite3.Connection | None = None,
) -> None:
    cid = str(character_id or "").strip()
    if not cid:
        return
    now = int(time.time())
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return
        db_conn.execute(
            """
            INSERT INTO workspace_character_scopes
                (character_id, scope, department_id, owner_user_id, contributor_user_id, storage_path, source_character_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(character_id) DO UPDATE SET
                scope = excluded.scope,
                department_id = excluded.department_id,
                owner_user_id = excluded.owner_user_id,
                contributor_user_id = COALESCE(NULLIF(excluded.contributor_user_id, ''), workspace_character_scopes.contributor_user_id),
                storage_path = COALESCE(NULLIF(excluded.storage_path, ''), workspace_character_scopes.storage_path),
                source_character_id = COALESCE(NULLIF(excluded.source_character_id, ''), workspace_character_scopes.source_character_id),
                updated_at = excluded.updated_at
            """,
            (
                cid,
                scope,
                department_id if scope == "department" else "",
                owner_user_id if scope == "personal" else "",
                contributor_user_id or owner_user_id,
                storage_path,
                source_character_id,
                now,
                now,
            ),
        )
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


# ── 跨空间只读媒体引用授权与防裂图保护 ──────────────────────────

def _normalize_grant_url(raw_url: str) -> str:
    text = str(raw_url or "").strip()
    if not text:
        return ""
    return text.split("?", 1)[0].split("#", 1)[0].strip()


def _normalize_grant_urls(resource_urls: Iterable[str] | str | None) -> set[str]:
    if not resource_urls:
        return set()
    items = [resource_urls] if isinstance(resource_urls, str) else list(resource_urls)
    result: set[str] = set()
    for item in items:
        norm = _normalize_grant_url(item)
        if norm:
            result.add(norm)
    return result


def _grant_scope_key(scope: str, *, department_id: str = "", owner_user_id: str = "") -> str | None:
    """将三层空间授权映射为 resource_scope_grants.department_id 分区键。

    - company: 固定 ''
    - department: 目标部门 ID（不能为空，避免写入通配授权）
    - personal: 受益个人用户 ID（不能为空，独立于原媒体所有者）
    """
    if scope == "company":
        return ""
    if scope == "department":
        key = str(department_id or "").strip()
        return key or None
    if scope == "personal":
        key = str(owner_user_id or department_id or "").strip()
        return key or None
    return None


def grant_resource_scope(
    resource_urls: Iterable[str] | str,
    scope: str,
    *,
    department_id: str = "",
    owner_user_id: str = "",
    granted_by: str = "",
    conn: sqlite3.Connection | None = None,
) -> int:
    """为跨空间共享画布/素材/角色或个人独立副本引用的本地媒体登记只读访问授权并递增引用计数。"""
    if scope not in VALID_SCOPES:
        return 0
    scope_key = _grant_scope_key(scope, department_id=department_id, owner_user_id=owner_user_id)
    if scope_key is None:
        return 0
    normalized = _normalize_grant_urls(resource_urls)
    if not normalized:
        return 0
    now = int(time.time())
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return 0
        count = 0
        for url in sorted(normalized):
            db_conn.execute(
                """
                INSERT INTO resource_scope_grants
                    (resource_url, scope, department_id, granted_by, ref_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(resource_url, scope, department_id) DO UPDATE SET
                    ref_count = resource_scope_grants.ref_count + 1,
                    granted_by = COALESCE(NULLIF(excluded.granted_by, ''), resource_scope_grants.granted_by),
                    updated_at = excluded.updated_at
                """,
                (url, scope, scope_key, str(granted_by or ""), now, now),
            )
            count += 1
        if own_conn:
            db_conn.commit()
        return count
    finally:
        if own_conn:
            db_conn.close()


def release_resource_scope(
    resource_urls: Iterable[str] | str,
    scope: str,
    *,
    department_id: str = "",
    owner_user_id: str = "",
    conn: sqlite3.Connection | None = None,
) -> None:
    """删除或撤下对象时安全递减对应空间/个人副本的媒体引用计数（不删除物理文件）。"""
    if scope not in VALID_SCOPES:
        return
    scope_key = _grant_scope_key(scope, department_id=department_id, owner_user_id=owner_user_id)
    if scope_key is None:
        return
    normalized = _normalize_grant_urls(resource_urls)
    if not normalized:
        return
    now = int(time.time())
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return
        for url in sorted(normalized):
            db_conn.execute(
                """
                UPDATE resource_scope_grants
                SET ref_count = CASE WHEN ref_count > 0 THEN ref_count - 1 ELSE 0 END,
                    updated_at = ?
                WHERE resource_url = ? AND scope = ? AND department_id = ?
                """,
                (now, url, scope, scope_key),
            )
        if own_conn:
            db_conn.commit()
    finally:
        if own_conn:
            db_conn.close()


def sync_resource_scope_diff(
    old_urls: Iterable[str] | str | None,
    new_urls: Iterable[str] | str | None,
    scope: str,
    *,
    department_id: str = "",
    owner_user_id: str = "",
    granted_by: str = "",
    conn: sqlite3.Connection | None = None,
) -> tuple[int, int]:
    """按对象实际媒体引用集合做幂等差量授权同步（新增 +1、移除 -1、未变 0 写入）。"""
    if scope not in VALID_SCOPES:
        return (0, 0)
    scope_key = _grant_scope_key(scope, department_id=department_id, owner_user_id=owner_user_id)
    if scope_key is None:
        return (0, 0)
    old_set = _normalize_grant_urls(old_urls)
    new_set = _normalize_grant_urls(new_urls)
    added = sorted(new_set - old_set)
    removed = sorted(old_set - new_set)
    if not added and not removed:
        return (0, 0)
    now = int(time.time())
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return (0, 0)
        for url in added:
            db_conn.execute(
                """
                INSERT INTO resource_scope_grants
                    (resource_url, scope, department_id, granted_by, ref_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(resource_url, scope, department_id) DO UPDATE SET
                    ref_count = resource_scope_grants.ref_count + 1,
                    granted_by = COALESCE(NULLIF(excluded.granted_by, ''), resource_scope_grants.granted_by),
                    updated_at = excluded.updated_at
                """,
                (url, scope, scope_key, str(granted_by or ""), now, now),
            )
        for url in removed:
            db_conn.execute(
                """
                UPDATE resource_scope_grants
                SET ref_count = CASE WHEN ref_count > 0 THEN ref_count - 1 ELSE 0 END,
                    updated_at = ?
                WHERE resource_url = ? AND scope = ? AND department_id = ?
                """,
                (now, url, scope, scope_key),
            )
        if own_conn:
            db_conn.commit()
        return (len(added), len(removed))
    finally:
        if own_conn:
            db_conn.close()


def transfer_personal_resource_grants(
    from_user_id: str,
    to_user_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> int:
    """离职/停用成员资产交接时，将其个人副本媒体持久授权转移给接任成员。"""
    src_uid = str(from_user_id or "").strip()
    dst_uid = str(to_user_id or "").strip()
    if not src_uid or not dst_uid or src_uid == dst_uid:
        return 0
    now = int(time.time())
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return 0
        rows = db_conn.execute(
            """
            SELECT resource_url, ref_count, granted_by
            FROM resource_scope_grants
            WHERE scope = 'personal' AND department_id = ? AND ref_count > 0
            """,
            (src_uid,),
        ).fetchall()
        moved = 0
        for row in rows:
            url = str(row["resource_url"] or "")
            rc = int(row["ref_count"] or 0)
            if not url or rc <= 0:
                continue
            db_conn.execute(
                """
                INSERT INTO resource_scope_grants
                    (resource_url, scope, department_id, granted_by, ref_count, created_at, updated_at)
                VALUES (?, 'personal', ?, ?, ?, ?, ?)
                ON CONFLICT(resource_url, scope, department_id) DO UPDATE SET
                    ref_count = resource_scope_grants.ref_count + excluded.ref_count,
                    updated_at = excluded.updated_at
                """,
                (url, dst_uid, str(row["granted_by"] or dst_uid), rc, now, now),
            )
            db_conn.execute(
                """
                UPDATE resource_scope_grants
                SET ref_count = 0, updated_at = ?
                WHERE resource_url = ? AND scope = 'personal' AND department_id = ?
                """,
                (now, url, src_uid),
            )
            moved += 1
        if own_conn:
            db_conn.commit()
        return moved
    finally:
        if own_conn:
            db_conn.close()


def resource_public_ref_count(resource_url: str, *, conn: sqlite3.Connection | None = None) -> int:
    """查询指定媒体 URL 在部门/公司公共空间中的有效引用总数（>0 时禁止删除底层物理文件）。"""
    url = _normalize_grant_url(resource_url)
    if not url:
        return 0
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return 0
        row = db_conn.execute(
            """
            SELECT COALESCE(SUM(ref_count), 0) AS total
            FROM resource_scope_grants
            WHERE resource_url = ? AND scope IN ('department', 'company') AND ref_count > 0
            """,
            (url,),
        ).fetchone()
        return int(row["total"] or 0) if row else 0
    finally:
        if own_conn:
            db_conn.close()


def has_explicit_resource_grant(
    actor: ActorContext,
    resource_url: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """仅核验 resource_scope_grants 中对操作者生效的显式公共授权或个人副本授权（不含原所有权回落）。"""
    url = _normalize_grant_url(resource_url)
    if not url or not actor.user_id or not actor.is_active:
        return False
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        if not is_workspace_scope_schema_ready(db_conn):
            return False
        row = db_conn.execute(
            """
            SELECT 1 FROM resource_scope_grants
            WHERE resource_url = ? AND ref_count > 0
              AND (
                    scope = 'company'
                 OR (scope = 'department' AND department_id = ?)
                 OR (scope = 'personal' AND department_id = ?)
              )
            LIMIT 1
            """,
            (url, actor.department_id or "__none__", actor.user_id),
        ).fetchone()
        return row is not None
    finally:
        if own_conn:
            db_conn.close()


def can_access_resource_via_scope(
    actor: ActorContext,
    resource_url: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """判定操作者是否可通过公共空间授权、个人副本独立授权、本地目录归属或部门管理员成员巡检读取指定媒体 URL。"""
    url = _normalize_grant_url(resource_url)
    if not url or not actor.user_id or not actor.is_active:
        return False
    if actor.is_system_admin:
        return True
    own_conn = conn is None
    db_conn = edb.get_db() if own_conn else conn
    try:
        v5_ready = is_workspace_scope_schema_ready(db_conn)
        if v5_ready:
            # 1. 公共空间显式引用授权 或 个人副本独立持久授权（不篡改原媒体所有者、不放开全员）
            row = db_conn.execute(
                """
                SELECT 1 FROM resource_scope_grants
                WHERE resource_url = ? AND ref_count > 0
                  AND (
                        scope = 'company'
                     OR (scope = 'department' AND department_id = ?)
                     OR (scope = 'personal' AND department_id = ?)
                  )
                LIMIT 1
                """,
                (url, actor.department_id or "__none__", actor.user_id),
            ).fetchone()
            if row is not None:
                return True
        # 2. 本地素材公共目录前缀或目录归属
        if url.startswith("/assets/uploads/"):
            rel = url[len("/assets/uploads/"):]
            folder_meta = infer_local_path_scope(rel, conn=db_conn)
            if folder_meta.scope in {"company", "department"} and can_read(actor, folder_meta):
                return True
        # 3. 部门管理员只读查看本部门成员个人资源（含成员合法创建的个人副本）
        if actor.is_dept_manager and actor.department_id:
            owner_row = db_conn.execute(
                "SELECT user_id FROM user_resource_map WHERE resource_url = ?",
                (url,),
            ).fetchone()
            if owner_row and owner_row["user_id"]:
                owner_dept = get_user_department_id(str(owner_row["user_id"]), conn=db_conn)
                if owner_dept and owner_dept == actor.department_id:
                    return True
            if v5_ready:
                holder_rows = db_conn.execute(
                    """
                    SELECT department_id AS owner_user_id
                    FROM resource_scope_grants
                    WHERE resource_url = ? AND scope = 'personal' AND ref_count > 0 AND department_id != ''
                    """,
                    (url,),
                ).fetchall()
                for hrow in holder_rows:
                    holder_dept = get_user_department_id(str(hrow["owner_user_id"] or ""), conn=db_conn)
                    if holder_dept and holder_dept == actor.department_id:
                        return True
        return False
    finally:
        if own_conn:
            db_conn.close()


def audit_workspace_action(
    actor: ActorContext,
    action: str,
    detail: Mapping[str, Any],
) -> None:
    """将公共空间维护、归档沉淀、代管编辑与归属交接写入统一操作审计日志。"""
    try:
        payload = dict(detail)
        payload.setdefault("actor_role", actor.role)
        payload.setdefault("actor_department_id", actor.department_id)
        payload.setdefault("actor_is_dept_manager", actor.is_dept_manager)
        edb.log_action(actor.user_id, action, json.dumps(payload, ensure_ascii=False))
    except Exception:
        pass
