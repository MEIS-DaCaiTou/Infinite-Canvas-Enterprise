"""Character profiles reuse authorized media references; no generation or credentials."""
from pathlib import PurePosixPath
import time
import uuid
import re

from enterprise import db as edb
from enterprise.character_repository import CharacterError
from enterprise.character_design import ASSET_KINDS, design_profile, voice_profile
from enterprise.policies import workspace_scope as ws_scope

GENDERS = ('unspecified', 'female', 'male', 'neutral', 'other')
AGES = ('unspecified', 'child', 'teen', 'young', 'adult', 'middle', 'senior')
REGIONS = ('unspecified', 'east_asia', 'south_asia', 'europe', 'africa', 'americas', 'middle_east', 'other')
FIELDS = {'name', 'description', 'gender', 'age_group', 'region', 'images', 'cover_url', 'expected_revision', 'archived', 'create_request_id', 'design', 'assets', 'voice', 'scope', 'department_id'}
PREFIXES = ('/assets/input/', '/assets/output/', '/assets/library/', '/assets/uploads/', '/output/', '/static/characters/')


class Characters:
    def __init__(self, repository, normalize_resource, can_access):
        self.repository, self.normalize, self.can_access = repository, normalize_resource, can_access

    def catalog(self, principal):
        rows = []
        for entry in self.repository.catalog():
            if not isinstance(entry, dict) or not isinstance(entry.get('id'), str):
                raise CharacterError(503, '官方角色库记录无效')
            profile = self._profile(principal, {key:entry[key] for key in FIELDS if key in entry})
            if any(not ref.startswith('/static/characters/') for ref in [*profile['images'],profile['cover_url'],*profile.get('assets',{}).values(),*(filter(None,[(profile.get('design') or {}).get('preview_source'),(profile.get('voice') or {}).get('url')]))]):
                raise CharacterError(503, '官方角色库只能引用内置公开素材')
            asset_labels = entry.get('asset_labels', [])
            if not isinstance(asset_labels,list) or len(asset_labels)>12 or any(not isinstance(label,str) or len(label)>40 for label in asset_labels):
                raise CharacterError(503, '官方角色资产标签无效')
            rows.append({**profile, 'asset_labels':asset_labels, 'id':entry['id'], 'revision':1, 'created_at':0, 'updated_at':0})
        return rows

    def _images(self, principal, values):
        if not isinstance(values, list) or not 1 <= len(values) <= 12:
            raise CharacterError(400, '请选择1至12张角色参考图')
        images = []
        for value in values:
            if not isinstance(value, str) or len(value) > 2048:
                raise CharacterError(400, '角色参考图格式无效')
            resource = self.normalize(value)
            # The shared normalizer covers private media, not bundled static
            # content. Accept only canonical paths in this public catalog tree.
            if not resource and value.startswith('/static/characters/'):
                path = PurePosixPath(value)
                if (path.as_posix() == value and '..' not in path.parts
                        and not any(char in value for char in ('\\', '%', '?', '#'))
                        and all(ord(char) >= 32 for char in value)):
                    resource = value
            if not resource.startswith(PREFIXES) or PurePosixPath(resource).suffix.lower() not in {'.png', '.jpg', '.jpeg', '.webp', '.gif'}:
                raise CharacterError(400, '仅支持项目内的图片素材')
            if not self.can_access(principal, resource):
                raise CharacterError(403, '参考图不可访问，请重新选择自己的素材')
            if resource not in images:
                images.append(resource)
        return images

    def _profile(self, principal, body):
        if not isinstance(body, dict) or set(body) - FIELDS:
            raise CharacterError(400, '角色字段无效')
        def text(key, maximum, required=False):
            value = body.get(key, '')
            if not isinstance(value, str) or len(value.strip()) > maximum or required and not value.strip():
                raise CharacterError(400, '角色名称或描述长度无效')
            return value.strip()
        profile = {'name': text('name', 80, True), 'description': text('description', 2000)}
        for key, allowed in (('gender', GENDERS), ('age_group', AGES), ('region', REGIONS)):
            value = body.get(key, 'unspecified')
            if value not in allowed:
                raise CharacterError(400, '角色筛选属性无效')
            profile[key] = value
        profile['images'] = self._images(principal, body.get('images'))
        if 'cover_url' in body and not isinstance(body['cover_url'],str):
            raise CharacterError(400, '角色封面格式无效')
        cover = body.get('cover_url') or profile['images'][0]
        profile['cover_url'] = self._images(principal,[cover])[0]
        if 'design' in body:
            profile['design'] = design_profile(body['design'])
            if profile['design'].get('preview_source'):
                profile['design']['preview_source'] = self._images(principal, [profile['design']['preview_source']])[0]
        if 'assets' in body:
            assets = body['assets']
            if not isinstance(assets, dict) or set(assets) - ASSET_KINDS:
                raise CharacterError(400, '角色资产类型无效')
            profile['assets'] = {key: self._images(principal, [value])[0] for key, value in assets.items()}
        if 'voice' in body:
            profile['voice']=voice_profile(body['voice'])
            audio=profile['voice'].get('url')
            if audio:
                normalized=self.normalize(audio)
                if not normalized or not normalized.startswith(PREFIXES) or PurePosixPath(normalized).suffix.lower() not in {'.mp3','.wav','.ogg','.m4a','.flac'}:
                    raise CharacterError(400,'仅支持项目内的语音素材')
                if not self.can_access(principal,normalized):
                    raise CharacterError(403,'角色语音不可访问')
                profile['voice']['url']=normalized
        if type(body.get('archived', False)) is not bool:
            raise CharacterError(400, '归档状态无效')
        profile['archived'] = body.get('archived', False)
        return profile

    def _collect_media_urls(self, profile):
        urls = []
        for ref in profile.get('images') or []:
            if isinstance(ref, str) and ref.startswith(PREFIXES) and not ref.startswith('/static/'):
                urls.append(ref)
        cover = profile.get('cover_url')
        if isinstance(cover, str) and cover.startswith(PREFIXES) and not cover.startswith('/static/'):
            urls.append(cover)
        for ref in (profile.get('assets') or {}).values():
            if isinstance(ref, str) and ref.startswith(PREFIXES) and not ref.startswith('/static/'):
                urls.append(ref)
        preview_src = (profile.get('design') or {}).get('preview_source')
        if isinstance(preview_src, str) and preview_src.startswith(PREFIXES) and not preview_src.startswith('/static/'):
            urls.append(preview_src)
        voice_url = (profile.get('voice') or {}).get('url')
        if isinstance(voice_url, str) and voice_url.startswith(PREFIXES) and not voice_url.startswith('/static/'):
            urls.append(voice_url)
        return list(dict.fromkeys(urls))

    def _filter_media_for_principal(self, principal, rows):
        for row in rows:
            original = row['images']
            row['images'] = [ref for ref in original if isinstance(ref, str)
                and ref.startswith(PREFIXES) and self.can_access(principal, ref)]
            row['unavailable_images'] = len(original) - len(row['images'])
            cover = row.get('cover_url') or (original[0] if original else '')
            row['cover_url'] = cover if isinstance(cover, str) and cover.startswith(PREFIXES) and self.can_access(principal, cover) else ''
            if 'assets' in row:
                assets = row['assets']
                row['assets'] = {key: ref for key, ref in assets.items() if key in ASSET_KINDS
                    and isinstance(ref, str) and ref.startswith(PREFIXES) and self.can_access(principal, ref)}
            if (row.get('design') or {}).get('preview_source') and not self.can_access(principal, row['design']['preview_source']):
                row['design'].pop('preview_source', None)
            if (row.get('voice') or {}).get('url') and not self.can_access(principal, row['voice']['url']):
                row['voice'].pop('url', None)
        return sorted(rows, key=lambda row: row['updated_at'], reverse=True)

    def list(self, principal):
        rows = self.repository.list(principal['user_id'])
        return self._filter_media_for_principal(principal, rows)

    def list_scoped(self, principal, query_params=None):
        """按三层空间（personal / department / company 及成员巡检）列出角色并附加企业权限元信息。"""
        actor = ws_scope.resolve_actor_context(principal)
        params = query_params or {}
        include_public = str(params.get('include_public') or '').strip().lower() in {'1', 'true', 'yes'}
        try:
            scope_filter = ws_scope.parse_scope_query(actor, params)
        except ws_scope.WorkspaceScopeError as exc:
            raise CharacterError(exc.status_code, exc.message) from None

        if not scope_filter.explicit and not include_public:
            return self.list(principal)

        users, user_dept, dept_names = ws_scope.load_directory_maps()
        collected = []

        def _attach(rows, *, scope, department_id='', owner_user_id=''):
            for row in rows:
                cid = str(row.get('id') or '')
                stored = ws_scope.get_character_scope(cid) if actor.schema_v5_ready else None
                contrib = (stored.contributor_user_id if stored else '') or str(row.get('contributor_user_id') or owner_user_id)
                meta = ws_scope.ScopeMeta(
                    scope=scope,
                    department_id=department_id if scope == 'department' else '',
                    owner_user_id=owner_user_id if scope == 'personal' else '',
                    contributor_user_id=contrib,
                    owner_department_id=str(user_dept.get(owner_user_id) or '') if owner_user_id else '',
                    source_id=(stored.source_id if stored else '') or str(row.get('source_character_id') or ''),
                )
                if not ws_scope.can_read(actor, meta):
                    continue
                item = dict(row)
                item.update(ws_scope.build_enterprise_metadata(actor, meta, users=users, user_dept=user_dept, dept_names=dept_names))
                collected.append(item)

        if include_public:
            _attach(self.repository.list(actor.user_id), scope='personal', owner_user_id=actor.user_id)
            if actor.department_id:
                _attach(self.repository.list_shared('department', actor.department_id), scope='department', department_id=actor.department_id)
            _attach(self.repository.list_shared('company'), scope='company')
        elif scope_filter.scope == 'personal':
            target_uid = scope_filter.member_id or actor.user_id
            _attach(self.repository.list(target_uid), scope='personal', owner_user_id=target_uid)
        elif scope_filter.scope == 'department':
            if scope_filter.view_mode in {'public', 'all'} and scope_filter.department_id:
                _attach(self.repository.list_shared('department', scope_filter.department_id), scope='department', department_id=scope_filter.department_id)
            if scope_filter.view_mode in {'member', 'all'}:
                member_ids = [scope_filter.member_id] if scope_filter.member_id else sorted(ws_scope.list_department_member_ids(scope_filter.department_id))
                for uid in member_ids:
                    _attach(self.repository.list(uid), scope='personal', owner_user_id=uid)
        else:
            # company
            if scope_filter.view_mode in {'public', 'all'} and not (scope_filter.unowned or scope_filter.inactive_only or scope_filter.unassigned_only):
                _attach(self.repository.list_shared('company'), scope='company')
            if scope_filter.view_mode in {'member', 'all'} and not scope_filter.unowned:
                for uid, urec in users.items():
                    if scope_filter.member_id and uid != scope_filter.member_id:
                        continue
                    u_dept = str(user_dept.get(uid) or '')
                    if scope_filter.department_id and u_dept != scope_filter.department_id:
                        continue
                    if scope_filter.inactive_only and bool(urec.get('is_active', 1)):
                        continue
                    if scope_filter.unassigned_only and (not bool(urec.get('is_active', 1)) or u_dept):
                        continue
                    _attach(self.repository.list(uid), scope='personal', owner_user_id=uid)

        return self._filter_media_for_principal(principal, collected)

    def save(self, principal, body, character_id=None):
        req_scope = str((body or {}).get('scope') or 'personal').strip().lower() if isinstance(body, dict) else 'personal'
        req_dept = str((body or {}).get('department_id') or '').strip() if isinstance(body, dict) else ''
        profile = self._profile(principal, body)
        nonce = body.get('create_request_id')
        if nonce is not None and (character_id or not isinstance(nonce, str) or not re.fullmatch(r'[a-f0-9]{32}', nonce)):
            raise CharacterError(400, '创建角色请求编号无效')
        expected = body.get('expected_revision')
        if character_id and (type(expected) is not int or expected < 1):
            raise CharacterError(400, '修改角色需要当前版本号')

        actor = ws_scope.resolve_actor_context(principal)
        if req_scope != 'personal' or req_dept:
            try:
                # 先校验目标空间与部门归属有效；已有对象的编辑权限（贡献者/部门管理员/系统管理员）在 apply() 内按对象级精确校验
                target_scope, target_dept = ws_scope.resolve_target_scope(
                    actor, req_scope, req_dept, action='append_archive',
                )
            except ws_scope.WorkspaceScopeError as exc:
                raise CharacterError(exc.status_code, exc.message) from None
        else:
            target_scope, target_dept = 'personal', ''

        def apply(rows):
            now = int(time.time() * 1000)
            if character_id:
                row = next((item for item in rows if item['id'] == character_id), None)
                if row is None:
                    raise CharacterError(404, '角色不存在')
                if target_scope in {'department', 'company'}:
                    meta = ws_scope.ScopeMeta(
                        scope=target_scope,
                        department_id=target_dept,
                        contributor_user_id=str(row.get('contributor_user_id') or ''),
                    )
                    if not ws_scope.can_write(actor, meta, action='edit'):
                        raise CharacterError(403, '无权限编辑该公共角色')
                if row['revision'] != expected:
                    raise CharacterError(409, '角色已在其他页面修改，请刷新后核对；本次内容未覆盖')
                old_active_media = set() if row.get('archived') else set(self._collect_media_urls(row))
                row.update(profile, revision=row['revision'] + 1, updated_at=now)
                new_active_media = set() if row.get('archived') else set(self._collect_media_urls(row))
                return {'row': row, 'old_media': old_active_media, 'new_media': new_active_media, 'replayed': False}
            else:
                existing = next((item for item in rows if item['id'] == nonce), None) if nonce else None
                if existing:
                    if any(existing.get(key) != value for key, value in profile.items()):
                        raise CharacterError(409, '该创建请求已保存其他内容，请刷新角色库核对')
                    return {'row': existing, 'old_media': set(), 'new_media': set(), 'replayed': True}
                if len(rows) >= 500:
                    raise CharacterError(409, '角色库已达到500个，请先整理')
                row = {
                    **profile,
                    'id': nonce or uuid.uuid4().hex,
                    'revision': 1,
                    'created_at': now,
                    'updated_at': now,
                }
                if target_scope in {'department', 'company'}:
                    row['contributor_user_id'] = actor.user_id
                rows.append(row)
                new_active_media = set() if row.get('archived') else set(self._collect_media_urls(row))
                return {'row': row, 'old_media': set(), 'new_media': new_active_media, 'replayed': False}

        if target_scope in {'department', 'company'}:
            outcome = self.repository.mutate_shared(target_scope, target_dept, apply)
            saved = outcome['row']
            if actor.schema_v5_ready and not outcome['replayed']:
                ws_scope.set_character_scope(
                    saved['id'],
                    scope=target_scope,
                    department_id=target_dept,
                    owner_user_id='',
                    contributor_user_id=str(saved.get('contributor_user_id') or actor.user_id),
                    storage_path=f'shared/{target_scope}_{target_dept}' if target_scope == 'department' else 'shared/company',
                )
                ws_scope.sync_resource_scope_diff(
                    outcome['old_media'],
                    outcome['new_media'],
                    target_scope,
                    department_id=target_dept,
                    granted_by=actor.user_id,
                )
                ws_scope.audit_workspace_action(actor, 'character_public_saved', {
                    'character_id': saved['id'], 'scope': target_scope, 'department_id': target_dept,
                })
            return saved

        outcome = self.repository.mutate(principal['user_id'], apply)
        saved = outcome['row']
        if actor.schema_v5_ready and not outcome['replayed']:
            ws_scope.set_character_scope(
                saved['id'],
                scope='personal',
                owner_user_id=actor.user_id,
                contributor_user_id=actor.user_id,
                storage_path=actor.user_id,
            )
            ws_scope.sync_resource_scope_diff(
                outcome['old_media'],
                outcome['new_media'],
                'personal',
                owner_user_id=actor.user_id,
                granted_by=actor.user_id,
            )
        return saved

    def remove(self, principal, character_id, expected, *, scope='personal', department_id=''):
        if type(expected) is not int or expected < 1:
            raise CharacterError(400, '移除角色需要当前版本号')
        actor = ws_scope.resolve_actor_context(principal)
        norm_scope = str(scope or 'personal').strip().lower() or 'personal'
        norm_dept = str(department_id or actor.department_id or '').strip() if norm_scope == 'department' else ''

        def apply(rows):
            row = next((item for item in rows if item['id'] == character_id), None)
            if row is None:
                raise CharacterError(404, '角色不存在')
            if norm_scope in {'department', 'company'}:
                meta = ws_scope.ScopeMeta(
                    scope=norm_scope,
                    department_id=norm_dept,
                    contributor_user_id=str(row.get('contributor_user_id') or ''),
                )
                if not ws_scope.can_write(actor, meta, action='delete'):
                    raise CharacterError(403, '无权限删除该公共角色')
            if row['revision'] != expected:
                raise CharacterError(409, '角色已在其他页面修改，请刷新后核对')
            was_archived = bool(row.get('archived'))
            active_media = set() if was_archived else set(self._collect_media_urls(row))
            row.update(archived=True, revision=row['revision'] + 1, updated_at=int(time.time() * 1000))
            return {'archived': True, '_media': active_media}

        if norm_scope in {'department', 'company'}:
            res = self.repository.mutate_shared(norm_scope, norm_dept, apply)
            if actor.schema_v5_ready:
                ws_scope.sync_resource_scope_diff(res.get('_media') or set(), set(), norm_scope, department_id=norm_dept)
                ws_scope.audit_workspace_action(actor, 'character_public_archived', {
                    'character_id': character_id, 'scope': norm_scope, 'department_id': norm_dept,
                })
            return {'archived': True}

        res = self.repository.mutate(principal['user_id'], apply)
        if actor.schema_v5_ready and res.get('_media'):
            ws_scope.sync_resource_scope_diff(res['_media'], set(), 'personal', owner_user_id=actor.user_id)
        return {'archived': True}

    def promote(self, principal, character_id, *, source_scope='personal', source_department_id='', source_owner_id='', target_scope='department', target_department_id='', new_name=''):
        """将角色以独立快照副本形式沉淀到目标空间（个人副本 / 部门公共 / 公司公共），自动授予独立持久的媒体只读引用。"""
        actor = ws_scope.resolve_actor_context(principal)
        try:
            dest_scope, dest_dept = ws_scope.resolve_target_scope(
                actor, target_scope, target_department_id, action='append_archive',
            )
        except ws_scope.WorkspaceScopeError as exc:
            raise CharacterError(exc.status_code, exc.message) from None

        src_scope = str(source_scope or 'personal').strip().lower() or 'personal'
        src_dept = str(source_department_id or actor.department_id or '').strip()
        src_owner = str(source_owner_id or actor.user_id).strip()

        if src_scope == 'company':
            src_rows = self.repository.list_shared('company')
            src_meta = ws_scope.ScopeMeta(scope='company')
        elif src_scope == 'department':
            src_rows = self.repository.list_shared('department', src_dept)
            src_meta = ws_scope.ScopeMeta(scope='department', department_id=src_dept)
        else:
            src_rows = self.repository.list(src_owner)
            src_meta = ws_scope.ScopeMeta(
                scope='personal',
                owner_user_id=src_owner,
                owner_department_id=ws_scope.get_user_department_id(src_owner),
            )

        if not ws_scope.can_read(actor, src_meta):
            raise CharacterError(403, '无权限读取源角色')

        source_row = next((item for item in src_rows if item.get('id') == character_id), None)
        if not source_row or source_row.get('archived'):
            raise CharacterError(404, '源角色不存在')

        media_urls = self._collect_media_urls(source_row)
        if any(not self.can_access(principal, url) for url in media_urls):
            raise CharacterError(403, '源角色素材不可访问，请重新选择可用角色')

        now = int(time.time() * 1000)
        clone_id = uuid.uuid4().hex
        cloned = {
            **{k: v for k, v in source_row.items() if k in FIELDS and k not in {'scope', 'department_id', 'expected_revision', 'create_request_id'}},
            'id': clone_id,
            'name': str(new_name or source_row.get('name') or '角色副本').strip()[:80],
            'archived': False,
            'revision': 1,
            'created_at': now,
            'updated_at': now,
            'contributor_user_id': actor.user_id,
            'source_character_id': character_id,
        }

        def insert(rows):
            if len(rows) >= 500:
                raise CharacterError(409, '目标角色库已达到500个上限')
            rows.append(cloned)
            return cloned

        if dest_scope in {'department', 'company'}:
            saved = self.repository.mutate_shared(dest_scope, dest_dept, insert)
        else:
            saved = self.repository.mutate(actor.user_id, insert)

        if actor.schema_v5_ready:
            ws_scope.set_character_scope(
                clone_id,
                scope=dest_scope,
                department_id=dest_dept,
                owner_user_id=actor.user_id if dest_scope == 'personal' else '',
                contributor_user_id=actor.user_id,
                storage_path=actor.user_id if dest_scope == 'personal' else f'shared/{dest_scope}_{dest_dept}',
                source_character_id=character_id,
            )
            if dest_scope in {'department', 'company'}:
                ws_scope.sync_resource_scope_diff(set(), media_urls, dest_scope, department_id=dest_dept, granted_by=actor.user_id)
            else:
                ws_scope.sync_resource_scope_diff(set(), media_urls, 'personal', owner_user_id=actor.user_id, granted_by=actor.user_id)
                edb.record_resource_owners(actor.user_id, media_urls, 'character_clone')
            ws_scope.audit_workspace_action(actor, 'character_promoted', {
                'source_character_id': character_id,
                'target_character_id': clone_id,
                'source_scope': src_scope,
                'target_scope': dest_scope,
                'target_department_id': dest_dept,
            })
        return saved
