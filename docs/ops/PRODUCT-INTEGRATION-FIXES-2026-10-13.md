# 产品集成修复：供应商图像适配、个人模型与企业入口

> 2026-12-12 核对。以下按日期保留各次开发与验证证据。12 月 7 至 9 日记录中的分支、Draft、待发布与两跳方案均为当时状态。#219 至 #224 的合入和最终验收见[当前状态](../CURRENT_PROJECT_STATUS.md)。
>
> 旧工作区的阶段复核可按提交追溯。`46932ad` 对应三层空间复验，`5098fb3` 对应解除封面后保留正文资源授权，`53ba109` 对应媒体去重第一阶段。随后 `6c40f90` 补正路径与别名核验、同内容不同后缀并发去重和内网地址兼容。上述提交已进入主线，各轮结果仍以对应提交为准。

<a id="install-runtime-isolation-direct-upgrade-20261209"></a>
## 2026-12-09 安装运行锁按目录隔离、统一死亡锁自愈与单安装包 11.3 直升 Schema v6 根治修复

**状态：代码与本机 CPython `3.14.6` 全量关联验证已完成（分支 `fix/install-runtime-isolation-and-single-step-upgrade`，基线 `main` @ `eaeff66`），以 Draft PR 交付 Codex 复核、编译打包、执行全版本脏机验收并替换有问题的发布包。** 本轮未合并 `main`、未提升 `VERSION`（保持 `2026.12.2`）、未直接发布正式版、未触碰生产数据、0 付费模型调用。

### 一、现场故障根因与结构性缺陷

1. **同一 Windows 账户下多安装目录共用全局运行锁**：`11.3` 及 `2026.12.1/12.2` 的所有安装目录均把运行态写入共享路径 `%LOCALAPPDATA%\InfiniteCanvasEnterprise\runtime`，而运行校验严格绑定单一 `INSTALL_ROOT` 与 `release_id`。测试机留存 19 天前的旧目录运行锁，直接导致新装 `11.3` 首次启动即报 `PORTABLE_RUNTIME_OWNERSHIP_UNTRUSTED`，并使历史目录彼此阻断。
2. **启动、停机与升级的死亡锁判定割裂**：`start` 仅收尾同版本重启遗留锁，`stop`/`restart` 缺少统一死亡锁自愈，`install_repair._runtime_quiescent` 只要见锁即报 `INSTALL_PROGRAM_RUNTIME_BUSY`；同时 `purge_control()` 未清理历史 `child-stop-*.request|complete`，且 `LauncherProgram.cs` 对错误码未呈现可操作中文指引。
3. **两跳预置安装包放大状态机复杂度**：`install_upgrade._eligible` 与 `mvp._database_update_plan` 强制要求离线安装器先经过一次同 Schema 预置版本（`2026.12.1`）登记注册表、完成 Windows 登记并停机，再跑第二份安装包（`2026.12.2`）迁移至 `Schema v6`，成倍增加现场操作与中间态中断面。

### 二、三项根治性修复范围

1. **按安装目录隔离 `RUNTIME_ROOT`（跨 Python / C# / PowerShell 逐字节一致）**：
   - `enterprise/paths.py` 新增 `portable_runtime_instance_key(install_root)` 与 `portable_runtime_root(install_root, local_base, use_legacy_shared_runtime=False)`，统一按规范化小写 `INSTALL_ROOT` 的 SHA-256 前 16 位派生 `%LOCALAPPDATA%\InfiniteCanvasEnterprise\instances\<hash16>\runtime`（开发模式为 `dev/<hash16>/runtime`），同步更新 `enterprise/release/windows_runtime_build.py`、`installer/windows/native/NativeCore.cs`（`Core.PortableRuntimeInstanceKey` / `Core.PortableRuntimeRelative` / `RuntimeMailbox.Observe` / `NativeDiagnostics.Collect`）与 `enterprise/runtime/fixed_python_preflight.ps1`（`Get-PortableRuntimeRoots`，并顺手修复原脚本中误赋值给只读自动变量 `$host` 的隐藏缺陷）；
   - `enterprise/runtime/launcher.py` 在 `rollback-start` 传递 `rollback=True`，`enterprise/runtime/portable.py` 通过 `_app_uses_legacy_shared_runtime` 在回滚至无隔离代码的旧版（如 `11.3`/`12.1`/`12.2`）时自动兼容旧共享目录，确保跨版本回滚不断链。
2. **统一死亡锁自愈、控制文件清理与中文故障提示**：
   - `enterprise/runtime/control.py` 新增 `_validate_dead_install_runtime`、`can_reconcile_dead_runtime`（纯只读）与 `reconcile_superseded_dead_release_runtime`，在严格核验 `launch-context.json`／锁／状态一致、全部已记录进程及子进程树退出、双端口完全空闲及预占锁超过宽限期后，允许安全收尾同安装目录死亡锁；
   - `enterprise/runtime/portable.py` 在 `start`/`stop`/`restart` 统一执行死亡锁自愈（`stop` 幂等返回 `already_stopped`）、在 `start` 时触发 `purge_control()` 清理过期 `child-stop-*.request|complete`（`enterprise/runtime/state.py`），并在 `PORTABLE_RUNTIME_OWNERSHIP_UNTRUSTED` 时透传安全无路径 `start_disposition`；
   - `enterprise/install_repair.py` 的 `_runtime_quiescent` 复用 `can_reconcile_dead_runtime` 放行已证实死亡锁，对损坏锁、新鲜预占锁、存活进程与外部端口占用保持强阻断；`installer/windows/native/LauncherProgram.cs` 新增 `FormatFailureMessage` 输出可操作中文提示，`NativeCore.cs` 诊断导出纳入 `runtime_instance_key`、`start_disposition` 与 `legacy_shared_lock_present`。
3. **离线安装器单包直接前向迁移（消除 `12.1` 预置跳板）**：
   - `enterprise/ops/update/mvp.py` 为 `_database_update_plan`、`UpdateMvpService.prepare_from_artifacts` 与 `execute_update_job` 增加显式受控参数 `allow_direct_registry_prefix: bool = False`（默认在线更新路径维持严格不变）；
   - `enterprise/install_upgrade.py` 在 `_eligible` 移除 `INSTALL_UPGRADE_REGISTRY_STAGING_REQUIRED` 阻断，改为校验源版本注册表为目标注册表严格前缀且 `migration_registry_sha256(prefix)` 精确一致，并在 `upgrade_retained` 显式启用 `allow_direct_registry_prefix=True`，使单一 `Setup.exe` 可直接将 `11.3 (Schema v4)` 备份并连续迁移至 `Schema v6`、失败时自动字节级回滚至 `v4`。

### 三、本机验证证据（固定 CPython `3.14.6`）

- **新增专项回归** `enterprise/tests/test_install_runtime_isolation_and_direct_upgrade.py`：**7/7 通过**（含中文路径 Python/PowerShell 哈希一致性、旧共享目录 19 天死亡锁零阻断、`purge_control` 清理、同目录旧版死亡锁统一自愈及损坏锁／新鲜锁／端口占用强阻断、旧版回滚路径探测、以及单安装包 `11.3 (v4) → Schema v6` 直升、健康失败回滚与在线更新严格性保持）。
- **全量关联回归（53 个模块）**：安装、运行时、升级、升级序列（短临时目录 `15/15` 通过）、原生构建策略（含 C# 源码 LF 换行契约）、三层空间 v5、媒体 CAS v6（第一／二阶段）、浏览器边界与文档契约合计 **1,385 项通过、38 项跳过、0 失败**；`test_env_1b1a_static_build.py` 应用写审计全绿（0 未登记写入、0 清单漂移）；`tools/check_development_runtime.py` 返回 `OK`；`tools/check_docs.py` 返回 `ok: true`（0 错误）。
- **待 Codex 发行验收项**：远端 CI（含 `native-entry-checks.yml` 编译 `NativeCore.cs` + `LauncherProgram.cs`）、重新构建正式单安装包（替换现有两跳包）、并在带历史安装与残留锁的脏机上完整实测 `11.1/11.2/11.3 → 新单包` 安装、启动、重启、升级、中断恢复与回滚。

<a id="pr221-review-20261209"></a>
## 2026-12-09 PR #221 第二阶段独立复核

以 `47132bd..28772a8` 为审查范围。整画布和工作流 ZIP64 保留流式响应，预检核对 CAS 文件可读性和当前素材访问，断开显式关闭源读取。历史 ZIP 恢复资源别名和 Comfy 文件元组，旧嵌套工作流恢复节点与连线，追加校验画布类型并重写组内节点引用。站内模板的引用访问随现存公共模板和它的当前空间生效，撤下不再遗留引用授权。

导入在写画布前复核目标写权限及未随包携带的素材权限。暂存配额计入中断会话，分片与解压的实际写入重新检查磁盘预留，已有 CAS 块继续在内存流式核对。取消先保留意图，清理成功才标记终止。画布已写入后的收尾失败保持可恢复状态，重启仅补齐数据库和清理，不重复追加画布或增加既有公共引用计数。大工作流追加复用编辑器原有保存、远端同步及冲突保护。

本机使用固定 Python 3.14.6 验证两个阶段的归档、旧资源兼容、应用写入审计、路径根、权限和前端回归。远端检查以修订后 PR 最新提交为准。原 `28772a8` 的 4.832 GB 导出与两次 289 片导入记录保留。审查修订另行构造 4,831,864,688 B 合成包，验证跨 4 GiB 偏移及 CRC，两次各上传 289 片并恢复 95 节点、1,343 处引用。第二次新增 CAS 字节数与写入 .part 次数均为零，两次暂存均释放。正式 Windows 安装包与真实脱敏 11.3 数据副本升级需另行验收。

<a id="media-cas-v6-phase2-draft-pr-20261208"></a>
## 2026-12-08 PR #219／#220 合流及 Schema v6 第二阶段（大画布流式导出、16 MiB 分片导入与恢复状态机）实现

**状态：PR #219（`567e0ed`）与 PR #220（`47132bd`）已按序合入 `main`（因正式安装包与真实脱敏 `11.3` 副本升级尚未执行发行验收，v5 与 v6 第一阶段仍记为「部分可用」）；Schema v6 第二阶段已在基于 `47132bd` 切出的 `feat/media-cas-v6-phase2` 完成实现、回归、隔离页面验收与 `4.832 GB` 大包实测并提交 Draft PR，记为「部分可用」（待 Codex 复核与发行验收）。** 本轮未合并第二阶段至 `main`、未提升 `VERSION`（`2026.11.3`）、未发布正式版、未操作生产数据、0 付费模型调用、0 自动物理删除媒体。

### 一、核心实现范围（严格对齐 v2.2 架构设计）

1. **纯流式 PKWARE ZIP64 跨环境导出与缺失资源硬失败（`enterprise/media/zip64_stream.py`、`enterprise/archive_api.py`、`main.py`）**：
   - 实现零磁盘临时文件、低内存占用的 `iter_zip64_stream`（按 `1 MiB` 分块流式读盘与计算 CRC32，原生支持 `> 4 GiB` 归档与 `> 65,535` 条目，兼容标准库 `zipfile`）；
   - 实现零截断资源收集 `collect_archive_media_urls`（排除瞬态任务与日志字段）与 `preflight_export_resources`：任意本地资源缺失、不可读或当前用户无访问权限时立即返回 `409 ARCHIVE_EXPORT_MISSING_RESOURCES` 及完整 `missing_resources` 清单（严禁静默跳过，本批不提供抢救性部分导出开关）；
   - 包内按 SHA-256 折叠去重至 `blobs/h01/h23/<sha256><ext>`，附带 `archive-manifest.json`、`canvas.json`/`workflow.json` 及向后兼容的 `resources-manifest.json`；流式连接中途取消或断开立即在 `finally` 释放全部源文件句柄。
2. **「站内引用」显式分流与历史旧 ZIP 兼容（`main.py`、`enterprise/interceptors.py`、`static/js/asset-manager.js`）**：
   - `/api/canvas-workflows/export-to-library` 默认生成轻量 JSON（显式携带 `export_mode="in_site_reference"`、`export_mode_label="站内引用"` 与 `portable_notice` 提示），零媒体二次拷贝；写入部门或公司资产库时自动同步 `referenced_urls` 的空间访问授权；
   - 保持对历史 `.zip` 工作流与旧版 `canvas.json + resources-manifest.json` 画布 ZIP 的 100% 向下兼容。
3. **16 MiB 分片导入、v2.2 `finalizing` 不可逆屏障与崩溃／取消恢复状态机（`enterprise/media/archive_stream.py`、`enterprise/gateway.py`）**：
   - 网关在反代前置挂载 `/api/canvases/{canvas_id}/export-archive` 与 `/api/archive-imports/{init, chunks, commit, get, delete}`，避免大流双跳代理与超时中断；
   - 默认配额与安全护栏：`16 MiB` 分片、`8 GiB` 单包上限、`12 GiB` 展开上限、双分区（`CACHE_ROOT` + `UPLOAD_ROOT`）最小保底与动态上限（507，提交期 `already_staged=True` 不重复扣减已落盘暂存包）、全局暂存上限（507）、单用户并发 1 / 全站并发 3（429）、`Idempotency-Key` 复用与参数冲突检测（409）、必填 `X-Chunk-SHA256` 与分片精确长度校验（400）、以及 ZIP 路径规范校验、加密条目拒绝与异常压缩比防护；
   - 随机偏移直写 `CACHE_ROOT/archive_imports/<sid>/archive.zip`（零二次拼装拷贝）；对 v2 归档中已入库 CAS 的物理块提供纯内存流式 SHA-256 核验快路径（0 字节写 `.blobs/.tmp/*.part`、0 次额外 `fsync`，内容与声明哈希不符时自动回落常规入库流程）；
   - 完整落地 v2.2 不可逆屏障与取消意图持久化：预分配确定性 `result_canvas_id` / `applied_batch_id`；`commit` 前与进入 `finalizing` 前执行两次实时数据库鉴权；通过 `BEGIN IMMEDIATE` 原子跃迁 `committing → finalizing`（条件 `cancel_requested_at IS NULL`）；进入 `finalizing` 或 `completed` 后 `DELETE` 一律返回 `409` 且不写 `cancel_requested_at`；`committing` 中途取消协作排空并关闭全部句柄后清理暂存收敛 `aborted`；画布 JSON 原子落盘后先清理暂存目录再提交 `completed`；网关启动恢复函数 `recover_archive_import_sessions_on_startup()` 严格保留取消意图（`cancelling` 直接清暂存收敛 `aborted`，不误改为 `interrupted`），并对已落盘 `finalizing` 会话执行 Finalize-Only 收尾（0 重复画布）；
   - 将新增的 6 处写边界与数据库连接站点登记至 `enterprise/release/app_root_audit.py`（W09/W13/W18）并更新固定清单摘要。
4. **前端接线（`static/js/archive-transfer.js`、`canvas-list.html/js`、`canvas.html/js`、`smart-canvas.html/js`、`asset-manager.js`）**：
   - 新增 `archive-transfer.js` 封装预检、缺失资源弹窗、流式下载及 16 MiB 分片导入（内置 WebCrypto + 非 HTTPS 局域网纯 JS SHA-256 回退、进度与取消浮层）；
   - 画布列表升级为流式 ZIP64 导出并新增顶部「导入归档」入口；普通与智能画布支持 409 缺图弹窗、工作流库默认站内引用导出及 `> 32 MiB` 导入自动切换分片模式；工作流管理页清晰展示「站内引用」徽标、跨环境提示及历史 ZIP 兼容项。

### 二、Python `3.14.6` 回归、隔离页面验收与 `4.832 GB` 大包实测

- **运行环境与静态门禁**：`tools/check_development_runtime.py` 返回 `Release-aligned development runtime: OK`；`tools/check_docs.py` 返回 `ok: true`（0 错误）；5 个前端 JS 文件 `node --check` 全通；纯 JS SHA-256 回退在 0 B 至 1 MiB + 17 B 共 8 组边界长度与 Node `crypto` 逐比特一致；`enterprise/tests/test_canvas_readonly_mode.js` 通过。
- **Python `3.14.6` 非重叠回归（`444` 通过 / `0` 失败 / `4` 跳过）**：
  - 核心新套件与安全审计 **`85/85` 通过**：`test_media_cas_v6_phase2.py`（6/6，覆盖 D1 1,350 资源 0 截断与二次导入 0 B 占盘／0 次 `stage_stream` 写 `.part` 与防篡改回落、D2 历史画布／工作流 ZIP 兼容与追加幂等、D3 配额／提交期非重复扣减／并发 429／分片校验／畸形 ZIP 拦截、E1 缺图 409 硬失败、E2 流式断连句柄释放、E3 上传至提交期权限变动阻断、E4 崩溃与取消全分支状态机）、`test_media_cas_v6_phase1.py`（12/12）、`test_env_1b1a_static_build.py`（30/30，含写边界审计 0 未覆盖站点）、`test_sec_p0_browser_boundaries.py`（37/37）。
  - 关联全量回归 **`359/359` 通过（4 跳过）**：资源收敛、三层空间 v5、角色及前端套件、所有权／上传／资产库／历史隔离、全新安装与 `v4→v5→v6` 升级恢复、路径根、角色鉴权、安全审计、代理传输、特性开关与文档契约全部 0 失败。
- **隔离浏览器验收（`127.0.0.1:8014`，5/5 通过）**：使用 `member_a` 在独立 Schema v6 实例完成端到端实测——① 缺图画布导出返回 409 并弹出 `#iceArchiveMissingModal` 列出缺失文件且 0 下载；② 有效画布预检 200（`portable_full_archive`）并下载标准 `.zip`；③ 顶部「导入归档」通过 16 MiB 分片协议导入测试归档，自动生成新画布并渲染图片 HTTP 200；④ 资产库「工作流管理」清晰渲染「站内引用」徽标、跨环境提示及并存的历史 ZIP 工作流项；全程 0 JS 控制台报错。
- **真实 `4.832 GB（4.500 GiB，> 4 GiB ZIP64）` 端到端全链路实测（默认配额全通过，0 B 残留）**：在隔离临时目录构造 95 节点 / 1,343 媒体 URL / 64 个 72 MiB 唯一物理块（4.83 GB），全程采用默认配额参数（`8 GiB` 单包、`12 GiB` 展开、`16 MiB` 分片、默认 20 GiB 分区预留）连续完成：① 流式 ZIP64 导出产出 `4,831,918,643 B`（`4.832 GB / 4.500 GiB`，SHA-256 `60c18c04065c8add...`），耗时 `95.39 s`，导出期进程峰值 RSS 仅 **`60.88 MiB`**，标准库 `zipfile` 跨 4 GiB 偏移与 CRC32 校验 `0.44 s` 通过；② 首次 16 MiB 分片导入完成全部 `289` 片（总耗时 `334.74 s`：上传 `112.22 s` + 提交解压入库 `222.52 s`，峰值 RSS **`75.39 MiB`**），`.blobs/` 精确落盘 64 文件 / `4,831,838,208 B`，95 节点 / 1,343 引用可读，暂存先于 `completed` 释放；③ 二次 16 MiB 分片导入同一 4.832 GB 大包完成全部 `289` 片（总耗时 `162.64 s`：上传 `150.87 s` + 纯内存流式 SHA-256 提交核验仅 **`11.77 s`**，较首次提交提速 **18.9 倍**，峰值 RSS **`75.78 MiB`**），`.blobs/` 新增物理占盘精确 **`0 B`**、`LocalCasDriver.stage_stream` 临时 `.part` 写盘 **`0` 次**，且成功生成独立新画布；④ 全局进程 Peak RSS 仅 **`91.79 MiB`**，结束后临时目录彻底清理（`exists=false`，0 B 残留）。

<a id="pr220-review-20261208"></a>
## 2026-12-08 PR #220 源码复核、角色撤下与提示词恢复修复

审查身份为 PR #220，Base `e28c0745dbde5c52803f9c4e312898f6e72b3833`，原 Head `6c40f90112f8879e4920781ffa4e2f8fb09b04a0`，目标分支 `feat/media-cas-v6-phase1`。该分支保留 #219 的累计营销与视频增量，本轮未合并 main、未发布、未部署、未执行收费模型或真实数据迁移。源码与检查在独立 Git 工作区执行，原开发目录的未提交资料保留。

### 复核结论与修复范围

- 原三项 v6 修复通过本机核心测试：Windows 尾点／空格、ADS、编码及真实路径别名阻断；同内容不同后缀并发只保留一份物理块、独立逻辑地址与授权；相对、回环、合规内网绝对地址及旧资源调用兼容。静态分段读取与原媒体转换边界保留。
- v1–v4 迁移源码未变，v5 迁移与已审 `5098fb3` 一致；六处正式安装／升级／构建入口统一使用追加 v6 的注册表。合成旧库连续升级和失败恢复测试通过，不要求先安装 v5 业务中间版本。
- 修复 `Characters.promote` 对已撤下角色仍允许新复制的问题：先核源记录未归档及当前媒体可读，再创建目标副本和授权。新增部门／公司撤下回归，确认既有个人副本继续可读，主动删除后不能借旧公共编号重新取得授权，失败不新增目标记录；另覆盖源记录仍在但媒体已撤权的拒绝路径。
- 同步修复工作区画布克隆对 `deleted_at` 源文件的状态校验；两类公共范围的回收站画布拒绝新建副本，已保存个人快照内容与访问保持。
- 修复智能画布提示词的存储 HTML 恢复：在惰性模板中解析，只保留安全文字、换行和由既有渲染器重建的合法媒体引用；只读回放、普通草稿及节点草稿统一使用，保留引用属性。新增语义回归，并将原 `test_canvas_readonly_mode.js` 接入 `test_character_frontend_suite.py`，保持现有 CI 作业和运行依赖。
- 清除智能画布移动项目回调中对只读常量的无效赋值，继续使用已更新的 `canvas.project` 返回目标项目；同步前端缓存键。

### 验证范围与限制

本机使用项目固定 CPython 3.14.6、原锁定应用依赖及独立测试工具。原候选的 v5 工作区／安装及 v6 第一阶段三个模块 **27 项通过**；资源、引用、权限、图层和文字六模块 **129 项通过**；四个旧数据／发行／运行时兼容模块另 **32 项通过**。角色修复后的工作区、角色及媒体三模块 **59 项通过**，随后新增的现时媒体授权用例单独通过。计数范围存在重叠，不累加成一轮全量企业套件。最初一次核心测试因临时父目录缺失发生 27 项准备错误，创建自有临时父目录后原样复跑通过；撤下回归在修复前两项失败、修复后通过，保留原始记录。

原 `6c40f90` 的远端 Enterprise #298 为 **2811 通过、53 跳过、3 失败、7 准备错误，另 12 subtests 通过**。逐项处理：上传入口恢复 `files` 首参并将 `Request` 置为可选注入；旧共享画布资源扫描遇到非法本地引用显式拒绝，避免新规范化器丢弃引用后复制反而成功；v6 测试夹具在首次导入 main 前显式安装并在结束后恢复自有进程根；CAS 写入和现有数据库连接登记至原 W13／W18 审计边界，重算固定调用清单摘要，不取消扫描或断言。上述旧失败、工作区新回归及现有前端入口组合 **65 项通过**。

按原排序先路径根、再 v6 的独立复验为 **67 通过、3 跳过、零错误**；写入审计及其失效保护检查 **7 项通过**，549 个站点全部登记，未知写入／摘要漂移仍拒绝。文档契约 **17 项通过**，登记检查为 156 文档／882 本地链接／零错误；固定开发运行时检查通过。

Browser plugin 未提供，使用现有 Playwright／Microsoft Edge 在 1280×800 的离线合成页面验证三个提示词恢复入口；活动标记不进入编辑器，正常文字、换行、媒体逻辑引用及 `asset_uris` 保留，页面错误为零。仅验证真实 DOM 与目标提示词交互，未启动产品服务或取得整套应用浏览器验收；证据在本机授权产物目录 `p220/prompt-browser.json` 与同名截图。

远端 CI 以本轮修复后 PR 最新提交的实际运行结果为准，本段不预记未完成的运行。安全插件报告初始化返回 9009，本轮没有生成插件托管扫描报告；结论来自源码、隔离测试和实际 CI 回读。正式发行安装包、真实脱敏 11.3 数据副本及整套应用浏览器验收未在本轮执行；v6 第二阶段与约 4.83GB 大包仍未开始。源码复核不替代这些交付验收。

下一顺序：完成 PR 最新 Head 检查回读；按 #219 → #220 处理依赖和最终 main 差量，负责人决定是否合并；后续按原路线推进第二阶段及实际发行验收。营销业务队列沿用原顺序。本地开发为隔离修复；GitHub 为 #220 分支；正式版仍为 2026.11.3；生产本轮未操作。

<a id="media-cas-v6-phase1-fixes-r2-20261208"></a>
## 2026-12-08 Schema v6 第一阶段复核三项修复与 Python 3.14.6 扩面回归

**状态：三层空间 v5 仍记为「部分可用」；Schema v6 第一阶段记为「部分可用」（三项复核缺陷与两处既有单测兼容均已修复并完成 Python `3.14.6` 515 项扩面验证，待 Codex 复核）；Schema v6 第二阶段记为「未开始」。** 本轮未推送 GitHub、未合并 `main`、未改动 `VERSION`（`2026.11.3`）、未发布正式版、未触碰生产数据、0 付费模型调用、0 自动物理删除媒体。

**一、三项复核缺陷与兼容修复清单（基于 `feat/media-cas-v6-phase1` @ `53ba109`）。**
1. **Windows 媒体路径与文件名别名全链路加固**：
   - `enterprise/media/paths.py`：引入迭代 URL 解码（上限 5 轮未收敛直接拒收）、单段安全检查（拦截目录穿越 `..`/`.`、反斜杠、控制字符、NTFS ADS 冒号 `:`、Windows 尾部点 `.` 与尾部空格、保留设备名、`/assets/` 与 `/output/` 及二级规范目录前缀大小写别名）；移除路径安全判定与 `/api/view` 解析前的 `.strip()`，避免末尾空格被静默裁剪；`is_forbidden_blob_url` 逐轮剥离 `:stream`、空白与尾部点后比对 `.blobs`；外部公网 URL 不受本地 ADS 规则误杀。
   - `enterprise/media/resolver.py`：`_resolve_legacy_file` 在 `safe_join_under` 后显式校验 `is_path_inside_blobs` 并通过 `Path.resolve(strict=True)` 核对真实落盘段名与请求段名一致（受保护目录要求精确一致，公开 `/assets/images/` 要求小写一致），彻底阻断 Windows 8.3 短文件名别名（如实机 NTFS 卷上的 `BLOBS~1` 与长文件名短名）及符号链接跳转；`CasFallbackStaticFiles.get_response` 在 Starlette `get_path` 归一化前先校验原始 ASGI `raw_path`/`path`，并兼容 Windows 路径分隔符还原。
   - `enterprise/route_policy.py`、`enterprise/gateway.py`、`enterprise/interceptors.py`、`main.py`：静态与受保护路径白名单、网关入口、前置拦截与 `/api/view` 统一接入别名校验；`interceptors._resource_urls_from_request` 与 `can_access_resource` 对 `/assets/` 下非公开白名单子目录实施统一 Fail-Closed 拦截（包括未登记子目录及 8.3 短名路径），媒体代理参数同步覆盖 `/api/image-jpeg`。
2. **同内容不同扩展名并发去重修复**：
   - `enterprise/media/drivers.py`：将 `_PUBLISH_LOCKS` 升级为可重入锁并导出 `stripe_lock(sha256_hex)`，新增 `LocalCasDriver.find_existing_blob_by_sha256` 扫描同 SHA-256 已有任意后缀不可变物理块并在 `publish_staged` 内优先复用。
   - `enterprise/media/ingest.py`：保持 `stage_stream` 锁外并发流式写盘与算哈希，并将 `SELECT media_blobs → publish_staged → INSERT media_blobs / media_logical_refs / user_resource_map → COMMIT` 完整放入 `stripe_lock(sha256_hex)` 与 SQLite `BEGIN IMMEDIATE` 事务中，彻底消除 `.png`/`.jpg`/`.jpeg`/`.webp`/`.bin` 同内容并发上传落出孤立物理文件的竞态，同时覆盖磁盘已有同哈希物理块但数据库尚未登记的崩溃恢复复用。
3. **内网／本机绝对媒体地址兼容与既有单测签名恢复**：
   - `enterprise/media/paths.py` & `enterprise/interceptors.py`：统一下沉 `is_local_resource_host` 与 `is_local_absolute_url`，恢复对本机回环、本机主机名／网卡 IP、RFC1918 内网私有网段（`10/8`、`172.16/12`、`192.168/16`）、链路本地地址（`169.254/16`）以及协议相对地址（`//host[:port]/...`）的完整支持，端口严格限制为 `None` 或 `{GATEWAY_PORT, UPSTREAM_PORT}`，并拒绝非 HTTP(S) 协议、公网地址与非同服务端口；`interceptors.normalize_resource_url` 统一委托共享模块实现。
   - `main.py`、`enterprise/media/ingest.py`、`enterprise/media/resolver.py`：恢复 `import_canvas_workflow(file: UploadFile = File(...), request: Request = None)` 首参签名并在内部直接按后缀判断媒体类型（实测 FastAPI HTTP POST 仍自动注入真实 `Request` 并写入 `owner_user_id`）；`import_local_ai_reference` 通过 `inspect.signature` 兼容单参测试回调；`ingest.py` 与 `resolver.py` 仅当 `eff_upload_root` 等于当前全局 `edb.PATH_ROOTS.UPLOAD_ROOT` 时自动连接全局 `DB_PATH`，保证独立临时目录单测零跨库污染。

**二、定向补测（C4–C6）与 Python `3.14.6` 扩面回归汇总（`515` 通过 / `0` 失败 / `4` 跳过）。**
- `tools/check_development_runtime.py`：`Release-aligned development runtime: OK`；`tools/check_docs.py`：`ok: true`（0 错误）。
- `enterprise/tests/test_media_cas_v6_phase1.py`（**12/12 通过**）+ `enterprise/tests/test_convergence_resources.py`（**26/26 通过**）= **`38/38` 通过**：
  - **C4**：覆盖 `.blobs` 与私有存量素材的尾部点、尾部空格、URL 编码空格／点、NTFS ADS `::$DATA`、三层编码、目录前缀大小写变体、文件名大小写变体及本机 NTFS 卷真实 Windows 8.3 短名（`BLOBS~1` 与长文件短名），横跨 `route_policy`、`gateway.app`、`interceptors`（含 `can_access_resource` 与 `_pre_process_sync`）、`output_file_from_url`、`CasFallbackStaticFiles` 及 `/api/view`、`/api/media-preview`、`/api/image-jpeg`、`/api/download-output` 全部阻断为 `False` / `None` / `404`；同时确认含中文与中间空格的正常文件名返回 `200`，外链 CDN 含冒号 URL 零误杀。
  - **C5**：10 线程屏障同步以 `.png`/`.jpg`/`.jpeg`/`.webp`/`.bin` 并发入库同一 1 MiB 负载，验证 0 异常、0 `.part` 残留、`.blobs/` 物理文件精确 1 份、`media_blobs` 精确 1 行、`media_logical_refs` 精确 10 行、全部逻辑引用共享唯一 `storage_key`，且验证崩溃后磁盘遗留 `.png` 物理块被后续 `.jpg` 入库直接复用。
  - **C6**：覆盖 `192.168.140.80:8000`、`10.20.30.40:3001`、`https://172.16.8.9`、`169.254.10.20:8000`、协议相对地址 `//192.168.140.80:8000/...`、本机主机名及 `/api/view`、`/api/media-preview`、`/api/image-jpeg`、`/api/download-output` 代理形式均正确解析到 CAS 与旧目录物理文件且鉴权一致，同时拒绝公网域名／IP、非同服务端口、缺规范目录前缀、非 HTTP(S) 协议及夹带别名的内网 URL。
- 关联全量回归全部 0 失败：运行时与文档 `22/22`、三层空间与角色隔离 `49/49`、全新安装／`v4→v5→v6` 升级与故障恢复 `201/201`（1 跳过，含 `test_install_database_preparation.py` 与 `test_install_department_upgrade.py`）、网关安全与 PR #219 兼容 `109/109`（含 `test_sec_1b1_role_auth.py`、`test_sec_1f0_security_audit.py`、`test_proxy_transport.py`）、上传／历史／素材隔离与路径审计 `96/96`（3 跳过，含 `test_history_isolation.py`、`test_task_history_isolation.py`、`test_feature_flags.py`）。

<a id="media-cas-v6-phase1-and-v5-qa-20261208"></a>
## 2026-12-08 v5 合流隔离页面验收与 Schema v6 第一阶段（上传去重、旧素材双栈兼容、升级恢复）实现

**状态：三层空间 v5 记为「部分可用」（本地合流基线 `feat/integrate-workspace-v5-pr219` @ `5098fb3` 隔离页面复验全绿）；Schema v6 第一阶段记为「部分可用」（本地分支 `feat/media-cas-v6-phase1` 实现与双端验收通过，待复核），第二阶段（大包流式迁移与中断恢复）记为「未开始」。** 本轮未推送 GitHub、未合并 `main`、未提升 `VERSION`（`2026.11.3`）、未发布正式版、未操作生产数据、0 付费模型调用、0 自动物理删除媒体。

**一、v5 合流核对与隔离页面复验（`feat/integrate-workspace-v5-pr219` @ `5098fb3`）。**
- 核对相对 `e28c074` 全部改动文件清单与合并历史，确认 0 冲突标记、完整保留 Codex PR #219 营销／图层／视频能力。
- 在隔离 CPython `3.14.6` 实例（`127.0.0.1:8012` / 上游 `3012`）实操验收：① `deptmgr` 清空并重复清空与正文共图的部门公共画布封面、切回正文图再清空均 HTTP `200`；② `member_b` 只读打开部门公共智能画布（0 `PUT`），两张正文图片（蓝／绿）均以 HTTP `200` 完整渲染，外部封面拒绝（HTTP `404`）；③ `sysadmin` 清空公司公共画布封面后跨部门成员 `member_c` 仍正常查看公司正文图（HTTP `200`）且设计部图片返回 `404`；④ 核对隔离库最终态三张正文图 `ref_count` 均为 `1`，全程 0 控制台异常。

**二、Schema v6 第一阶段核心实现（基于 `5098fb3` 切出分支 `feat/media-cas-v6-phase1`）。**
1. **连续版本化迁移与 6 处注册表统一对齐**：新建 `enterprise/migrations/media_cas_v6.py`（`ice_media_cas_v6`，`5 → 6`，创建 `media_blobs`、`media_logical_refs`、`archive_import_sessions` 及 7 个索引，内嵌 v2.2 表级 `CHECK (NOT (status IN ('finalizing', 'completed') AND cancel_requested_at IS NOT NULL))`；绝不修改 `v1..v5` 校验和），同步对齐 `enterprise/fresh_install.py`、`enterprise/ops/update/mvp.py`、`enterprise/install_upgrade.py`、`enterprise/release/release_builder_v2.py`、`tools/build_release_manifest_v2.py` 与 `tools/check_development_runtime.py`。
2. **独立共享媒体核心包 `enterprise/media/`**：
   - `paths.py`：统一逻辑 URL 规范化、目录穿越与 Windows 设备名拦截、单／二次编码 `/.blobs/` 硬拦截与 `.blobs` 路径判定；
   - `drivers.py`：`BlobStorageDriver` 协议与 `LocalCasDriver`（不可变 `UPLOAD_ROOT/assets/.blobs/h01/h23/<sha256><ext>`，流式 `.blobs/.tmp/*.part` 算 SHA-256 + `fsync` + 按哈希分片锁 + Windows NTFS 创建型 `os.link` 原子发布，`finally` 零 `.part` 残留）；
   - `resolver.py`：双栈只读解析（`media_logical_refs JOIN media_blobs` 优先，支持软删但保留有效 `resource_scope_grants` 副本可读，未命中安全回落既有目录，未升 v6 绝不静默建表）+ `CasFallbackStaticFiles`（保留 `Range 206`/`HEAD`/`ETag`）；
   - `ingest.py`：流式去重入库（单 `BEGIN IMMEDIATE` 事务写 `media_blobs` + `media_logical_refs` + 兼容写 `user_resource_map`，未升 v6 平滑回落传统写盘）+ 逻辑软删除／恢复（0 物理删除）。
3. **薄装配全量读入口（R1–R9）与上传／导入去重（W1/W2）及权限联动**：
   - `main.py`：`/assets` 与 `/output` 改挂 `CasFallbackStaticFiles`；`output_file_from_url`、`runninghub_local_asset_path`、`local_media_file_by_basename`、`/api/view` 全部薄委托双栈解析（带动 `/api/media-preview` 同 Blob 共享缩略图缓存、`/api/image-jpeg`、`/api/download-output`、`/api/canvas-assets/check|download`、推理参考编码与 `VideoReferencePreparation` 全部兼容 CAS）；`convert_output_to_jpg` 禁止向 `.blobs/` 写入派生文件；`/api/ai/upload`、`/api/ai/upload-base64`、`/api/ai/import-local-image` 与 `/api/canvas-workflows/import` 接入 CAS 去重；AI 生成产物与可变目录 `assets/uploads/`、`assets/library/` 维持原有独立落盘。
   - `enterprise/gateway.py`、`enterprise/interceptors.py`、`enterprise/policies/workspace_scope.py`、`enterprise/workspace_api.py`：三重硬阻断 `/.blobs/`（含管理员与编码变体）；`can_access_resource` 优先识别 `media_logical_refs` 独立生命周期并与 v5 `has_explicit_resource_grant` 协同；`admin_handover_user` 同步交接 `media_logical_refs`。

**三、Python `3.14.6` 回归（452 项通过／0 失败）与 v6 隔离页面实测。**
- `tools/check_development_runtime.py`：`Release-aligned development runtime: OK`；`tools/check_docs.py`：`ok: true`（0 错误）。
- `enterprise/tests/test_media_cas_v6_phase1.py`（**9/9 通过**）：全项验证 A1–A4（全新 v6 安装、`v4→v5→v6` 连续升级、`v5→v6` 升级同 `schema_sha256`、未预置拒绝、普通启动零改表、迁移／启动／健康检查失败恢复 v4）、B1–B2（R1–R9 双栈含 `Range 206`、共享缩略图缓存、防写 `.blobs/` 与可变目录安全）、C1–C3（上传与工作流导入 6 次同图仅 1 物理块、多租户隔离、软删与恢复、v5+v6 个人副本联合留存、网关三重拦 `/.blobs/`、Windows NTFS 10 并发上传同 2 MiB 文件 0 `PermissionError`／0 `.part` 残留）。
- 关联全量回归：**452 通过 / 0 失败 / 3 跳过**（运行与文档 22、三层空间与角色 49、安装升级恢复 175、网关与 PR #219 兼容 102、上传／素材隔离与路径写入审计 95 + 新增 v6 第一阶段 9）。
- **隔离浏览器实测（`127.0.0.1:8013`，由 `11.3 v4` 连续升至 `v6`）**：`member_a` 打开 `11.3` 旧画布渲染存量旧图 HTTP `200`；`member_a` 与 `member_b` 先后通过真实页面上传完全相同的 PNG，分别生成独立 `logical_url`（`ai_ref_23636aa38bf6.png` 与 `ai_ref_661209ef6d44.png`）且均 HTTP `200` 渲染；`member_b` 访问 `member_a` 的地址被拒（HTTP `404`）；`sysadmin` 直访 `/assets/.blobs/...` 与 `/assets/%2eblobs/...` 均被拒（HTTP `404`）；实查隔离库与磁盘：`media_blobs` 精确 1 行、`media_logical_refs` 精确 2 行、`.blobs/` 精确 1 个物理文件（499 B）、`.tmp/` 0 残留、`assets/input/` 0 重复落盘，全程 0 控制台异常。

<a id="workspace-v5-cover-sync-and-v6-v22-20261208"></a>
## 2026-12-08 三层空间 v5 封面共图授权回归窄范围修复与 v6 设计 v2.2 修订

**状态：三层空间 v5 记为「部分可用」；v6 记为「未开始」。** 本轮仅在本地集成分支 `feat/integrate-workspace-v5-pr219`（基于 `46932ad`）针对 Codex 本机复验指出的两项具体问题做窄范围修复、复验并打包交回，未推送 GitHub、未合并 `main`、未改动 `VERSION`（`2026.11.3`）、未发布正式版、未触碰生产数据、未触发付费模型调用。

1. **问题 1（公共画布正文图同时用作封面，清空封面误撤正文图访问权）**：
   - **根因**：`e314524` 中 `enterprise/workspace_api.py` 的 `set_canvas_cover` 仅以 `{old_cover_url}` 与 `{cover_url}` 做差量回收，未聚合整张画布正文仍有效的媒体引用；当正文图片同时被设为 `enterprise_cover_url` 并公开后，公开克隆按集合去重仅授予 `ref_count=1`，随后清空或替换封面会将该图片误判为移除并把 `ref_count` 减至 `0`，导致同部门／全公司成员看到裂图。
   - **窄范围修复**：在 `enterprise/workspace_api.py` 统一新增 `_extract_canvas_media_urls(doc)`（委托 `enterprise.interceptors._extract_local_resource_urls` 做查询串、URL 编码与 Comfy 文件字段规范化，并排除 `logs`、`active_tasks`、`pending_tasks` 瞬态键）；`clone_canvas_snapshot` 与 `set_canvas_cover` 统一使用整张画布有效引用集合，`set_canvas_cover` 在 `document_lock` 内计算修改封面**前后整张画布**的媒体集合并调用 `ws_scope.sync_resource_scope_diff`。
   - **先红后绿验证**：在 `enterprise/tests/test_workspace_scope_v5.py` 新增 `test_public_canvas_cover_changes_sync_whole_canvas_media_grants`，改前在 Python `3.14.6` 下精确复现失败（`AssertionError: assert 0 == 1`，清空共图封面后 `ref_count` 被误减至 `0`）；改后全部场景通过——涵盖部门与公司公共画布共图清封面、query 变体共图、smart-group `runs` 产物共图、替换外部封面（正文→Z→重复 Z→W→回正文→外链）、叠加第二公共对象后重复清空幂等性、瞬态 `logs` 不误保旧封面、物理文件完好保留。
2. **问题 2（v6 设计 v2.2：明确「画布已写入后」取消规则并持久化取消意图）**：
   - 在架构设计文档（v2.2，§3.2、§3.2.1、§3.3 DDL、§5.3、§5.3.1、§6 E4）引入持久化不可逆提交屏障状态 **`finalizing`** 与独立取消意图列 **`cancel_requested_at` / `cancel_requested_by`**，并加表级 `CHECK (NOT (status IN ('finalizing', 'completed') AND cancel_requested_at IS NOT NULL))`；
   - 写画布 JSON 前须在 `BEGIN IMMEDIATE` 原子完成 `committing → finalizing`（条件 `cancel_requested_at IS NULL`），并移除原 v2.1 中“写完画布后、提交 SQLite 前再响应取消”的矛盾检查点；
   - 跨过 `finalizing` 屏障（含画布正在写盘与已写入、尚未标 `completed` 窗口）后，`DELETE` 取消一律返回 `409`（`ARCHIVE_IMPORT_FINALIZING_NON_CANCELLABLE` 或 `ARCHIVE_IMPORT_ALREADY_COMPLETED`），绝不先报告取消、重启后又完成；
   - 崩溃重启扫描严禁把 `cancelling` 覆写为 `interrupted` 丢意图：`cancelling`（`cancel_requested_at IS NOT NULL`）直接清暂存并收敛为 `aborted`；仅 `finalizing`（`cancel_requested_at IS NULL`）且固定路径画布已原子落盘时走 Finalize-Only 收敛 `completed`（若崩溃在 `os.replace` 前则降级 `interrupted` 允许重试或取消）。
3. **Python `3.14.6` 复验汇总**：
   - `tools/check_development_runtime.py`：`Release-aligned development runtime: OK`；
   - `tools/check_docs.py`：`ok: true`（0 错误）；
   - v6 v2.2 `archive_import_sessions` DDL 内存 SQLite 校验：表级 `CHECK` 约束成功拦截携带 `cancel_requested_at` 的会话向 `finalizing` / `completed` 跃迁；
   - 四批共 **348/348 项 Python `3.14.6` 测试全部通过（0 失败）**：运行时与文档 `22/22`、三层空间与角色隔离 `49/49`（含新增共图清封面综合测试）、安装升级与恢复 `175/175`、网关边界与 PR #219 兼容 `102/102`。

<a id="workspace-v5-codex-review-fixes-20261207"></a>
## 2026-12-07 三层空间 v5 复核修复、正式安装升级接线、隔离浏览器验收与 v6 设计修订

**状态：三层空间 v5 记为「部分可用」（隔离自动化、Python 3.14.6 复验与隔离浏览器验收已通过，待 Codex 源码包复核及后续合并／正式包验证）；v6 记为「未开始」。**

**工作基线与范围。** 开工基线确认在集成分支 `feat/integrate-workspace-v5-pr219` 的 `bf30f607d229afe84b9656da40dd8163d8b4900f`（已合入 Codex `e28c074` 全部营销、图层与视频能力；`main` 仍为 `d821098`，`VERSION` 保持 `2026.11.3`，本地合流不代表 GitHub PR #219 已合并）。本轮未推送远端、未合并 `main`、未发布正式版、未触碰生产数据、未自动物理删文件、未触发任何收费模型调用。

**一、四项已复现问题（先补失败复现测试，再修复并通过回归）。**
1. **个人角色副本独立留存**：复现 `test_personal_character_copy_retains_independent_media_access_after_source_revoked_or_author_changed` 改前失败（`unavailable_images == 2`）。修复在 `enterprise/policies/workspace_scope.py` 利用既有 Schema v5 表 `resource_scope_grants` 为个人副本建立 `scope='personal', department_id=owner_user_id` 独立持久授权（零 DDL 变动，不改 `user_resource_map` 原所有者，不向无关成员开放，并支持部门管理员只读巡检下属副本与离职交接转移 `transfer_personal_resource_grants`），同步覆盖 `enterprise/characters.py` 与 `enterprise/workspace_api.py`（个人画布克隆与资产沉淀）。
2. **公共角色更新与撤下幂等授权**：复现 `test_public_character_save_and_revoke_uses_idempotent_diff_grants` 改前失败（幂等重放或多次保存后 `ref_count == 2`）。新增 `ws_scope.sync_resource_scope_diff(old_urls, new_urls, ...)` 统一按实际活跃媒体集合差量增减，并修正 `Characters.save()` 更新已有公共角色前误以无贡献者上下文拦截贡献者本人编辑的问题；`workspace_api.py` 的自定义封面与重复资产沉淀同步改为差量/幂等保护。验证公共撤下后无副本成员立即失权、有副本成员保留访问、底层物理文件完好保留。
3. **制作过程历史输入快照准确回放**：复现 `testSmartReadOnlyHistoricalInputSnapshotStability` 改前失败（`smartReadOnlyReferenceImagesFor` 丢失原提交图并混入 `later_manual.jpg` 与重连新上游）。在 `static/js/smart-canvas.js` 中由 `attachRunMeta` / `createLayerResultNode` / `showDirectLoopRoundPreview` 冻结不可变 `submittedRunInputRefs` 与 `submittedRunPromptRefs`，`disconnectConnections` 与 `clearDetachedRunInputRefs` 清理前先通过 `preserveSubmittedRunInputSnapshot` 保护历史快照；新增 `smartReadOnlyReferenceSnapshotFor(node)`，有快照时绝不混入 `manualInputRefs` 或当前上游产物，仅在历史快照缺失时回退上游并展示 `.ro-inferred-badge`「推断参考（历史未存快照）」。
4. **v5 正式安装、11.3 升级与故障恢复接线**：复现 `test_v5_install_upgrade.py` 改前失败（`fresh_install` 报 `INSTALL_DATABASE_CONTRACT_UNSUPPORTED`，`mvp._database_update_plan` 报 `SYSTEM_UPDATE_DATABASE_MIGRATION_PLAN_INVALID`）。统一将 `enterprise/fresh_install.py`、`enterprise/ops/update/mvp.py`、`enterprise/install_upgrade.py`（`SUPPORTED_SCHEMA_VERSIONS` 改为由 `mvp.RELEASE_MIGRATIONS` 动态派生）、`enterprise/release/release_builder_v2.py`、`tools/build_release_manifest_v2.py`（`--database-schema-version` 增加 `5`）与 `tools/check_development_runtime.py` 对齐至 `workspace_scope_v5.release_registry()`。验证：`v1..v4` 迁移校验和零改动、普通 `db.init_db()` 不在 v4 库上静默建表、`check_instance` 只读报错不改库；全新 v5 安装、11.3（v4）预置注册表升级 v5 并回填个人空间、迁移校验失败回滚 `FAILED` 恢复 v4、目标启动失败/健康检查失败 `ROLLED_BACK` 还原 v4 备份并重启原版本全部通过。

**二、隔离环境真实浏览器验收与同步修复 3 处页面缺陷。**
在独立临时目录与端口（`127.0.0.1:8010` / `3011`，零触碰项目与生产数据，空 `api_providers.json` 杜绝收费调用）预置 5 类测试角色（`sysadmin`、`deptmgr`、`member_a`、`member_b`、`member_c`）、两类公共画布、带冻结快照与无快照历史节点、PR #219 多图层节点与公共角色，经真实浏览器逐项操作：
- **初轮发现并当场修复的 3 处页面问题**：① 只读公共图层节点点击 `#roLayerPanel` 报 `ReferenceError: smartPreviewMediaUrl is not defined`（`smart-canvas.js:12325` 改为 `smartPreviewImgHtml` 并补 VM 渲染单测）；② 首页画布列表切至「本部门 / 全公司」时 `autoLayoutNulls` 自动发 `POST /meta` 触发 403 弹“保存失败”（`canvas-list.js:521/972` 改为仅个人可编辑画布持久化）；③ 「角色造型室」更新与删除公共角色未透传 `scope`/`department_id` 报 404（`character-studio.js:516-596` 补齐透传与元数据保留）。
- **复验全绿结果**：① 五角色三层空间与组织树权限严格隔离；② 部门公共智能画布与公司公共普通画布均只读进入、零 `PUT /api/canvases/*`、零任务恢复、缩放平移正常、节点禁拖、`n_gen` 仅显示原提交参考图（不含干扰 `qa_later_manual.png`、无推断标记）、`n_legacy_nosnap` 显示「推断参考（历史未存快照）」、`n_layer_ro` 正常展开 `#roLayerPanel` 2 个图层与缩略图、「一键做同款」克隆个人可编辑副本且图片全部 200 加载；③ 公共角色经 `member_b` 制作个人副本、`member_a` 在造型室连续保存 2 次（`revision` 1→2→3）并撤下、`sysadmin` 将 `member_a` 调至市场部后，实查隔离 SQLite：`department/dept_design` 的 `ref_count == 0`、`personal/u_b` 的 `ref_count == 1`、`user_resource_map` 所有者仍为 `u_a`、物理文件完好，`member_b` 副本两张图页面 HTTP 200 渲染，`qa_char_v2.png` 返回 404，`member_c` 全部返回 404；④ `member_a` 个人画布验证 PR #219 图层浮层（3 层显隐与全屏编辑）、智能改图打开退出、文字编辑侧栏打开退出、参考图端口 `+` 菜单均正常，0 个未捕获控制台错误。

**三、Python 3.14.6 完整复验（含首次调用失败与重测留痕）与 v6 设计 v2.1 修订。**
- **固定运行时校验**：使用本机独立隔离 `Python 3.14.6`（`ICE-Review-Workspace\.venv-cp314`），`tools/check_development_runtime.py` 返回 `Release-aligned development runtime: OK`；`tools/check_docs.py` 返回 `ok: true`（156 文档／874 本地链接／0 错误）。
- **首次调用异常与重测记录**：初次调用 pytest 传入未预先创建的 `--basetemp` 父目录导致 `FileNotFoundError`（setup error），以及首批批量脚本误写 `test_shared_canvases.py` 导致 `exit=4`；两份原始错误日志均原样留存于交付包 `test_logs/` 目录中。修正目录与实际模块名后完整重跑如下，全部 0 失败：
  - 运行时与文档契约（`test_development_runtime.py`、`test_documentation_contract.py`）：**22/22 通过**；
  - 角色副本、公共授权与三层空间隔离（`test_workspace_scope_v5.py`、`test_characters.py`、`test_ownership_isolation.py`）：**48/48 通过**；
  - 全新 v5 安装、11.3 升级、迁移失败与启动／健康检查失败恢复（`test_v5_install_upgrade.py`、`test_department_release.py`、`test_versioned_release_snapshot.py`、`test_install_mvp_1.py`、`test_install_upgrade.py`、`test_data_mvp_1.py`、`test_update_mvp_1.py`）：**175/175 通过**；
  - 网关安全边界、部门治理与 PR #219 图层／文字兼容（`test_sec_p0_browser_boundaries.py`、`test_canvas_workspace.py`、`test_department_governance.py`、`test_canvas_layers.py`、`test_image_text.py`）：**102/102 通过**；
  - 独立前端 JS 单元测试：**66/66 通过**（另 3 个实机服务/浏览器脚本 `test_canvas_persistence.js`、`test_seedream_dual_source_ui.js`、`test_video_model_choices.js` 跳过，未纳入离线单测）。
- **v6 设计修订（v2.1 · 未开始编码）**：补清「画布写完、任务尚未标完成」崩溃时通过预绑定固定 `result_canvas_id` + Finalize-Only 收尾防重复创建规则；补清「`committing` 执行中取消」经 `cancelling` 协作通知后台 worker 检查点停止并关闭全部句柄后再清理暂存转 `aborted`；将生产默认上限调整为 `8 GiB` 单包上传／`12 GiB` 总展开并叠加双分区预留动态封顶，将原约 `4.83 GB` 大包列为 Phase 2 强制实测验收项；明确本批不增加抢救性部分导出开关。最新代码 Bundle／补丁、完整清单、Python 3.14.6 日志与页面截图已统一打包交付 Codex 复核。

<a id="new-device-closeout-20261204"></a>
## 2026-12-04 新机 Photoshop 验收与工程收口续批

负责人已实机确认图层节点导出的 PSD 可在 Photoshop 打开，截图显示独立的图像与文字栅格层。该样本的打开验收通过。负责人批准继续 CI／环境／错误提示收口，随后验收图层与文字效果，再推进商品替换。

新机实际成功回执包括 `qwen3-vl-plus` 文字定位、`seedream-v5.5/layer-decomposition` 拆层及 `gpt-image-2`、`seedream-v5.5` 图片生成，按平台记录的创建至完成耗时为 16.82、51.83、156.87 和 36.75 秒。原任务及用户产物保留。开发环境缺少业务迁移时曾在来源预检返回 `DEPARTMENT_SCHEMA_UPGRADE_REQUIRED`，已通过仓库版本化迁移与一致性备份补齐 Schema 4。

原六项 CI 失败已在本地修复并复验。任务恢复与凭据测试采用已维护视频型号，保留真实请求校验和拒绝行为。Comfy 隔离脚本装配真实输出组件。写入审计补录内存编码和自有媒体探测临时文件。发行组件清单补齐 ag-psd 三个文件及当前第三方目录说明；导出库固定 LF checkout，清单哈希绑定 Git 中的规范字节，避免 Git 换行设置导致跨设备／源码 ZIP 校验不同。来源预检的对象错误转换为可读消息，三个入口统一刷新脚本版本。开发工具增加显式新库初始化与只读实例检查，已有库不会被初始化覆盖。

**默认模型按即梦对齐。** 负责人最新要求直接采用即梦对应功能的模型，停止大范围模型优劣比较。2026 年 12 月 4 日只读核对[即梦公开首页](https://jimeng.jianying.com/ai-tool/home)及该页公开的图片模型配置，确认 Seedream 5.5 对应 `high_aes_general_v55`，Seedream 5.0 Pro 对应 `high_aes_general_v50p_large`，两者声明图片编辑、空提示词编辑、自定义比例编辑等能力；12 月 2 日既有官网画布核对也记录了 5.5／5.0 Pro 菜单。项目现有贞贞 API 分别使用 `seedream-v5.5`、`seedream-v5-pro` 别名，方舟现有原生 5.5 型号为 `doubao-seedream-5-5-261028`。营销图片默认沿该 Seedream 路线，拆层使用 `seedream-v5.5/layer-decomposition`，改字、普通局部改图和多尺寸默认 5.5；5.0 Pro 为已有相应能力时的同系列候选。官网内部请求 Key 与项目供应商 API 别名各按其真实协议使用，不互相填入接口。

文字识别内部型号在当前公开页面没有披露，保留现有 `qwen3-vl-plus` 识别接线，不声称它与即梦同款，也不追加横向模型测试。[方舟图片 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)声明 5.5 有拆层富文本 OCR，但当前贞贞拆层回包会丢弃 OCR／布局字段，不能只改型号冒充已接入同款文字识别。后续营销功能按对应已确认模型接入，验收聚焦请求、参数、操作流程及必要样本，不再围绕大量候选排序。当前即梦内置浏览器读取连续超时，因此本次官网依据是当前公开配置与既有画布核验记录，未将连接尝试写成已实操新菜单。

**选择与历史。** 复用 `model-picker` 的纯选择函数，只处理已启用且经过该功能能力过滤的型号，配置缺 Key 的普通渠道不优先。新任务使用对应 Seedream 功能默认，不自动回退 GPT／Gemini 等其他系列，不继承原图生成时无关的型号；已有明确的编辑草稿／设置保留原选择，旧任务仍查询原编号与渠道。文字识别与改字的模型统一置于折叠设置，主面板直接识别／编辑；局部改图先显示当前模型，展开后可更换。缺对应默认时显示明确的未选择状态，手动选择第一个可用型号也能正常生效，避免原生下拉框视觉默认与请求状态不一致。无新增 SDK、凭据来源、供应商或自动重试。

**单次真实对照。** 本轮另用已有源图在独立验收画布提交恰好一次 `gpt-image-2.5-sunburst` 原生蒙版编辑，49.11 秒成功，实际返回 1024×1536；原图仍为 790×1405。复核准备截图与提交坐标发现，本次测试选框为横向 51.3%～61.5%，没有覆盖预期的右侧文字；该次不能作为局部保真或型号优劣的有效对照，不用于默认模型排序。人物细节与画幅变化作为原产物事实保留。随后在稳定视口下以真实鼠标重新验证横向 62%～97%、纵向 32%～87% 的目标选框，坐标与预期一致，该项不提交生成。原任务结果已按原编号恢复并保存，没有第二次提交。同 Key 时段聚合用量差为 15.0，沿既有换算约 0.2025 元，仅为费用观察，不能作为逐任务精确账单。

**本地回归。** 固定 CPython 3.14.6、锁定核心依赖、独立锁定测试工具。完整企业套件初次 2710 通过、50 失败、23 错误、64 跳过，另有 12 subtests 通过。73 个失败／错误由 Windows 测试中转路径过长和缺少固定上游 Git 对象引起；改用短临时目录并取回精确对象后，原 73 项全部通过。合并两次执行为 2783 项通过、64 跳过，不能写成一次全绿运行。跳过涉及需显式启用的安装／真实发行资产、符号链接权限及可选分割等条件。首次与复查 XML／日志留在新机私有工作目录，未提交。新增默认模型后七个受影响前端脚本单独通过，含保留旧识别型号、按功能初选、透明能力、缺 Key 及自定义型号兼容。 关联图层、文字、请求契约、初始化、原 CI 回归与文档共 180 项通过，失败任务更换模型并显式确认重试的行为另作最终复核；文档检查为 156 文档／872 本地链接通过，运行实例预检通过。最后追加 LF 字节绑定检查 4 项及 PSD roundtrip 通过；无推荐配置时的显式选择另经七个前端脚本与真实页面零收费复核。

**页面验证。** Browser plugin not available，沿现有 Playwright／Edge，在本机 8000 根首页进入无限画布与独立验收画布，原真实结果恢复并保存。新默认、设置展开／切换、草稿保存重开在 1440×1000 与 860×900 视口核验，窄窗口设置未越界，无相关控制台错误。用户原画布的验证写入在浏览器内隔离，收费任务 POST 为 0。该页面检查验证功能默认与操作流程，后续不开展大量模型对照。远端 CI 以本批提交后的 PR #219 Head 为准，仍未合并、发行或操作生产。

<a id="cumulative-pr-handoff-20261204"></a>
## 2026-12-04 累计开发 PR、异步保存核对与跨设备接续

**业务状态：部分可用。** 图层与文字编辑的真实操作已有可用样本；复杂服装保真、独立人物遮挡与自然融合仍未达标，文字识别速度仍波动。交互可用，生成效果未达标，因此该功能对业务而言仍未完成。MKT-04～07 的专用营销流程不因现有菜单、模板或视频底座而记为完成。

**保全范围。** 本轮负责人明确要求检查长期累计分支、整理并创建 GitHub PR。核对远端 main 为 `d8210980d5c773ff91798cac20e8cfb5c14ee92b`；开工分支为 `codex/zhenzhen-video-compat-20261126`，原 Head 为 `bb15ab07b3f90c927fed58bd7013d6cf628866f5`，相对 main 有五个保全／验收提交。另有 47 个修改和 17 个新文件，开工先保留本地差异与副本；其中 `canvas.js` 还有不产生文本差异的换行状态。PR 同时包含供应商／视频、资产兼容、创作候选、图层／智能改图／文字／多尺寸的累计源码，不能只按分支名理解为视频修改。完整最终文件与提交清单以 PR Diff 为准，不再新增第二套源码状态表。

**本轮最小修正。** 独立审查复现两处旧操作写回：Node 在等待合成绘图期间被 Undo 重建同 id，旧保存会找到新对象；全屏合并／保存等待解码时关 A 开 B，旧操作动态读取 B 的节点与文档。分别在原 Node 固定对象／草稿、在原 Editor 固定来源／文档及打开代次；上传后宿主仍核对节点与画布，旧操作不再关闭或修改新窗口。不新增任务、数据库或供应商逻辑。原 Interactions／Editor 以真实方法和延迟绘图验证撤销、较新草稿、跨窗口及正常保存，Marketing／NodeSmartEdit 和 JS 语法检查通过。

**累计验证。** 使用项目固定 CPython 3.14.6，运行时核对通过；Node 为 24.16.0。选择相对 main 改动涉及的 29 个 Python 模块，首次 506 项中 502 通过、4 失败。两项请求用例仍断言旧版缩图或旧参数，现分别验证限制内原尺寸／PNG／原字节直传及精确 5 Pro 的 `output_format=png`。另两项缺可选 numpy；仅在外部测试目录安装锁定的 2.5.5，应用核心依赖与运行环境未更改。原失败项、图层入口及两个需后端输入的前端入口共 29 项复核通过；新增的 Editor／Interactions 与相关节点脚本通过。31 个受影响 JS 脚本通过 Python 装配或独立 Node 执行覆盖，40 个运行时 JS 语法通过。初次与复核 XML、源码差异副本保存在私有验收资料，不能据此声称真模型全型号或正式部署通过。本轮无新增收费模型调用。

**必须保留的实现与规则。** `canvas-image-text`、`canvas-layer-popover`、`canvas-node-references`、`canvas-node-smart-edit` 及各 CSS／i18n／测试，`providers/image_text.py`／`qwen_ocr.py` 与已有 LLM 任务接线必须随完整源码保存；不能只拷贝 `smart-canvas.js`。新增营销只装配智能画布，普通画布只保留原能力与共享兼容。自动画幅包裹内容且不能拖出；拖白框改成手动后才允许明确拖出，原图与变换不重新缩小；徽章随节点缩放，浮层列表保持可读。透明结果验证真实 Alpha，不以旧 Alpha 硬贴；5.5 输出适配模型有效像素范围，保留原生结果，不生成后强缩回原尺寸。贞贞／方舟能力分开，官方 OCR 模块只是未启用候选，不设百炼默认、不要求新 Key；未知受理只查原任务，不自动重投。

**新设备接手。** 先拉取本 PR 最新 Head，而非旧保全 SHA、main 或 VERSION 指向的 11.3；先读 CURRENT、CODEX_WORKFLOW、CODE_BOUNDARIES、ARCHITECTURE 与唯一路线图，再核实际运行代码。固定 Python 与运行时锁保持；测试工具单独安装，可选本地分割还需相应依赖及模型文件，未随源码提供权重。Git 不包含业务画布、素材／输出、原任务数据、私人验收目录、运行环境或凭据；需按原私有备份／迁移流程恢复，Windows 加密凭据可能需管理员重新配置。开发预览与源码目录不是同一份运行副本，换机后端口、启动配置、登录／权限及真实模型可用性均须现场确认，不复制含 Key 的临时脚本到公共仓库。

先在新设备以不收费操作验证上传、图层两种画幅、移入移出、显隐／历史／重开、文字草稿和参考图连线；需要恢复旧任务时读取原编号。现有创作模板样图、标记示例视频与 ag-psd 的来源记录随累计分支保留，示例媒体的再分发许可仍待确认；ag-psd 保留 MIT LICENSE／SOURCE。没有创建正式安装包、进行 Photoshop 原生导入验收或目标设备验收。GitHub 审查／CI、正式发行和生产分别记录，PR 创建不表示自动合并或部署。

**下一步仅按原顺序。** 先让 PR 内容可审查且新设备不丢状态；随后图层保真／遮挡／融合、文字效果／速度、商品替换。正式版本仍为 v2026.11.3，本轮不升级 VERSION、不发布 Release、不操作生产；PR 最新 Head、创建结果与 CI 以 GitHub 实际页面为准。

<a id="mkt-layer-badge-zoom-20261203"></a>
## 2026-12-03 MKT-01 图层徽章总览缩放续修：可用

**用户实际能做**：右上徽章、全屏与错开的节点删除按钮随画布上的图片一起缩放，不再在总览下挤出小节点；浮层列表保持240px可读宽度。约13%下徽章仍可实际点击展开，连续缩小／放大及大比例收起命中正常。负责人原验收页已刷新，原作品和视口保持。

**原因和对照**：上一轮把用于选框控制点的 `--layer-control-scale` 同时用于徽章尺寸、角落偏移和节点删除按钮，导致按钮恒定为屏幕像素，而节点可以缩得更小。本轮实际核对即梦同一图层节点在61%、35%、20%下的表现：徽章随图片缩小，保持在图内右上角；核对后恢复61%，24节点与40积分保持。本轮不是图层业务或生成链路变更。

**最小修正**：仅移除 `layer-inline-badges` 与图层节点直属 `floating-node-actions` 的逆缩放及偏移补偿，恢复图内6px锚点／38px错位；Node.layout不再把控制点缩放变量写到父节点，自身变量仍服务选框与Hover描边。图层文档、浮层状态、显隐、历史、拖出和普通节点逻辑不变；HTML更新两处缓存键。没有另建缩放系统或新增依赖。

**实际验证**：独立三节点画布 `f4ace84c166149f982839c9988c9588f`（图层徽章缩放验收 · 12月3日），从13%展开列表，滚轮到2.455%再连续放大至约8.6%、29.9%、104%、240.23%。节点内按钮保持随图位置与比例，列表字号／宽度稳定；240%实际点击收起成功。原页面 `ea8ae2842492467a8f6180c4a01fff3f` 刷新后已呈现新样式，前后节点、连线和视口完全相同。截图与鼠标过程见本聊天工具记录；结构化画布读数和本轮改前副本保存在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/node-layer-badge-zoom-20261203`。

**验证与交付**：原 Popover／Interactions 两个定向脚本与Node语法检查通过，独立Review为 `NO_ACTIONABLE_BUGS_FOUND`；复用上一轮图层其余验证，没有重跑整库。本轮无模型请求／费用，不提交GitHub、不更新11.3正式版、不部署生产。下一步负责人在原页面连续缩放验收，再沿原业务顺序推进。

<a id="mkt-node-layer-popover-20261203"></a>
## 2026-12-03 MKT-01 节点图层浮层及右上角按钮间距：可用

**后续更正**：本节“徽章按屏幕尺寸固定布局”只通过了常用／放大比例，未覆盖总览。现已按上节撤回徽章固定屏幕大小，按钮随节点缩放，浮层列表仍独立保持可读尺寸。本节其余列表行为及证据保留。

**用户实际能做**：右上图层徽章切换右侧列表；关闭显示图标和总层数，悬停改向右箭头，打开改向左箭头。未选中节点可直接展开，不会跳全屏。列表从顶层到底层显示缩略图、名称、眼睛；悬停在节点对应位置画蓝框，不改变选中层。点击名称选择图层，眼睛仅切显隐并在必要时选中节点；隐藏行变淡，底图隐藏后露出棋盘格，层数不变。空白单击关闭并取消节点选择，拖动画布保持；自身撤销／重做工具栏不当作外部空白。原自动／手动画幅逻辑保持，图层生成质量仍部分可用。

**对照依据**：负责人 `C:/Users/22259/Downloads/20261203-155535.mp4` 长12秒，738×582，按秒查看列表展开、隐藏底图和收起过程。即梦当前 `23234777-3d5f-45a1-b7e2-6b382bd619e4` 页面实际核对：0 selected 时展开图层2；眼睛隐藏标志后1 selected、浮层仍展开；再次点击恢复，空白单击回到0 selected并收起，24节点与40积分保持。官网公开 `canvas-core.7e509aa7cc.js` 的 LayerListDisclosure 订阅节点／选择状态，作为行为辅证；不据此推断私有服务端。此次无生成提交。页面DOM通道不可用时使用原生浏览器窗口完成鼠标核对。

**原因与实现**：旧徽章两处都绑定 full，原浮动删除节点按钮又占同一右上位置。新增独立 `canvas-layer-popover.js` 负责展示、悬停与开闭，沿 Node adapter 装配；从共享文档逆序投影最顶层在前的 `id/name/thumbnailUrl/visible/bounds` 列表，底层绘制顺序不变，没有第二份可修改图层数据。眼睛沿 Session.action/history、draft/flush/commit 保存；打开状态只作为会话UI状态保留，页面刷新不强行重开浮层。列表不随画布缩放，优先右侧10px、窗口边缘翻到左侧；溢出列表滚动。徽章与全屏按屏幕尺寸固定布局，现有节点删除按钮移至徽章下方8px，删除入口和处理器保持。

**销毁与互斥**：Node 重新渲染时销毁旧浮层，沿同一Session恢复当前展开状态；只保留一个节点列表。点击／拖动按指针位移区分，Hover绘制不占命中区域。全屏、智能改图和日志期间暂停浮层；被遮住的浮层不能抢走日志Esc，日志遮罩同时隐藏节点工具栏与浮层。

**实际页面验证**：独立预览 `ea8ae2842492467a8f6180c4a01fff3f`（节点图层浮层验收 · 12月3日）保留左自动、右手动各两层和一个零层画板。真实鼠标验证未选中展开、顶层优先、悬停红标志出现对应蓝框、眼睛隐藏底图透棋盘格并选中节点、撤销与重做保持列表。隐藏后刷新仍隐藏，重开列表并显示回原图；列表返回后重开画布保留。放大零层画板验证徽章与删除按钮分开、空列表正常；拖动画布浮层跟随且保持，空白单击关闭。日志打开时无浮层／工具栏穿透，Esc一次关闭。最终保留自动节点的列表供验收；源反馈画布 `8ddd04a1131c4d63a62881a0e2c9bf71` 数据未作改写。

**验证与交付**：图层定向入口22项通过；新增 Popover 行为检查覆盖投影不改原顺序、悬停、显隐／撤销、外点与平移、工具栏内操作、Esc与模态暂停、边缘定位及销毁。独立Review修正隐藏浮层拦截Esc后复审为 `NO_ACTIONABLE_BUGS_FOUND`。外部证据集中 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/node-layer-popover-20261203`，有本轮改前副本、公开前端摘录、录屏时间轴和当前画布比较。开发预览已同步，无新模型调用或费用，本轮不提交GitHub、不更新11.3正式版、不部署生产。

<a id="mkt-layer-board-modes-20261203"></a>
## 2026-12-03 MKT-01 两种画幅状态更正：可用

**实际问题与原因**：负责人新录屏指出左侧拖远时外框继续包裹内容、图层留在原节点；右侧才可拖出成独立图片。上一轮从公开前端取得24屏幕像素距离函数，却漏查允许移出的状态前提，将它无差别用于自动／手动画幅，打断自动外框跟随。此前“图层转移可用”覆盖不足，本条更正该结论中的自动移出部分。

**已确认规则**：自动画幅内，移动图层继续扩大／收拢白框，蓝框跟随该层；拖远仍属于原节点。用户拖动白色外框的边或角、实际改变画幅大小后，切为手动画幅；此时白框固定，画外部分可裁切，明确拖离后松手才会变成独立节点。点击控制点但未拖动不会切换状态。沿原历史撤销外框调整可恢复自动状态，文档重开保留已保存状态。

**官网与公开前端证据**：新录屏 `C:/Users/22259/Downloads/20261203-134646.mp4` 长23.17秒：前半段左侧图层远移仍由白框包住，后半段右侧可移出，不能只看移动距离。当前官网两侧选中后均显示为组／图层编辑并提供八个画幅控制点；临时拖动左侧右下白角，白框扩展出棋盘格、图片不被拉伸，操作后撤销并退出选择，原8层外观恢复，节点总数23与积分40保持。正文读取接口超时后改用原生窗口核对，没有新增生成或保留作品修改。

公开 `canvas-data.a4841b108e.js` 的 Fusion 命令计划，对 `detach-layers` 明确校验 `board.sizing !== "manual"` 并报 `Only manually sized fusion boards can detach images`；同文件 `resize-board` 显式设置 `sizing:"manual"`。这是本轮判断两种状态的直接依据；上一轮将另一条 `image.layerBoard` 数据路径与当前两侧表现并列推断，不能取代这条具体校验。代码摘录、原URL相关文件与录屏时间轴保存在本轮外部证据目录。

**最小修正**：Surface 的移出候选条件增加开始时画幅为 manual；自动状态始终走原 Document.reframe，距离再远也不拆出。拖外框切手动、静止层世界位置、历史和保存继续复用现有模块；不增加节点类型、供应商、任务、数据库字段或新模式按钮。adapter.detach 删除自动收拢分支，因为自动状态不应进入该路径。仅更新 Surface／SmartCanvas 和页面缓存，前次原素材保真、异步保护、描边不占尺寸及日志遮罩修正保留。

**项目实操**：新建 `8ddd04a1131c4d63a62881a0e2c9bf71`（图层两种状态验收 · 12月3日）。同一红色贴纸从同一起点拖到同一落点，自动时画板扩张、两层保留；拖回外框收拢。再拖白框扩大画幅，图片不变形；再次按同路径拖贴纸，成为独立图片、原画板剩一层；一次撤销恢复两层，刷新后手动画幅371.392×482.658保持。原底图世界位置／大小最大差 `5.68e-14`，页面无新增脚本错误。实操结束仅重置这个新QA样本为左自动、右手动，便于负责人对照；过程结果保存在 `qa-after-ui.json`，原验收画布 `a8a70fdbd3664e44b6ab4dc377f4aa8c` 的节点、连线和视口逐项保持。

**验证与交付**：原真实 Surface 用例更正自动／手动预期，增加拖白框切手动、撤销回自动及重开保留；独立Review为 `NO_ACTIONABLE_BUGS_FOUND`。定向图层与文档检查结果保存在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/layer-container-modes-20261203/verification.json`；同目录有本轮改前副本、公开校验和尺寸切换选段。开发预览已同步，本轮无模型调用或费用，源码未提交GitHub、正式版仍11.3、生产未部署。下一步由负责人按两种状态对照验收手感；原营销业务顺序保持。

<a id="mkt-layer-transfer-20261203"></a>
## 2026-12-03 MKT-01 图层移入／移出、白框与蓝框：可用；生成质量仍部分可用

**后续更正**：本节此前将明确拖离后的移出同时用于自动／手动画幅，判断错误。当前自动画幅只包裹内容，只有手动设定画幅才允许移出，详见上方“两种画幅状态更正”；本节保留先前排查与实施过程，不能作为无条件移出的验收依据。

**用户现在能用什么**：智能画布节点内支持图层明确拖出为独立图片、独立图片拖入多图层画板；近边调整保留自动／手动画幅的区别，蓝框按图层真实大小显示。自动画幅移出后收拢，其他图层位置和显示比例保持。开发页已实际操作并保留独立样本，不以函数检查代替页面验收。

**交互规则梳理**：

| 场景 | 用户看到的行为 | 对数据的影响 |
| --- | --- | --- |
| 拖节点标题／拖动柄 | 整个节点、内部所有层与连线一起移动 | 只改节点位置 |
| 编辑图层，自动画幅内／附近调整 | 白框按可见内容扩大／收拢，蓝框只跟所选层 | 重定画幅与坐标，其他层世界位置保持 |
| 固定画幅中部分越界 | 拖动时完整预览，松手恢复裁切；蓝框仍显示完整层范围 | 画幅和完整素材保留，没有删除画外像素 |
| 节点内明确拖离画板后松手 | 该层成为独立图片，原画板层数减少 | 是移动而非复制；一次撤销恢复两端 |
| 把独立图片拖到可接收画板 | 接收画板高亮，松手插到顶层并选中，原独立节点消失 | 原素材及可恢复变换信息保留，落点适配画幅 |
| 全屏编辑中越界 | 保留裁切与完整选框，返回节点同步当前层状态 | 本项目全屏不执行外层画布的独立节点转移 |

**官网证据**：负责人新录屏 `C:/Users/22259/Downloads/20261203-110911.mp4` 长13.43秒：2–4秒可见部分越界只裁切，6秒移出预览，7秒贴纸成为独立节点、画板计数5→4；8–9秒拖回后进入画板。当前官网实际拖出红色贴纸复现5→4，随后一次撤销还原五层及原位置；本轮官网拖回尝试没有观察到成功变化，因此拖回依据为该录屏和公开前端，而不冒称这次官网实操也成功。没有触发生成、扣分或保留对官网作品的修改。

**公开前端核对**：当日公开 `canvas-data.a4841b108e.js` 模块743895保留旧图像融合组的 auto/manual 画幅；`canvas-core.7e509aa7cc.js` 模块745823则处理固定 `image.data.layerBoard` 的图层变换，模块845381另有移出、移入几何。移出辅助函数按指针离开画板矩形超过24屏幕像素判定，随画布缩放保持相同手感；不是图层刚有一点越界就拆出。移入辅助函数按接收画幅与来源范围适配、限制落点，不是任何图片都强制放大。core同时公开 attach/detach/transfer 图层动作，canvas-view公开画板接收高亮与移入路径；使用原资源、更新父容器并可撤销。以上同时存在两种数据路径，不能仅凭外框样式认定某节点当前调用哪一个内部函数；本次未逐个追踪所有官网节点的调用方，也没有取得私有服务端实现。

**项目修正**：原 `Board.detach` 已有提取／独立节点实现，但先前固定画幅修改后不再从松手调用。现只在节点内 Surface 装配移出回调；手势按开始时矩形计算屏幕距离，近边继续原画幅逻辑，明确移出时停止外框跟随，返回画板范围可取消移出意图。松手复用原 Document 提取、上传与 canvas adapter，普通图片直接复用素材，旋转／裁切等层生成显示预览同时保存原片段；拖回复用片段而不是累积导出图片。移出后自动画幅沿原 reframe 收拢，独立图片落点仍按收拢前比例计算。悬停与松手共用同一接收目标判断，保留多选、视频、待出图和正在操作画板的拦截。

**稳定性**：画布撤销保存指针按下时原文档／几何，避免只恢复到越界预览；本地解码／上传期间禁用当前画板按钮、撤销、删除和后续修改，避免看似撤销后又被旧导出覆盖。撤销重建同ID画板后，旧对象失败不再按ID写回新草稿。实际页面还发现原2px布局边框被扣入内容宽度，往返后未移动背景也会缩小；改为不占尺寸的outline，白色画板框保持，内容与节点使用相同比例。

**实操与证据**：新建 `a8a70fdbd3664e44b6ab4dc377f4aa8c`（图层移入移出验收 · 12月3日），包含自动／固定两个双层画板与一张独立图片。验证自动靠边扩大、移出收拢、旋转贴纸重复拖回、固定画幅部分越界裁切／完整蓝框、固定画幅明确移出、一次画布撤销、全屏越界及撤销、关闭返回、刷新保持三节点与两端各两层。最终前后回读：未移动背景的世界矩形最大差 `5.68e-14`，原素材、旋转、裁切、翻转、透明度均相同；用户原 `ed11b98563c549f5bca093ecceed43e1` 的四节点、连线、视口逐项一致。浏览器无新增脚本错误，没有付费模型调用。源前后、公开文件／几何选段、录屏时间轴与验证JSON保存在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/layer-transfer-behavior-20261203`。

**检查与交付**：受影响图层21项检查通过，覆盖真实 Surface 指针事件、近边／明确移出／返回／取消、自动收拢、移动保真、一次撤销及异步旧对象保护；四个JS语法检查通过。独立Review发现两处异步写回／撤销问题，已修复、定向复测并最终复审 `NO_ACTIONABLE_BUGS_FOUND`。开发预览仅同步六个前端文件，无供应商、任务、数据库或普通画布变更。本轮仍未提交GitHub、发行或部署生产，正式版11.3。

**剩余业务事项**：本轮修正交互，没有提升模型的服装保真、遮挡补全或自然融合质量。交互可用，生成效果未达标，因此图层生成对业务而言仍未完成。下一步由负责人在保留样本验收手感，再按原图层保真／遮挡、文字效果／速度、商品替换顺序推进。

<a id="mkt-layer-log-overlay-20261203"></a>
## 2026-12-03 MKT-01 日志遮罩与独立图层工具栏：可用

**实际问题**：负责人当前十层画布打开生成日志，顶部图层浮动栏和底部标注／融合输入仍清晰可见，并可盖住遮罩。实际页面复现；日志在 shell 内 z-index86，图层控件挂在 body 的独立 Portal 为150。

**最小修正**：智能画布CSS按 `#smartLogModal.open` 隐藏整个图层 Portal，覆盖日志页、任务页和任务中心直接打开同一弹窗的路径。使用 `visibility:hidden` 保留定位所需的 offsetWidth，关闭自动恢复，避免第一版 `display:none` 在隐藏期间重新布局后导致底栏左偏。沿 adapter 报告原日志状态，暂停图层手势／快捷键，外层画布键盘同样跳过日志打开状态；日志自身按键和Esc保持原处理。没有关闭编辑会话、清空提示词、改动日志／模型调用或重建另一套弹窗系统。

**实操验证**：独立复制当前画布到 `b420aaf7e16747a39c27a72fdbff2ba9`，选中灰色上衣层、输入原融合提示词后开日志，浮动工具栏、标注与融合栏从屏幕及可访问树中隐藏；切到生成任务仍隐藏。QA中按Delete和Ctrl+Z后，3节点、10图层均保持。Esc关闭后选中与提示词恢复。回到用户原 `ed11b98563c549f5bca093ecceed43e1` 验证最终样式：日志、任务切换与X关闭均正常，底栏返回位置正确；融合输入“融合图层后人物自然，光影正确”完整恢复。只读前后比对用户节点、连线、视口逐项相同；没有触发新生成。

**证据与交付**：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/layer-log-overlay-20261203` 保存改前文件、原画布／QA前后文档、检查记录和本轮Diff。既有 `test_canvas_layer_interactions.js` 增补真实键盘处理器的日志保护，`test_canvas_image_text_flow.js` 原日志互斥检查和两个JS语法检查均通过。独立Review及最终visibility复审均 `NO_ACTIONABLE_BUGS_FOUND`。本地预览已更新，未提交GitHub、发行或生产部署；正式版11.3，无新增收费。下一步负责人可在当前原画布继续验收，原营销效果优先顺序保持。

<a id="mkt-layer-auto-bounds-20261203"></a>
## 2026-12-03 MKT-01 节点内自动外框跟随：可用；模型效果仍部分可用

**用户实际变化**：节点内移动图层，白色外框随内容范围扩大／收拢，蓝框继续只标出所选层的完整矩形；不移动其他图层或缩放其原始像素。手动拖画板角点调整画幅后保持该裁切范围，越界图层保留完整选框和源数据。修正上一节把节点内自动外框也固定住的判断。

**当日官网与公开代码依据**：重新查看负责人 `20261203-021027.mp4` 的 0–5.5 秒，当前即梦原画布双击进入内部层操作，拖动大图片后外白框改变、撤销后恢复；官网原素材位置已撤销还原，没有生成。匿名公开页面取得当日 `canvas-data.a4841b108e.js`、`canvas-core.7e509aa7cc.js`：data 模块 `743895` 对 `board.sizing === "manual"` 不自动调整；自动模式按可见图层旋转后范围与最小画幅计算尺寸，纯位置修改可收拢，并把图层／标注原点与节点位置同步换算。core 的 `previewImageFusionEdit` 复用该计算，并向画布发布节点位置与尺寸预览。以上是公开前端行为依据，没有取得或推断私有服务端代码。完整当日 URL、原文件、选段保存在本轮外部证据目录。

**实施**：沿原 Document／Session／Surface／Node／SmartCanvas adapter。可选 `boardSizing` 保留用户手动裁切选择与自动最小尺寸；旧文档未设置时默认自动。拖动从开始时的屏幕坐标和完整文档重算，避免外框改变反过来放大鼠标偏移。文档重定原点时同步节点世界位置，非当前层不跳动；保存和导出沿该完整文档，源素材不重采样。节点几何只由原 adapter 更新实时草稿及连线。Session 历史恢复宽高字段原先不存在的状态，取消／撤销同步外框。

**开发页面真实验收**：新建 `ed11b98563c549f5bca093ecceed43e1`（图层外框跟随验收 · 12月3日），复制负责人反馈的九层文档，原 `11f8e4eb39004714b1bdb4e5ab01c742` 未改写。实操旋转贴纸向左拖出／拖回，外框扩张／收拢；连续两次撤销恢复原外框，重做恢复新框；进入全屏同步新画幅，手动裁切后把贴纸拖出可见边界，图像被裁切但蓝色选框完整，撤销两次回自动模式；关闭回节点、刷新保留九层和新框；再拖动大背景可见外框同步、人物与文字保持原位，撤销恢复。最终服务端回读为 2253×2562，自动最小画幅1689×2484；所有九层素材地址一致，八个非贴纸图层的世界位置差仅浮点误差，原生像素到世界坐标比例保持0.21314387211367672。拖动中间帧由手势处理器检查补证，不冒充截取到原生按住状态的截图。

**检查与评审**：21项图层定向检查通过，新增覆盖边界扩大／收拢、旋转包围、隐藏层、手动画幅、重复鼠标移动无反馈放大、撤销／重做／取消、缺省节点尺寸、实时连线文档和重开；Node语法通过。独立Review定位并修复连线使用旧文档比例和旧节点Undo残留宽度两项，复审 `NO_ACTIONABLE_BUGS_FOUND`。完整源码前快照、页面文档、当日公开文件与检查记录：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/layer-border-feedback-20261203`。

**业务与交付**：本轮只处理图层交互，不新增收费请求；图层保真、独立遮挡补全及自然融合仍部分可用。交互可用，生成效果未达标，因此该功能对业务而言仍未完成。仅同步本机固定预览，未提交GitHub、未发行、未部署生产；当前正式版11.3。

<a id="mkt-layer-artboard-20261203"></a>
## 2026-12-03 MKT-01 固定画幅与图层交互：可用；模型效果仍部分可用

**对用户的变化**：节点内和全屏编辑同一张固定画板，移动图层不再拆出独立节点。闲置／松手时按画板裁切图像，拖动时当前层可越界预览，完整蓝色选框保留真实尺寸；空白部分是深灰透明棋盘格。左右选中同步、隐藏层穿透、四角等比缩放和角外旋转、旋转／翻转、层级、复制、删除与撤销重做、叠图和保存重开沿同一份文档工作。

**已确认的官网行为**：本轮读取负责人 `20261203-021027.mp4`（62.8 秒，联系图保存在本轮证据目录），实际在当前即梦原项目选中图层画板、打开全屏、把贴纸拖到左边界外、确认松手裁切和完整越界选框、撤销恢复原位、切换显隐并返回画布。官网 22 个节点／6 条连线保留；未提交生成或扣积分。拖动中完整预览及新素材导入过程同时以负责人录屏对照，未宣称取得官网私有服务端实现。

**实现**：复用 `canvas-layer-document/session/surface/node/editor`。每层拥有独立裁切容器，移动时只对当前层解除显示裁切，原生像素和负坐标不变；固定框线与选框独立。旋转／缩放写回原几何参数；列表指针拖动超过阈值才捕获，普通点击／眼睛不被拖动吞掉。工具栏在变换期间隐藏，松手恢复。空画板再次导入不重置尺寸。全屏重绘恢复对话框焦点，智能画布外层键盘在图层编辑打开时不处理 Delete 等节点操作。

**开发实例验证**：另建 `11f8e4eb39004714b1bdb4e5ab01c742`（图层画板交互验收 · 12月3日），复用既有八层素材。实际验证节点内拖出／从框外拖回、缩放／旋转；全屏普通选行、列表排序及工具栏下移、显隐穿透、复制、Delete／Backspace 删除和撤销、底图偏移露棋盘格、返回节点；画布选图加入第九层且居中选中。服务端只读核对仍为两个画布节点，1689×2484，八层原 asset 对象逐一保持，第九层关联原参考图。中途发现全屏重绘后 Delete 会落到外层并删画板，已在独立 QA 撤销恢复、修正并实测只删图层；不影响用户原画布。本地上传／资产库沿原导入与同一 Session 接线；本轮新增实际操作覆盖画布选图，未将菜单出现当成三个来源都重新验收。

**证据与检查**：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/layer-artboard-interaction-20261203` 保存任务前增量快照、录屏联系图、初始／操作后文档、验证记录和本轮差异。21 项图层定向检查通过，包含真实 Surface／Editor 处理器的非破坏坐标、透明命中、裁切／工具状态、缩放旋转、排序／删除历史及外层快捷键保护；独立 Review 发现的普通点击捕获问题已修正，最终无可证实新增缺陷。浏览器中间拖动帧的工具栏隐藏由手势状态测试和实现复核覆盖，不冒充逐帧截图证据。最终刷新／恢复及文档检查见本轮验证记录。

**业务与交付**：本轮仅收口画板交互，没有新的模型调用、费用或质量结论。服装保真、独立人物遮挡和融合自然度仍部分可用；交互可用，生成效果未达标，因此该功能对业务而言仍未完成。只同步固定开发预览，不提交／推送、发行或部署；原图、其他作品和来源设置保留。

<a id="mkt-node-smart-edit-20261202"></a>
## 2026-12-02 MKT-01 图片节点智能改图、异步结果与引用联动：部分可用

**现在能用什么**：智能画布所有已有图片（上传、API 输出、改图输出）的常规工具栏可直接进入智能改图；空节点保留左右端口而没有图片编辑入口。聚焦、周围减暗、标记／文字／箭头／画笔、标记标签与局部预览、撤销／重做、单击空白／Esc 退出、平移不退出、重开草稿沿同一组件实施。异步提交另建来源连线输出，输出按住原图对比并可再次编辑；原图不被覆盖。

**真实结果与业务差距**：`canvas_img_a0b8a4decb4c4e58bfffb45399bcd58a` 使用现有贞贞 `seedream-v5.5`，从原页面提交“仅将标记区域内开衫改成酒红色，保留人物脸部、裤子、文字和背景”，约 46.96 秒成功返回原生 `1040×1536`，输出 `/assets/output/online_66057c667fc647f1a038604ce92da8f9.png`；退出编辑不取消任务，原图790×1162仍保留，无生成后缩回。当前现场另有同源成功记录 `canvas_img_d2f91a2b59aa4dfb93d171906c56966a`，单独保留，未将两条记录计为一个任务或无依据认定其触发来源。本轮观察窗口同Key总用量增加213872，按500000配额／点与1.35元／点折合约0.5775元，是聚合观察而非逐任务结算凭证。按负责人现有“合理调用，以测试出结果为重”的授权执行；不自动重试。透明服装保真及独立人物遮挡补全仍未达目标。交互可用，生成效果未达标，因此该功能对业务而言仍未完成。

**已确认的即梦行为**：先看 `20261202-150345.mp4`、`20261202-151258.mp4`，再在既有官网画布选择已有智能编辑结果：入口、放大聚焦、原标记／提示词、工具栏、Seedream5.5／5.0Pro模型说明、空白退出、右上按住对比及左端上下文菜单均由当前可见页面核实。新增实现使用项目自己的组件；本轮未在即梦提交或消费积分。

**实现范围**：`canvas-node-smart-edit.js` 只负责图片节点展示、同源草稿、冻结提交原图、原图对比及近邻空位；共享 `canvas-layer-smart-edit.js` 保留图层默认行为，通过可选展示接口复用标注和提交。关闭后上传完成仍只提交原绑定图片，重新打开另一张图不会串来源。后台结果仍走既有图片任务、画布保存、原ID查询与输出归档；不新增任务表、供应商或权限入口。等待点阵只投影供应商明确返回的百分比，未返回则不编造。模型说明仅扩展共享下拉的可选说明文本。比较与删除按钮错开，切换文字／多尺寸／拆层先关闭节点改图。

`canvas-node-references.js` 管端口菜单与蓝色选择条／左侧抽屉；图关系变更仍由原连线函数处理。左右 +、输出↔输入正反拖动、同向拒绝提示、连线×断开引用、从画布选图和 @ 已连素材优先／画布素材分区均接入同一引用集合；旧视频通过现有媒体类型判断排除，组图原图序号保留，音频不显示破图预览，视频预览移开会停止。范围限 `smart-canvas.html`，未把该入口扩到普通画布。

**验证证据**：原首页进入既有持久智能画布后实际框选、输入、Esc退出／重开；浏览器连接在中断后不可用时继续通过同一个桌面内置浏览器窗口完成实操，未另建模拟页面替代。实测独立等待输出、真实回填与再次编辑、平移保持、端口建下游、断线参考图消失、输入→输出反向拖线、输入→输入拒绝、画布抽屉选图确认后双参考、@选未连素材后第三参考与自动连线。比较按下／释放、冻结提交与关闭重开异步竞态、原生尺寸与固定节点位置、合法方向及序号由定向检查补证；不以此宣称复杂模型效果通过。修订后的最终页面还需负责人审核。

原图／结果／完整任务记录／页面前后画布／报价与账单观察保存在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/node-smart-edit-20261202`。独立Review发现并修复了上传期间切组图串来源、旧视频候选、媒体预览清理及切换营销面板重叠，复审 `NO_ACTIONABLE_BUGS_FOUND`。准确检查结果见同目录 `verification.json`；没有执行不相关全量回归。当前分支 `codex/zhenzhen-video-compat-20261126`、HEAD `bb15ab07b3f90c927fed58bd7013d6cf628866f5` 加既有本地增量。

**后续与交付**：负责人验收节点操作；随后按图层保真／遮挡、文字效果／识别速度、商品替换推进，不越过商品套图／多角度主图／动态海报顺序。当前本地可验收，未提交GitHub、未正式发布、未部署生产，正式版保持11.3。


<a id="mkt-03-hover-dismiss-20261202"></a>

## 2026-12-02 MKT-03 文字侧栏悬停联动与空白退出

**本轮侧栏交互可用，图片文字编辑整体仍部分可用。** 负责人明确不增加生成后缩回 `790×1162` 的处理，只适配模型参数并保留模型实际输出；本轮不改上一节输出尺寸函数、参考图、识别位置或生成流程。

### 先核对实际参考

已查看负责人 `C:/Users/22259/Downloads/20261202-140604.mp4`（17.667 秒）四处帧：文字行 hover 显示垃圾桶及对应区域高亮，移出行控件隐藏。即梦当前原画布文字侧栏中，公开 DOM 的 `group/text-edit` 包含 hover/focus-within ring 与垃圾桶 hover 控制；现场在画布空白点击后，侧栏退出，选中数归零。没有触发识别、生成或会员操作。

### 最小改动与实际验收

`canvas-image-text` 分开维护临时 hovered 与点击／焦点 selected，绘制优先使用 hovered，移开后恢复 selected；关闭销毁高亮内容并清空临时状态，草稿继续用原保存服务。行 hover 和蓝色透明框仅改自身 CSS。SmartCanvas 在原 `shell.onclick` 已排除拖动／框选／节点／控件后，仅左键空白关闭同一组件，不恢复旧视口；缩略导航单独排除，不新建全局手势系统。

从根首页刷新、重开负责人当前七节点智能画布，使用已保存识别的 `smart_ugh93pk3uiio` 图片：

- 原六行依次为“小糯米新品”“软滑舒适”“穿出松弛”、S、&、W，未新增识别。
- 无选中悬停首行出现蓝框、行边框与删除图标，离开后蓝框数量为 0。
- 点击首行后，悬停第二行显示第二行；移开后恢复首行，未改变文字内容。
- 图片内部点击保持侧栏；空白处实际平移 29×20px 后侧栏仍在，图片及面板随视口移动；点击缩略导航也不关闭。
- 空白单击后 panel/overlay 隐藏、剩余 polygon 为 0、编辑模式类移除，原文件名／删除／连线控件 visibility 恢复；随后的右键正确打开正常画布菜单。
- 再次打开保留全部六行；删除 W 后为空，原重置恢复 W，生成按钮回到禁用。最终保留该图片文字侧栏供负责人继续验收。

本轮模型调用 0、图像处理 0；用户七节点及原素材不覆盖。三份受影响 JS 检查及语法通过；独立 Review 首次发现缩略导航被误判空白，已补排除和用例，复审 `NO_ACTIONABLE_BUGS_FOUND`。当前桌面黑夜界面实际显示蓝色描边／透明度，页面非空、无框架报错遮挡；既存 Tailwind 警告及较早根页面加载 MutationObserver 错误分别保留，不报告全局控制台全净。源码前后及核验记录位于 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/text-edit-interaction-20261202/`。本地可预览，本次不提交／发布／部署。

<a id="mkt-03-output-size-20261202"></a>

## 2026-12-02 MKT-03 原图低于输出像素下限的提交修复

**本次尺寸提交可用，图片文字编辑整体仍部分可用。** 负责人原图 `790×1162` 共 917980 像素，低于 Seedream 5.5 的最低输出 921600 像素，差 3620（约 0.39%）。实际浏览器错误来自 `CanvasImageText.requestFor` 调用前端尺寸校验；错误发生在生成请求发出前，非供应商本次拒绝。原图作为输入仍可使用，输出限制不能当成输入限制。

### 文档与修复

只读核对[火山方舟图片生成 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)：当前中文页普通 5.5 输出总像素 921600–8294400、宽高比 1/16–16；5.0 Pro 上限仍为 4624220。最低像素不是宽高分别至少 1280、720。旧工坊当前 `/api/pricing` 对 `seedream-v5.5` 明确声明支持宽高像素、1K／1.5K／2K、最多十张参考。没有将方舟新上限直接扩大到旧工坊，当前保守上限与本次低于下限问题分开。

`canvas-image-text` 仅为无独立输出尺寸设置的文字编辑请求选择接近原比例的合法输出，复用 `CanvasModelPicker.sizeError` 和服务端已有能力；原始图、识别坐标、同尺寸定位 PNG 不缩放，不改变生成节点的显式尺寸。面板提前展示原／输出尺寸，原尺寸合法则原样使用；超出宽高比的素材仍明确拒绝，不裁切。共享校验文案分清过小／过大。未修改普通画布营销入口、供应商配置、任务服务或存储结构。

### 真实页面和结果

从根首页刷新、重开原智能画布及负责人新上传图片，保留“小糯米服装”草稿；面板实际显示 `输出 792 × 1165；原图 790 × 1162`。仅点击一次生成，原任务 `canvas_img_b69eadba563041799fc7705244ab8aa0` 成功，耗时 25.752 秒，返回 `792×1165` PNG `/assets/output/online_b0e90b8b97064193890e6e6ee7dc5d6b.png`，标题准确替换，原图与其他可见文字保留。本次只验证该样本，严格人物／服装像素保真未据此升级；本轮不将最终成图缩回原尺寸，模型归档保持真实原始输出。

现有“测试密钥”来源实际提交 1 张，无新 OCR、自动重试或新渠道。公开报价、原素材、提交前后画布、真实回执与分辨率保存在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/text-edit-size-20261202/`。此前观察工具取的是另一个存量 Key，已明确标注其零增量不适用于本次任务，不声称本次免费；以当前任务实际来源账单为准。

五个受影响 Node 检查、JS 语法和 `git diff --check` 通过；独立 Review 结果 `NO_ACTIONABLE_BUGS_FOUND`。当前预览仍有既存 Tailwind 开发警告及根页面加载时的 MutationObserver 错误，发生在本次改动前，未影响此次实际提交／回填；不报告控制台全净。本轮本地候选已同步预览，GitHub、正式版、生产均未更新。

<a id="mkt-03-qwen3-spotting-live-20261202"></a>

## 2026-12-02 MKT-03 贞贞 Qwen3-VL 真实文字定位与智能画布接入

**图片文字编辑部分可用。** 问题商品图和原海报的文字、位置已有真实结果，选中、修改／清空文字草稿及刷新重开可用；供应商等待仍波动，本轮未新增改字／删字成图验收，不能将侧栏改字当成成图已经修改。

### 按负责人最新指示调整执行方式

下节原生候选 404 后，负责人先明确模型调用只要合理、出结果最重要，再明确费用也以合理和实际结果为重。本轮据此从已知可用的聊天入口验证合适的同平台型号，不继续猜原生路径、不新增服务，也不再为分厘级验证逐笔询问。沿同一记录计数，在开发自设累计 0.5 元及 4 次上游提交内完成；原“最多 2 次、首项失败即停止”是新指示前的阶段条件，不隐去追加调用。

### 已确认的真实方法与结果

采用 [Qwen3-VL 官方 OCR 示例](https://github.com/QwenLM/Qwen3-VL/blob/main/cookbooks/ocr.ipynb)的逐行文字定位请求：返回 `bbox_2d` 矩形和 `text_content` 原文，坐标为 0–999；不是将百炼的 `ocr_options` 塞进普通聊天。旧工坊当前目录及当前 Key 均可列出 `qwen3-vl-plus`，其模型倍率 0.5、补全倍率 10、默认组倍率 1 已只读核价。

| 核验 | 素材与请求 | 结果 | 上游耗时 |
| --- | --- | --- | --- |
| 问题商品图 | 原 `790×1162` WebP，`POST /v1/chat/completions`，`qwen3-vl-plus` | HTTP 200；“小糯米”、S、&、W、“软滑舒适”“穿出松弛”六处及位置完整 | 10.453 秒 |
| 原成功海报 | 原 `1024×1536` PNG，同型号／提示词／参数 | HTTP 200；“秋冬新品”“羊毛针织外套”“¥399”“AUTUMN KNIT”“面料细节”“精致纽扣”六处及位置完整 | 33.688 秒 |
| 智能画布真实入口 | 从首页 → 无限画布 → 独立原图节点 → 营销 → 编辑文字 → 识别文字 | 原任务 `canvas_llm_fd9843f8bac442a5a554bc27035c8c6f` 成功；再次返回问题图六处文字和位置 | 142.734 秒 |

三次原图编码和尺寸保持，未做本地压缩；采用官方示例中适合这两张图的像素上限。位置在独立检查图和实际选中框上逐一核对，原问题图过去缺失的“软滑舒适”本轮两次均返回；没有提供预置答案或人工补进识别结果。两张图的检查图为 `native-audit-prepared/text-spotting-review.png`，只在副本上叠框，原始素材不变。上述三次内容成功不证明任意复杂海报或固定响应时长：第三次明显较慢，不能称速度已收口。

### 项目实现与真实页面

- `enterprise/providers/image_text.py` 仅为已验证的 `qwen3-vl-plus` 增加官方请求格式、输出上限和转换。0–999 矩形按真实约定换算到编辑器的 0–1000 四角；`recognition_source.received_lines` 保留原始文字和矩形。坏 JSON、缺字、倒置／越界框不猜测修复，继续原失败记录；原三个 OCR 型号的请求不变。
- `main.py` 的图片文字业务读取上述结果；Qwen3-VL 即使配置在阿里官方域名也沿其聊天文字定位方法，不误走仅供 OCR 型号的原生任务。普通聊天、图像生成、凭据、队列、持久化和归档职责不变。
- 智能文字面板允许选择已配置的 `qwen3-vl-plus`，更新缺模型提示与该组件缓存键；没有给普通画布新装配。开发预览原贞贞平台 `custom-api-2` 仅追加这一聊天型号，原 Key、地址、图片型号及旧任务保持。
- 原页面真实任务通过一个只允许相同原图／参数的本机审核转发端送往旧工坊，完整上游回包已保存，不是模型夹具。该端严格只转发一次，重复提交被挡在付费请求之前；这只是开发核验工具，不进入产品运行。独立画布 `07dd1b3377cb43c59179c0e7f96177aa` 保留实际结果供审核，负责人原画布未覆盖。
- 页面选中“软滑舒适”时选框与原图文字对应；修改第一行为“小糯米新品”，清空 W 再恢复，关闭编辑器、返回列表、刷新根页面并重开同一画布后，六处结果和修改草稿仍在。只读恢复沿同一原任务，没有第五次上游调用。没有点击图片“生成”。

### 检查、费用与收口

40 项受影响 Python／Node 检查通过，覆盖真实返回格式、坐标换算、原图传递、旧 OCR 请求不变、同任务恢复和官方域名下保留聊天方式。验证使用发行对齐 CPython 3.14.6；原 Runtime 未安装 pytest，按既有 `test-tools.lock` 在独立证据目录加载四个测试工具，不修改交付运行时或全局 Python。只同步五个受影响运行文件；先核对预览前态与源码前态一致、没有运行／排队任务，再重启原 13001／18000 开发服务。

根页面刷新／iframe 重开时仍观察到一条既往已有同文案、未带源码位置的 `MutationObserver.observe` 错误，以及 Tailwind 旧提示。当前实际识别、选框、草稿与重开均未中断；本轮没有据此宣称整个首页控制台问题已解决，也没有将它归因为本次模型适配。

本轮共 **4 次上游提交：候选原生入口 404 一次、Qwen3-VL 成功三次**；当前 Key 费用前后增量约 **0.0133569 元**，与三份实际 Token 用量按公开默认组计价相符，是同 Key 观察值而非逐任务发票。本批已关闭；临时真实核验来源／provider 停用、审核接收端停止，原任务结果仍可读取。现有贞贞平台的新型号选项保留，无新供应商默认设置。

全部原始请求、回包、价格、费用、任务、页面草稿及检查依据保存在开发机 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/ocr-platform-research-20261202`。下一步继续图层保真／遮挡，以及本次文字位置基础上的改字／删字成图和等待速度，再推进商品替换；不能用本轮准确位置代替成图效果验收。

本地开发：已实现并更新预览；GitHub：本轮未提交；正式版：仍为 11.3；生产：本轮未更新。

<a id="mkt-03-workshop-native-audit-20261202"></a>

## 2026-12-02 MKT-03 旧工坊专用文字定位入口真实核验

**图片文字编辑仍为部分可用，候选原生入口不可用。** 既有成功海报及逐行编辑保持；问题商品图没有新的可靠文字和位置结果，本轮不将接口核查当作识别质量修复。

### 已确认的型号与入口

- 从旧工坊当前公开前端 `index-d96797d2.js` 取得其实际导入的 `ModelDetail-bae8828e.js`，再沿其中实际读取的 `/api/models/price?version=` 查询公开配置。版本 `f39d07ef`，共 895 个型号、356 份接口定义；三个专用型号 `qwen-vl-ocr`、`qwen-vl-ocr-2025-11-20`、`qwen-vl-ocr-latest` 均仅绑定三份 `POST /v1/chat/completions` 定义（普通／图片／流式）。接口配置中未找到 OCR 原生服务路径或专用参数；`latest` 的真实版本映射仍未公布。这证明当前公开接法，不证明未公布的所有网关能力。
- [官方 Qwen-OCR 文档](https://help.aliyun.com/zh/model-studio/qwen-vl-ocr)明确提供 `/api/v1/services/aigc/multimodal-generation/generation`，通过 `parameters.ocr_options.task=advanced_recognition` 取得 `ocr_result.words_info` 中的文字和位置。固定日期型号本身适用于该任务；聊天兼容方式不能直接据此认为已启用专用任务。
- [旧工坊万相原生示例](https://gpt-best.apifox.cn/doc-7809777)使用 `/qwen/api/v1/...` 前缀。将官方 OCR 服务路径接到该前缀得到本轮**待核验候选** `https://ai.t8star.org/qwen/api/v1/services/aigc/multimodal-generation/generation`，并未将其写入产品配置或当作已支持入口。

### 授权、请求与实际回包

负责人本聊天另批「0.5 元、最多 2 次识别」。先问题图，只有返回可用原生文字和位置才提交原成功海报；失败计数、不重试、不换路、不回退聊天，不新增供应商或购买服务。费用检查仍使用原旧工坊 Key；Key 没有发往新站、百炼或其他主机。

1. 两张请求事先准备：问题图为原始 `790×1162` WebP／233,020 bytes，原海报为 `1024×1536` PNG／3,239,136 bytes。均保留原编码和像素，不缩放、不压缩；图片只进入本地请求文件和已批准的旧工坊核验。
2. 提交前只读核对当前 Key 可列出日期型号、该型号按 Token 计费、模型倍率 0.15、补全倍率 1.6667、可用组倍率不超过 1、每积分 1.35 元。以每图 10 万输入 Token 和 4096 输出 Token 作保守储备，单次约 0.0433 元、两次约 0.0865 元；这是预算预估，不是已发生费用。
3. 实际在 **2026-12-02 10:59:54（上海时间）** 提交问题图一次。请求使用固定日期型号、`enable_rotate=false`、`max_pixels=8388608`、`advanced_recognition` 和最大输出 4096；没有自由提示词。约 **0.391 秒**返回 **HTTP 404**，错误为 `Invalid URL (POST /qwen/api/v1/services/aigc/multimodal-generation/generation)`，类型 `invalid_request_error`。未取得识别文字、原生位置或请求 ID。
4. 该拒绝发生在候选入口层，不能作为模型识别质量或所有贞贞地址均不支持的证据。按约定停止，**第二张未提交**；没有自动重试、拼接其他路径或回退聊天。

当前同 Key 费用观察增量为 **0 元**；这是聚合读数，不是逐请求发票。最终预算状态与最后读数保存于开发机 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/ocr-platform-research-20261202/native-audit-prepared/budget.json`。本批未使用的第二次额度不挪给其他型号或其他服务。

### 保留证据与下一步

同一研究目录保存公开脚本、完整公开配置、三型号实际接口绑定、两张原图请求、预检价格、原始 HTTP 回包和耗时。核验脚本仅用于这次开发机审核，不进入产品任务、供应商适配或数据库；没有新增产品依赖或改动负责人原任务。本轮产品代码、真实来源配置、原画布及服务进程保持。

下一步应取得旧工坊有效的专用入口及完整请求／回包示例，或先只读核对现有方舟的文字和坐标能力，再决定接法。没有默认启用百炼，也不要求负责人先配置它的 Key 才能继续；早前原生模块只是未启用候选。业务顺序仍为图层保真／遮挡 → 文字效果／识别速度 → 商品替换。

本地开发：仅补真实核验和记录；GitHub：本轮未提交；正式版：仍为 11.3；生产：本轮未更新。

<a id="mkt-submission-native-ocr-20261202"></a>

## 2026-12-02 MKT 图层提交一致性与专用文字定位接线

**图层编辑／自然融合仍为部分可用，专用文字定位当前不可用。** 融合现在按点击时的同一份构图、模型、提示词和尺寸提交；结果首次显示和刷新重开后的模型、尺寸对应关系已修正。服装保真、独立人物遮挡与自然融合的真实效果未因这些修正达标。官方文字定位请求及解析已实现，但开发预览尚未配置百炼官方渠道，其真实准确率、速度及改字效果没有验收。交互可用，生成效果未达标，因此该功能对业务而言仍未完成。

负责人批准继续按图层保真／遮挡／融合 → 专用文字定位及速度 → 商品替换推进。上一批 1 元／2 OCR＋1 融合已关闭；本轮新增收费调用 **0**，不滚用旧额度、不操作即梦生成。新增营销仍只装配智能画布，MKT-04～07 没有提前开始业务实现。

### 已确认的问题与本轮修正

1. 即梦当前全屏仍是“融合图片 → 提示词卡片 → 生成”，已再次实际打开核对，未点击收费生成；当前 `canvas-core.77f0818987.js`、`app-shared.e65fdf34a5.js` 与上轮证据版本一致。公开融合逻辑先拷贝画板再异步合成。项目原 `Editor.submitImage` 在异步配置／加载／上传期间仍引用同一个可变 session，模型、尺寸、提示词和图层可能属于不同时点。现在第一次等待之前拷贝文档和提交设置；明确选择的型号若已不可用就停止，不悄悄改投其他平台。
2. `createLayerResultNode` 原先先调用 `createNode` 渲染，再设置运行参数，生成表单首次选中时已经读取默认模型。现在通过节点工厂的可选初始化回调，在第一次渲染前写入来源、模型和输入快照；其他创建入口保持原顺序。实际浏览器同时发现像素尺寸只留在 `size`，表单仍显示无关默认“1:1 · 4K”，现复用既有尺寸解析生成自定义尺寸字段，原请求参数不变。新结果显示 `seedream-v5.5 / 自定义 · 1392x2048`，刷新并从首页重开仍保持。未猜测批量回填旧结果。
3. 沿[百炼官方原生接口文档](https://www.alibabacloud.com/help/en/model-studio/qwen-vl-ocr-api-reference)实现 `enterprise/providers/qwen_ocr.py`。只在显式图片文字识别业务、用户已配置官方 HTTPS 域名时，复用当前 Key／任务向同一主机的原生接口提交 `advanced_recognition`；普通聊天和贞贞聊天式识别保持原协议，没有新增供应商固定路由、协议枚举、表或 SDK 包。请求不附自由提示词，优先读原生四角位置，否则在真实像素坐标里旋转矩形后再按原图宽高转换为现有编辑器坐标，避免竖图旋转框被拉歪。

### 文字定位的数据与使用条件

原图在官方已确认限制内保留原编码与分辨率；无效尺寸、超过 1568 万像素或编码后超过 10 MB，在发送前提示，不自动压缩或产生一次失败收费。`enable_rotate=false` 保持原画面方向。返回的原生文字、位置、原始文字字段、请求 ID 及提交尺寸随原文本任务保存；缺少定位、截断、坏框均沿原业务失败校验处理，不用普通正文代替专用定位，也不失败后另投聊天接口。原有恢复继续只查同一任务，已受理调用不重投。

本地已核对当前配置：没有百炼官方渠道，未新增或启用真实渠道。后续可在原「API 设置」新增百炼官方平台，使用其官方 Key，地址例如 `https://dashscope.aliyuncs.com/compatible-mode/v1` 或文档中的工作空间地址，协议选 OpenAI，聊天模型添加 `qwen-vl-ocr-2025-11-20`；在智能画布「编辑文字」选择该平台。只有这一图片文字操作使用专用定位；普通对话仍走兼容聊天接口，后续改字出图仍使用用户另选的图片模型。旧工坊 Key 不发往官方主机，未将任何官方 Key 写入本轮夹具。

### 本地验证与实际效果分开

- 定向 Python 检查覆盖原生同主机路由、原图校验、四角／旋转框、坏回复、原文及使用量保存、原任务重开和普通聊天；所有外部 HTTP 在检查中由 MockTransport 截获，没有真实模型费用。原生定位 24 项，加原识别及文本／任务投影共 61 项通过。
- Editor 测试在配置、图片加载及上传等待期间改变画板、提示词、尺寸和型号，验证只有点击时的一份内容被提交；Marketing 测试运行真实节点工厂，验证第一次渲染已经带有来源／型号，并保留原等待位置和像素尺寸。文字、智能改图及语法检查按受影响范围执行，没有全量回归。
- 从 `http://127.0.0.1:18000/` 进入无限画布列表，再打开独立 `bd421f3b470048f29541c439e17d40d9`。本机一次文字夹具验证四行／定位显示、改字草稿关闭重开；一次融合等待／回填及尺寸修正后一次复验，共三次 **127.0.0.1** 请求。两次图片均返回所提交构图，明确为流程夹具，不能当作模型融合效果；文字位置也是已知夹具，不算真实识别准确率。三个原任务均可读，刷新重开无第四次提交。临时来源和 provider 已停用，本机接收端已停止，原负责人画布未覆盖。
- 根页面跨 iframe 刷新时浏览器记录两次没有脚本定位的 `MutationObserver` 异常；本轮提交／回填／重开功能未中断，独立智能画布原入口复验无错误。没有据此宣称整个首页所有控制台错误已修复；旧 Tailwind 提示也不作为本轮新增故障。

六个运行文件同步到持久开发预览，后端重启前确认无排队／运行任务，未重置 provider、数据或原回执。源码前态、原生夹具、三份任务、提交图、配置停用与检查记录保存在开发机 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/marketing-closure-20261201`，不进入产品的任务／存储体系。下一步仍先收口图层真实质量，再在官方渠道配置及新验收额度明确后实测定位与速度，其后商品替换。

本地开发：可预览本轮参数一致性与已实现的定位接线；GitHub：本轮未提交；正式版：仍为 11.3；生产：本轮未更新。

<a id="mkt-ocr-fusion-live-20261201"></a>

## 2026-12-01 同图文字识别与自然融合真实核验

**文字编辑、自然融合均为部分可用。** 原成功海报的真实改字产物保留；本轮问题图仍不能用于准确改字，2K 融合也未达到自然摄影效果。交互可用，生成效果未达标，因此该功能对业务而言仍未完成。

负责人新批「1 元，2 次识别＋1 次融合」，失败计次数、不自动重试。本轮恰好提交两次 Qwen OCR 和一次 Seedream 5.5，均从独立智能画布 `e38a8972aad148cbb7d8cc9a1449b3a2` 的真实编辑入口执行；使用已获准测试 Key 的临时来源，不改负责人正在编辑的画布。测试只读到的同 Key 时段用量增量约 **0.3460 元**，不是逐任务发票；海报超时的供应商最终受理／计费仍未确认。三次额度已用尽，临时来源和 provider 均停用，127.0.0.1 转发接收端已停止，不继续补测。

| 核验 | 实际结果 | 对业务的判断 |
| --- | --- | --- |
| 问题商品图 OCR | `canvas_llm_94fcb84ec91c43bb86902be053d8f15b`，完整上游回包 HTTP 200，约 35.86 秒，含「小糯米」「穿出松弛」「S&W」三项 | 漏掉「软滑舒适」；「穿出松弛」的位置落在裤腰，「S&W」的位置落在额头，不能用于准确文字修改 |
| 原成功海报再识别 | `canvas_llm_1d738382f5c54b0d8a1b069afee2e844`，等待上游 300 秒未收到回包，ReadTimeout | 最终结果未知，无正文可恢复；本次没有重试，也不把旧海报成功当成本次成功 |
| 当前构图自然融合 | `canvas_img_c47a128332304c978308ba4968e593d5`；上游 `1059434f02934a3f8c85f848b617e75e`，真实成功回填约 37.21 秒；1689×2484 原 PNG 未压缩提交，输出 1392×2048 | 构图大致保持，但光照、落地阴影及抠图感未有明显改善，人物／衣料细节仍被重绘，视觉未验收通过 |

### 文字识别：已确认与待核验

本次完整 JSON 只有 `choices[].message.content` 中生成的文字／旋转框及 usage，**没有** `ocr_result`、`words_info` 或另一份精确位置数据。因此不能把本次错位归因为项目漏读了已经返回的专用定位字段；此前两次坏回包未保留完整供应商 JSON，也不能补猜其不存在或存在。当前校验只能检查格式、文字字段与坐标范围，不能证明位置实际对应图片中的文字。

[阿里云当前官方说明](https://www.alibabacloud.com/help/en/model-studio/qwen-vl-ocr)明确区分：兼容聊天接口由提示词索取并自行解析结果；内置高精度定位通过原生 OCR 任务调用。[原生接口参考](https://www.alibabacloud.com/help/en/model-studio/qwen-vl-ocr-api-reference)提供 `ocr_options.task=advanced_recognition` 和 `ocr_result.words_info`。旧工坊当前目录只明确列出该型号的 OpenAI 接口，未找到其专用定位协议的公开承诺；不能据此断言该模型本身没有定位能力，也不能保证换官方渠道后任意图片都达标。

即梦当前公开前端 `app-shared.e65fdf34a5.js` 的 `extractText({image_uri})` 走独立 `/mweb/v1/ocr`，检查逐行文字及四角坐标；按图片 URI 缓存识别，再用改动行制作原尺寸定位 PNG 提交 TextEdit。服务端使用哪个识别模型尚无公开证据。后续应以专用接口返回的真实位置替代聊天自由生成坐标，沿用现有 LLM 任务、凭据与逐行编辑组件；不凭空增加协议参数或另建任务系统。官方原生识别尚未接入、未有本轮真实效果证据。

### 融合：已确认与待核验

负责人原融合 `canvas_img_769457aa27d24745b78d27b56d947422` 确实调用旧工坊 Seedream 5.5、原输入 1689×2484 未压缩，约 48.03 秒返回 1040×1536；不是本地合并或模拟回包。其输入不含随后新增的红色圆标：该标导入时间晚于提交约四分钟，旧结果不会自动包含后续编辑。

即梦当前公开 `canvas-core.77f0818987.js` 也先将可见图层合成为一张 PNG，再提交专用 ImageFusion 模式，工具要求 2K；因此不能把“只传了一张合成图”直接认定为缺陷。项目沿原通用图生图处理，用户填写内容又替代了原默认融合提示；两者调用能力有实际差别。当前[方舟公开图像接口](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)未找到可直接对应的 ImageFusion 模式，不能把官网内部模式名直接发给供应商当作已经支持。

本轮在项目原 UI 选择 2048px，明确要求统一光影／接触阴影／边缘，并保留服装和商标，再只生成一次。原图与真实结果并排检查仍未达标，**不能用升级到 2K 或补长提示词作为质量修复通过的依据**；本轮不将未验证有效的提示词改动写入默认业务行为。下一步先收口图层保真／遮挡及融合的实际模型能力，再落实原生文字定位与识别速度，之后仍是 MKT-04 商品替换，后续套图／多角度／动态海报保持原顺序。

完整请求的安全参数、上游完整回包、三份原任务详情、输入／输出、定位对照、费用和关闭记录在开发机 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/fusion-ocr-audit-20261201`。`fusion-before-after.jpg` 为未改原件的并排审阅图；`ocr-returned-locations.jpg` 仅按实际回包绘框，不人工修正位置。本次没有修改产品运行代码，没有重启服务或覆盖负责人画布；源码增量、本轮证据、本地预览、正式版／生产仍分列。

<a id="mkt-ui-failure-waiting-20261201"></a>

## 2026-12-01 MKT 等待画面、拆层节点和识别失败反馈

**业务状态：部分可用。** 等待、任务恢复和失败提示交互已可在开发预览使用；当前商品图两份坏 OCR 不能继续改字，服装保真／人物遮挡仍未达标。交互可用，生成效果未达标，因此该功能对业务而言仍未完成。

### 原因和实际行为

负责人原画布 `fdebc14ec79c425ba464582d14425190` 的两个识别请求均收到 HTTP 200。14:27:39 的 `canvas_llm_06c5835b045f4d458afadaf86cd1513e` 约 27.524 秒，只有三组坐标、没有文字；15:27:21 的 `canvas_llm_aba5f1fc6aad484bbd59f41e52f0b396` 约 25.222 秒，正文中第二项括号损坏且缺少文字。旧通用 LLM 任务只检查非空正文，因此日志误显示已完成。第一次提示词修正没有解决业务失败判定，本轮补到原服务端任务和任务中心。

后一个任务关联另一节点 `smart_ha0t0dc8j5p3`，前一个关联 `smart_1havlh0tms8b`，间隔约一小时。两个素材路径不同、照片字节相同；后续原任务查询均是 GET，代码及当前记录不足以认定浏览器自行再次提交。不能通过解析时补括号恢复遗漏的整行文字，也不能把已有坐标编造成成功识别。

显式 OCR 任务现在先保存收到的原文，再校验文字及位置；缺字、格式损坏和非法框都进入明确失败，任务中心显示 0 个可用结果，但原正文及 usage 仍可查看。通用聊天不受此业务校验影响。两份明确已知的历史 OCR 在停核心且确认无活动任务后只补 `image_text_recognition=true` 用途标记；完整原件先备份，原 result、llm_result、provider_receipts、status、时间及费用数据未改。公开视图按该标记计算业务失败，不批量猜测历史任务用途。

前端保存失败草稿，重开不自动再次查询已失败任务；“查看失败详情”关闭文字面板再开原任务。工具栏打开日志也会先收起文字面板、保存草稿，不靠不断调高层级覆盖另一窗口。主动选择“重新识别”先显示新建任务和可能再次计费的提示，取消保持原 ID；确认后才提交一次，并保留旧 ID。没有自动补发 OCR。

拆层原先用源图占据输出，再在多张结果回来后重新找空位，形成不一致的等待和位置跳动。现在先核对既有调用来源；明确缺少密钥／授权时不创建输出任务。正常提交复用 API 原 pending 和计时，以空等待输出保留预留长宽，不自动选择／重定视口；拆层过程不逐张塞入部分图片，拿到整组后在原 x/y 建图层文档。普通生成仍保留已有逐图回填。

### 即梦当前页面和等待参照

修改前只读核对官网当前项目页、已加载的 `canvas-core.77f0818987.js`、`5689.30768efc5c.js`、`5971.73a1496b71.js` 及 `canvas-core.eb321502d1.css`；另从负责人 `20261128-115222.mp4` 的 36 秒画面核对真实等待状态。可见行为为保留源图、轻微变暗、中心小转圈、提示词与标注工具收起、底部工具／缩放保留，下载可见而融合不可操作。当前官网未再发起生成，不购买会员或使用已关闭积分预算。

项目沿原 Editor／SmartEdit 同步等待状态：18px 小转圈、无可见大段状态文字、黑色 24% 轻遮罩，提交及运行期间收起提示词栏，保留原图和周边层、底部缩放；编辑及融合工具暂禁用。没有新百分比、任务或生成实现。整层结果仍经原尺寸／透明度检查后回填，不硬贴框选矩形。

### 定向检查与实际开发预览

- CPython 3.14 定向运行 image_text、canvas_llm_tasks、generation_tasks、canvas_llm_tasks_main，41 项通过，6 条既有警告；新增营销适配器 Python 测试入口单项通过。Node 的 image_text_flow、marketing_tasks、layer_editor、layer_smart_edit 实际模块检查通过，覆盖坏 OCR 原文保留／不重投、明确确认、防重复提交、来源预检、纵图等待尺寸、视口和回填位置、工具状态。
- 内置浏览器独立画布 `ceb67c8a79f1406783d263e87b00c62f`（营销运行反馈验收 · 本机不收费）。文字面板显示具体失败；重新识别选择取消后无 OCR POST；详情及工具栏两条日志入口均验证文字面板隐藏、日志可见，两个原坏结果显示明确失败。
- 本机接收端只监听 `127.0.0.1:13010`，不转发外部接口，最多两次图像 POST；一次返回已有五张拆层素材，一次原样返回所选层 PNG。正常原任务受理、归档及用户身份路径参与，不能把这些回包当成模型保真证据。第一次发现纵图等待被挤成方形，已补预留尺寸分支及实际布局检查；新智能改图等待框 340×544，未再挤成方形。
- 拆层任务 `canvas_img_41f2d1d4f7a64a928cc8aa6a532f7860` 的输出 x/y 为 519/680，等待与结果不变；视口 `translate(50px,80px) scale(0.75)` 不变。结果五层，刷新只读原任务。智能改图任务 `canvas_img_b5fca72565844e45b38c2828ff200664` 等待时可退出／重进，中心状态 `aria-busy=true`、无可见大段文字、缩放可用；回填为 `applied`，六层增至七层，撤销恢复六层、重做七层，刷新后七层仍保留，浏览器无错误。
- 本轮仅两个本机图片请求，无新 OCR 或外部模型提交，新增模型费用为 0。临时来源 `67754024bc1e4335b4ad369473d174b1` 及 `mkt-ui-flow-local-20261201` provider 已停用。负责人正在编辑的原画布没有用旧快照覆盖；普通画布 HTML／业务脚本与 HEAD 内容一致。

证据目录：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/image-text-failure-flow-20261201`，保存改前副本、两份原 OCR 回执、匿名公开模块、录屏等待参考、本机请求清单和最终 QA 画布。运行预览仍为 `creation-workbench-20261119/app`，同步本批静态文件及核心模块，核心只在无活动任务时重启；HTML 静态键为 `20261201.failure-flow3`（主智能脚本／图层词条）、`20261201.failure-flow`（其余本批组件）、`20261201.waiting`（等待 CSS）。当前源码基线 `bb15ab07b3f90c927fed58bd7013d6cf628866f5` 加本地增量，本批不提交、推送、发行或部署，正式／生产仍为 11.3。

下一步仍只有原顺序：图层保真与遮挡 → 文字效果与识别速度 → 商品替换。新请求的真实识别稳定性及模型复杂服装效果不由本轮 UI 验证替代。

<a id="mkt-03-missing-text-20261201"></a>

## 2026-12-01 MKT-03 商品图只返回文字框，缺少文字内容

**业务状态：本图不可用，文字功能部分可用。** 负责人上传的 790×1162 商品图这次没有拿到文字正文，不能继续替换／删除。上一张海报的成功结果保留，不将单张成功扩大为所有图片均可用，也不将本次不完整结果直接归因于密钥或图片模糊。

原任务 `canvas_llm_06c5835b045f4d458afadaf86cd1513e` 属于原画布 `fdebc14ec79c425ba464582d14425190` 的 `smart_1havlh0tms8b`，实际 `custom-api-2`／`qwen-vl-ocr-2025-11-20`。供应商 HTTP 200，创建到归档约 27.524 秒，usage 为 prompt_tokens=1087、completion_tokens=122。保存的正文为带 `coordinate_system=normalized_1000` 的 JSON，但 `lines` 只有 `[166,94,51,195,90]`、`[172,526,47,219,90]`、`[842,526,47,219,90]`，没有任何 `text`。前端不能从这些坐标恢复「小糯米」等原文字；不填造或把无字结果当成没有文字的空图。通用文本任务成功只证明接口已返回，不能代表图片文字编辑已经可用。

重新核对 [Qwen 官方识别文档](https://www.alibabacloud.com/help/en/model-studio/qwen-vl-ocr)：OpenAI 兼容方式须手写任务提示，完整文字定位需要文字内容和 `rotate_rect`；原生 DashScope 则通过另一个结构化字段提供结果。当前只留存返回正文，不能据此确认是模型省略文字还是第三方转换损失，也不能假设原回包还存在可读取的文字。本轮不增加第二条 OCR 路由或未经验证的原生协议。

原提示要求模型额外改成四角 JSON；现改为明确索取逐行 `text` 与 Qwen 自有旋转框，并要求不要只给坐标。坐标仍为此入口要求的 0–1000，前端沿用原几何转换，兼容此前成功的四角／旋转框结果及归一化外壳，不将其他像素坐标自动猜成归一化。缺字结果使用专门错误码，面板显示「模型没有返回文字内容，无法继续编辑。原识别任务已保留，查询不会重新调用模型。」原任务 ID 和查询方式不变，生成继续禁用，不增加自动重试或清空旧回执。

定向检查覆盖这次三位置无文字的实际形态、原成功旋转框／四角、无效位置拒绝，以及同一已收到结果连续两次仅 GET 原 ID、无准备／POST。`enterprise/tests/test_image_text.py` 九项检查通过。开发页面重开已显示具体原因；复验期间原画布节点继续发生变更，未用旧快照覆盖当前画布，改在独立 QA `8be5a8bf35b5453b8da1c62e30774b65` 查询同一原任务。页面身份、非空、无错误遮罩、生成禁用、原任务按钮和控制台 `[]` 均核对；服务端日志只有旧任务 GET，没有新增生成 POST。原节点和原回执快照保存在外部排查目录，未修改原回执或供应商配置。

证据目录 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/image-text-missing-words-20261201`；新增模型调用 0、收费 0。本轮只在无进行中任务时更新开发预览，新提示是否能稳定返回文字仍需真实验收。智能画布限定保持，没有提交 GitHub、正式发布或生产更新。下一顺序仍是图层保真／遮挡、文字效果／速度、商品替换。

<a id="mkt-03-c-20261201"></a>

## 2026-12-01 MKT-03.C 文字替换／删除真实产物与公开实现核对

**业务状态：部分可用。** 同源海报的一次真实图片已实现改标题、改价格与删除英文，原图保留、预览对比和重开可用；更多素材的稳定效果及首次识别速度仍待收口。即梦需要会员，没有取得它的新成图，不能宣称两边效果对比通过。

### 当前官网、公开代码与项目调用

保留负责人在即梦原标签上的另一张商品图草稿，另开标签 41，在同一官网项目的 `ai_ref_c00f84c2fe12` 图片节点进入更多工具 → 营销 → 编辑文字。六行识别与项目真实识别对应。两边统一「秋冬新品→春季新品」「¥399→¥299」「AUTUMN KNIT→空」，其余三行不改。当前报价 3 积分、可见余额 100。负责人明确批准项目不超过 1 元／一个图片任务、即梦不超过 3 积分／一次生成；失败计次数，无重试和额外会员购买。

当前公开文件已更新为 `canvas-core.77f0818987.js`、`app-shared.e65fdf34a5.js`，继续追踪其实际加载的 `5971.73a1496b71.js`、`5689.30768efc5c.js`；匿名读取公开 CDN，没有使用其登录态调用生成接口。确认的流程如下：OCR 以图片 URI 读取逐行文字和四角；同图结果在前端缓存。提交时克隆当前文字行，加载原始图片并核对尺寸，只给改动行画 4px 彩色边框，编码原尺寸 PNG 上传。逐行替换／清除指令与该定位图进入 `TextEdit`，型号和分辨率取官网工具目录；模型生成前另做商业权限检查。会员不足是当前即梦生成的实际阻断，不是项目缺少绘制文字框。

公开入口：[OCR 服务模块](https://lf3-lv-buz.vlabstatic.com/obj/image-lvweb-buz/ies/lvweb/octo_web/static/js/app-shared.e65fdf34a5.js)、[文字行／提示生成](https://lf3-lv-buz.vlabstatic.com/obj/image-lvweb-buz/ies/lvweb/octo_web/static/js/canvas-core.77f0818987.js)、[TextEdit 参数组装](https://lf3-lv-buz.vlabstatic.com/obj/image-lvweb-buz/ies/lvweb/octo_web/static/js/async/5971.73a1496b71.js)、[定位图准备与生成顺序](https://lf3-lv-buz.vlabstatic.com/obj/image-lvweb-buz/ies/lvweb/octo_web/static/js/async/5689.30768efc5c.js)。仅保存短上下文用于核对，没有将整个公开包或其会员判断嵌入项目。

项目采用同样的可观察流程独立实现：原 LLM 任务保存真实 OCR；自有组件按 0–1000 坐标标出已修改行，经原素材上传与图片任务调用官方 Seedream 5.5。此次没有再做 OCR，未修改供应商接口或生成提示词，不把私有 `TextEdit` 模式伪装成方舟参数，也不硬贴字体到用户原图。开发预览遗留的 `mkt03-text-local` 固定样本通道已停用，防止它被选来识别另一张用户图片；原用户图片、已存草稿及旧任务不覆盖。

### 唯一真实结果与费用

智能画布 `d62fb240a2014fbcb853ad7c71165a2f`（文字替换与删除 · 即梦同图对比），从开发首页列表进入。原图来自 `/assets/input/ai_ref_c00f84c2fe12.png`，单张定位 PNG 为 `/assets/input/ai_ref_1e3c71168d14.png`。任务 `canvas_img_1803614195bd407f9058968a22cbe4e7` 成功，方舟 `doubao-seedream-5-5-261028`，1024×1536，17.597 秒，供应商请求追踪 ID `021796094138390ed95513e461b85a83ff8b942ff8c8617213c1a`。

真实归档 `/assets/output/online_77db4ad430d04bee88d6781fd13b0f1e.png` 为同尺寸 RGB。三处指定文字修改均正确，英文删除处自然还原背景，原来未改的三行仍可读，未见定位框和明显擦除接缝。放大核对脸、针织、白包、毛呢及细节卡片，整体位置和视觉细节保持良好；抽样区域平均 RGB 绝对差为 0.76–0.95（0–255 量级），不是逐像素一致，也不据此推广任意海报均可稳定使用。

准备记录显示唯一参考图 `processing=original`，3,237,643 字节原样提交，没有缩小或有损重编码。供应商 usage 明确 input_images=1、generated_images=1；按[当日官方价](https://docs.volcengine.com/docs/ark/model-pricing?lang=zh&redirect=1)，输入 0.05 元＋该尺寸输出 0.13 元，估算 0.18 元，非逐任务结算发票。没有第二次图片或新 OCR。

即梦只点击一次生成，未取得新任务产物；负责人随后明确反馈需开会员。可见积分仍 100，节点仍 14，三处修改草稿保留。未购买会员、改用其他收费型号或重试，不补造即梦成图。其 3 积分预算不挪作项目第二次出图。本批已关闭，临时方舟来源及 provider 均停用，旧 provider 设置保留。

### 原图对比缺口修正与验证

真实结果预览时发现「对比原图」禁用：原营销派生节点只有 `layerParentNodeId`，没有预览使用的来源字段。现由原结果构造器保存来源 ID，派生入口在提交前捕获所选原图快照；定位 PNG 只用于模型请求。原滑杆、主图、缩放及比较逻辑不改。该次已受理 QA 结果仅补已知同源字段，回执与图片保持原样。读取保存版本并重开后，对比图 src 确认是未标注原图，滑杆从 50% 拖至约 9.28% 正常。

新增定向构造器用例验证来源关联、输入变动不污染快照及保存重开数据，原图片文字测试通过。浏览器实际提交、结果回填、刷新重开及原图滑杆验证通过；一次控制台 MutationObserver 无源信息异常已记录，未阻断预览操作，未据此声称控制台全绿。现有缓存 OCR 直接复用，首次识别约 179 秒的性能结论没有被 17.6 秒改字耗时替代。

外部证据 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/text-effect-comparison-20261201`：`original.png`、`project-result.png`、`text-edit-before-after.jpg`、`non-target-detail-comparison.jpg`、`project-task.json`、`effect-review.json`、公开模块索引及本批费用记录。源码仅本地预览及备份，不提交／推送、不发布或部署生产；普通画布源码不改。原顺序仍是图层保真与遮挡、文字效果与识别速度、商品替换。

<a id="mkt-01-d2-fidelity-20261201"></a>

## 2026-12-01 MKT-01.D2 图层保真与遮挡已有结果整理

**业务状态：部分可用。** 原图、拆层和编辑结果已保留并整理对照，用户能修正前后层序，精准服装保真和独立人物遮挡补全仍未达标。交互可用，生成效果未达标，因此该功能对业务而言仍未完成。负责人本轮选择“暂不收费，继续整理已有结果”，没有新增真实模型请求。

### 当前官网与输出协议复核

在即梦原项目重新打开五张上传 PNG 的图层组，确认左侧选层、智能改图时显示周围四层，当前该组可选 Seedream 5.0 Pro／Lite；普通图片编辑器与图层组的选项不能混用。本轮未点击官网生成，积分仍显示 100。当前加载的四个相关公开模块散列名与前批一致，复用已归档公开前端，不重复获取。

复核[方舟图片 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)中拆层字段：`z_index` 越大越靠前，`bounding_box` 为绝对位置；项目按层序和位置合成符合该约定。旧独立人物任务 `canvas_img_0b097d6609284662890f9123efbe38c8` 返回女性 z=1、男性 z=2，合成后男性遮住原本可见的女性针织。只交换这两层能恢复女性在前，但不恢复已被生成改动的纹理，也不证明男性被挡部位补全正确。没有自动更改通用供应商层序、覆盖旧任务或补造像素。

### 本轮最小修正与实际页面验证

`drawEditMask` 原来直接对浮点边缘向上取整，例如 `(0.2+0.1)*100` 得到 `30.000000000000004`，会多开放一列相邻像素。现只消除计算误差后取整；仍覆盖真正跨过像素的小数边缘。定向用例同时覆盖精确边缘和真实小数边缘；没有改动提示词、模型路由或图层合成方式。

从开发首页进入智能画布 `7f71dca3b3a3451c873df293e74fa9b8`（图层保真与遮挡 · 12月1日本机检查）。本机检查共两次：首次因测试接收器工作目录错误而未监听，任务 `canvas_img_60783674c888455a8b6d51798abce615` 失败，仅连接本机；更正并确认监听后，本机任务 `canvas_img_63e6bcd0aeab43209f2e72a4e2afa9b6` 成功。两次外部生成请求均为 0。

实际请求为一张 1024×1536 RGBA 原图和同尺寸二值 PNG 遮罩，编辑框像素范围 `[102,598,493,1000)`，开放 157,182 像素，其余保持保护；原图和遮罩均按原分辨率传入。接收器原样返回既有透明图，只用于检查归档、整层回填和恢复。原人物层隐藏保留、周围四层逐字段不变，新结果位置／大小／旋转／透明度不变，输出像素与回包原图一致。刷新从首页重新进入后，六层及原人物隐藏状态恢复。供应商层序样本另在原界面上移女性一层，确认画面改变及一次撤销／重做，最后撤销恢复对照基线。控制台无相关应用错误，既有 Tailwind 提示保留。

已有 OCR 任务记录再次核对：服务器总时长 178.80 秒，创建到开始执行 0.22 秒；其余在识别执行期间，现有记录不能区分网络传输、供应商排队与推理各占多少。原成功识别可直接重开复用，不再次收费。真实文字替换／删除及速度改善仍未通过业务验收，商品替换未开始。

### 证据与交付

外部证据目录：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/layer-fidelity-closeout-20261201`，含三列遮挡对照图、原始层序与前景层序 PNG、遮罩原文件、两份原任务、像素与周边层检查、费用方案未执行记录及当前源码备份。临时本机 provider／来源停用，接收器停止，原结果可查看。负责人暂不新增费用；后续仍按图层 → 文字效果／速度 → 商品替换推进，只进入智能画布。

本地开发可预览；本轮未提交 GitHub、未发布正式版、未部署生产，11.3 保持原状。

<a id="mkt-03-b-20261130"></a>

## 2026-11-30 MKT-03.B 真实文字定位与智能画布逐行编辑

**业务状态：部分可用。** 同源复杂服装海报的六行文字能真实定位，修改／清空／重置、图文互选及草稿恢复可用；真实改字后字体、排版、背景和服装细节尚未通过效果验收，本次识别约 179 秒也偏长。

### 当前官网核对与独立实现

当前官网原项目已上传 `ai_ref_c00f84c2fe12.png`；页面有六行编辑框，未改动时生成禁用，修改后允许提交。点击一行只高亮原图对应文字，输入时原图像素保持；清空保留行和位置，重置与输入撤销可用。核对了当前页面及公开 `app-shared.8ab75fe398.js`、`canvas-core.29496077c2.js`、`2931.c448773161.js`、`5218.4b30014245.js`：OCR 请求 `/mweb/v1/ocr`，原图 URI 对应逐行文字及坐标；相同 URI 的结果缓存复用。提交前加载原图并验证尺寸，仅在改动行画彩色 4px 定位框，上传同尺寸 PNG，随后用文字替换／清除指令和定位素材进入 TextEdit。没有复制其登录信息、私有服务或整段前端实现，也没有点击本次官网收费生成。

项目独立组件 `canvas-image-text` 使用原尺寸坐标和实际节点显示比例，右侧面板宽 289px／高至多 513px／24px 圆角，支持原图片与文本行互选。服务端 `providers/image_text.py` 负责精确 Qwen OCR 型号、单张原图、无历史／额外系统指令、OpenAI 请求及最多 4096 回复 token；原 LLM 任务先保存正文再解析。按[Qwen 官方文档](https://www.alibabacloud.com/help/en/model-studio/qwen-vl-ocr)使用自定义提示词要求 0–1000 坐标，不将 DashScope 专用 `ocr_options` 当作 OpenAI 参数。实际返回保留旋转矩形形状，前端按已收到的中心点、宽高及角度转换四角，没有编造固定文字框。

生成仅制作已改行的定位 PNG，复用原全分辨率加载与上传，固定单张、原图片任务及派生节点；原图保留，不硬贴文字。此次定位图为 1024×1536、3,239,246 字节；原参考图准备记录为 `processing=original`，没有再次缩小或有损编码。只有标题细框的 5,010 个像素变化，变化范围为 (31,69)–(428,183)，框外像素及 Alpha 与原图完全一致。

### 真实识别、费用与恢复

负责人新批批准不超过 0.5 元、最多 1 次 OCR；原 5 元／3 图片批次已结束，不借用其余额。通过实际智能画布菜单提交唯一任务 `canvas_llm_326096b215da490cb6c802ea643bde8c`，型号 `qwen-vl-ocr-2025-11-20`，原图 1024×1536／3,239,136 字节，与官网同源文件字节相同。

结果 `succeeded`，约 178.8 秒，六行依次是「秋冬新品」「羊毛针织外套」「¥399」「AUTUMN KNIT」「面料细节」「精致纽扣」。首次页面因只支持四角格式未显示，现已补真实旋转矩形格式；重开读取同一个成功任务，六个区域贴合原文。供应商同 Key 当日用量从 280.646 增至 280.7088（供应商单位），按其 1.35 元换算约 0.0008478 元；这是用量聚合观察，不是逐任务结算发票。临时真实来源及 provider 均停用，原任务仍可读，批次关闭，无第二次 OCR。

实际页面检查了选行／点图互选、改为「春季新品」、清空与恢复价格、关闭重开和刷新草稿。随后仅选 `mkt03-text-local` 本机接收端，生成一次原图回包任务 `canvas_img_0f01819a954143f087220e66c8ab56d4`，确认定位图上传、原任务受理、结果回填、派生节点和保存；它不收费，也不证明真实改字效果。新任务结果已标注本机回包，避免误认为改字质量通过。

真实验收画布 `fdebc14ec79c425ba464582d14425190`，标题「真实文字定位 · 智能画布 · 0.5元1次」，开发预览 `http://127.0.0.1:18000/`。外部证据目录 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/marketing-alpha-closeout-20261130/` 保存 `ocr-budget.json`、原 OCR 正文与任务、`text-guidance-pixel-check.json`、本机任务及当前公开前端分析文件。原任务与 LLM 定向测试通过，真实改字后字体／背景／服装保持仍待新增明确验收。

**范围更正：仅智能画布。** 普通 `canvas.html` 和 `canvas.js` 中本次文字编辑接线已全部撤回，原有普通画布功能保留。只将本次误建普通 QA 画布 `af3eab888c264f658e229f4f03a345d1` 移入可恢复回收站，没有删除用户画布。本地可预览；本批未提交 GitHub、未发版、未部署生产。

<a id="mkt-01-d2-ark-acceptance-20261130"></a>

## 2026-11-30 MKT-01.D2 同源透明服装三次真实验收

**业务状态：部分可用。** 方舟 5.5 白包改色案例可用，严格商品细节保持和两人独立遮挡补全仍未通过整体目标。

| 渠道与型号 | 唯一本次尝试及结果 | 对用户的影响 |
| --- | --- | --- |
| 方舟 `doubao-seedream-5-0-pro-260628` | `canvas_img_ffd70077674e40d0aac6e446b75e4717`，404，账号未开通该型号；未重试 | 需账号开通后才能验收，当前不能选它保证透明编辑 |
| 方舟 `doubao-seedream-5-5-261028` | `canvas_img_a9d87c01fa3a44088498b32ceaed5a36`，约 17 秒成功；1024×1536 RGBA，Alpha 0–255，棕包变白 | 本次能直接接回真正透明的整层，人物整体位置和周围四层保持 |
| 旧工坊 `seedream-v5-pro` | 单张原始透明图，显式 `background=transparent`、`output_format=png`、原尺寸；供应商原文件仍 RGB／白底 | 本次补参仍不能取得透明输出，项目不能声称此旧工坊路径已支持 |

方舟 5.5 沿实际页面任务回填生成整层，不复用旧 Alpha；以 Alpha≥128 计算轮廓重叠 0.9924849714。周围四个层逐项原样保留，原人物层隐藏保留；撤销／重做、保存、刷新和重开均已验证。非目标像素不全部一致，不能把本例写成严格服装保真或所有场景稳定。

负责人批准本批不超过 5 元、最多 3 图片任务；失败亦计数，本批恰好三次。旧工坊同 Key 时段聚合增量约 0.3655422 元；方舟 5.5 参考公开价格约 0.23 元，不冒称已取得逐任务结算账单。预算关闭，临时来源停用，原方舟 provider 配置已恢复，原任务和资源保留。本轮没有固定图层功能的长期供应商，后续由负责人决定。

证据同上外部目录，含 `budget.json`、三项原请求／回包／产物、`quality-review.json`、`real-result-canvas.json`；开发验收画布 `1d7e08dbaee54aae9c6fe6eab38ef7de`。旧工坊 5 Pro 只补公开 PNG 输出适配，不开放未经成功证明的透明能力；方舟未开通错误现直接说明账号原因。新增效果与旧不透明样本分开保留。

<a id="mkt-01-d2-transparency-diagnosis-20261130"></a>

## 2026-11-30 MKT-01.D2 用户透明编辑失败与渠道选择

**业务结论：部分可用。** 透明改图不能只靠提示词稳定实现；旧工坊 5 Pro 另有项目适配缺口，普通 5.5 已知请求未取得透明输出，两者不能混为供应商同一种故障。方舟官方适合作为原生能力的优先验收渠道，接入不等于复杂服装效果全部达标。

保持用户当前图层、提示词与平台配置不变，只查询开发画布 `e04c77a2e012443abb6c5f3bb6bb338e` 的已有任务及归档图片：

| 用户已有任务 | 实际记录／图片 | 结论 |
| --- | --- | --- |
| `canvas_img_d5c40babd2134a0ea9be1c1aed578fc7`、`canvas_img_b706218766a7464caecc8180de63fbc1` | `seedream-v5-pro`；自动背景，2 张参考图；均为 1024×1536 PNG、RGB，无透明通道，未覆盖原图层 | 当前调用方式没有原生透明要求，不能以这两次结果证明供应商拒绝了正确的透明协议 |
| `canvas_img_3781c970a10c42fdaf1da38201d5f95e`、`canvas_img_0c06b381f4c645f1b2c099780190a06a` | 同为 `gpt-image-2`、自动背景、2 张参考图；前者 RGB，后者 RGBA／Alpha 0–255 | 普通 GPT 2 凭提示词取得过透明图，也出现失败，不冒称此路径稳定 |
| `canvas_img_1c2b4389d9e741fb9ad9d083b56cc3e9` | 记录为 `PROVIDER_SUBMISSION_UNKNOWN`，受理未知，无结果 | 不重投；先核对原供应商任务和账单 |

当前 `zhenzhen.IMAGE_FAMILIES` 的 5 Pro 未声明背景能力及坐标编辑。SmartEdit 依普通模型构造原图＋标注参考图；`zhenzhen.image_body` 实际生成的字段只有 `model/prompt/response_format/size/image`，没有 `background`、`output_format`。本机直接调用构造函数复核了该差异，没有向供应商提交。不能把界面允许选择误写为透明调用已经适配。

本轮重新读取的贞贞 [5 Pro 文档](https://gpt-best.apifox.cn/api-485030908)与[统一格式文档](https://gpt-best.apifox.cn/api-514194485)示例提供 `output_format`，未列透明背景或原生坐标参数；这代表当前公开依据不完整，不证明后台绝不接受这些字段。旧工坊普通 5.5 的根层／metadata 透明失败证据继续见本记录 [参数核查](#seedream55-parameter-audit-20261127)；本轮没有重测，不将其推广为所有分组、所有场景或官方模型都不支持。

方舟当前[图片生成 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)明确：`background=transparent`、`output_format=png`；5.0 Pro／Flash 只支持一张带透明通道的参考图进行透明编辑，不支持文生透明；5.5 支持文生透明与至多十张图生透明，输入无需透明。其[交互指南](https://docs.volcengine.com/docs/ark/seedream-5-0-pro-editing-guide?lang=zh)明确 `<point>`／`<bbox>` 坐标方法。项目官方分支已按该方式接线，5.5 既有真实简单透明样本与 5.0 本机透明链路分开记录，复杂服装尚未因此通过。

建议只把需要原生透明、坐标编辑和细致拆层的能力优先放到方舟官方验收，旧工坊继续承担已验证的普通生图及适用型号；沿用现有供应商接入和任务，不增加另一套业务系统、不自动收费切换。准确缺项为：5 Pro 透明协议与项目适配补齐、旧工坊 5.5 有效透明依据、官方同服装实效。新增生成请求 0、费用 0，未改业务代码、GitHub 或生产。排查结果和请求字段对照保存在仓库外 `Infinite-Canvas-Enterprise-Artifacts/development/layer-transparency-diagnosis-20261130/`。

<a id="mkt-01-d2-layer-context-20261130"></a>

## 2026-11-30 MKT-01.D2 智能改图周边参照与恢复

**业务结论：部分可用。** 用户编辑单个图层时，现在能同时参照整幅画面的其他图层，框选与画面同步缩放／平移，退出后恢复原视图。交互可用，生成效果未达标，因此该功能对业务而言仍未完成；本轮没有新增真实模型出图，不替代复杂服装和独立人物效果验收。

先在当前即梦图层编辑页面复核：选中 `split-occlusion-4` 的智能编辑仍显示周边四层。沿上一节公开前端确认的“所选资源作为编辑源”实现，保持项目按供应商位置还原的五层布局。

- `canvas-layer-viewport` 将所选层的像素坐标映射回原画板；`canvas-layer-editor` 复用原分层画板，并保留进入前视图。周边保留原顺序、裁剪、透明度和显隐；不再重复覆盖一张所选图，避免半透明边缘叠深。
- `canvas-layer-smart-edit` 只增加全屏编辑区域裁切，放大／平移不遮住左侧图层列表及顶部工具。实际上传源、标记坐标、原任务提交及整层回填沿用既有实现；周边画面不进入提交图片。
- 周边区域滚动／平移共用编辑视图；单击先按当前画面定位所点图层，再退出改图并恢复原视图，不把这次退出手势变成图层移动。准备图片期间不接收周边视图手势。原行内编辑路径不增加全屏裁切。

从开发根首页 `http://127.0.0.1:18000/` 进入 **MKT-01.D1 局部保真与透明输出验收**，选原 `split-final` 五层图板：纽扣框选、边线移动、撤销／重做、选中删除与撤销、57%→68% 放大、周边滚动同步通过。标记归一化坐标保持，所选绘图层与标记面实际对齐误差小于 0.1px；单击周边人物层后正常退出、直接选中人物，原画板样式位置及尺寸完全恢复。人物层重开无旧标记，五层仍可见；控制台仅有原有 Tailwind 使用方式提示，没有本轮运行错误。

另建开发画布 **图层周边参照与恢复 · 本机不扣费验收**（`e04c77a2e012443abb6c5f3bb6bb338e`），只复制 QA 五层图板，原画布未覆盖。实际页面使用既有 `region-qa-ark` 本机来源 `127.0.0.1:13006`：

- 在女性开衫上框选并提交，进入生成状态后退出；刷新并重开取得同一任务 `canvas_img_fbf620007b254719af8a8f3f64d861a7` 的已归档结果，无重复提交。五层变六层，新图层紧邻原人物层、位置／尺寸／旋转／透明度不变，原层隐藏保留；其余四层完整数据不变。
- 本机接收端检查只收到一张 `1024×1536` 人物 PNG、坐标指令与透明背景参数；输入透明度及不透明衣物像素与原素材一致，返回与实际提交图逐通道一致。周边底图／文字／细节图没有混入模型输入。此接收端只原样返回输入，证明提交、回填和恢复，不证明改色质量。
- 再次编辑派生图层时标记为 0，周边五个可见层仍保留。新增外部生成请求 0、收费 0；未启用任何真实来源或改变平台配置。

相关图层 19 项定向测试及 JS 语法检查通过，包含周边几何、退出命中、原视图保留、全屏裁切与行内清除；未运行全仓回归。修改前后源码、`01-person-context.jpg`／`02-result-reopened.jpg`、验收脚本与任务核对保存于仓库外 `Infinite-Canvas-Enterprise-Artifacts/development/layer-context-20261130/`。开发根首页保留可操作预览；本轮未提交 GitHub、未正式发布、未部署生产。

<a id="mkt-01-d2-jimeng-import-20261130"></a>

## 2026-11-30 MKT-01.D2 即梦导入同组拆层图与智能编辑对照

**业务结论：部分可用。** 已在即梦实际上传本项目既有五张 Seedream 5.5 拆层图片，验证了多图层操作及素材保留，并与项目同一组素材进行页面对照；本次未取得官网新生成结果，因此真实编辑效果对照仍未完成。当前明确的交互差异是项目进入改图后隐藏了周边画面，不利于用户对照整体构图；不能把它误判为官网必然把整个画板提交给模型。

### 实际操作及素材

输入来自原 `canvas_img_75fbcf6e8ba84db5a50a7ac5480f9e20` 的五个原产物：`split-occlusion-0.png`～`split-occlusion-4.png`，含背景、文字、互相遮挡的两人组、面料卡、纽扣卡。使用当前[即梦画布](https://jimeng.jianying.com/ai-tool/ai-canvas/922e50a8-1174-491f-8399-9371ca8cad0b?enter_from=sidebar_project_list&from_page=create)中原空的图层编辑节点，入口为添加图片→上传图片；选择器允许多选，另有从资产库、从画布选择的菜单入口，后两项本次未做素材导入。上传后五项全部 ready，节点总数 7→12（新增五个图片资源子节点），其他旧节点保留。

即梦直接批量上传 PNG 后，各层按默认尺寸居中相叠，文字和细节卡并未自动恢复原位置。项目原验收画布 `54ede8b973fe477c8cf2e48f8ba59256` 的 `split-final` 使用同组五个素材及返回的 bounding_box，能恢复标题、人物及底部细节卡的位置；两者输入方式不同，不把项目必要的位置还原撤掉。本人导入节点中的显隐操作已恢复到五层全部显示；一次探索时的拖动已撤销，其他原有节点未编辑。

人物组上传前为 1024×1536 RGBA。通过即梦已显示图片的下载入口取回文件后，仍是相同尺寸、Alpha 0–255；文件编码字节不同，但解码后的 RGBA 全部像素一致，四通道差值均为 0。说明这一次上传／显示素材没有造成透明或服装像素损失，不代表其他上传或模型处理阶段一概无损。

选人物组隐藏其余四层后，智能编辑显示两人透明素材；框选女性开衫并输入只改酒红、保留纹理／人物／裙子／包／透明背景。另在纽扣图层核对周边参照，标记新增→撤销→重做为 1→0→1，Delete 删除后为 0。关闭与刷新后五项资源仍 ready，保存恢复通过。本次当前图层编辑模型菜单只显示 Seedream 5.0 Pro 与 Lite，不将该入口的菜单外推成全站型号范围。

### 一次额度内的入口尝试与实际结果

负责人批准即梦最多 5 积分、最多一个生成任务，失败不重试。Pro／1.5K 报价 5 积分，一次按钮操作触发会员购买页，没有返回新层，当前账号页面为 Free 计划，可见积分仍 100。负责人随后明确“继续完成”，核实 Lite 标记版／2K 报价 3 积分后操作一次，立即提示“智能改图失败，请重试”，未再次点击。控制台只有 `Smart Edit layer redraw failed` 包装异常，没有可据以判断底层原因的错误详情。

两次按钮操作均记录在本批证据，不能写成一次成功的模型调用。结束时可见积分为 100→100，生成历史最新记录仍为 11/28 和 11/19，未发现本次新增或在途记录，结果层为 0；这组界面证据不是供应商独立账单。本批关闭，不再使用其额度试其他入口，没有开通会员、项目模型 POST 或生产操作。Pro 的会员拦截与 Lite 的即时异常分别记录，不能把 Lite 也归因为会员问题，不能据此判断模型本身不支持透明编辑。

### 与项目的设计对照及公开前端依据

| 项目 | 即梦本次可观察行为／公开代码 | 当前项目 |
| --- | --- | --- |
| 普通 PNG 导入 | 多选进入同一多图组，各层居中；提供资产库／画布导入入口 | 拆层接口结果按供应商位置还原；普通文件导入与模型拆层结果不是同一输入方式 |
| 编辑源 | `resolveSource` 解析所选层对应的原资源；周边图层仍显示在编辑界面 | `sourceDocument` 构造所选层可见裁剪，模型源同样只含该层；编辑时周边画面完全隐藏，视觉参照有差距 |
| 标注提交 | 校验一张同源尺寸 PNG，图上带标注，另传提示词和原资源／标记信息；5.5 分支检测输入 Alpha 后显式请求透明 | 原生方舟 5.0 走原图＋公开坐标协议；其他模型按已维护能力走原图＋定位图或 edits 遮罩，不能直接把即梦业务网关参数塞给这些供应商 |
| 回填 | 所选层对应的完整结果新增为图层，并按原位置及结果比例摆放 | D2 也是完整归档图新增图层；不再执行新任务的矩形像素硬贴 |
| 背景处理 | 普通 image-layer-board 的一条分支在生成后调用 cutout；本次上传形成的 group 通过 `ImageFusionRedrawTarget.resultBackground=preserve` 保留结果背景 | 目前校验真实 Alpha，缺失时不覆盖透明源；尚未统一成按节点来源区分的后处理。本次未取得官网结果，不能声称其所有分支均自动抠图或效果已验证 |
| 保存与操作 | 五层资源刷新保留，显隐、选层、标记删除／撤销／重做已操作 | 原五层文档可重开，当前选中细节层的隔离视图已现场截取；本次不收费生成 |

公开脚本使用当前页面实际加载的 `builder-runtime.e6aa8cf4d5.js`、`canvas-core.29496077c2.js` 解析其确切异步模块，核心证据在 [5218.4b30014245.js](https://lf3-lv-buz.vlabstatic.com/obj/image-lvweb-buz/ies/lvweb/octo_web/static/js/async/5218.4b30014245.js) 与 [2931.c448773161.js](https://lf3-lv-buz.vlabstatic.com/obj/image-lvweb-buz/ies/lvweb/octo_web/static/js/async/2931.c448773161.js) 的源解析、输入校验、请求构造及结果处理；没有依赖旧哈希推测，也没有读取或执行页面内部状态来代替操作。脚本只作本地行为核查，未复制进项目业务代码。

完整截图、导入位置、公开模块索引、取回人物 PNG、逐通道对照、budget／verification、历史和控制台文本保存在仓库外 `Infinite-Canvas-Enterprise-Artifacts/development/jimeng-import-compare-20261130/`。其中 `08-detail-mark-context.jpg` 对照 `10-project-isolated-layer-edit.jpg` 展示周边画面差异；`09-project-metadata-layout.jpg` 展示按模型位置还原；`05-membership-gate.jpg` 和 `12-lite-edit-failure.jpg` 保留未取得结果的实际原因。

下一步先在原编辑器补周边参照、保持提交源仍为单层，再按节点来源核对背景处理；取得可用官网生成条件后再做同素材真实效果对照。本次仅更新原事实记录，没有改业务源码、提交 GitHub、正式发布或生产部署。

<a id="mkt-01-d2-quality-20261130"></a>

## 2026-11-30 MKT-01.D2 真实改色质量与原生遮罩

**业务状态：部分可用。** 同款白帽改黑已经实际出图并可保存恢复，矩形硬拼接没有重现；复杂透明人物的服装改色仍会改变人物位置、裙子、脸部和发丝细节，不能直接当作精准商品编辑使用。交互可用，生成效果未达标，因此该功能对业务而言仍未完成。独立人物遮挡补全沿用原未通过结论，图片文字编辑尚无业务实现。

实际核对即梦当前登录页面的图层编辑、框选、引用、撤销及关闭，当前模型为 Seedream 5.0 Lite，菜单另有 5.0 Pro；未点击官网生成，积分未变。下载当前原白帽 PNG（649×869）供本批同素材测试。营销菜单确认存在编辑文字等入口，但未稳定打开文字编辑面板，本批不把该面板写为已验收。原 `20261128-115222.mp4` 的白帽改黑流程继续作为可见效果对照。

负责人新批新增不超过 5 元、最多 3 个图片任务，失败计数。本批恰好三次、每次一张，全部通过项目实际图层编辑页面提交到旧工坊，均成功且没有自动重投：

| 用例／型号 | 实际结果 | 原平台任务 |
| --- | --- | --- |
| 白帽改黑／`seedream-v5.5` | 1136×1536 RGB；帽子为黑、姿态／服装和 SIRUI 仍可见，没有矩形拼接边，背景和细节有生成变化 | `canvas_img_c6d8a16046c64b3aaf70c41e4997928c` |
| 白帽改黑／`gpt-image-2.6-flare` | 1136×1536 RGB；帽子为黑，没有矩形拼接边，非目标区域仍有重绘 | `canvas_img_4ae12ce8738447199dea60881d2e8c43` |
| 透明开衫改酒红／`gpt-image-2.6-flare` | 1024×1536 RGBA，Alpha 0–255；透明有效，但人物位置、衣裙及发丝改变，精准保留未通过 | `canvas_img_d9435e3025f74a11a22ecbfdd12b592e` |

三项使用当时的原图＋定位图路径；第三项旧能力缺旗标，原任务 `background_mode=auto`，透明来自提示词和实际模型结果，不能作为显式透明字段或新遮罩有效的证明。原图层隐藏保留，归档整图成为新层；归档下载字节与所保存产物一致，未再次局部拼接。页面验证实际撤销／重做，关闭编辑器、刷新根首页并重开画布，原层与结果层均保留。另一普通账号读取这三个任务及验收画布均为 404。

已根据旧工坊 [GPT 2.6 edits 文档](https://gpt-best.apifox.cn/api-534982355) 和 [EditImageRequest 字段](https://gpt-best.apifox.cn/schema-327743745) 补两项代码：

- `canvas-layer-smart-edit.js` 对 `supports_mask=true`、`reference_endpoint=edits` 且标记全部为矩形的模型生成与源图同尺寸的 PNG 遮罩，框内透明、框外不透明。原图保持第一张，遮罩经原上传入口以 `role=mask` 进入既有 multipart edits，不再额外发送定位参考图。点／混合标记仍走原定位图，方舟原生坐标路径优先，整图归档回填不变。
- `providers/zhenzhen.py` 给精确 `gpt-image-2.6-flare`／`gpt-image-2.6-sunburst` 补透明背景能力，透明源编辑实际发送 `background=transparent`、`output_format=png`。没有给分组不明的 `gpt-image-2` 或旧普通 5.5 泛开能力。

本机服务只接收并核查上述新请求，不外发生成；两次先前请求因缺少 background 被本机拒绝，修正精确型号能力后一次成功。实际收到一张 1024×1536 原图、一张同尺寸 RGBA 遮罩，521,529 个可修改像素、1,051,335 个保护像素，Alpha 仅 0／255，透明背景字段正确；本机回送本批既有真实图片，确认任务归档、2→1→2 撤销重做、关闭与刷新重开。该用例只证明请求和保存流程，**新遮罩对真实模型的效果尚未验证**，不将本机回送图片算作第四次真实出图。

CP314.6 的创建设置、Images edits、图层、参考图准备和贞贞路由 103 项相关测试通过，JavaScript 原智能改图测试及语法检查通过。限定三次结束后同 Key 时段聚合增量 **0.5587272 元（约 0.56 元）**；非逐任务发票。批次关闭、真实来源停用、原平台字段逐项恢复，本机遮罩验收来源亦停用且服务关闭。仓库外证据在 `Infinite-Canvas-Enterprise-Artifacts/development/marketing-quality-20261130/`，含 budget／verification、三个原任务回执、原产物、页面截图、mask-wire 和实际遮罩 PNG；独立画布为 **11月30日 · 图层改图真实效果验收**（`e149b52f27a54b04bafaf59983f24284`）。

后续最多三项：先以新区域约束收口真实服装细节，再处理独立人物遮挡和重建，随后接图片文字编辑。当前只更新本地预览；本批源码未提交 GitHub，未发布正式版、未更新生产 11.3。

<a id="mkt-01-d2-marker-drag-20261129"></a>

## 2026-11-29 MKT-01.D2 标记移动与角点缩放

负责人录屏 `20261129-033818.mp4` 前半段展示官网调整标记矩形的角点及整体位置，后半段项目在角点／图钉拖动时未改变原框并可能新建点。现场在官网当前页面拖动框边确认整框平移，核对既有公开 `3545.1333477ea9.js` 的角点优先命中、移动抓取偏移和归一化边界计算。项目缺口在 `hitMark` 只命中选中且立即返回，四个角点没有对应拖动路径；此前命中范围也没有覆盖框外的可见图钉。

在原 `CanvasLayerAnnotations` 中增加标记命中、移动和缩放几何。边框或图钉命中移动，四角优先缩放，框内部保留新标记操作；移动保留鼠标抓取偏移和矩形尺寸，缩放固定对角并限制最小显示尺寸和图像边界。SmartEdit 原指针事件维护手势快照，移动预览不写任务或文档，松手只入一次原撤销历史并刷新对应引用缩略图；取消事件、Esc、重绘或关闭恢复尚未提交的拖动。标记 ID、编号和提示词内容保留，原删除控件继续跟随悬停项。三项静态资源缓存更新为 `20261129.marker-drag`，没有新依赖、路由、模型调用或持久化字段。

从开发根首页进入 `透明图层 · 框选改图回放（不扣费）` 的 `alpha-ark` 原图层全屏编辑，在 1280×720 内置浏览器完成以下实际指针验证：矩形顶边拖动改变位置但宽高不变；右下图钉主体拖动同一矩形；左上与右下对角缩放；点图钉拖动且锚点保留抓取偏移；拖出图像后限位到左上边界，宽高保留，一次撤销恢复原几何。全过程始终两个标记、两个提示词引用，文字不变，第一项缩略图随移动更新；单次撤销和重做均恢复准确位置，页面错误日志为空。

原 `test_canvas_layer_annotations.js` 增补四角最小尺寸、边界和图钉／边框命中；`test_canvas_layer_smart_edit.js` 驱动真实原指针处理函数验证移动、缩放、一次历史、Esc 和 pointercancel 恢复。`test_canvas_layers.py` 19 项通过。录屏抽帧与页面截图 `local-marker-drag-resize.jpg` 保留在仓库外 `Infinite-Canvas-Enterprise-Artifacts/development/layer-marker-drag-20261129/`。本轮新增收费提交 0 次；只交付本地预览，未提交、推送或发布。

<a id="mkt-01-d2-delete-box-20261129"></a>

## 2026-11-29 MKT-01.D2 框选和点标记删除反馈

根据负责人再次反馈，核对官网当前页面和既有公开 `3545.1333477ea9.js` 模块，确认入口随鼠标所指的标记显示，矩形和点标记均支持原位删除。组件采用白色圆形减号，视觉直径 16px，透明点击范围 24px；矩形锚在右上角，点标记锚在图钉右上方。边缘处内收，离开后隐藏，键盘可从画布聚焦到当前标记的删除按钮。当前缓存版本为 `20261129.marker-delete-2`。

SmartEdit 复用原标记命中、删除和历史。悬停编号只存在于编辑会话中，删除使用按钮对应的标记 ID。移除时同步清除该标记全部编号引用，其他标记和输入文字保留；原位与全屏使用同一组件。生成期间隐藏入口。

从本机首页进入原透明服装验收画布，在 1280×720 内置浏览器中画一个矩形和一个点标记，并分别输入说明。真实指针点击第 2 点的减号后，第 1 框、它的编号及两段输入文字保留；撤销恢复点与编号，重做后同步移除。另用真实指针点击矩形右上角减号，点和引用保持，撤销／重做通过。贴近图像右上边缘的第 3 点仍可操作，Tab 聚焦后空格删除。离开至提示词区域后入口隐藏，重新指向标记可用。19 项原图层测试通过，页面日志无错误，新增收费请求 0 次。两类截图保留在原仓库外验收目录的 `marker-delete-box-full-20261129.jpg` 和 `marker-delete-point-full-20261129.jpg`。

<a id="mkt-01-d2-20261128"></a>

## 2026-11-28 MKT-01.D2 智能改图整层回填

录屏 `20261128-115222.mp4` 约 29 秒在全屏画面框选白色遮阳帽，Seedream 5.0 Pro／1.5K 输入「颜色换成黑色」。约 35 秒在同一视口等待，49 秒看到黑帽和完整图层，原服装、人物姿态和画面文字仍可见。项目旧 D1 使用原图及带选框的参考图让模型生成整图，前端再把框内像素硬贴回原层并固定透明源轮廓。旧服装改色真实归档复现了选框边缘的拼接感，完整原回包中的服装边界连续，且衣物、文字和背景仍可能有模型重绘变化。录屏和回放证明可见流程，当前无法从录屏确认即梦服务端推理配置。

新 SmartEdit 以所选层的完整可见构图生成源 PNG，有裁剪的按可见裁剪取源。方舟原生 `doubao-seedream-5-0-pro-260628`、`doubao-seedream-5-0-flash-260915` 的点或框选按公开协议写入 `<point>`／`<bbox>`，坐标 0–999，只提交原图。旧工坊及需参考画笔等标记的普通模型在第一张原图之外带一张同画幅定位图。两条路径都提交一张结果、使用原授权来源和归档。PNG 透明编辑时方舟 5.0 仅接受一张带 Alpha 的原图，混合需第二张定位图的标注由界面阻止；未验证透明能力的旧工坊普通 5.5 提示更换。方舟 5.0 精确型号共用已经维护的输入边界及与 5.5 一致的普通输出尺寸规则。[交互编辑指南](https://docs.volcengine.com/docs/ark/seedream-5-0-pro-editing-guide?lang=zh) [图片生成 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)

等待在原图层全屏内呈现。新 `layerEditTarget.sourceFrame` 用于核对返回图实际宽高比；透明源校验有效 Alpha。通过后原始归档图直接作为一个可撤销的「改图结果」层回填，原层隐藏保留；检查失败留在独立输出节点。框选外的内容由模型按保留提示生成，局部质量仍需看实际图片。历史已受理任务如果带 `regionEdit` 继续原配方，保存过的图层文档不迁移。画布、任务、凭据、文件和归档继续原服务。

从开发首页进入 **框选改图 · 整层回填回放（不扣费）**（`412f44744f1747b6bf5e94d97079b629`）。真实鼠标框选和输入，两条本机协议分别收到一张原图及两张原图／定位图，回放同一历史真实 RGB 结果。读取保存后的两层文档与原任务，回填图的解码像素与归档相同；撤销／重做 `2 → 1 → 2`，普通旧工坊 5.5 透明源预检禁止提交。图层、Seedream 协议、创建设置和参考图准备 94 项定向测试通过。录屏抽帧、同回包前后对照和原页面证据留在仓库外 `Infinite-Canvas-Enterprise-Artifacts/development/layer-region-edit-20261128/`。本批未新增真实模型出图、未发布，复验录屏同一改色效果单列。

**透明图层 · 框选改图回放（不扣费）**（`231ed6e94840429eb53b0a7218751bc0`）以服装人物 PNG 测试。在同一框选输入下，贞贞普通 5.5 禁止提交，切回方舟原生 5.0 Pro 后本机收到一张 1024×1536 RGBA 原图和 `background=transparent`。模拟服务回送输入像素，任务归档保留 Alpha 0–255。重开保持可见的「改图结果」与隐藏的原层，另一测试节点仍为单层。此用例核验透明输入和应用链路，实际改色质量待实测。

<a id="video-multisize-live-20261128"></a>

## 2026-11-28 SUP-04.VID／MKT-02.D 少量真实验收与预算收口

源码先行保全完成后，负责人另批本批新增总费用不超过 10 元、最多 2 个视频＋5 个图片任务；失败计数，不自动重投未知受理。仅旧工坊 `ai.t8star.org`，复用原加密调用来源、持久任务／原供应商 ID 查询及归档。没有新增业务协议实现、任务系统或生产操作；本地测试辅助脚本、实际媒体、原回包和凭据均留在仓库外。

恰好 2 个视频和 5 个单张图片生成任务，七项均 succeeded 并归档；不含前置一次新来源未授权的本机 403（原任务不存在、账单未变、没有供应商提交，记录保留，补来源 grant 后才正式验收）。没有重投七个已受理任务或以 n 扩大数量。

| 实测项目 | 实际产物 | 本机完整链路耗时 | 原平台任务 ID |
| --- | --- | --- | --- |
| Seedance Mini · 4 秒／480p | 560×752／4.042 秒 | 188.16 秒 | `canvas_video_44e9490782c94caa8f97e10216c49cc7` |
| Grok 1.5 · 4 秒／480p | 480×640／4.042 秒 | 87.40 秒 | `canvas_video_339e4e931fbe4db789d50e668b7a3dd5` |
| 多尺寸 · portrait | 1200×1600 | 50.33 秒 | `canvas_img_b686f0f2eea6429c8838dfd4e4c05bc2` |
| 多尺寸 · story | 1080×1920 | 61.26 秒 | `canvas_img_4804a83067b84d35ba86afdf19b3b31a` |
| 多尺寸 · poster | 1600×1200 | 52.66 秒 | `canvas_img_64927ad17c124dafb0329f1a73104850` |
| 多尺寸 · cinema | 2520×1080 | 68.32 秒 | `canvas_img_4529212ca90b4457a47dcce6ec343d38` |
| 多尺寸 · custom | 1440×1800 | 63.06 秒 | `canvas_img_4f1f60f2d59c4e9da134522bc64fe12e` |

两条视频使用相同 4500×6000／6,120,585 字节服装人物 JPEG，原字节上传，比例 3:4；Mini 首帧走 `/seedance/v3/contents/generations/tasks`，Grok 1.5 走 `/v1/videos`。真实 supplier ID 在生成后即写原 journal；本机原任务读取、下载归档及 ffprobe H.264 解码信息正确。浏览器已分别点击播放，Mini currentTime 递增并播放到结尾，Grok currentTime 递增、paused=false、readyState=4；刷新后两者 duration／readyState 保留。请求 480p 的 Mini 实际返回 560×752，Grok 返回 480×640；不得写为二者均严格 480 像素或全部视频型号均已真实通过。Grok 此样本附带音轨，未验证可关闭音频。视频动作／人物服装轮廓可用，背面和微观材质不做原始实物准确性保证。

五张图片调用当前 `CanvasMultiSize.requestFor` 的同一请求构造器、原复杂服装海报与 Seedream 5.5，四项为原固定尺寸 1200×1600、1080×1920、1600×1200、2520×1080，第五项为 1440×1800 自定义。逐文件尺寸完全等于请求，均是模型新构图并各自独立归档；目视核对“秋冬新品”“羊毛针织外套”“¥399”“AUTUMN KNIT”“面料细节”“精致纽扣”，五项均可见且保留。与既有 1920×1080 和 1200×1200 有效证据合并后，六个固定用途及一个自定义尺寸的本样本限定效果证据补齐。人物、针织纹理和构图仍会被生成模型改写，不能称逐像素保真或所有素材稳定通过；负责人视觉认可保持独立。

预算结算观察：七项结束后同 Key 时段聚合增量 **2.6364987 元（约 2.64 元）**，低于 10 元。Mini 运行时曾观察到约 13.5079 元临时扣减，任务完成后回落至约 0.5749 元；期间暂停新增提交并只查原 ID，结算回落后才继续。该读数变化是预扣／回退的观察证据，不是供应商逐任务发票，公开价不能当作最大预扣保证；后续验收先核预扣规则，仍不滚用剩余额度。本批已关闭，临时来源停用，原测试 provider 的启用、名称及视频列表已恢复；原加密版本保留用于追溯。

全七项原 API 下载字节与归档一致；第二普通账号读取七个任务均 404，新验收画布跨账号同为 404。独立审核画布为 **11月28日 · 真实视频与多尺寸验收**（`3cd8ff0f81f341b983c0824662250e81`），未覆盖负责人原画布。仓库外证据位于 `Infinite-Canvas-Enterprise-Artifacts/development/video-acceptance-20261128/` 的 `budget.json`、`verification.json`、`browser-playback.json`、两条 mp4 及逐任务回执。

MKT-01.D 复用已有效 Alpha 拆层、遮挡人物组和原区域保真证据，不新增无收益收费重试。普通旧工坊 5.5 直接透明、两人独立补全和严格重建仍未通过；GPT Image 2.6 官转组透明未实测，本批不将它或新站记为可用。以此明确当前业务可用范围，不把图层全能力标为完成。

<a id="mkt-03-a-20261128"></a>

### MKT-03.A 逐行编辑文字的官网与渠道依赖核对

已读取当前官网公开 `main.806cae0e14.js`、`app-shared.c08727155e.js`、`canvas-core.d41bbfa42d.js` 和 builder runtime；本轮菜单可见“营销 → 编辑文字”，完整编辑面板未取得稳定现场证据，不冒称已完成视觉复刻。公开前端明确以 `imagePostEdit.open({mode:'text-edit',nodeIds,...})` 进入，且依赖 `postEditCatalog`、`imageTextEditServices` 与实际像素源就绪。OCR 服务请求 `/mweb/v1/ocr`，输入 `image_uri`，结果逐行 `text`＋`points: [{x,y}]`，对坐标做有限数值校验。这是官网可见调用契约，私有 OCR／重绘实现与服务端提示词未公开，不能直接搬入本项目或复用其登录凭据。

旧工坊当前 Key 的只读目录包含 `qwen-vl-ocr`、`qwen-vl-ocr-2025-11-20`、`qwen-vl-ocr-latest`；目录存在不等于高精定位接口已通过。[阿里云原始文档](https://www.alibabacloud.com/help/en/model-studio/qwen-vl-ocr)说明 `advanced_recognition` 输出逐行文字及旋转矩形；[API 参数文档](https://www.alibabacloud.com/help/en/model-studio/qwen-vl-ocr-api-reference)列出 `ocr_options.task`。本轮没有发送收费 OCR 或新图片任务，旧工坊是否透传该选项及其坐标／文字准确性仍需核验。

下一个最小实现范围保持原边界：OCR 适配只负责已确认请求和坐标归一化；持久化／身份／费用／查询复用原 LLM 任务；独立前端组件做逐行选中、原图区域联动、替换／删除／重置；明确点击生成后沿原图片编辑任务产生派生结果，保留原图、原记录、回填保护和归档。按负责人 2026-11-30 更正，此新增营销功能只在智能画布加 adapter，不进入普通画布；不把供应商或 OCR 状态塞进图层文档组件，不增加新任务账本、SDK 大包或重绘引擎。当前实现和真实识别见本文件 MKT-03.B；MKT-04～07 仍按原顺序，尚未提前开发／验收。

本记录对应源码为已保全的 `b8b092e`；本轮业务代码未变，新增为真实证据及原事实源更新，main／正式 11.3／生产保持。文档检查 156 文档／770 本地链接、0 错误，17 项文档契约通过，`git diff --check` 无错误；无新业务改动，不重复全量协议回归。

<a id="increment-preservation-20261128"></a>

## 2026-11-28 当前 59 项增量保全与后续顺序

负责人明确授权先保全并整理当前增量，随后少量视频真实验收、图层／多尺寸效果收口，再按 MKT-03～07 顺序实施。开工分支 `codex/zhenzhen-video-compat-20261126`，HEAD `b5251ccc0a7b430318e1f0f96a1419556f8577ff`；暂存 0，49 个修改加 10 个未跟踪文件。原 GitHub main 仍为正式 11.3 基线 `d821098`，11 月 26 日独立备份不包含本次后续修改。

59 项按原职责整理为：文档／状态 7、原任务恢复与耗时 2、视频协议与参数素材 11、参考图清晰度 2、定向测试 25、原入口装配 1、画布输出／交互 11。整体保存一个开发检查点，不通过拆提交、重写历史或清理文件改变本地成果。逐文件结果见[本批源码清单](./backup-audits/2026-11-28-development-files.csv)，恢复方式见[本批恢复说明](./backup-audits/2026-11-28-restore.txt)。

本地外部 `development/increments-backup-20261128/` 已保留开工原始 59 文件 ZIP、完整状态／大小／分类清单及扫描结果。读取所有本批文本，未发现真实 API Key／GitHub Token／私钥特征，Python 源码语法和 19 个 JavaScript 文件语法通过；65 个被忽略项均为缓存，没有被忽略的开发代码。不读取运行凭据，不把数据库、用户素材或外部实验产物提交到公开源码仓库。

源码提交 [`b8b092e67c2e7c984ff6a04be53713161844fed4`](https://github.com/MEIS-DaCaiTou/Infinite-Canvas-Enterprise/commit/b8b092e67c2e7c984ff6a04be53713161844fed4) 已推送 `origin/codex/zhenzhen-video-compat-20261126`。提交包含全部原始 59 项加两份保全记录，共 61 文件；GitHub API 独立回读这 61 个路径的类型／Git 对象，与本地提交逐项一致，完整源码树有 941 个文件。CSV 的全部 59 行均已填入源码提交、已提交／推送、远端一致和准确文件链接；恢复说明已固定源码快照。后续保全报告另作同分支文档提交，不改业务代码，11 月 26 日备份分支保持。

此保全只证明源码可恢复，不代表视频真实出片、MKT 效果审核、合并／发行或生产部署通过。后续工作依然使用旧工坊优先、原任务／来源绑定和原归档边界；旧付费批次不滚用余额，新验收在明确额度内提交且不自动重试未知结果。

<a id="reference-quality-20261128"></a>

## 2026-11-28 SUP-03.Z 参考图清晰度与逐张尺寸

负责人发现任务中心的四张原文件 21.53 MiB 被准备为 2.11 MiB，批准在模型真实限制内保留原分辨率、超限才缩小并逐张展示提交尺寸。原任务 `canvas_img_4ef43325ff264d14ac1f7fa7f74fa115` 的实际提交分别为 1152×1536、1333×1536、1097×1536、1229×1536；原素材仍在。1536／8 MiB 是项目旧策略，并非已核实的贞贞模型限制。

本轮查阅[旧工坊 GPT Image 2](https://gpt-best.apifox.cn/api-447258891)、[2.6 编辑](https://gpt-best.apifox.cn/api-534982355)、[Nano Banana Pro](https://gpt-best.apifox.cn/api-420361512)、[Seedream V5 Pro](https://gpt-best.apifox.cn/api-485030908)及[方舟图片 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)。旧工坊页面没有完整声明参考输入边长／像素／字节边界；其中 size 的约束属于输出，不可用于压缩输入。新站未加入长期供应商，也未借用其限制。方舟原生 5.5 的输入契约单列：单图 30 MB（本实现按 30,000,000 bytes）、总像素最多 36,000,000、长短边比最多 16、普通输入每边至少 15px；拆层输入至少 262,144 像素且仅 PNG／JPEG。本轮仍以项目已维护的 PNG／JPEG／WebP 直传集合装配，其他可解码格式转 PNG，不声称已新增 HEIC 等格式解码能力。

原 `ImageReferencePreparation` 不再默认缩边或压至 8 MiB；限制内文件原字节复用，方向校正／格式转换先保持分辨率并无损编码；真实单文件限制超限先重编码，仍超限再等比缩小，透明图保留 Alpha。不通过拉伸、裁剪或放大规避宽高比／最小像素要求。批内一次准备／重复引用顺序和 JSON／multipart 的共用副本继续保留。main 沿原模型能力装配，非回执同步入口与既有 JSON 分支也使用同一准备结果；其他供应商路径没有批量迁移。编码总量与实际请求体 32 MiB 仍是项目预算，超限在付费 POST 前阻止，不截断素材或自动低画质重试。

| 原输入尺寸 | 旧提交尺寸 | 本轮离线提交尺寸 | 字节与 Alpha |
| --- | --- | --- | --- |
| 4500×6000 | 1152×1536 | 4500×6000 | JPEG 原字节相同 |
| 3828×4411 | 1333×1536 | 3828×4411 | JPEG 原字节相同 |
| 2926×4096 | 1097×1536 | 2926×4096 | PNG 原字节／Alpha 相同 |
| 3793×4741 | 1229×1536 | 3793×4741 | PNG 原字节／Alpha 相同 |

四图准备总量 22,570,852 bytes（21.53 MiB），当前编码请求模拟 30,094,707 bytes（约 28.70 MiB），在 32 MiB 内；MockTransport 验证实际请求中四个 Base64 内容均还原为原文件字节，外网生成 POST 为 0。这证明项目提交侧未再缩图，不等于供应商内部处理或模型最终服装细节效果已实测。

任务中心复用原 `image_preparation.items`，逐张显示原始／提交尺寸、原图直传／转换／超限缩小、原因及格式／Alpha；旧数据没有新处理字段时根据当时尺寸标为历史缩小，不改写原任务。经典 1280×720 与智能 1311×1013 原页面分别打开“日志 → 生成任务 → 详情”，同一独立本地 QA 回执显示四张原图直传，原反馈任务保留 2.11 MiB／历史缩边。无空白、框架覆盖或新增 JS 错误；经典页仅有既存 Tailwind CDN 使用建议。未移动原画布节点、换提示词或点击生成。

定向验证覆盖原字节保持、总像素／文件限额缩小、Alpha、EXIF／格式处理、批内并发与顺序、请求预算在 transport 前拦截、原生提交／拆层／重启回读、无回执 JSON 路径及任务中心历史兼容。原旧尺寸迁移测试错误地从 HEAD 取已经迁出的旧函数，本轮改用 `d8210980d5c773ff91798cac20e8cfb5c14ee92b` 实际运行捕获的 18 组固定结果，避免随 HEAD 和浅克隆漂移；旧尺寸业务算法未改。外部证据位于 `development/reference-quality-20261128/`，含改前源码／运行副本、离线请求核对、逐图记录、两类页面截图和定向结果。所有素材原件、原任务、凭据与归档保持；本地代码与预览已更新，无新增收费调用、Git 交付、正式发行或生产操作。旧工坊未声明的输入限制和新策略真实生成质量仍需后续独立证据。

<a id="smart-generation-feedback-20261128"></a>

## 2026-11-28 SUP-03.Z.O 智能画布生成节点四项反馈

负责人反馈正常生成出现逐张“供应商已受理”行、首张返回时多图节点布局不合理、新建节点继承 3 张以及底栏弹层和滚动条干扰。本批沿原 `codex/zhenzhen-video-compat-20261126` 本地候选追加，不覆盖既有视频、恢复、图层或预览修改，不操作原用户画布的生成任务。

| 反馈 | 原因与本地修复 |
| --- | --- |
| 正常受理明细干扰 | 原 smartImageTaskStatusHtml 输出所有 imageStatus；现在正常过程行不渲染，异常说明及原任务查询入口保留，回执数据和轮询不删除 |
| 首张导致放大／跳动 | 原 imageLayout／nodeBodyHtml 只按已返回张数选单图或网格，待完成位置随首张消失，pending 时还不复用媒体元素；现在原呈现模块 smartEntries 按 taskId／imageIndex 计算固定格，图片就地替代自己的占位，回执补可选 canvasTaskId／outputOrder 并排序，完整多图保留预留尺寸，部分结果也复用原媒体 DOM |
| 新节点默认多张 | 原 smartSettingsForNode 继承近期设置和画布默认 count；新节点 count 覆盖为 1，旧 runSettings.count 明确值保留，切换模式不从近期值覆盖当前数量 |
| 下拉与底栏 | 数量面板 overflow visible；点击式 top-layer 面板移除旧 ::after 悬停桥，其 8px 高度原本造成额外溢出和双滚动条。四面板共用 rgba(24,28,38,.94)／blur 14px／12px 圆角，长列表 5px 暗色滚动条；搜索框与个人模型按钮深色化，模型按钮 max-width 110→240px。上下／左右边界仍用现有 StudioDropdowns，未另加定位逻辑 |

实现只涉及原纯呈现模块、SmartCanvas 原显示／回执函数、样式与缓存键。正常状态字段仍保存，查询不中断，没有重投任务、替换供应商、限流或迁移。旧部分产物缺少图片任务映射时兼容显示，不能反推缺失的历史任务身份。经典呈现入口不改其业务方法；它只更新同一共享模块的缓存键。

本地受控回执使用原服装画布的四张输入和三张已归档结果，在独立 QA 画布 `a551e0310d894e109e5e90adbaf26848` 中按 B 部分返回、B 完成、C 完成、A 完成推进；夹具只写本地 journal 和原画布 API，没有调用生成提交接口。0／1／2／3 图均保留三格，位置与节点 420×420 尺寸不变，部分和最终 B 不重复。最终存为 A／B／C，原任务 ID 与序号保存在原图片 JSON，GET 回读／页面重开通过。之后为底栏验收主动使用原“生成设置”居中视口，重开后的屏幕坐标随保存的视口变化，节点自身位置和尺寸不变。

实际页面先把当前 QA 节点选为 3 张，再通过底栏添加节点创建上传节点，新节点显示 1 张。旧源节点仍为 3 张。四面板背景／边框／阴影／blur 与要求一致，count 的 scrollHeight=clientHeight=95 且 overflow visible；平台／模型／尺寸面板没有原 8px 多余溢出。长列表滚动条实测 5px／rgba 白色 .16，搜索框 6px 10px padding，模型 gemini-nano-banana-2.1 完整显示，搜索 gemini 仅显示三项匹配。模型／尺寸面板下方空间不足时出现在触发器上方，所有面板位于 1280×720 视口边界内。关闭菜单、选择模型和数量均继续原入口，没有点生成。

原页面和独立页均为同一本地 QA 身份。独立验收页无空白、框架覆盖层或 console error／warn。定向检查复用原输出、智能日志、视频续查、图层尺寸、下拉定位与工具栏入口；测试夹具补齐新共用模块及既有时间投影依赖，不为 CSS 写镜像断言。完整结果保存在外部 `development/smart-generation-feedback-20261127/`，目录名沿用开工日，收口日期为 11 月 28 日；含源码基线、回执脚本／身份、布局阶段数据、四面板截图和 browser-verification.json。没有新增收费生成、生产修改或源码提交，模拟证据不代表新一轮真实模型质量验证。

<a id="output-review-20261127"></a>

## 2026-11-27 SUP-03.Z.O 图片结果重复占位、顺序与多输入审核

负责人提供生产 11.3 录屏及四张截图：结果返回后短暂增加“部分完成，其余仍在跟踪”卡片，多个模型输出按完成先后出现，预览只能与第一张输入比较。本轮在 `codex/zhenzhen-video-compat-20261126@b5251ccc` 加既有未提交候选上实施，未覆盖此前视频／隔夜恢复修改，不新增收费调用或操作生产。录屏文件 71.07 秒，截图直接展示同一任务图片与占位并存；代码定位不以供应商生成速度解释客户端显示问题。

| 问题 | 已定位原因 | 当前行为 |
| --- | --- | --- |
| 短暂多卡 | renderOutputGrid 与局部刷新分别列出图片和全部 pending；部分结果已加入 images，pending 等最终状态才移除 | 同一平台任务有图片即用图片占原位置；跟踪状态附在原卡，失败待核对仍可查原任务，不增加一张活动占位 |
| 顺序及模型难辨 | 结果完成时追加 images；输出没有模型名 | API 图片新任务生成提交前给原 pending 分配 outputOrder，回包将序号／请求模型放原 run；显示和保存数组同序，卡片及预览显示冻结模型 |
| 只有第一张输入 | appendOutputImages 的旧比较映射只存 refs[0]，预览只读取该映射 | 优先读取该结果的 run.refs，识别全部图片引用，去重并过滤非图片；左下胶囊任选输入，原双击切换和滑杆继续有效，旧单图映射作为回退。初版额外按钮已由下述 UI 反馈移除 |

`canvas-output-presentation.js` 只计算条目／位置／模型／输入，调用、任务、存储和凭据继续原边界。HTML 加载该模块并更新缓存键，CSS 只增原卡标签和预览素材条。返回部分图片后仍通过原任务 ID 继续查询；没有取消后端任务、自动换源、重试生成或新调度。局部刷新保留媒体 DOM，只更新模型／状态／耗时徽标，修复本轮验收发现的“最终服务端耗时已正确、原卡尚显示部分结果时耗时”的滞后。旧输出没有提交序号或模型元数据时保留兼容，不从当前生成器编造历史身份。

本地受控任务 A/B/C 的模型为 Seedream 5.5、GPT Image 2、Seedream v5-pro，复用既有复杂服装原图／图层及已归档宽／方图作为返回素材；这些是呈现夹具，不冒称三次新真实模型生成。任务按 B 部分返回、B 完成、C 完成、A 完成推进：初始三占位；B 部分返回后三卡／两个占位；最终三图／零占位，位置始终 A→B→C。保存刷新后原本人接口回读的 URL／模型顺序一致，refs 分别为 3／2／3；没有在换模型或换输入时串用当前配置。

首次恢复与部分返回在 core `127.0.0.1:13001/static/canvas.html` 原页面验证；随后用原本地 QA 身份在 `127.0.0.1:18000/` 首页登录，经无限画布列表打开同一画布，实际点击第一张输出、任选第二／第三张输入、切换只看结果、打开第二张结果的两张输入及滑杆拖动通过。1280×720 内置浏览器无空白、框架错误页和页面 error；仅 core 页面有既有 Tailwind CDN 构建方式警告。未在本轮重做其他浏览器、普通账号鼠标及手机现场验收。

定向验证包括 `test_canvas_output_presentation.js`、`test_canvas_performance.js`、`test_canvas_image_timing.js`、`test_output_video_preview.js`、两份业务 JS 语法，以及原 Python 入口运行。performance 夹具补齐既有 ModelPicker 环境与实际 gcd 比例规范化，未为本次呈现修改尺寸业务规则。文档检查与合同结果记在外部 verification；未跑无关全量回归。证据目录 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/output-review-fixes-20261127/` 保存改前源码、受控回执脚本／画布身份、browser-verification.json、部分返回／顺序／多输入截图和源码候选副本，不包含环境凭据或数据库。

本批新增供应商生成 POST／费用 **0**。源码待负责人审核，未提交／推送、合并、发行或更新生产 11.3。历史结果的缺失输入快照不能凭空补齐；仅保存一张旧比较引用的历史条目继续能比较该张。新结果的模型标识来自请求快照，不根据供应商实际内部路由推断模型真实性。

### 后续反馈：只改输入切换器 UI

本编号最新深色反馈按两类画布分别处理：复用 `theme.js` 已有的 html／body `theme-dark` 标记，经典 `.output-compare-source*` 和智能 `.compare-thumbs`／`#compareToggleBtn` 增加深色覆盖，背景 rgba(24,28,38,.85)、blur 12px、白色 .12 边框与 .45 阴影；文字／箭头白色 .85，缩略图底色 #262b36、白色选中框及深色 .65 角标。智能画布保持原横向输入选择和原开关，没有改成经典抽屉，也未改变其白天布局。经典 theme.css 对预览 img 强制 background／border-color，因此仅在 `#outputCompareSources` 内以限定重要性覆盖这两项；全局主题和主图样式不改。

本轮 CSS 仅新增 `.theme-dark` 作用域行，两份业务 JavaScript 与改前副本逐字节相同，两份 HTML 只有 CSS 缓存键变化。原首页进入经典预览，白天样式／主图／提示词几何与改前采样完全相同；深色展开及点击第二张更新 2/7，白色 2px outline 和实际缩略图 #262b36／.12 边框确认。智能画布原预览／对比开关启用、缩略图取消／重新选中、明暗切换实测，主图几何不变，原滑杆保持 50%。独立 1280×720 经典与智能页面均无脚本 error，经典保留既有 Tailwind CDN 构建提示；未扩为移动端或全浏览器验收。

证据追加外部 `development/output-compare-dark-20261127/`：六份源码基线、protected-source.json、browser-verification.json 和两类明暗／局部截图。复用现有相关检查，不为纯配色新增实现镜像测试，不触发模型生成或生产操作；源码仍为本地候选。

最新反馈将横向胶囊升级为悬停向上抽屉：左下 16px／z-index 20 保持原定位，收起时为 28px 当前缩略图、1/N 计数与上箭头，玻璃背景 0.88／blur 12px／padding 5px 8px。上方抽屉以 opacity／translateY(8px) 的 200ms ease 过渡展开，箭头旋转 180°；8px 透明区域连接触发器与面板，无鼠标盲区。列表竖排 40px 缩略图、6px 间隔，浅灰底／细边／角标及黑色选中框保留，最多五张高度 230px，超出可纵向滚动且滚动条隐藏。

本轮仍只改原渲染函数、胶囊事件部分和 `.output-compare-source*`，HTML 仅更新缓存键。点击就地更新原输入 src、aria-pressed 和锚点缩略图／计数，不重建列表或重置其滚动位置。其余 JavaScript、CSS 与本轮改前副本逐段一致；原滑杆／对比模式、主图／缩放及底部提示词栏均在保护范围内。

本地首页同一 QA 身份实测：初始 1/6 收起，悬停 opacity 1／translateY 0／箭头 180°；指针位于触发器上方 4px 的透明桥接仍保持展开，移出后隐藏。真实鼠标滚动到第六张再点击，原输入与锚点同步切换、计数 6/6，滑杆 5.60074%、clipPath、1.1 倍 transform、模式、主图与提示词前后一致。横图七张列表高 230／scrollHeight 322／scrollTop 92，末张选中 7/7 且主预览 scrollTop 0；零／单张隐藏且内容为空。原预览、主图和提示词栏几何与改前一致。

证据保存在外部 `development/output-compare-drawer-20261127/`，含保护区域核对、桥接／切源记录、边界数据、收起／展开截图及源码副本。工具对被裁切缩略图的定位点击曾自动滚动隐藏祖先，未计作通过；改用真实鼠标滚动到可见项再点击完成验收。日志保留一条无源码位置的 MutationObserver observe 错误，未扩大修改原功能或据此声称页面无错误。相关原 Python 入口、JS 语法及文档检查通过，未新增模型提交、费用、生产操作或 Git 提交。以下为此前横向胶囊阶段的历史记录。

缩略图边界的再次微调仅在原 img 规则加入 `background:#f3f4f6`、`border:1px solid rgba(0,0,0,.08)` 和 border-box，外部尺寸仍为 36×36，CSS 缓存键更新。JavaScript 与改前逐字节一致；原首页回读三张缩略图样式、选中第二张及原 2.70913% 滑杆恢复核验。其余 CSS 与 HTML 控件不改，无新增测试或收费调用；局部截图与范围核验追加原外部目录 thumbnail-border 文件。

负责人明确禁止改动原滑杆、对比逻辑、主图展示和底部提示词栏。此前移除白底通栏、计数和额外对比按钮，仅留预览容器左下 bottom／left 16px、z-index 20 的毛玻璃胶囊；外层 padding 6px、圆角 12px、0.85／hover 1 透明度，缩略图 36×36、8px 圆角、左上 10px 小角标，选中为黑色 outline，非选中 0.6／hover 1 并 scale(1.05)。超过五张时列表最大 210px，全部输入可横向访问；原 theme.css 全局 thin!important 会显示滚动条，只在胶囊选择器中覆盖为 none，未改全局样式。

运行时代码只改 `renderOutputCompareSources`、`initOutputCompareEvents` 的胶囊事件部分及对应 CSS；HTML 只更新 JS／CSS 缓存键。点击只换当前输入 src 和 aria-pressed，不重建缩略图列表、不重置滚动位置、模式或缩放；胶囊内双击不传给原预览切换。预览其他区域的原双击、滑杆事件、主图样式和提示词栏均与本轮改前源码保持逐段一致。

原首页、同一 QA 身份和原画布在 1056×1013 内置浏览器复验：切源前后 slider=71.3256%、clipPath、主图 URL／transform 和 compare-mode 完全相同；预览、主图、结果图、提示词栏的尺寸／位置相同。横图 1920×1080 和竖图 1024×1536 均左下定位。独立本地边界画布验证 0／1 张时胶囊内容为空且 hidden，单图原双击比较仍有效；7 张列表 clientWidth 210／scrollWidth 294，末张可选择、scrollLeft 约 81.33，原生与 WebKit 滚动条均隐藏。悬停实测父容器 0.85→1，未选中缩略图 opacity 1／scale 1.05，原生 title 为“切换对比输入图 N”。

证据在外部 `development/output-compare-capsule-20261127/`：四份改前源码、前后布局／滑杆数据、边界画布、横／竖图截图及 protected-regions.json。一次跨页工具验收日志出现无源码位置的 MutationObserver observe 错误；未据此改动原功能，独立新开首页沿相同入口进入七图预览后未复现，console error 为 0，分别保留原记录与 fresh-page-health.json。1 项相关 Python 入口、JS 语法和本批文档契约验证通过；未扩成全量回归、收费生成、生产操作或源码提交。

<a id="official-fallback-proposal-20261127"></a>

## 2026-11-27 透明能力分类与火山方舟官方兜底提案

负责人明确旧工坊 `ai.t8star.org` 优先，新站 `api.seedance.nz` 后续单独决定是否长期接入；本轮先给方案，不安装依赖、不接新站、不做新付费验证。直接生成透明图片与拆出透明图层按不同业务合同维护：

| 平台／路径 | 已有依据 | 当前边界 |
| --- | --- | --- |
| 旧工坊普通 seedream-v5.5 | 已测复杂服装根层 background 及 metadata 请求原图均为 RGB | 该场景直接透明未通过；不能扩大成该平台全部型号不支持透明，参数透传／上游原因未明 |
| 旧工坊 seedream-v5.5/layer-decomposition | 原项目任务返回有效 Alpha 图层，位置／层序保留 | 属于拆层成功；复杂独立人物遮挡／重建和规整文字质量不是全部通过 |
| 旧工坊 gpt-image-2.6-flare／sunburst 官转组 | [生成请求](https://gpt-best.apifox.cn/api-534896365)、[编辑请求](https://gpt-best.apifox.cn/api-534982355)与[背景定义](https://gpt-best.apifox.cn/schema-327743737)声明 transparent、PNG／WebP | 直接透明候选，尚未完成本项目复杂服装实测；需要准确 Key 分组，不能只换模型名就认定可用 |
| 旧工坊 gpt-image-2 | [分组说明](https://gpt-best.apifox.cn/api-447258891)：逆向组只列 model／prompt／size／image／quality，官转组声明参数透传 | 逆向组不以 background 当作可用；官转声明仍需真实产物验收 |
| 新站 zhenzhen-image-g-v2.5-flare／sunburst | [新站公开文档](https://api.seedance.nz/docs/llms.txt)列背景参数，透明需 PNG／WebP；lowprice 无透明背景选项 | 文档支持且未实测，当前不接入；新站型号／单数路径／metadata 与旧站严格分开 |

### 官方 SDK 事实

[方舟安装及升级 SDK](https://docs.volcengine.com/docs/ark/install-and-upgrade-sdk?lang=zh)推荐 Python `arkruntime`，导入 `from arkruntime import Ark`；旧 `volcengine-python-sdk[ark]` 仅在新版暂不覆盖所需 API 时考虑，不默认并装两套。[快速入门](https://docs.volcengine.com/docs/ark/quick-start?lang=zh)统一官方基础地址 `https://ark.cn-beijing.volces.com/api/v3`，分别提供文本／理解、`images.generate` 和 `content_generation.tasks.create`。账号仍需开通相应模型服务、可用凭据及余额；SDK 不代办这些条件。

[官方 SDK 源码说明](https://github.com/volcengine/ark-runtime-python)提供同步／异步客户端、类型和超时／重试设置；默认存在自动重试。若后续用于收费创建任务，建议在该提交路径显式关闭 SDK 自动重试，继续原项目的受理未知／原 ID 查询策略。发行只锁定已验证版本，不在员工启动时自动升级。项目固定 CPython 3.14.6 及离线锁文件，实际依赖、打包和重启恢复须独立验收；本轮未宣称兼容性已验证。

SDK 更新可以减少新 API 字段与 HTTP 封装维护，但不等于更新后所有模型可直接出现在产品。相同 API 族的新模型通常只需新增准确模型 ID、能力／素材规则及验收；新 API 或字段再评估升级包与最小映射，不能绕过前后端一致的参数校验。

### 建议的最小接入方案（待负责人决定）

保持现有节点 → 能力规则 → 原素材／凭据／任务服务 → 供应商适配 → 原归档。已有 `enterprise/providers/volcengine_images.py` 就是方舟图片边界，先复用其真实能力和服务；如选择 SDK，只在供应商内部替换传输，不把 SDK 对象带进节点、main 大入口或任务数据库。不新增任务库、调度器、通用路由 DSL、并发门槛或第二套凭据系统。

| 业务族 | 官方备用候选 | 实施和验收边界 |
| --- | --- | --- |
| 生图、智能改图、多图融合、智能多尺寸、分层／透明 | Seedream 家族；5.5 文档列原生 RGBA 与拆层 | 复用已有图片适配；逐功能映射尺寸／图片上限／背景及分层合同，用复杂服装验收框外像素、Alpha、中文和遮挡，不能只看 HTTP 成功 |
| 视频、动态海报 | Seedance 家族 | 在原 CanvasVideoTasks 和媒体预检边界补官方适配，前后端按精确型号显示参数；受理／重启／归档先模拟，再另批少量真实生成 |
| 对话、提示词与图像理解 | 豆包 Seed 系列 | 原文本／Agent 调用边界增加官方配置与必要参数映射，验证视觉输入、工具调用及中断语义，不从图片 SDK 接线推断 Agent 全流程可用 |
| 精确点击抠图、发丝轮廓、严格像素重建 | 现有本地分割或另行核实的官方图像工具 | 方舟生成模型不自动等同确定性分割；[图片 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)的 RGBA／图层能力不保证每个复杂样本都保真。此项单独列未覆盖，不以“全部业务保底”掩盖 |

建议分三步：①先确认上述覆盖矩阵和旧站／官方主备关系；②只补已选业务族的最小适配，离线／模拟、原页面、普通身份、原任务重启恢复通过；③在另行批准预算且官方账号恢复可调用后，少量复杂服装真实验收、固定版本与正式发行／部署。先让用户明确选择官方备用；自动故障转投另行评估，供应商可能已受理的任务不得换来源重复生成。官方解决稳定的供应路径，并不保证与第三方各型号同价或逐像素同效。本轮没有把提案写成已获实施授权或当前交付完成。

<a id="image-overnight-timing-20261127"></a>

## 2026-11-27 SUP-03.Z.T 员工关机后次日恢复的图片耗时与 ID 提示

负责人报告正式 11.3 的局域网员工客户端生成期间关机，次日显示图片耗时 921m42s、供应商任务 ID 未取得。截图任务为 `canvas_img_752d8fed2f8e4acf91ac8fac50e58f3a`／custom-api／seedream-v5-pro：提交 2026-11-26 18:01:24，平台子请求结束 18:03:10（106 秒），供应商控制台 18:01:25–18:03:04（99 秒），画布日志 2026-11-27 09:23:06。921m42s 精确等于从提交到次日页面取得结果的间隔，不是截图中供应商的实际生成时间。平台时间还包含请求与归档；相差的 7 秒未单独拆分测量。

以 `v2026.11.3@a5613da` 对照当前候选：经典 `appendPendingImageResults` 和智能 `finalizeSmartPendingTask`／恢复日志用本机 now−started 结算，原轮询仅把 result 交给呈现、未采用 journal 的创建及完成时间。故客户端隔夜后才恢复输出时误把离线间隔写入卡片和日志；主机已在前夜完成，与“因客户端关机而上游一直生成”不同。生产 IAB 确认为 11.3／Aidan02；该账号本人任务里没有反馈员工这笔任务，未绕过权限、重试生成或写生产。负责人最后的 nano-banana-pro-2k／image-sync JSON 为另一笔示例，未据此认定 Seedream 原回包类型。

实现保持原任务服务：`canvas_image_recovery.image_task_timing` 只从原记录投影时间，GET 与手动续查携带可选 timing，不用可因续查改变的 updated_at；未知结束时间不补造。`canvas-task-query` 换算毫秒并兼容旧服务端的 created_at／result.timestamp，两类画布继续原 ID GET，经典卡片及日志一致，智能多子任务按最早开始／最晚完成累计且中途保存可恢复。任务中心只把成功图像无异步 ID 改成说明，未知受理仍保留核对提示；`ImageReceiptSink` 增加 x-oneapi-request-id 追踪头兼容，仍与 upstream_task_id 分开，不以追踪 ID 发异步查询。未取得这笔生产原始头，不能声称新增头兼容就是其已证实根因，也不能恢复原来没有保存的 ID。模型、素材、Key 绑定、并发、付费提交与权限无变更。

验证使用同一既有复杂服装海报，创建两份本地 QA 的“已完成服务端记录＋隔夜仍 pending 的画布”夹具；没有供应商生成 POST。原经典／智能页面在 `127.0.0.1:13001` 实测恢复后 1m46s／1:46，图片和日志 106000ms、各一条，保存重开日志不变；控制台错误 0，无框架错误页。经 `127.0.0.1:18000` 原本人接口回读任务与归档；这与生产登录及普通身份端到端验收分开。Node 五组检查覆盖经典原 ID 只读、智能多图中途保存／重开、共享协议、任务中心与既有视频恢复；CP314 定向回执、图像执行及恢复集成验证按本批结果登记，不跑全量回归。证据在外部 `development/image-overnight-timing-20261127`：改前副本、两份 fixture 身份、verification.json、服务日志和源码候选快照。

本批为本地待审核修复：未重新生成这笔任务、未新增付费调用、未改生产配置／文件、未修改历史错误耗时或强行补供应商 ID，未提交／推送或发行。待办为读取原生产回执／响应头核对 ID 来源，负责人审阅后固定正式候选与升级验收；不能将本地页面验证写成已修复生产。

<a id="seedream55-parameter-audit-20261127"></a>

## 2026-11-27 SUP-04.S55 旧工坊参数与新站封装交叉复核

负责人指出此前未测试新站 metadata 在旧站的实际效果，明确批准本批新增 **不超过 3 元、最多 3 次生成提交**。此前各图片批次余额不滚用。本批外部诊断直接请求 `ai.t8star.org`，只使用原 DPAPI 保存的第一个新增工坊 Key，未回显、改写或发送给新站。源码仍为 `codex/zhenzhen-video-compat-20261126@b5251ccc` 加原本地候选，没有将新试验协议接入业务代码、开启正式来源或改生产配置。

### 当前参数依据

旧站鉴权模型列表仅找到 `seedream-v5.5` 与 `seedream-v5.5/layer-decomposition`，未列新站 t2i／i2i／Dola 别名；目录可见不是所有参数可用的证明。旧站 `/api/pricing` 当前说明普通图生图最多 10 张参考、输入不必带透明通道、1K／1.5K／2K 或宽高像素、背景 auto／transparent／opaque，透明需 PNG，默认关闭水印，提示词优化只有 standard，不支持组图／联网搜索。它把相同普通生成描述用于拆层型号，不能据此推断拆层支持多参考图或普通背景控制。

[旧统一格式](https://gpt-best.apifox.cn/api-514194485)与[旧普通接口](https://gpt-best.apifox.cn/api-485030908)仍用 `POST /v1/images/generations`、`model`／`prompt`／`size`／`response_format`／`output_format`／`image[]`；其 5.5 目录关联的[旧拆层页](https://gpt-best.apifox.cn/api-522995149)没有普通 5.5 专用字段说明。[新站文档](https://api.seedance.nz/docs/)和供应商 `Comfyui-zhenzhen@ea1ace13f6a89ca587186e2bedd8e8141364eab9` 的 `seedream55_contracts.py` 则明确使用单数 `/v1/image/generations`、`seedream-v5.5-i2i`／`images`、metadata 背景／格式／分辨率。新站的文档及源码不能直接当作旧站字段已透传的证据。

| 字段／范围 | 已取得的旧站证据 | 尚未证明 |
| --- | --- | --- |
| `model` | `seedream-v5.5` 真实生成；拆层后缀已有原批次证据 | 新站 t2i／i2i／Dola 别名在旧普通接口的可用性 |
| `prompt` | 当前复杂服装改酒红色生效，返回 revised_prompt | 旧站完整长度边界、优化器内部规则 |
| `image` | 一张原始 RGBA PNG data URL 成功；既有请求也使用此字段 | 本批没有另做 10 张上限或全部编码组合 |
| `size` | 根层 `1024x1536` 返回同尺寸；原批次保留其他指定尺寸证据 | 所有档位与自定义宽高边界；新 metadata.resolution 是否生效 |
| `response_format` | `url` 成功并下载供应商原文件 | b64_json 只在本批失败的 volcv 路径请求，未得到图片验证 |
| `output_format` | 原请求和当前结果均有 PNG，目录声明 jpeg／png | 新 metadata.output_format 是否被读取，不能因默认同为 PNG 就认定生效；JPEG 切换未在本批实测 |
| `background` | 此前根层 transparent 与本批 metadata.transparent 都未取得有效透明图 | 参数是否完整透传、上游路由及模型遵循原因 |
| `watermark` | 目录声明默认 false，原请求可携带 false | 开／关对照和新 metadata.watermark 的实际影响 |
| `metadata` | 普通接口接受该对象、请求成功 | 其中 resolution／output_format／background／watermark 是否被透传或使用；200 不证明各子字段生效 |
| 层数／OCR | 旧批次 max_images 没有限住输出数量，text_recognition 未返回 OCR，全部产物仍保留 | 新站 metadata.max_images／text_recognition 在旧工坊未测试；不解除现有能力限制 |
| 其他候选 | 目录提到优化 standard；新站有 safety_identifier 等规则 | seed、quality、mask、组图数量、联网和新站特有字段均未因此认定旧站支持 |

### 三次实际提交与结果

全部使用同一复杂服装透明人物原图，不新增简单自制样本。输入 1024×1536 PNG、RGBA，1,455,153 字节；Alpha 0–255，其中全透明 925,641、半透明 29,054、全不透明 618,169 像素。按新封装、完整新合同和错误回包发现的原生转发逐次推进，各一次 POST，响应不明时不重投；没有绕过三次上限执行更多收费参数扫描。

| 次序 | 实际路径及改动 | 结果 |
| --- | --- | --- |
| 1 | `/v1/images/generations`；`seedream-v5.5`，原 `image[]`／根层 size／url，移除根层背景／格式，将 resolution=1k、output_format=png、background=transparent、watermark=false 放入 metadata | HTTP 200；1 张 1024×1536 PNG，RGB，Alpha 转换后全部 255，透明像素 0。保留女性和复杂服装，开衫改为酒红，背景变成实色白底。不能据此认定 metadata 子字段已生效 |
| 2 | `/v1/image/generations`；完整新站 `seedream-v5.5-i2i`、`images[]`、metadata，域名仍为旧工坊 | HTTP 404 Invalid URL；新站单数入口在旧站本次不可用，未执行模型，不能单独据此判定别名解析行为 |
| 3 | 第 2 次错误回包明确提示存在 `/volcv/v1/images/generations`；用旧 `seedream-v5.5`、原 image／size、根层 transparent／PNG，response_format=b64_json | HTTP 500，供应商返回上游 DNS lookup / no such host；没有图片。它只证明该备用转发本次上游不可达，不能归因于本机 DNS 或据此判断透明／b64_json 参数效果 |

供应商 Request ID、脱敏后的完整请求、原响应、原图与像素统计保留在外部 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/seedream55-parameter-audit-20261127/`。`verification.json` 记录本批顺序、次数与费用；`parameter-contract.json` 是分证据等级的字段清单，`public-source-evidence.json` 保存准确源码版本。请求记录用本地素材身份代替 Base64，不包含 Key；原响应可能含限时下载地址，不进入公开仓库。

### 费用、收口与剩余边界

共 **3 次生成端点 POST、1 次成功出图、2 次错误回包**。第一笔用量先按预扣观察到增量 1.1475 元，之后回落；最终同 Key 时段聚合增量 **0.2245644 元**，低于批准的 3 元。记录使用供应商既有 total_usage 与公开换算系数 1.35；这是聚合读数，不是逐任务发票，不能外推任何失败均会退款。批次已设 closed，不继续滚用余额。

新 metadata 在旧站没取得透明成功，完整新路径已 404，备用原生路由遇到供应商 DNS 错误；不能声称已还原旧工坊全部服务端参数，也不能仅凭这些失败断言模型本身不支持透明。后续准确缺项是供应商确认普通接口字段透传／有效透明样例及 volcv 路由故障，再决定是否需要另一批有界验证；不对现有业务加入自动切换端点、Key、型号或收费重试。没有改业务源码、原任务／归档、生产或新增凭据，没有提交／推送／发行。与本批前候选副本逐字节比较的 28 份业务文件无变化；155 文档／745 本地链接检查、17 项文档契约及 `git diff --check` 通过，不用这些检查替代本批真实结果。

<a id="sup-04-vid"></a>

## 2026-11-26 SUP-04.VID 视频适配与生成前检查（本地候选）

负责人要求继续实施，最新生产截图确认 `https://ai.t8star.org` 使用“异步协议”且标签 APIMART。本轮在 `codex/zhenzhen-video-compat-20261126`、Base `b5251ccc0a7b430318e1f0f96a1419556f8577ff` 上继续，未提交／推送新修订、建 PR、发行或操作生产。下方只读调查及正式 11.3 表保留其阶段含义，不能作为本候选或生产的最新通过清单。

### 2026-11-27 原页面反馈：仅呈现支持的开关

负责人指出 Grok 下仍显示大量无效开关。旧呈现会保留显式开启的不支持项供用户取消；这虽保留旧设置，但增加了无效内容。现按负责人要求替代该呈现约定：智能和经典画布仅显示当前型号／通道支持的开关，没有支持项时收起整行；隐藏可信素材模式时，其来源入口一并隐藏。

`model-picker.js` 继续读取同一能力规则，同时计算当前有效参数，隐藏项按关闭值参与新请求和本地校验，原画布保存值不变。两类实际生成函数使用该参数构造普通开关、首尾帧角色及可信素材引用，避免隐藏的旧开启状态继续生效或阻止生成。切回支持的型号仍显示原开启状态。时长／比例／清晰度等可见参数的非法旧值保持提示，后端严格校验及已受理任务恢复不变；没有另建能力表、协议或任务分支。

验证：`test_zhenzhen_video_compatibility.py` 与 `test_canvas_video_tasks.py` 共 **30 项通过**；既有 `test_video_canvas_resume.js` 扩展两类实际提交函数，验证隐藏项不发送为开启、参考图不遗留不支持的帧角色／可信地址、原值不被修改，原受理／保存冲突场景继续通过。三份 JavaScript 语法检查、17 项文档契约及 155 文档／742 本地链接检查通过，`git diff --check` 无错误。未重跑全仓回归。

原首页交互：经典画布 Mini 开启水印／固定镜头后切 Grok 1.5，无开关且合法参数下可生成；切回 Mini 水印仍开启。负责人智能画布的 Grok 1.5 开关数量为 0，原非法 adaptive 比例仍提示；主动选择 16:9 后运行可用，切 Mini 显示生成音频、镜头固定、水印、全能参考、首尾帧 5 项，切回 Grok 无残留开关。固定预览 5 份前端文件已同步，原画布和登录保持。此轮未点击生成，真实供应商请求与新增费用为 **0**，未新增提交／推送、发行或生产操作。真实出片、计费／退费、Kling 合同及媒体工具部署仍按原缺项。

### 2026-11-27 原页面反馈：生成面板跟随

负责人指出节点下方生成框的跟随效果不一致，要求先分析官网代码。当前官网登录画布 `23234777-3d5f-45a1-b7e2-6b382bd619e4` 保留 19 节点、未提交生成；公开前端当前主入口 `main.806cae0e14.js`。从本次页面实际加载的脚本定位：`6841.88a21e4f35.js` 的模块 `84904` 通过节点几何和 viewport 计算屏幕位置，浮层 portal 到 renderer、默认不启用视口边缘避让；`7244.f3d117ca75.js` 的 node-toolbar 接线为 Bottom／offset 20，交互时隐藏；`4194.af8a6875e6.js` 给出 680px 宽、窄屏最大宽 `100vw - 48px`。原始公开文件及脚本索引位于外部 `composer-follow-20261127/`，未将竞品整包或登录信息纳入项目。这是公开客户端证据，不是私有后端源码。

官网实测：约 21% 下选中空视频节点，面板宽 680px、高 206px，居中且底部相距 20px；抓手平移 700px 后面板左边为 -163.37px，没有吸附回屏幕；缩放到 50% 后宽高仍 680×206，继续跟随节点。官网只操作选择／视口，未改节点内容或触发生成，结束使用“适配画布”恢复可浏览视图。

原项目 `positionComposerForNode` 在 world 内用世界坐标放置面板，宽度随画布缩放；另外按视口左右、顶部与底部 dock 夹取坐标，节点越界后面板单独停在边缘。现在 `canvas-composer-layout.js` 只负责屏幕投影和宽度，composer 在 shell 内固定挂载。节点底部中心投影后增加 20px，不做独立夹取，保持 680px／两侧 24px 的响应宽度；节点拖动／调整尺寸用原交互 class 隐藏，结束后恢复。节点重绘不再移动输入 DOM，保留原草稿和输入法上下文；引用菜单不再重复除以画布 scale，dock 显式聚焦按当前视口转换回世界坐标。图片／视频共用这套布局，现有控件内容、协议、凭据、任务及归档没有迁移。

定向验证：原 `test_canvas_dock.js` 扩展实际定位与引用菜单函数，覆盖 0.2／0.5／1／2／4 倍缩放的固定面板尺寸和间隔、负坐标／底部越界不吸附、640px 宽窗口、dock 屏幕到世界聚焦、caret／引用按钮定位；既有顶部工具、原面板路由、Escape／键盘和不提交生成检查继续通过。两份 JavaScript 语法、原返回保存检查、17 项文档契约及 155 文档／743 本地链接检查通过，`git diff --check` 无错误。原首页进入 `577c89660c7c4d5b879845ce918e83a6`：82% 时节点宽约 259.12px，30% 时约 94.06px，面板均 680px；缩放、平移与拖动结束后的底部间隔约 20px、中心偏差小于 0.02px。取消选中隐藏、重进恢复、临时输入及引用菜单、图片／视频切换通过，临时测试文字已清空；控制台新增错误 0。此窄屏场景为定向代码检查，未写成实际设备验收。

预览同步当前 4 份前端文件并保留原登录和数据；列表中遮住入口的两张旧测试卡片仅通过界面移开，未改列表源码。源码及交互前副本在本批外部目录保存。本次没有生成 POST 或费用，没有后端／模型协议改动、源码提交／推送、发行或生产操作。负责人本轮效果审核和 VID 原真实出片／计费／Kling／部署缺项分别保留。

### 原因与实现

正式 11.3 将异步语义与 APIMart 专用协议混淆，使贞贞地址进入 `/v1/uploads/images`，上传 404 后没有进入视频生成。现在贞贞身份与 APIMart 互斥，设置页明确显示“APIMart 专用协议”；贞贞本地素材使用供应商画布实际采用的 `/v1/files`。新模型的参数错配独立修复，不能仅把生产协议改为 OpenAI 就宣称全部模型已兼容。

`zhenzhen_video_profiles.py` 只定义精确型号、通道及参数／素材能力；`zhenzhen_video.py` 负责验证与协议转换；`zhenzhen_video_execution.py` 编排已有 HTTP、上传、受理与归档注入；`video_reference_preparation.py` 只读当前授权可解析的素材、解码图片并探测音视频。main 只装配原凭据、素材解析、任务受理和归档，移除原重复构造分支。没有新队列、凭据表、任务表或并发限制。

所有输入先检查，再开始素材上传和生成：文件存在／非空、应用单文件 50MiB 范围、PNG/JPEG/WebP 解码与实际 MIME、音视频容器／真实流和有限时长、当前型号数量与时长上限。原图字节及 Alpha 不重编码；不会截取前几张参考图或前几段音频。官方 Sora 首帧另检查与请求画幅对应的 1280×720／720×1280 像素。此预检减少已知错误，不承诺供应商服务可用、内容审查通过或失败一定不计费。

CanvasVideoTasks 在识别已有请求后、绑定新调用来源前执行参数检查；同请求重复读取不重新校验或提交。已受理任务在查询前保存原 ID、实际路由与原凭据版本；旧 generic 和曾误配 APIMart 的冻结回执按原协议 GET，不能因新映射改成另一个生成入口。未知受理不自动换端点、Key 或型号重交。原权限／Owner／归档仍走现有边界。

两类画布共同读取服务端能力：时长离散集合／范围、比例、分辨率、选项、参考数量及通道联动。时长、比例、清晰度等旧无效值保留可见并禁用生成；功能开关按上方 2026-11-27 反馈隐藏不支持项并从当前有效参数过滤，不改原保存值。新经典节点按模型采用合法初始值。Sora 相同 ID 的两类 Key 分组必须显式选择；分组和时长不能静默推断。1080p 放大另计费用按贞贞 2.5 说明提示。未落实协议的目录型号显示“尚未适配”，不允许收费试错；既有回执续查不受此新提交限制。

### 当前精确型号清单

以下为 **27 个型号的本地协议适配**，不是 27 个当前真实出片通过，也不是对 Key 分组／余额／当前供给的保证。

| 系列 | 本地已适配的精确 ID | 本批接入范围 |
| --- | --- | --- |
| Seedance | `doubao-seedance-2.5`、`doubao-seedance-2.0-mini`、`doubao-seedance-2-0-260128`、`doubao-seedance-2-0-fast-260128` | 原生 `/seedance/v3/contents/generations/tasks`；Mini 4／10／15 秒、480p／720p；参考图／视频／音频和首尾帧，2.5 的 1080p 放大额外费用提示 |
| Grok | `grok-imagine-video-1.5`、`grok-imagine-video`、`grok-1.5-video-6s`、`grok-1.5-video-10s`、`grok-1.5-video-15s` | 前两种保持各自 JSON／XAI 协议；后三种单张图 `input_reference` multipart、固定时长及 720p，不把名称相近当作同一接口 |
| Veo | `veo3`、`veo3-fast`、`veo3-pro`、`veo3-pro-frames`、`veo3-fast-frames`、`veo3.1`、`veo3.1-fast`、`veo3.1-pro`、`veo3.1-components`、`veo3.1-fast-components` | 统一 v2；当前接入 8 秒档，输出分辨率由型号决定；不传接口未支持的通用 duration／resolution／seed，帧／参考数量按型号收敛 |
| Sora | `sora-2`、`sora-2-pro` | 显式 Key 分组：官方 multipart 当前接入 4／8／12 秒、720p；兼容 v2 为 10／15 秒，Pro 15／25 秒和 HD；这是当前维护子集，不宣称覆盖供应商全部档位 |
| MiniMax | `MiniMax-H3` | 既有 `/v1/videos`，5–15 秒、768P／2K，三类素材及专用字段 |
| Wan | `wan3.0-video`、`wan3.0-video-prime` | 既有 `/v1/videos`，1–30 秒、480P／720P／1080P；专用参考字段和选项 |
| Vidu | `viduq2-pro`、`viduq2-turbo`、`viduq4-preview` | 原生 Vidu v2；Q2 Pro 可多图，Turbo 保留已维护 720p；Q4 只启用当前示例明确的单图 5 秒／720p，原任务 `/creations` 查询 |

Kling 尚未开放新提交：当前工坊文档 3.0 图生路径含双斜线 `/kling//image-to-video/kling-3.0`，查询文档则分别使用旧 `/kling/v1/videos/text2video/{id}` 与 `/kling/v1/images/image2video/{id}`；未取得新生成与查询的同一可靠契约。供应商开源画布的 Kling 4 接入又属于另一 `api.seedance.nz` 通道，不能将工坊 Key 发给该站点，也不能凭 `kling-video-4.0` 目录名称拼接接口。相关文档已留在外部证据中，后续先澄清再实施，不能以收费试错补文档。

原始依据为贞贞 [Seedance 原生接口](https://gpt-best.apifox.cn/api-440251336)、[Mini](https://gpt-best.apifox.cn/api-513301405)、[2.5](https://gpt-best.apifox.cn/api-515548387)、[旧 Grok 1.5](https://gpt-best.apifox.cn/api-472416532)、[Veo](https://gpt-best.apifox.cn/api-343590061)、[Sora 原生](https://gpt-best.apifox.cn/api-362481361)／[兼容](https://gpt-best.apifox.cn/api-358024351)、[Vidu](https://gpt-best.apifox.cn/api-374481658)与开源画布固定 `c3292f0f` 的实际请求。参数解释优先相同渠道，目录和示例不足以证明所有组合。

### 验证、预览和未完成项

固定预览仍为 `http://127.0.0.1:18000/`，原开发数据和登录身份保留。本机模拟平台新增六个视频型号供交互检查，仍指向 `127.0.0.1:13002`，没有改真实平台或部门来源。内置浏览器从原首页建立并操作两份独立画布：智能 `577c89660c7c4d5b879845ce918e83a6`、经典 `e570c4a3e19a4076ae3de4fc91aa602f`。Mini 旧 5 秒禁用，选 4 秒恢复；经典新节点默认 4 秒；Veo 只选 8 秒且不再自动开启不支持的全能参考；Sora 未选通道禁用、官方 8 秒合法、切兼容保留 8 秒并提示、只提供 10／15 秒。未适配 Kling 禁用，页面控制台未观察到错误。未点击任何生成按钮，普通用户真实鼠标本轮未另复验。

真实贞贞只补素材上传：使用新增第一个 Key、已存复杂服装海报 PNG 1024×1536／2,632,640 字节，当前执行模块的 `/v1/files` 返回 **HTTP 200**，取得 `webstatic.aiproxy.vip` 地址。没有提交图像或视频模型生成，没有重投原失败；此结果只证明鉴权和素材上传，不证明出片。证据 `video-reference-upload-live.json`，带签名的 URL 只留在私有外部文件。

开发环境以隔离的 `@ffprobe-installer/win32-x64@5.1.0` 为本批参考音视频检查提供工具，未改全局 Python／Node 或项目应用依赖；当前预览进程 PATH 已配置。真实文件使用复杂海报制成 3 秒 512×768 MP4 及 3 秒 WAV，探测通过；音频误放视频槽、33 秒超限音频和不存在文件均生成前拒绝，HTTP 调用 0。外部 `media-preflight-real-files.json` 保留结果。正式部署仍需在实际服务进程 PATH 配置 `ffprobe`，并完成包内依赖／重启验收；未随本轮源码自动发行该二进制。

定向测试覆盖误路由、新旧 Grok、Seedance 全参考、Sora 分组、素材错误不提交、上传失败不生成、原始 RGBA 字节、实际 Python 能力驱动的两类前端规则，以及主进程中断后的原 ID GET 续查。191 项相关定向检查通过；特殊字符原 ID 查询补验所在 56 项通过；JavaScript 语法、17 项文档契约及 155 文档／741 本地链接检查通过。没有重跑全仓企业回归，不以这些结果替代真实视频质量、计费／退费或容量验收。

下一阶段按同一路线图：负责人审阅本地交互；单独明确视频预算与 Key 分组后，以已准备的少量 Seedance／Grok 请求验证真实图生视频、回执与归档；确认 Kling 同渠道生成／查询契约；在候选正式固定后纳入媒体工具、升级包及 11.3 部署验证。普通 5.5 原生透明与双 Key 真实容量仍按下方原结论，不能借本轮视频修复关闭。

<a id="zhenzhen-provider-audit-20261126"></a>

## 2026-11-26 贞贞渠道与正式 11.3 视频只读复核

该只读阶段为负责人要求的兼容与失败原因调查，不是新增收费验收或生产修复。正式源码基准 `v2026.11.3@a5613dabb6307ceeae4d3bdfc67979b78363ccd7`；供应商仓库当前 main 固定为 `T8mars/T8-penguin-canvas@c3292f0fcf92d620490acc62042882387354a976`。本地图片／视频执行纯函数与正式视频模块对照，不把 main 或备份分支当成已部署内容。外部证据目录 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/provider-audit-20261126/` 保留公共文档、源码片段、只读结果、路由对照；私有凭据只在其 private 子目录中以现有 DPAPI 密文保存，不进入仓库或本记录。

### 多 Key 凭据与容量

按负责人本轮提供顺序，新增第一个 Key 的工坊 `/v1/models` 为 HTTP 200，模型目录 914 项，包含本轮两种 Seedance 与 Grok；订阅查询成功，用量只读查询为 0。新增第二个 Key 的模型与订阅查询为 HTTP 401 Invalid token，不能因此判断其他站点也无效，更不能投入当前容量对比。既有 Key 从原加密版本只读取出，重新鉴权和订阅查询均为 200，模型目录同为 914 项。未将目录可见当作真实生成成功，未将订阅额度单位擅自换算为人民币。

两个新增 Key 已使用原 `WindowsCredentialVault` 加密并回读核对；未改产品配置、部门来源或既有凭据。现有 Key 加新增第一个 Key 可作为后续双 Key 比较材料，仍须确认供应商 Key／分组／账号的限额口径、目标业务并发和单独预算。余额独立不证明运行容量独立。该只读阶段只有 GET；新图片／视频生成 POST 为 0，无视频压测或旧任务重投。

### Seedream 5.5 透明协议

方舟[图片 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)的普通 5.5 使用根层 `background=transparent` 与 PNG。工坊当前公共定价目录及负责人截图也声明这些选项，但其 `seedream-v5.5` 和拆层型号仍链接 [api-522995149](https://gpt-best.apifox.cn/api-522995149)，正文为旧 `seedream-v5-flash/layer-decomposition`，未提供普通 5.5 的专用透明编码证明。不能把目录声明写成实测通过，或以旧 Flash 的单图拆层参数替代普通编辑。

供应商[工坊通用 Seedream 请求](https://github.com/T8mars/T8-penguin-canvas/blob/c3292f0fcf92d620490acc62042882387354a976/backend/src/routes/proxy.js#L3215)发送根层 model／prompt／size／image／output_format，却没有透传 background，不能作为工坊普通 5.5 透明成功样例。新 [5.5 合同](https://github.com/T8mars/T8-penguin-canvas/blob/c3292f0fcf92d620490acc62042882387354a976/backend/src/shared/seedream55DraftContract.mjs#L12)属于平价 AI 小屋：`api.seedance.nz`、`/v1/image/generations`（image 单数）、`seedream-v5.5-i2i` 等精确型号，透明字段为 `metadata.background`／`metadata.output_format`，素材用 `images`；需该渠道自己的密钥。与现用 `ai.t8star.org/v1/images/generations`、`seedream-v5.5` 不是同一调用合同。本轮未向新域名发送凭据或收费请求。

因此 D1 的“上游原图 RGB、与归档一致”仍有效，不能只改成 metadata 就宣称解决。工坊参数透传、实际路由和原请求的具体生成原因仍需供应商核查；既有框选保留源 Alpha 不变。没有撤销能力限制或重新调用试错。

### 正式 11.3 视频故障与支持范围

负责人最新截图明确显示 `grok-imagine-video-1.5` 与 `doubao-seedance-2.0-mini` 使用本地 `/assets/input/ai_ref_4ab355da6205.png`，分别报 APIMart 上传 404／上传异常；用户另确认 `grok-imagine-video` 也失败。前两项的直接失败点在图片转换阶段，不是上游视频模型的生成拒绝。截图 Mini 还选了 3 秒，另不符合其公开文档列出的 4／10／15 秒。

正式 `is_apimart_provider()` 只检查 `protocol=apimart` 或地址含 `apimart.ai`；`canvas_video()` 优先进入该分支。精确函数离线对照证明，`https://ai.t8star.org/v1` 加 APIMart 协议会同时被识别为贞贞和 APIMart，进而选择 `/v1/uploads/images` 和错误的通用提交；同一地址加 OpenAI 协议则不走 APIMart，Grok 1.5 选择 `/v1/videos`。报错字符串硬编码 APIMart，上传主机跟随当前 Base URL，不能据此断言图片发给了 APIMart 公司。对生产 `http://11.0.0.37:8000/api/config` 仅发一次未认证 GET，返回 401；该只读请求没有取回生产配置；随后负责人设置截图已确认贞贞地址与 APIMart 协议混用，见上方 SUP-04.VID。本机仍未直接核验生产运行包。未登录／更改生产、重投失败任务或设置公网素材地址。

| 精确型号 | 正式 11.3 已有适配 | 实际证明及当前边界 |
| --- | --- | --- |
| grok-imagine-video-1.5 | `/v1/videos` JSON、seconds 字符串及原 ID 查询 | 历史 1 秒文生视频成功；本轮生产图生视频失败，上传路径问题未消除，不列为当前生产通过 |
| grok-imagine-video | `/xai/v1/videos/generations`、专用素材和查询 | 已有协议适配；负责人本轮报告失败，缺原错误，不列为真实可用 |
| MiniMax-H3 | `/v1/videos`、imageUrls／videoUrls／audioUrls | 历史 5 秒 768P 文生视频成功；未复验本次生产主机与多模态全部组合 |
| wan3.0-video | `/v1/videos`、image_urls／video_urls／audio_urls | 历史 5 秒 480P 文生视频成功；未复验本次生产主机 |
| wan3.0-video-prime | 同类专用适配 | 协议检查通过，无对应真实出片证据 |
| doubao-seedance-2.5、doubao-seedance-2.0-mini | 仅走通用 `/v2/videos/generations`，缺专用能力规则 | 本轮报告失败；Mini 时长、camera_fixed、多模态角色／音频及选项存在独立缺项 |
| grok-1.5-video-6s／10s／15s | 无专用适配，回落通用 JSON | 供应商画布要求 `/v1/videos` multipart、size 和单张 input_reference，合同不匹配；不是本轮截图的旧 Grok 型号 |

Seedance 参考[2.5 统一接口](https://gpt-best.apifox.cn/api-515403085)、[Mini 统一接口](https://gpt-best.apifox.cn/api-510506694)、[2.5 原生接口](https://gpt-best.apifox.cn/api-515548387)及供应商 [Seedance 实际请求](https://github.com/T8mars/T8-penguin-canvas/blob/c3292f0fcf92d620490acc62042882387354a976/backend/src/routes/proxy.js#L8134)。当前文档本身有矛盾：2.5 的 schema 型号枚举遗留 2.0，部分 required 与文生示例不一致；不机械照搬错误的枚举／必选项。[新版 Grok 表单路径](https://github.com/T8mars/T8-penguin-canvas/blob/c3292f0fcf92d620490acc62042882387354a976/backend/src/routes/proxy.js#L7806)与[旧 Grok JSON 文档](https://gpt-best.apifox.cn/api-472416532)也不能混用。Veo、Sora、Kling 等目录名称不构成本项目逐型号支持或当前上游可用证明。

建议先核实并校正生产平台协议／地址，再修复供应商识别优先级与缺失的精确视频合同，沿原素材、任务凭据、查询和归档实现。离线／本机模拟先覆盖各输入路径，确认后再按单独预算选最小真实样本；不通过切换型号反复付费排查。本轮未实施业务修复、提交／推送、发行或生产操作，既有营销路线保留。

<a id="pre-cleanup-backup-20261126"></a>

## 2026-11-26 当前目录磁盘清理前备份

范围为本聊天 f2ad 工作树 `C:/Users/22259/.codex/worktrees/f2ad/26-5-27-无限画布`。负责人明确要求确认已修改、已暂存、未跟踪代码和文件全部提交／推送。开工 detached d821098，与实时 fetch 后的 origin/main 相同；实际展开目录后是 58 个修改、72 个未跟踪文件，暂存为 0，共 130 项、7,617,830 原始字节。没有删除、重命名、冲突或 stash。公开仓库中真实凭据不得上传；内容扫描的三个 `sk-` 样式命中均来自历史 task 分支名，无真实 provider／GitHub token 或私钥。忽略项为 58 个 pyc 和 5 个 pytest 缓存，没有忽略开发源码、env 或数据库文件。

创建独立 `codex/backup-20261126-precleanup` 并精确暂存 130 项，保留原业务内容。提交 [`e98731c9865a5952fa6ecb8c6cf230be852aa3f8`](https://github.com/MEIS-DaCaiTou/Infinite-Canvas-Enterprise/commit/e98731c9865a5952fa6ecb8c6cf230be852aa3f8) 已 push 到 origin；`ls-remote` 与本地提交一致，随后调用 GitHub 递归 Git Tree，全部 926 个文件路径／blob ID 与本地树一致，130 项逐一在远端存在。原始行尾由本机 Git 既有 autocrlf 规则处理，不修改业务语义；外部另有提交前原始字节 ZIP 和补丁，不把同盘副本当成远端备份。

每项文件的原状态、字节数、提交 ID、提交／推送状态、远端内容核对和固定提交文件链接保存在[CSV 清单](./backup-audits/2026-11-26-development-files.csv)。后续本轮只提交备份清单／恢复说明和原事实文档更新，源码快照仍可由该固定提交恢复；业务代码没有因备份整理而修订。`main`、正式版本、PR／合并与生产部署保持原状态，不因源码备份就标记营销功能或模型质量通过。

补查同一 Git 仓库其他工作树，只读发现下列目录还有未提交内容（数量为默认 status 条目，目录未展开，不是当前 130 项）：

| 其他工作树 | 状态条目 | 本轮结果 |
| --- | ---: | --- |
| `C:/Users/22259/.codex/worktrees/launcher-upgrade-maintenance/26-5-27-无限画布` | 46 | 当前目录范围外，未提交／推送 |
| `C:/Users/22259/.codex/worktrees/manual-acceptance/26-5-27-无限画布` | 134 | 当前目录范围外，未提交／推送 |
| `C:/Users/22259/.codex/worktrees/one-confirmation-upgrade/26-5-27-无限画布` | 1 | 当前目录范围外，未提交／推送 |
| `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/t/CHAR1011/source` | 36 | 当前目录范围外，未提交／推送 |

另有 **27 个本地提交不在任何 origin 分支的可达历史内**，固定清单见[本地提交 CSV](./backup-audits/2026-11-26-other-local-commits.csv)。它们未由本次源码提交自动备份；本轮不自动推送其他历史分支，避免扩大当前源码范围。`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/` 的运行副本、测试证据、模型样本、配置和辅助脚本也不属于本仓库源码快照，不能据此删除。没有执行磁盘清理、reset、clean、递归删除或生产操作。

按[恢复说明](./backup-audits/2026-11-26-restore.txt)可从 GitHub 克隆备份分支，或锁定源提交；不需要依赖当前工作树和外部本机索引。恢复源码不等于恢复运行数据库、凭据或未上传实验资料。本轮源码核对、提交和推送结果与完整业务／设备现场验收分开，下一任务仍以原 CURRENT／唯一路线图为准。

本机审计副本：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/backups/pre-cleanup-20261126-144534/`，含原始清单、源码 ZIP／补丁、远端树对照和其他工作树只读盘点；审计资料须以 GitHub 上的清单与本段为可跨设备恢复的事实，不依赖清理后本机副本存在。

<a id="mkt-01-b4"></a>

## 2026-11-26 MKT-01.B4 全屏智能改图、文字与视口交互

### 后续五条反馈：文字重叠、逐层显隐与取消清空

负责人实际操作补充了文字输入重叠、侧栏显隐无效，以及取消后 1–7 号标记和输入继续累积。本轮沿原 B4 修订，不启动其他营销节点或模型测试；此前有限页面检查未覆盖这些组合路径，以下追加结果为当前状态。

实际复现与原因：

- 新的透明输入仍与文字 canvas 同时显示，旧 `layer-text-edit` 的深色 textarea 入口也保留；文字工具与双击不是同一路径。首次点击完成后调用整块重绘，破坏后续双击事件；失焦确认同样可能在按钮 click 前替换其 DOM。
- Editor 已取得被点行的 layer，但 `Session.action` 再次只读 selected，故点击非选中行的眼睛实际隐藏另一层；智能改图 document 捕获阶段的关闭／重绘还可能吞掉侧栏同一次点击。
- SmartEdit 在 close 时缓存 marks／prompt／undo，open 时自动恢复。此行为与负责人本轮明确的“取消后清空”要求冲突。

修订只有同一批组件：移除旧全屏文字编辑 DOM、样式和开关，所有文字入口使用 Surface／Annotations 的透明输入。编辑文字时仅隐藏当前层的预览和控制点，输入确认后恢复；使用继承的 visibility，避免破坏智能改图期间普通画板的隐藏。失焦确认更新原文档但不重建被点按钮，普通选中只刷新悬浮工具栏；双击和工具栏文字入口共享一次撤销边界。Surface 阻止 textarea 双击继续冒泡，不再出现额外输入或新文字层。

Session 的 action 接受可选目标 ID，旧调用仍默认 selected；Editor 显式传入被点行 ID，不改选中项。侧栏纳入全屏呈现上下文，点击阶段退出 SmartEdit 后仍处理原目标，避免捕获阶段替换按钮。隐藏选中层同步隐藏控制点与悬浮工具，撤销可恢复。SmartEdit 移除同页草稿 Map，关闭前先断开本次 state 再取消输入，防止取消回调重绘旧会话；重新进入从空 marks／prompt／undo／redo 开始。该规则适用于点外取消、关闭及退出，不删除已保存 LayerDocument、持久模型设置、归档输出或已受理任务；先前 B2 的自动草稿恢复说明保留为历史，由本条新要求取代。原任务绑定和完成幂等回填不变。

官网依据复用本批当前公开 `9054.8f8410c480.js` 的文字编辑器（普通输入元素排除于画布手势、onBlur 提交）和前文全屏模块；没有复制未知私有服务端。取消清空规则来自负责人本轮明确要求。未变更方舟／贞贞协议、Key、HTTP 路由、Schema 或并行策略；本轮生成请求 0、付费 0，不沿用前批预算。

从原首页进入新审核画布 **MKT-01.B4 反馈修复 · 输入与显隐验收**（`6c4573ef5f9d45f1b9014f347fb607ac`，reviewer 所有），使用复杂服装整图和五层分离图。管理员浏览器实际验证：

- 输入期间 `layer-annotation-text` 恰好一个、旧输入为 0，当前文字 canvas 为 hidden；双击 textarea 不增加输入，Enter 后文字预览恢复，双击画布文字也只开一个输入。两行“单一输入／保留纹理”保存关闭重开保持；取消新文字后层数仍为 2。
- 正在输入时直接点另一行眼睛，一次点击即隐藏所点层，原选中层不变；非选中层显隐、隐藏选中层、撤销恢复均验证。智能改图期间点另一行眼睛也一次完成退出与显隐，重新进入无残留标记。
- 三轮各新建三个标记及描述、点外取消再进入，均为 3 → 0 标记、空描述、撤销禁用；关闭全屏再进入同样清空。分离细节图层的两个标记／描述取消重进为空，临时文字输入取消后 textarea／marks／prompt 均清空。正常保存的文字层和五个分离图层保持。
- 最终重载后复验文字双击和显隐，无相关应用控制台错误；曾发现的工具栏刷新作用域错误已修复并加入实际函数检查。原 B4 标签也已重载最终版本，原节点／图层 ID 与素材引用经 API 比较保持。

普通所有者 API 回读成功，新审核画布保存两层整图／文字和五层分离图，六份图片素材 HTTP 200；另一账号访问画布 404。此为普通身份读取与隔离，不冒称普通账号全部浏览器路径已复验。既有模型任务／供应商效果沿用前文与 D1，未新增真实出图或以纯 UI 检查替代原生透明、独立人物分层质量。

CP314 图层／文档契约 **36 项通过**，5 个修改 JS 语法通过；新增检查覆盖显隐目标、空选中时行操作、同一次退出和显隐、单输入绘制、失焦不重建、双击不重建画板、取消后空会话及已受理任务保留。最终文档检查 154 文档／722 链接／0 错误，文档契约 17 项复核及差异空白检查通过。11 个静态文件逐字节匹配运行副本，缓存 `20261126.fullscreen-02`。外部 `marketing-layer-feedback-20261126/` 保存修改前副本、审核画布身份、原画布回读、`delivery-verification.json` 和运行文件映射。页面结果取自中断前已完成的复验，收尾重新连接浏览器不可用，没有转用另一浏览器或重跑模型。未增加报告文档、提交、推送、PR、合并、发行或生产部署，仍待负责人审核；窄屏、其他浏览器及 B3 原生保存／Photoshop 现场项不在本批覆盖。

### 依据、问题原因与模块边界

负责人本轮五条反馈限定为：文字工具、全屏底部交互、空白取消选中及全屏内智能改图。本轮先操作登录态官网的文字色板、百分比输入／菜单、选中项禁用和历史提示，再读取当前公开 `async-canvas-image-layer-board-fullscreen.47ffca273a.js`、`5733.a5becc3c6b.js`、`3166.74b367866b.js`、`5912.cf2f05ed5f.js` 和 `9054.8f8410c480.js`。提取的 65190／31557／69922／80729 模块分别提供全屏内交互编辑上下文、视口命令、标注选项和文字渲染依据。文字使用六色、透明输入、600 字重、1.25 行高、Enter 确认／Shift+Enter 换行、选择／移动／缩放与双击编辑；百分比支持输入、适配画布、聚焦选中项和 50／100／200% 预设。官网源文件和提取片段保存在外部 B4 `public` 目录，未把整份官网 bundle 引入产品。

原问题一是空白取消只发生在图层 Surface 内，外层 stage 没有相应失选；二是全屏 `edit-panel` 显式先调用 `close()`，随后走外部画布聚焦；三是文字只提供简易输入，缺少共用编辑状态、色板和几何。修订后 stage 点击清除选择并隐藏工具／控制点；Editor 提供全屏呈现上下文，将同一 SmartEdit 挂在原 dialog 内，侧栏、标题、关闭及底部视口工具保留，暂时隐藏普通画板与输出按钮。进入与退出恢复原全屏视口，结果通过原回填流程添加派生层，不返回外部画布完成操作。

新增独立 `canvas-layer-viewport.js` 计算适配、焦点、锚点缩放、滚轮和平移／快捷键；`canvas-layer-annotations.js` 管理六色色板、透明多行文字输入、一次确认／取消以及文字几何。Surface 和 SmartEdit 共用输入但各用原历史，普通文字仍写 LayerDocument，智能改图文字仍为临时指示。普通新文字保存可选 fontWeight／lineHeight，旧文字未设置时保持原字重／行高，图片原资产不变。模型加载期间工具显示不可操作，避免尚未准备原图时接受无效输入。呈现上下文只含 UI 回调，不进入画布存储或模型请求；SmartEdit、Editor、Surface、Session／Document、原样式、i18n 和 HTML 负责各自接线。缓存更新为 `20261126.fullscreen-01`，无新增路由、Schema、队列或凭据处理。

### 原页面实际操作

通过 `http://127.0.0.1:18000/` 原首页进入新画布 **MKT-01.B4 全屏与文字交互验收**（`fc033e82cd0043278e711a49700a6836`，普通所有者 reviewer）。保留负责人原 B3 画布，不覆盖旧测试记录；当前共享浏览器身份为管理员，普通身份范围由下面独立 API 验证限定。

- 普通全屏点击画板外 stage：选中行、选框和悬浮工具消失。缩放输入 150% 生效，Shift+Digit1 恢复适配 39%；百分比菜单紧贴底部工具上方，未选择时禁用聚焦。空历史提示分别为“无需撤销操作／无需重做操作”。英文六色标签与 Nothing to redo 检查后恢复中文。
- 普通文字从六色色板创建红色两行“秋冬特惠／针织细节”，Enter 确认、Shift+Enter 换行；24px 显示、600 字重、30px 行高、背景透明。关闭／重开后五层原服装文档加文字共六层，文本及参数保持。
- 全屏选图层进入智能改图，父 dialog 始终打开、编辑 portal 在内部；普通色板及旧弹层被清除。蓝色两行文字输入、拖动 60×55px、比例缩放、双击替换文字、撤销通过，选择框与画面联动。Esc 退出仅返回原全屏并恢复进入前 39% 视口；重新进入和 100% 输入后仍在全屏内。
- 全屏底部保留选择／历史／百分比，普通场景保留标注工具；Ctrl/Meta 加减／0／1、Shift+1／2、滚轮锚点和平移计算有定向函数检查。普通 Space 平移接线已实现，本轮未用浏览器原生按住 Space 同时拖动补证，不将数学检查写成该原生手势现场完成。

最后原页面再次打开复杂服装整图的全屏智能改图，实际六色色板为 182×32px（红／黄／绿／蓝／黑／白），父窗口和侧栏保留。预览交付标签保留此状态；未新增生成或改动负责人原画布。普通文字与智能文字不等于 MKT-03 的图片 OCR 改字，后者仍为独立业务批次。

### 任务、权限、文档和验收边界

本轮核对[方舟图片接口](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)与[贞贞 GPT Image 2 接口](https://gpt-best.apifox.cn/api-447258891)，继续原两渠道图片适配。官网公开交互参数不能直接当作贞贞已支持能力，私有后端／隐藏提示词未取得。本轮没有修改模型协议或发起付费请求；原图＋标注参考及文字坐标仍走既有图片 API。

原页面全屏完成两次 **本机协议模拟**（请求地址 `http://127.0.0.1:13002`）：Seedream 5.5 `canvas_img_f7d8f052a0394375a22a634df990d860`，以及 gpt-image-2 `canvas_img_ecb434a069f54908b7e0433eda0b8dba`。各恰好一次提交、两张参考、succeeded、归档一图并回填一次；前者矩形参考、后者绿色文字指示。成功退出 SmartEdit 后父全屏仍在，撤销恢复海报原一层。模型原始 900×675 RGB 模拟输出保留正常独立节点，两个回填绑定均为 applied；不据此宣称真实文字／商品效果通过。

只读回验普通所有者访问该画布、任务、媒体成功，另一账号读取画布及任务为 404。此前真实 `canvas_img_e9bed9d785584466a09444dac7b56762`（普通 Seedream）、`canvas_img_08cb562f7c8d4276baca7aada1695ce2`（GPT）及 `canvas_img_75fbcf6e8ba84db5a50a7ac5480f9e20`（拆层五图）仍可从原 ID 回读，不重新提交。本轮不代表普通账号所有浏览器操作已复验，也不改变 D1 原生透明仍 RGB、复杂人物独立分层未通过的质量边界。

CPython 3.14.6 图层及文档契约定向检查 **36 项通过**，8 个受影响 JS 语法检查通过；开发运行时检查通过，无全仓回归。最终文档检查为 154 文档／717 链接／0 错误，文档契约 17 项复核通过，差异空白检查通过。11 个实际静态文件与预览副本逐字节一致，外部 `delivery-verification.json` 保存原 API 回读与模型模拟证据；最终页面重载后全屏内文字色板仍正常，控制台未见错误。未回显 Key、未改账号费用或生产。源码仍为 d821098 加本地候选，未同步另一端、提交／推送／合并／发行。负责人 UI 审核、B3 系统保存与 Photoshop 现场项、D1 模型质量及下一营销批次不被本轮测试替代，按[原营销路线](../roadmap/DEVELOPMENT-ROADMAP-2026-2027.md#marketing-node-batches)继续。

外部证据目录：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/marketing-fullscreen-interaction-20261126/`。含改动前副本、公开源码、QA 画布身份、静态映射、两份模拟回执和只读验证结果；不含产品新增密钥或运行数据库，不覆盖不可变 COORD-R1 快照。

<a id="mkt-01-b3"></a>

## 2026-11-26 MKT-01.B3 全屏融合与下载对齐

**后续负责人现场确认（2026-11-26）**：负责人反馈“我下载 psd 到能正常打开”，该样本的 PSD 下载及正常打开记为现场通过，替代下文原时点的这两项待验状态。未取得应用名称／版本或全部逐层操作说明，不扩大为所有 Photoshop 版本的人工兼容验收；文字与标注仍为栅格图层。此确认无需重新生成或再次要求负责人下载，同步 CURRENT 和唯一路线图，本轮新增付费调用为 0。

### 官网依据、原因与改动

负责人本轮四条浏览器反馈要求对齐全屏图层编辑右上角。本轮先操作登录态官网的下载、融合及模式菜单，再读取公开 `async-canvas-image-layer-board-fullscreen.47ffca273a.js`、`async-canvas-image-layer-board-psd-export.3c5af20d61.js`、`image-layer-board-psd.47c5b92c82.js`、`async-canvas-image-layer-board-zip-export.6745c14fa7.js`。官网实际入口为“下载／融合图片及下拉／关闭”，下载只有“导出全部图片／导出为 PSD”；模式只有“融合图片／合并图层”。公开调用分别进入 generate 和本地 merge；私有后端代码、模型内部提示词未公开，不将本项目默认指令写成官网隐藏提示词。

原项目缺少独立的画板下载入口，把单层 PNG、合成 PNG、ZIP、拆分等混在弹层；融合主按钮直接调用 run，导致缺少填写提示词和确认生成的步骤。现在 Editor 只维护一个活动弹层，头部下载和单层工具分开；融合点击先开卡片，卡片“生成”才沿原图片任务提交；合并图层继续本地合成。切换菜单、点外、Esc／卡片 X 收起弹层，保留同页提示词，Esc 不直接退出整个编辑器。单层工具仍可下载当前 PNG，原位入口复用同一导出模块。

按官网 DOM 测量实现头部 36px 按钮、28px 模式按钮、8px 间距和 12px 右边距；融合卡片右上对齐、top 56px、320×216、16px 圆角，输入区 288×92，生成按钮 80×36。参数旁显示本项目实际平台／模型来源，不套用即梦的积分价格。中英文文案继续原 i18n；最终原页面切换英文后下载菜单与按钮右边界相等，恢复中文后卡片仍为 320×216／输入区 92px，画布名称保留。缓存为 `20261126.output-01`。

### 职责、导出与实际结果

新增 `canvas-layer-export.js`，仅依赖 LayerDocument 和传入的图片读取／上传／下载；负责 ZIP 条目、图层栅格化及 PSD，不读取密钥、业务数据库、任务或供应商协议。PSD 使用固定 MIT `ag-psd@34.2.3` 本地 bundle，仅点 PSD 时加载，保留原 LICENSE／SOURCE.json，部署不依赖外部 CDN。ZIP 仍 POST 原 `/api/canvas-assets/download`，图片使用原文件，文字与标注通过原上传保存 PNG；PSD 保留中文名称、顺序、位置、Alpha、隐藏和不透明度。文字与标注是栅格图层，未交付可编辑字体样式、PSD 导入或 Photoshop 原生文字。合并、融合和原任务的接口／凭据绑定、权限、归档均未迁移，没有新 Schema、限流或供应商。

固定复杂服装样本的导出夹具包含 5 个原图片层、1 个中文文字层及箭头标注；其中一个图片隐藏、另一个不透明度 0.65。实际导出 PSD 1024×1536、13,384,252 bytes、7 层；ag-psd 完整解码核对层名、顺序、隐藏、不透明度、边界及像素 Alpha。独立 Pillow 成功读取合成图及 7 条图层记录；Pillow 逐层解码存在自身帧限制，不把它写成完整逐层像素验收。ZIP 6,028,284 bytes，含 7 个图片文件及 layers.json，5 个原图片逐字节等同原归档，隐藏层、文字和标注保留。内置浏览器未回报原生下载落盘事件；实际文件通过外部只在本机运行的导出夹具捕获，Photoshop 人工打开及系统保存对话框仍未验证。

### 页面、身份、原任务与费用

原根首页 → 无限画布 → **MKT-01.B3 图层融合与下载对齐验收**（`c16a2a8c7c4e4e5bb56c94623c1b141b`）完成实际点击：两个下载选项、模式选中态、弹层互斥、卡片尺寸、Esc 收起／同页草稿重开、本地合并回到画布。重载后五层原文档保持，合并只新增正常结果节点。管理员原页面提交一次本机模拟融合 `canvas_img_2a4a64e7470b47cda947a07942a61821`，状态 succeeded、归档 1 图，提示词保留；不是新的上游真实效果验收。

普通所有者 reviewer 可读取验收画布、原图片并通过原素材接口导出全部内容；使用本人上传的复杂服装图提交一次本机模拟任务 `canvas_img_60ff6c9b61824939bbb20ab46f4c2bc7`，succeeded 并归档。跨账号上传参考图、其他账号画布及他人任务仍 404；验收画布所有权不赋予读取管理员私有任务回执的权限。原真实拆层任务 `canvas_img_75fbcf6e8ba84db5a50a7ac5480f9e20` 由原身份回读 succeeded、5 图归档，未重投或改变绑定。原负责人画布和前批 D1 文档未改写。普通账号的正向调用与下载是接口验收，不能冒称普通账号浏览器现场逐项操作。

本轮重新读取[贞贞图片编辑文档](https://gpt-best.apifox.cn/api-447258891)，方舟文档本轮读取超时，沿用 SUP-04.S55 已验证编码和 D1 既有真实证据，没有据此更改协议或宣称本轮官方模型补验。新增付费调用 **0**，没有滚用此前预算。34 项 CP314 定向检查（图层／导出／Editor 和文档契约）、4 个变更脚本语法检查和运行时检查通过；最终文档检查 154 文档／709 链接／0 错误，8 个静态运行副本与当前工作区逐字节一致。负责人现场认可、原生透明／独立人物质量、源码审核、双设备增量同步、合并、发行和生产部署仍各自登记。

证据目录：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/marketing-layer-header-20261126/`，含 before／public 源码、PSD／ZIP／合成预览、psd-layer-metadata、delivery-verification、mock-ui-task、ordinary-owned-reference-task 和运行文件清单。独立导出夹具只存在开发产物目录，不加入产品 HTTP 入口。

<a id="mkt-01-d1"></a>

## 2026-11-26 MKT-01.D1 框选保真与复杂分层效果

### 范围与实施

负责人本轮要求收口局部编辑保真、透明输出及复杂分层。沿原 MKT-01.D 登记 D1，收益是防止框选外服装／文案被整图重绘、在局部改色时保留已知透明轮廓，并减少人物层补全覆盖原遮挡。独立 `canvas-layer-edit-result.js` 只做矩形区域判定、源与生成像素合成；SmartEdit 负责界面、源快照、上传与派生结果，画布 adapter 仍只接原任务和文档。未新增服务、数据库、依赖、限流或任务体系。

本轮复核官网当前登录态智能编辑 DOM、既有公开 SmartEditCommerceEditor／redraw 模块及[方舟图片 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)、[贞贞编辑文档](https://gpt-best.apifox.cn/api-447258891)和[拆层文档](https://gpt-best.apifox.cn/api-522995149)。公开前端不能提供私有后端提示词；本地像素保护是本项目适配，不冒称即梦内部实现。贞贞公开 `T8-penguin-canvas@c3292f0f` 的新 5.5 文档使用平价小屋型号，不能将其参数或验证外推本项目工坊型号。

只有全部指示均为明确矩形框选时，保存 `layerEditTarget.regionEdit`（原图资产、源尺寸、区域及保留 Alpha）；原模型请求仍是图片＋文字／坐标，不向不支持 mask 的模型发送伪造 mask。候选图对齐源像素网格后只替换框内 RGB，透明源保留原 Alpha；框外逐像素复用，回填保持原尺寸，原模型高分辨率产物仍在原输出／归档。点、画笔、箭头或混合指示不强行猜选区。保留轮廓只适用于局部编辑，不能生成原本不存在的透明轮廓。

派生 PNG 走原上传，存于可选 `preparedAsset`；同一在途完成通知复用一次准备，保存重开复用已存资产，不重做上传或收费提交。原始模型输出、任务 ID 和所有层始终保留；回填复用原 Session.remember／撤销，复制仍移除旧回填绑定。原无该可选字段的任务继续原行为。

### 实际结果

| 范围 | 本轮证据与结论 |
| --- | --- |
| 三份既有真实服装结果，新增费用 0 | 原页面重新应用 Seedream／GPT 原改色回包和原 RGB 透明失败样本。两张海报各 1,147,284 个框外像素 RGB／Alpha 无变化；透明人物整张 Alpha 无变化、范围 0–255。框内实际使用生成像素，不以完全不修改源图冒充通过 |
| 原页面本机模拟 | 透明人物选层聚焦，未框选时显示当前渠道未通过原生透明；框选及输入后允许继续。仅请求本机贞贞模拟服务，原图片任务回填一层；撤销 3→2、重做 2→3，再撤销恢复业务样本。模拟生成内容不作为业务质量验收 |
| 新真实透明补验 | 原任务 `canvas_img_c45aea06739546c09f80bb0fc8ccfa03` succeeded，但原生 `/v1/images/generations`、无 async、`background=transparent`／PNG、RGBA 输入（Alpha 0–255）仍返回 1024×1536 RGB。这是效果失败，不能只归因异步包装。无收益的同步路由试改已撤回，最终 main 接线保持批前原样 |
| 新真实复杂分层 | 原任务 `canvas_img_75fbcf6e8ba84db5a50a7ac5480f9e20` succeeded，底图＋4 个 RGBA 层，全部归档。沿真实 bbox 和 z_index 合成，人物组保留女性开衫／手臂在男性前的关系，标题、价格及两张细节卡片完整。以“互相遮挡的人物作为一组”规避独立补全冲突，不调整层序掩盖旧失败样本；不代表两个人可各自移动或整图逐像素复原 |
| 准确能力 | 当前维护的贞贞 Seedream 5.5 普通生成新增 `supports_transparent_background=false`；共同能力接口不再宣称已通过，后端拒绝新透明要求。opaque、auto、分层 RGBA、方舟原生透明与历史原任务查询分别保留。智能改图的框选合成使用原 Alpha，不将其标记为供应商原生透明成功 |
| 费用 | 负责人另批不超过 3 元、最多两次，独立于已结束的 13 元／5 元批次。恰好两次新提交，对应 Key 时段账单聚合增量约 1.09 元，不是逐任务独立账单；余量不再使用，临时来源及平台已恢复停用，无方舟付费调用 |

新画布 **MKT-01.D1 局部保真与透明输出验收**，ID `54ede8b973fe477c8cf2e48f8ba59256`；从原 `http://127.0.0.1:18000/` 首页进入。业务原画布 `24380129204441859bedb7b9094fb97a` title／nodes／connections 与批前一致，另建本批副本，不覆盖协作快照。普通所有者可读派生结果，另一账号画布与派生文件 404；原真实任务的持有人及跨账号权限另在最终读回记录核验。

最终以固定 CP314 运行图层、creation-settings、双来源、原生任务／重开、贞贞原结果／归档和文档合同共 **98 项通过**；4 个变更 JS 语法检查、文档检查 **154 文档／702 本地链接／0 错误**及定向 diff 检查通过。原入口重开三组各 2 层，未重复上传／回填，新语义分层 5 层，旧失败分层 7 层仍保留；画布共 10 节点（含原始输出、一次本机模拟和新真实样本）。8 个受影响运行文件与候选逐字节一致，main 与批前完全相同。两项新原任务 succeeded、全部 6 张图片在来源停用后可读，另一账号查询任务 404，方舟透明能力仍为 true、当前贞贞为 false。

直接下载新同步请求回包 URL 的供应商原文件，确认本身为 RGB，且与项目归档文件逐字节相同，因此该样本不是归档丢失 Alpha。普通画布所有者经原下载 API 获得 ZIP：5 张 PNG 与归档原文件逐字节相同，4 个图层均保留 0–255 Alpha，`layers.json` 含全部 5 层。原页面触发单层 PNG 导出，但内置浏览器未捕获下载事件，不以 API／ZIP 证明浏览器本机落盘；该现场边界单列。页面本轮未记录新增 error，不能外推其他来源或历史控制台。

资料集中在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/marketing-quality-20261126/`，包含源码前副本、实际出站参数摘要／原回包、像素对照、原任务、画布读回、ZIP 及费用。未提交／推送／合并／正式发行／部署生产，也未覆盖不可变 COORD-R1；剩余效果边界与后续只见[同一路线图](../roadmap/DEVELOPMENT-ROADMAP-2026-2027.md#marketing-node-batches)。

<a id="mkt-01-b2"></a>

## 2026-11-25 MKT-01.B2 智能改图：聚焦、指示输入与原任务回填

### 2026-11-26 连续预览与多行输入反馈修复

本轮沿用 B2，两项反馈分别是引用预览不流畅、文字被拆在左侧窄区。官网当前 DOM 显示 `data-layout=multiline`、680px 面板内 652px 正文、13px 字号／22px 行高，正文最多 66px，参数独立位于下方右侧。公开 `6680` 按段落／自然文字宽度与操作区可用空间判断布局；`1225` 对图像窗口、图像、选框和编号的 left／top／width／height 使用过渡，公开主题变量为 600ms、cubic-bezier(.4,0,.2,1)。保留原 500ms 悬停等待，不据这些公开 UI 推断私有后端。

原实现等 500ms 后一次重画 canvas，缺少中间过渡；文字区与参数固定为两列，显式换行也只占左侧。现将源图绘制一次作为预览纹理，由浏览器执行同样的几何过渡，选框和图钉同步；同一引用的重复聚焦不会重启计时，退出取消等待，减少动态效果偏好得到保留。正文按内容自然宽度和显式换行切换单／多行，操作区宽度变化重新测量；ResizeObserver 属于本页输入实例，重建／关闭时断开。显示转换不改变源文件、参考图或模型请求。

原首页进入新独立画布 `59fcbb92c3b34e0596829e9a6e1e8346`（MKT-01.B2 连续预览与多行布局验收）：真实鼠标框选后测得图像宽度 174.46 → 178.66 → 268.01 → 363.99 → 406.06 → 417.67 → 418.58px，选框及图钉同步变化；computed transition 为 0.6s 与上述缓动，证明存在中间几何。采样时间从点击工具回包后开始，不能拿它作为绝对悬停延时。原来相邻两次重画的静态预览实现由本段更新，前段验收保留历史范围。

短文本为 56px 紧凑条；长描述无需手工换行即可自动使用 652px 正文宽度，参数位于正文下方、右侧 12px。手动换行保留；两行面板为 108px，三行显示 66px 时面板为 130px。清空、撤销、模型切换与关闭／主动重开均通过，引用未丢失。清空测试发现 Chrome 留下 `<br>` 占位，已在删除输入事件中规范为空内容，复验恢复 56px 单行；该规范不删除用户显式换行。最终缓存 `20261126.smart-marker-04`。

本轮仅改 smart-prompt／smart-edit／CSS／HTML 与原定向检查，无后端或模型接入变更，未点击生成或重试，费用 0；沿用前轮真实回执及未通过的透明／局部保真边界。固定 CP314 图层 14 项、文档契约 17 项共 31 项通过，2 个变更脚本语法检查通过；文档检查 154 文档／695 本地链接／0 错误，定向 diff 检查通过。7 个静态资产与预览逐字节一致；新画布保持 2 节点／7 语义层，普通所有者读取 200、另一账号 404，负责人原画布 title／nodes／connections 与批前副本一致。资料位于 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/marketing-smart-edit-motion-20261126/`。未提交／合并／发行／生产部署，未覆盖原协作快照。

### 2026-11-26 标记引用与示例卡片反馈修复

两条反馈均沿用 B2。原 textarea 只拼 `【1】`，无法表现选区缩略图、图钉和联动预览。官网当前 DOM 实测引用 34×16px、左右各 4px，含 16px 图片和 16px 图钉；公开 `1225.e85395c15d.js` 的 98901／36491 管理裁切与 320×180 预览，悬停 500ms 后放大。`6680.4ea632437e.js` 使用行内原子引用，`3545.1333477ea9.js` 提供 280×227.55px 提示卡片和 98912 公开视频映射。实际 DOM 与公开代码是本批依据，不据截图猜测私有服务端。

| 改动 | 实现与兼容边界 |
| --- | --- |
| 独立 smart-prompt 组件 | 引用和文字混排、光标、原子删除、行内移动及复制／剪切／粘贴；回调复用改图历史，无新富文本依赖。未知 `【99】` 原文保留 |
| 缩略图与预览 | 点标记取周围 180px，框选按最大边加 48px 并限制在源图内；缩略图只显示为 16px，源图与模型输入不降采样。预览 320×180、绘制 640×360，并关联画面虚线框、右下图钉及白色角点 |
| 原页面交互 | 聚焦期间隐藏底层大控制点和边框，退出恢复。工具切换不重建输入框，保留光标和焦点；短输入条同行展示模型／分辨率 |
| 操作示例 | 官网公开视频 `static/media/marker.731e8c1f9f.mp4` 按公开映射保存到本地 `static/media/smart-edit-marker-guide.mp4`，907090 字节。示例卡片按 280px、圆角和文案显示，隐藏即暂停，不进入模型参考图 |
| 请求与归档 | 引用在提交边界仍为原 `【编号】` 与坐标说明。SVG、显示预览、HTML 和说明视频不写入提示词或参考图；原图片任务、权限、凭据和归档服务不变 |

原首页进入独立画布 `24380129204441859bedb7b9094fb97a`，使用复杂服装“面料细节”层：真实框选插入、缩略图尺寸、原图／局部预览、拖动引用到文字后仍仅一个副本、删除／撤销、画面橡皮同步移除引用、引用前后输入、换行、多标记稳定编号、同页关闭主动重开草稿，以及切换模型不关面板／不丢引用均通过。只有引用无描述仍禁止生成。示例 readyState=4、paused=false，隐藏后 paused=true；最终版本 `20261126.smart-marker-02`。

测试发现末尾换行后续文字落到换行前，已改为 BR 与不参与序列化的末行光标锚点；复验为“第一行 → BR → 第二行”。原位／全屏共用组件，普通重选不会自动弹回。固定 CP314 图层 14 项及文档契约 17 项，共 31 项通过；4 个变更脚本语法检查通过，文档检查 154 文档／694 本地链接／0 错误。7 个静态资产与预览逐字节一致，验收画布仍为 2 节点／7 语义层，普通所有者读取 200、另一账号 404，负责人原画布 title／nodes／connections 与批前副本一致。资料在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/marketing-smart-edit-marker-20261126/`。复制／剪切／粘贴接入原生事件，本轮页面验收未覆盖这三项；既有原生画布 Ctrl+C/V 待验状态不变。浏览器曾记录未标来源 URL 的 `MutationObserver.observe` 初始化错误，未归因为本批代码，未宣称所有控制台来源零错误。

本轮没有生成或重试，模型费用为 0；不把前轮费用再计入本轮，不据 UI 对齐宣称透明、复杂分层或局部保真已通过。源码未提交／合并／发行／部署生产，未覆盖不可变协作快照。前轮真实结果保留下文。

负责人提供 `20261125-140352.mp4`，指出旧简易弹窗反复出现、没有选层聚焦、没有复用图片 API 的编辑体验。本批在原 MKT-01 下实施 B2；收益是直接选中图层进入编辑、标记修改位置，减少另建 API 节点和错误选层。未推进其余六项营销功能、增加供应商、限流或执行框架。源码基线为 d821098 加原候选，文件前副本和验证资料在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/marketing-layer-edit-20261125/`，不覆盖 ICE-COORD-20261125-R1。

### 公开依据与协议边界

官网实际进入“智能编辑编辑器”，小 Logo 聚焦至 800%，提供标记、模型、分辨率和窄输入条。公开模块 `3545.1333477ea9.js` 的 `SmartEditCommerceEditor` 提供临时文档、编辑工具和提示词提交；`async-canvas-feature-runtime.2ba1970936.js` 的图层 redraw 会校验源身份、导出源尺寸 PNG、上传、提交并将成功结果加入派生图层。其内部 mode、smart_edit.extra 和私有服务端行为不能直接冒充第三方 API 契约。录屏还确认了画笔、箭头、文字、橡皮和退出状态。原当前脚本版本与已有公开缓存相同，新增延迟资源按公开加载映射读取，未调用竞品生成、会员或私有接口。

对照[方舟图片生成 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)、[贞贞 GPT Image 2 编辑文档](https://gpt-best.apifox.cn/api-447258891)、[贞贞通用图生图](https://gpt-best.apifox.cn/api-302915860)及现有能力表，复用本项目已验证路由。Seedream 5.5 的精确型号仍以现有平台能力和真实调用为证，不把 GPT 2.6 文档或目录中的其他名称套入。官网交互协议没有移植到方舟／贞贞请求中；本项目使用原图＋临时指示图和 0–1000 坐标说明表达用户指令。未声称挖到私有默认提示词或取得所有型号支持。

### 实现与原问题原因

| 原因／职责 | 本批结果 |
| --- | --- |
| `session.popup=edit` 在失选时只是隐藏，重选又按旧值渲染 | 移除旧改图弹窗，独立组件持有活动会话；点外关闭活动 UI，重新选图不会自动弹出，只有显式点击智能改图才进入。关闭／主动重开同源图层保留本页临时草稿 |
| 没有聚焦视口和指示输入，原位／全屏又有重复改图执行 | `canvas-layer-smart-edit.js/css` 组织聚焦、窄提示词条、标记／框选／画笔／箭头／文字／橡皮、撤销重做和关闭；两入口共用，旧分支移除。旋转／翻转按官网已观察限制明确提示先恢复 |
| 后续图层依次异步解码，重绘时短暂没有对应 DOM | adapter 使用当前画板与图层几何，组件保留上一帧位置；不会把尚未挂载的图层误判为退出 |
| 简易弹窗自造输出尺寸，与模型能力脱节 | 新编辑器直接使用 `CanvasModelPicker` 与 API 节点尺寸计算；切换型号重建合法选项，旧失效选择保留并阻止提交，来源授权复用 source-preview |
| 编辑输入、实际画板与任务目标混在一起 | 从原素材按实际像素准备选层副本，临时指示单独导出，不修改画板；原图片任务保留独立输出，节点 JSON 中 `layerEditTarget` 只保存目标身份、源内容及 Alpha 要求。完成／重开读原任务并幂等加入派生层，源已换图则只保留输出，复制不携带目标绑定 |
| 真实透明请求返回 RGB，不能直接贴回透明人物层 | 以实际像素而非 PNG 后缀判断 Alpha；新请求如不满足透明源要求，保留原图层和独立输出，显示“模型未返回透明图”。不伪造 Alpha，不替用户自动抠图或新增付费重试 |

原上传、任务、素材权限、凭据冻结和归档不改；没有后端协议／数据库／依赖变化。`main.py` 本轮未修改。图层编辑组件只读取公开模型能力、组织本地编辑与结果校验；智能画布只装配视口、选择、原任务和保存。

### 验证记录

真实渠道预算：负责人新增批准 5 元，独立于已结束的 13 元。隔离临时渠道 `mkt01-smart-edit-qa` 只授权 QA 账号，使用已保存凭据，不在源码、日志或文档中保存明文 Key。3 次明确生成均使用原 `/api/canvas-image-tasks`，没有原任务不明后重投。

| 原任务 | 输入／实际结果 | 效果判断 |
| --- | --- | --- |
| `canvas_img_e9bed9d785584466a09444dac7b56762` | Seedream 5.5，复杂服装原图＋编号指示图，1024×1536 RGB，原任务 succeeded 并回填 | 开衫酒红、主要中文／英文和价格可见，无定位标记；纹理／纽扣等仍需严格局部保真验收 |
| `canvas_img_08cb562f7c8d4276baca7aada1695ce2` | GPT Image 2，同原图和指示，1024×1536 RGB，原任务 succeeded 并回填 | 改色生效；还改变了细节卡片颜色及针织纹理，不能记为指定区域外完全不变 |
| `canvas_img_100692fe81414b30a441eae1200d7d0b` | Seedream 5.5，真实女性 RGBA 图层，背景要求 transparent；实际返回 RGB | 透明效果未通过。原产物保留，QA 画板通过撤销恢复原层；新增 Alpha 校验之后以实际 RGB 样本／函数及本机模拟复验，不再次付费投同一请求 |

Key 时段用量：基线 `total_usage=609.6148`，收口记录 `738.6364`，渠道公开换算系数 1.35，对应增量约 1.7418 元；期间也读到过 `653.6364`／`694.6148`，对应约 0.5943／1.1475 元。保留各读数；这是同 Key 时段聚合统计，不能确认变动来自本批结算还是同 Key 其他使用，不能当作逐任务发票。最高观察值及收口值均低于 5 元。临时真实来源和平台已停用，保留原凭据版本以便读原任务／结果；方舟本轮未生成。

原页面从根首页 → 无限画布列表 → 本批 QA 画布进入：单击图层、改图、供应商切换、点外关闭／主动重开、同源草稿、全屏图层入口、小细节聚焦（实际画布缩放约 289%）、文字标记与撤销重做、编号指示、两项真实任务的关闭后回填、画布重开和独立输出已观察。只有编号没有实际描述时生成按钮禁用。页面管理员为 `sup02-qa-admin`，没有通过切换共享浏览器登录来冒充普通账号页面；普通账号另走真实 Gateway 原接口的本机协议模拟，任务／结果归档成功，其他账号读取画布／任务／文件均 404，画布所有者可读本轮真实输出。保留前轮原生 Ctrl+C/V 现场尚未补证的状态。

最终定向检查：固定 CP314 图层 14 项、文档契约 17 项、透明请求构造 6 项、双渠道原页面能力控件 1 项，共 38 项通过。另 5 个 Node 脚本验证智能画布日志、两类画布原视频任务恢复、拆层、多尺寸及模型选项；5 个变更脚本语法检查通过。双渠道 UI 脚本需要后端能力 JSON，通过其原 Python 测试入口输入，不能直接空 stdin 运行。文档检查为 154 文档／688 本地链接／0 错误。

原页面最终本机模拟另有两个任务：透明 RGBA 返回可正常回填并关闭编辑器；不透明 RGB 返回被标为 `alpha-missing`，原层保留、独立输出可读并显示原因。两项均为本机协议模拟、付费 0；前者回填后以实际撤销恢复原层，后者不覆盖。修正拒绝回填后按钮状态没有立即刷新，补入实际组件检查。没有把这两项混入上方三项真实调用。

图层检查覆盖实际 JS 函数、源像素、标记坐标、能力选项、单次原任务、复制／旧绑定、重复应用、源变化、透明像素与异步挂载。停用临时真实来源后，三项真实原任务仍为 succeeded，普通画布所有者可回读归档；跨账号画布／任务／文件继续 404。最终 `smart-edit-05` 原首页重开确认 7 个原语义层、透明失败提示及约 350×354 的小图层聚焦控件，关闭正常；7 个静态文件与预览副本逐字节一致，负责人原画布 title／nodes／connections 与批前副本一致。模拟只证明流程与权限，不证明服装效果；真实 3 项不代替负责人现场认可或全型号稳定性。旧画布新增字段均可选，负责人原 `52bdaa9841e6424eb2e30de5d12cd7f3` 没有被本批写入。

当前状态见 [CURRENT](../CURRENT_PROJECT_STATUS.md)，全部后续工作只在[既有营销路线图](../roadmap/DEVELOPMENT-ROADMAP-2026-2027.md#marketing-node-batches)。没有提交、推送、合并、发行或生产变更，也未将 B2 回写不可变协作快照。

<a id="mkt-ui-1125"></a>

## 2026-11-25 MKT-02.D1／MKT-01.B1 营销面板与图层移动修复

负责人反馈原 18000 入口的供应商选择关面板、双生成器重叠、图层节点重叠／移动／复制问题；随后明确普通拖入／拖出必须是移动，只有主动复制才增加副本。早先本批把拖入做成导入副本的处理已撤回，最终实现不再保留同一图片的独立原节点。源码仍是 d821098 加本地候选，本批发生于不可变 COORD-R1 快照之后，不覆盖快照，也未提交、推送、合并、正式发行或部署生产。

| 问题与实际原因 | 修复边界与最终行为 |
| --- | --- |
| 公共 select 将菜单挂在面板外的顶层，外部点击判断先关面板，旧 select 断开后无法提交选择 | `studio-select` 提供逻辑包含判断；多尺寸及拆分模块保留自己菜单的点击，真正外部点击仍可关闭 |
| 图片选择自动打开普通生成器，营销入口没有协调；重复打开营销入口可留下旧营销面板 | 画布 adapter 装配面板开关互斥，不把营销领域逻辑放入公共下拉控件；图层节点只显示自己的生成条，多选隐藏单图层编辑条 |
| 新建图层画板固定偏移，拆层返回实际尺寸后也可能变大 | 新建和返回路径共用原布局模块的 `freeRect`，按最终画板大小避让其他节点，不自动重排负责人既有画布 |
| 之前图层只在双击后接管手势，框外仍留在原文档；本批首版拖入又留下原图片 | Surface 单击接管选层／拖动，以框外松手触发移出；Document 保留旋转／裁剪／Alpha 输出 PNG，源层移除，新普通节点独立。完成的单图片节点拖入时按松手世界坐标保持位置／大小，原独立节点及其画布连线移除；不删除文件、归档任务或其他用户素材。文件上传／素材库导入继续属于明确导入入口 |
| 选中高亮缓存未随实际渲染更新；标题按残留 DOM 高亮跳过真正选择，可能复制旧对象 | 更新实际渲染分支缓存、标题读取模型选中状态，保留已有多选。复用原框选／剪贴板，复制移除原任务／外部父节点引用，内部引用重映射；单图层快捷键不拦截多选操作 |

移入先完成本地解码及目标文档准备，再通过 adapter 同时更新两侧；失败不移除原节点。跨边界移动使用画布整体撤销，合成预览的延迟保存不再增加中间撤销条目。移出后的图片没有 layerParentNodeId、sourceNodeId 或原任务绑定；拖动不会牵动原画板。本批不更改协议、模型参数、数据库、账户／凭据或调用并发，无新付费生成。

源码前副本、原画布开始前内容及机器可读结果在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/marketing-layer-interaction-20261125/`。第一个旧画布副本用于复现菜单、布局和本地合并；最新独立画布 **MKT-01.B1 图层双向移动 · 无复制验收**（`91f9a99eea7c46829e8ba27e122f04f9`）从首页进入，复杂服装图真实鼠标往返三轮，每轮移入为 1 画板／7 层，移出为 1 画板／6 层＋1 独立图；总图片数始终 7。连续两次撤销恢复两侧，重开仍为 2 节点／6 层，无浏览器错误。移出 RGBA 文件 Alpha 为 0–255，无父节点／任务绑定或连线。此前独立副本连续新建两画板及本地合并通过，新增画板互不相交；原负责人画布 title／nodes／connections 未被本批改写。

定向验证复用 10 个 Node 脚本，其中新 `test_canvas_layer_interactions.js` 运行真实手势、提取、adapter、创建、框选及剪贴板函数；五轮往返数量守恒、跨边界撤销、松手几何、解码失败不丢图通过。文档合同 17 项与图层原协议／新增前端入口共 13 项使用固定 CP314；结果不冒充完整回归或真实模型效果。浏览器工具拦截原生剪贴板组合键，框选／复制粘贴的函数检查通过，**快捷键现场验收仍单列，未用工具失败断言产品失败或宣称已经通过**。已有普通账号跨用户画布／原任务返回隐藏 404，五个已受理原任务可读 succeeded；另两个旧 403 拒绝占位 ID 本来未受理，不重投。前端移动不变更这些服务端规则，本批没有新增进程退出／重启恢复测试。

下一工作仍按同一路线图：本批负责人原页面审核及快捷键现场补证、MKT-01.D 遮挡／保真、MKT-02.D 其余用途效果；MKT-03–07 保留各自前置，不能把本次交互修复写成全部营销功能完成。既有未同步候选的双设备接收和源码审核继续独立记录，源码／合并／发行／生产按对应授权推进。

**同编号后续：反复拖放模糊。** 负责人再次反馈，之前框外提取一直按图层文档显示尺寸调用 `D.paint` 生成 PNG，移回时又使用该 PNG，导致重复降采样。实际纽扣原始产物是 1018×1030 RGBA，而其反馈旧副本为 420×426；这是项目的光栅化链路造成，不是供应商故障。此前数量守恒验证不包含原始像素比较，不能作为清晰度通过证据。

最终将原始素材与显示几何／编辑参数分开：普通图片移出直接复用原文件，不重绘／上传缩小副本；有旋转、裁剪或透明度效果时，从原素材生成具有源像素密度的显示预览，并在普通节点的 `layerElement` 保存独立图层片段。移回仅在预览 URL 对得上当前图片时恢复原素材及参数；图片已被另行编辑则使用新素材，不回填旧内容。片段不保存原节点 ID、父子绑定或连线，旧画布没有该字段仍正常导入；沿用既有画布 JSON，不增加后端 Schema／接口。计算手势几何在异步解码前完成，并按画板实际内容区投影，避免重绘后的空 DOM 尺寸及边框缩放偏差。

新原页面 **MKT-01.B1 原图保真拖放验收**（`52bdaa9841e6424eb2e30de5d12cd7f3`）从首页进入，真实鼠标三轮往返及保存重开后仍为 2 节点／6 层＋1 独立图；源地址保持 `/assets/output/online_edd56704a8.png`，实际尺寸 1018×1030、显示尺寸 130×132，文件字节及解码像素均与原文件完全一致，Alpha 0–255，独立片段中的原素材引用也持久保存，无连线。`quality-verification.json` 记录该证据；此前移动画布后续有负责人继续操作，其快照按所有独立图片计数，不能把移出的第二个不同图层误记为副本。新脚本还执行 20 轮普通／有编辑参数的往返、移回恢复原图／参数、新编辑不被旧片段覆盖，以及解码期间 DOM 重建的几何检查；有编辑参数的 20 轮属于函数验证，不冒充各效果均已完成真实鼠标验收。已缩小的旧副本不会自动变回原图，新验收页直接使用保留的原始高清产物，没有重投模型或新增费用。

最终定向结果：CP314 图层／文档合同 30 项通过，10 个 Node 脚本通过；现有文档检查 154 文档／680 本地链接／0 错误。预览缓存号为 `20261125.interaction-07`，改动静态文件与工作区逐字节一致，不新增哈希。源码、提交、发行及生产状态仍分开。

<a id="coord-1125"></a>

## 2026-11-25 COORD-1125 双设备阶段 0 与任务分配

负责人转交 Antigravity 只读自检：其仓库为 `c:/CodeProject/Antigravity-Project/项目提交审查-Infinite-Canvas-Enterprise`，main@d821098，0 源码改动；保留 review/user-gov-mvp-1@e66b8ea 与 .agents/。文档 152／557、合同 17 项为该端自报，环境检查因只有全局 Python 3.11.9 与缺锁定依赖而未通过，Node 为 24.16.0。整合方未远程操作该设备、未把另一端结果当作本机执行证据。

本机通过已连接 GitHub 的只读接口确认 main=d8210980d5c773ff91798cac20e8cfb5c14ee92b；[PR #213](https://github.com/MEIS-DaCaiTou/Infinite-Canvas-Enterprise/pull/213) 当前 open／Draft／未合并，Head=9a7e1ecaaf943fc4840aff1c5a9fad5061a2de51、Base=22c4a9300198a9e348a9d5b28766217696aecfe8。变更仅 `docs/architecture/MODEL-ACCESS-RUNTIME-CLIENT-PLUGINS-RFC-2026-11-13.md`，257 行；不是当前营销候选，且其正文的旧基线／发行和设计承诺须对当前代码重新判断。未发布审查评论、改 PR、提交／推送或合并。

本机快照从 Git HEAD 加全部已跟踪差异／未忽略新文件组成：R1 采集时 107 条 status 记录，展开为 109 个文件，55 改动／54 新文件／0 删除，包含此前供应商、资产、图层与创作／营销候选，不能都标为 MKT-02。外部源码资料根为 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/cross-device-coordination-20261125/`，修订 `ICE-COORD-20261125-R1`。只包含相对 Base 的源码增量、机读清单与必要版本参考；没有原 .git、环境／Key／DPAPI 材料、业务 DB／JSON、上传／生成媒体或安装运行时。仓库自带的三张创作模板 JPG 属源码资产，单独列入清单。归档逐项字节对照与自带 CRC 校验，不新增内容哈希；这不是正式 Release，也未传到另一端。

在原唯一路线图分配 RFC-213.R1 给 Antigravity：先基于 main 与 PR 精确版本做静态事实、职责与迁移边界审查。可独立读取候选修订后补候选差异，未收到时不得判断 MKT 新功能已存在或未实现。交付包含可定位问题、最小建议、证据范围和待决定项，不在本轮实施 Adapter/Run/MCP 等提案。ENV-CP314.AG 仅准备该端项目隔离环境，复用正式 runtime policy／锁文件／checker，不改全局 Python；文档检查不等于 CP314 业务测试。共享入口、模型／任务／凭据、营销节点与总文档由整合方写入，首批审查对所有业务源码只读。

另一端需要保留原目录与分支，仅在干净独立 worktree／目录接收增量；接收后回报 Base、快照修订、文件清单及差异，未回报前状态为待接收。源码快照无提交身份，不以相同 HEAD 代替清单；后续修改产生新修订，不覆盖本快照。任务／边界只在[唯一路线图](../roadmap/DEVELOPMENT-ROADMAP-2026-2027.md#cross-device-collaboration)，状态仍只在 CURRENT。没有新业务代码、依赖、Schema、API 限流、收费请求、服务重启或生产变更。

<a id="sup-03-z-e"></a>

## 2026-11-25 SUP-03.Z.E 贞贞设置验证／保存权限错误提示

本批为负责人原设置页故障反馈，不新增供应商或营销范围。内置浏览器管理员旧标签页显示 sup02-qa-admin，但只读当前会话接口实际返回“开发测试账号”、role=user、is_admin=false。原设置页点击验证后，Gateway 日志为 POST /api/providers/test-connection HTTP 403；同会话只读 GET /api/providers 返回 `{"error":"需要管理员权限才能访问企业高风险设置","code":403}`。`interceptors.pre_process` 在代理转发前拒绝普通用户高风险设置请求。因此验证未到贞贞，也未调用生图；未验证输入 Key 的上游有效性。

保存同属管理员门禁，原页面“还没有保存 Key”与画布中“未配置 API Key”一致。旧页面显示的用户名不是新请求身份；同浏览器会话切到普通账号后，不能依赖旧页继续管理供应商。前端 `testConnection`／`saveProviders` 只取 detail，网关返回 error 被替换为通用“验证未通过／保存失败”，是项目错误反馈缺口。

小范围修正：`api-settings.js` 增加页内 `readProviderResponse`，供验证／保存／加载读取 detail／error／message 并显示 HTTP 状态；加载拒绝不清空草稿，保存失败不删除未保存 Key。`api-settings.html` 更新脚本缓存号。复用原错误区域和状态栏，不新增模块框架、登录流程、权限绕过或自动保存。同步两个静态文件到既有预览，不需进程重启。负责人现有标签页有未保存输入，本轮没有刷新或重新登录，故旧标签页仍运行旧脚本；新提示的现场复验需恢复管理员会话后重新打开页面，Node 定向验证不冒充该项已完成。

原 `test_settings_feedback_ui.js` 新增实际函数执行测试：Gateway 403 在验证／保存／加载完整显示，保留状态码、平台列表和未保存草稿；兼容原 detail／message 与正常响应，全部使用本机模拟 fetch，无外部请求。该 Node 检查及 JS 语法通过，既有 settings permission guard 检查通过，文档合同 17 项通过；现有文档检查 154 份／672 个本地链接无错误。门禁脚本说明字符串的既有转义 SyntaxWarning 不影响结果，未因此扩范围。没有触发真实模型费用、改变用户角色、保存输入 Key、调整渠道授权或生产部署，也没有源码提交／推送。

外部资料根为 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/provider-settings-permission-20261125/`，只保存修改前源码、去敏诊断及运行文件对照，不保存浏览器输入的 Key。用户处理步骤为先保留尚未保存的本机输入，再以管理员登录并重新打开设置页，保存成功后验证；普通账号测试与管理员管理建议使用不同浏览器配置，减少同站点会话互换造成的旧页面误解。

<a id="mkt-02"></a>

## 2026-11-25 MKT-02 智能多尺寸与 MKT-01.D 同素材补验

### 范围与公开依据

负责人要求继续营销功能，公开官网前端代码优先，使用复杂服装，真实测试暂用贞贞而非余额不足的方舟。当前为唯一路线图 MKT-02.A–C，附带 MKT-01.D 保真对照。参考累计约 9.72 元时停止新增生成并询问；负责人明确追加 3 元，仅用于 1920×1080 横图与文字保持补验，累计授权 13 元，两项均已完成。没有新增官方方舟付费请求、API 限流、生产操作或源码交付授权。

当前官网 lazy import 指向[公开 chunk 8590.b7a65aea9f.js](https://lf3-lv-buz.vlabstatic.com/obj/image-lvweb-buz/ies/lvweb/octo_web/static/js/async/8590.b7a65aea9f.js)，模块 32829 为 MultiSizeEditorOverlay；结合 async-canvas-feature-overlays、canvas-core 的尺寸政策和 main CSS 分析。可确认 411px 面板、20px 圆角、4px inset、最大高度 358px、多选计数／最多 20 个目标、按账号保存的个人预设、60 字名称、增改删和比例锁。20 是单次营销操作目标数量，不是全部 API 节点的并发或调用上限。本轮从登录官网菜单点击没有展开最终面板，未消费即梦会员或生成；未出现的状态用公开代码与用户录屏交叉核对，不能将研究截图标为该面板已现场打开。

用户 103456 录屏对应固定用途：电商主图 1200×1200、电商长图 1200×1600、竖屏视频封面 1080×1920、横屏视频封面 1920×1080、横屏海报 1600×1200、宽屏电影画幅 2520×1080（显示 21:9）。客户端可见提交为 `mode:multi-size` 和 targets（width／height／source／可选 presetId）；没有找到服务端重构图提示。项目的商品／人物与文字保持提示是本项目实现，**不称为取得即梦私有提示词**。

模型继续核对[方舟图片 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)、[贞贞图层文档](https://gpt-best.apifox.cn/api-522995149)与既有 `T8-penguin-canvas@6181ef59` 证据。图片编辑与分层能力分别读取现有契约，不能以 native 字段推断代理支持；本轮不再扩供应商协议或将目录全部型号当作真实可用。

### 实现与职责

| 模块 | 本批修改及边界 |
| --- | --- |
| canvas-multi-size.js／CSS／i18n | 多选、自定义尺寸、比例锁、模型／尺寸组合和目标请求计划；每项生成新构图，不用本地缩放替代；使用原主题与语言 |
| canvas-layer-separation.js | 营销菜单装配可选 actions，不反向依赖多尺寸或修改原拆分状态 |
| smart-canvas.js／HTML | 原 adapter 复用节点放置、连线、素材和任务；显式像素用于新结果占位比例；新增控件加载；语言切换保持用户画布名。经典画布／在线生图 HTML 仅同步共享任务中心缓存版本 |
| generation-task-center.js | 仅导出既有 CallSourceHint.preview，面板复用原授权来源预览，不另建密钥／来源服务 |
| image_size_presets.py | 当前用户个人尺寸 JSON；复用 DATA_ROOT、document_lock 和 atomic_write_json，保持 id／顺序；不涉及任务和供应商 |
| image_size_api.py／Gateway | 小型登录用户 CRUD 路由及装配；普通用户仅管理自己的预设，复用 Gateway 身份和同源保护 |

每个目标沿原 CanvasTaskQuery／持久任务／归档独立提交，成功项和失败项分别保留；Promise.allSettled 不引入并发闸门。当前面板只选共同能力明确支持自定义尺寸的普通 Seedream 5.5 编辑型号，排除图层别名。已选值在切换模型后若不兼容可取消，提交禁用并显示原能力校验结果。无新 Schema、运行依赖、队列或跨来源重试。

### 复杂服装真实结果与缺陷

固定输入沿用前批由贞贞 gpt-image-2 生成的 1024×1536 复杂服装海报，含双人遮挡、针织／蕾丝／毛呢、发丝、枝叶、文字／价格与细节卡片。四项经普通 reviewer 账号原 `/api/canvas-image-tasks` 提交，使用隔离加密凭据；没有调用生产账号素材。后台自动化复用原任务 ID 查询，不重投。

| 阶段／原任务 | 实际输出 | 结论 |
| --- | --- | --- |
| split-preserve／canvas_img_0b097d6609284662890f9123efbe38c8 | 底图加六个 RGBA 图层，Alpha 0–255；名称／顺序／位置完整归档 | 指定逐字保留后，“秋冬新品”标题在本样本完整；重组人物仍改变遮挡，MKT-01.D 未通过 |
| resize-square／canvas_img_d1fa2603c266458c83d8973fd31ac18c | 1200×1200 RGB | 初版提示生成了原图没有的装饰英文，保留为质量失败样本 |
| resize-wide／canvas_img_dbd3fbdd8dc4471b8bc6d82a6e059c10 | 1920×1080 RGB | 收紧固定文字约束后，主要原中文、价格、AUTUMN KNIT 及两处细节标题可见，没有新增装饰英文；为新构图，非加边或拉伸 |
| resize-square-strict／canvas_img_e09a46c007f44d8788364a8f917322f7 | 1200×1200 RGB | 使用最终提示，未再出现初版新增英文；主要文字／细节卡片保留 |

最终横图人物头顶靠近／部分触及边界，模型重绘的服装纹理与人物不保证像素等同；尚不能将两张结果推广为所有用途、品牌或即梦同等效果。拆层遮挡仍须分辨供应商生成与合成责任，未擅自改层序、覆盖普通文字或伪造 OCR 来掩盖原始问题。所有十张原始产物及初版缺陷保留。

### 原页面、权限、持久化与检查

审核仍从根首页进入“无限画布”。新建独立 **MKT-02 智能多尺寸 · 贞贞复杂服装验收**，ID `82ce153466ed47bfbb925e1cc57d932b`，当前九个节点含真实对照、原位连线、两项模拟成功及两项原权限失败。旧 MKT-01 画布已有负责人操作，本轮没有重置或用旧快照覆盖。

原页面已检查：多选／数量／空选禁用；无效 512 方图不能保存；新增 1280×1280、比例锁、重开、英文状态修改为 1440×1440；中文／英文、浅／深主题、键盘进入预设编辑；语言切换保留用户画布名。初次页面选择贞贞本机模拟渠道，当前管理员没有授权，原提交返回两次本地 403，未发上游请求；随后接原 source-preview，在生成前显示原因并禁用。没有通过新增授权绕过问题。另一现有 native 本机协议夹具从同一页面完成两个独立任务；夹具固定返回 640×480 色块，仅证明入口／任务接线，**不作为请求像素或模型效果证据**。真实像素与效果以上表为准。

Gateway 实际由 PID 62760 重启为 61664，上游应用 PID 34988 保持。本轮没有执行上游退出恢复，不重复计算前批的该项证据。重启后自定义预设保存仍在；普通账号可保存自己的尺寸，伪造 owner 无效、跨用户更新 404、跨 Origin 写入 403、普通用户供应商管理 403。四个原真实任务及十张图均 owner 200、其他账号 404、逐项内容相同；只读验证新增付费 POST 为 0。既有同步／异步和历史任务凭据规则未改。

本批后端及既有个人偏好 13 项、文档合同 17 项合计 30 项定向检查通过；新多尺寸与原图层分离／布局／文档／session／任务中心共六组 JS 功能检查通过。新 Node 夹具第一次缺 document，虽先打印成功仍退出失败；补齐测试环境后重跑通过，不把该次写作产品失败或首次通过。最终复验另捕获三个原页面的共享任务中心缓存号不一致，已统一为 `20261125.4` 并复验对应检查；其他新营销文件缓存仍为 `20261125.multisize-04`。三项 JS 语法和 git diff --check 通过，现有换行提示不作为业务失败。12 项运行文件与源码逐项字节一致，不新增哈希。现有文档检查核对 154 份文档、669 个本地链接无错误；没有新增独立文档或全仓回归。

### 费用、资料与交付状态

最终只读 usage=609.6148，原基点 32，兑换 1.35；按原口径 `(609.6148-32)/100×1.35 + 1.45 ≈ 9.2478` 元，期间最高参考约 10.1707 元。1.45 为此前方舟公开价格估算；贞贞累计读数发生结算调整，不将差额等同于四项的逐任务最终发票。累计授权 13 元，指定追加补验已完成，未继续消费余量。临时真实贞贞／方舟来源和平台均保持停用，加密原版本供历史任务读取，不回显密钥。

资料在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/marketing-mkt02-20261125/`，含公开模块与来源索引、录屏帧、四任务／原回包／十张 PNG、重建图、两套请求、只读费用、权限／重启记录、原页面截图和运行文件映射。预览 `http://127.0.0.1:18000/` 保留；当前面板选择本机协议夹具，不会自动真实消费。源码仍基于 `d8210980d5c773ff91798cac20e8cfb5c14ee92b` 的本地候选，正式 11.3 仍为 `a5613dabb6307ceeae4d3bdfc67979b78363ccd7`。未建分支、提交、推送、建 PR、合并、发行或部署生产。负责人页面／效果认可与代码实现分开记录。

收益是一次选择多种营销用途、独立追踪结果和复用个人尺寸，减少反复配置、手动拉伸及误选参数；未测量实际节时比例或生产收益数字。下一工作仅在[唯一路线图 MKT-01.D／MKT-02.D 和 MKT-03–07](../roadmap/DEVELOPMENT-ROADMAP-2026-2027.md#marketing-node-batches)维护，不另建营销路线图。

<a id="mkt-01"></a>

## 2026-11-25 MKT-01 营销图层分离与复杂服装双渠道验收

### 授权、官网代码与实际范围

负责人批准继续实施，并要求今后的效果测试使用复杂服装图；无合适样本时用贞贞 gpt-image-2 生成。本轮源码仍为 `d8210980d5c773ff91798cac20e8cfb5c14ee92b` 加原候选及本批增量，发行基线沿用 11.3 的 `a5613dabb6307ceeae4d3bdfc67979b78363ccd7`。预览为原 `127.0.0.1:18000`，保持持久数据和用户既有编辑，没有准备／重置数据库。未提交、合并、正式发行或部署生产。

登录态页面确认 `main.11a4ab8465.js`、`canvas-core.444262369d.js` 等版本与已存公开资源一致。沿页面 runtime manifest 读取 `async-canvas-feature-runtime.2ba1970936.js`、`8774.e122134eb9.js` 及模块 40399；只分析，不将供应商整包复制执行。实际菜单有七项，图层入口为 `imagePostEdit.open({mode:"layer-decompose"})`。当前官网账号打开时进入会员引导，已退出，未购买／生成；无法直接现场核对的面板细节由相同版本代码与负责人录屏补足。

公开代码能确认：smart／selection／description 三模式，提取文字默认 false，描述最长 800 字，Enter 提交、Shift+Enter 换行；框选以原图坐标生成中文百分比说明，不裁切原图。面板宽 534、圆角 16、内边距 12。智能拆分前端提示词为空，服务端私有默认提示词未公开。方舟 API 允许分层不传提示词，现已接通；贞贞仍使用明确标识的语义分层说明，不冒称即梦服务端预设。官方依据为[图片生成 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)；贞贞公开[分层文档](https://gpt-best.apifox.cn/api-522995149)仍是 flash 名称，不能替代本次 5.5 的实际验证。

### 模块与兼容改动

- `canvas-layer-separation.js`／CSS 负责独立营销菜单和拆分面板；原智能画布 adapter 负责任务、节点放置、连线、画布保存与结果导入。其余六项没有添加无效按钮。
- 原全屏编辑器复用该模块的模型列表和参数规则，不另维护供应商型号判断。新控件复用原主题、Lucide、中英文和输入习惯；英文窄行自动折行，避免提取文字与确认按钮重叠。
- 贞贞真实同步响应使用 `zindex`／`boundingBox`／`outputType`；原共同解析只识别下划线命名，导致元数据丢失。现由贞贞适配器统一，保留全部图片、名称、顺序和位置。共同图层文档继续使用底图坐标和 bbox 摆放尺寸，不用图片固有尺寸覆盖 bbox。
- 贞贞异步查询包装仅保留 URL，因此新 5.5 拆层改用同步结果；旧已受理任务仍按原 ID 查询，不改绑定或重新 POST。同步响应中断仍是 unknown，不自动重投。
- 贞贞实测 max_images=3 返回六张、text_recognition=true 未返回 OCR。当前维护契约为自动分层，前后端明确关闭这两项；旧编辑器保留不兼容值并提供用户主动重置，后端在付费提交前拒绝。不能静默截掉三张产物或伪造 OCR。方舟保留真实已验证／官方声明能力；新增公开布尔字段无数据库迁移。
- 方舟智能拆分可空提示词，由模型自动识别；普通生图仍拒绝空提示词。账号欠费 403 与权限、429 模型用量上限分别提示；保留原请求标识，无自动重试或充值。

### 真实复杂样本、缺陷与费用

固定样本为贞贞 GPT-image-2 生成的 1024×1536 服装海报：双人遮挡、绞花针织、蕾丝、人字纹毛呢、围巾、细发丝、皮包、枝叶、标题／价格及两个特写卡片。不是简单色块或白底瓶罐。新付费请求均经原 `/api/canvas-image-tasks`，每个阶段独立 request ID，失败／诊断记录不改写为成功，无自动重投。

| 阶段及原任务尾号 | 实际结果与用途 |
| --- | --- |
| GPT-image-2 `bc970985014841109d7065ac17026ce6` | 一张复杂服装样本，后续全部复用 |
| 方舟指定分层 `2809f9da3b4a48839e291e6ed3a7b633` | 底图加五层，前景均有 Alpha 0–255，保留 z_index／bbox；四行中英文 OCR、坐标、近似字体／颜色 |
| 贞贞异步 `e0d77187eff24561842709a1fe456b37` | 六张真实图片，但原任务查询仅有 URL；保留该失败验收证据 |
| 贞贞同步诊断 `84574cd048884a6ea9ca85865119772a`／`19646ee908ca49289e1354fa4c12492d` | 前次未收集原始回包，后一次在隔离进程捕获原响应，明确三项字段命名；捕获仅保存响应 JSON，不保存请求、鉴权头或密钥；临时捕获 launcher 已退出 |
| 贞贞修复后 `e0b7f9357abb458babadd3254edb0889` | 六张全部保留，z=0–5、五个 bbox 和名称正确归档；请求上限三张仍回六张、OCR 缺失，据此收窄维护能力 |
| 方舟自动分层 `8a6f68b0e98c4df891b26f574168747a` | HTTP 403，明确账号 overdue balance；无产物，不重试，自动识别的真实质量仍待账号恢复 |

原始图片与按真实位置重建均已检查。两渠道前景保留真实透明通道；方舟／修复后贞贞按 bbox 还原，已消除客户端把裁切图全幅铺满导致的严重错位。但模型返回的标题 PNG 缺“品”字；人物按返回层序叠放时改变原有遮挡。OCR 识别完整文字并不等于文字图片完整。故 **技术接线与元数据通过，业务保真／即梦同等效果未通过**，需要进一步对照自动识别、分层提示与原图保护策略，不用 UI 修饰掩盖。

贞贞 Key 的原账单基点 32、最终 471.7868，兑换 1.35，按原口径差额 `(471.7868-32)/100×1.35≈5.9371` 元，包含此前约 1.75 元。方舟之前 0.62 元、本轮一输入六输出估算 0.83 元，参考累计 **7.39 元**，仍在原 10 元内；方舟为公开价格估算，不是实付账单，欠费拒绝未取得结算证据。无更多付费调用；两个临时真实来源／平台均停用。没有生产密钥或账号付费设置变更。

### 原页面、普通账号、恢复与检查

从根首页“无限画布”进入同一审核画布，三模式／空描述／空框选、键盘框选移动、原图不裁切、模拟任务受理与三图归档通过；这次模拟只证明页面接线，真实效果仍由上表复杂样本判断。双渠道选择的层数／OCR 差异已在原页面核对。中文／英文、深／浅主题均检查，英文紧凑行修正后复验。通过本机真实鼠标从标题拖动节点、原位拖动男装图层、全屏拖动同一图层；记录节点和图层各自坐标变化，原位图层拖动未改变节点坐标，撤销／拖回恢复原位置。

原任务在应用／Gateway 重启、真实来源停用后仍可读；普通账号取得全部已归档图片，另一普通账号对任务／媒体拒绝。原画布重开保留真实层、用户新增 Logo／显隐／合并结果及连接，没有以测试数据覆盖用户编辑。既有简单模拟样本和旧原生画布继续保留用于协议／恢复验证，不外推为复杂业务效果。

162 项受影响 Python 检查通过，覆盖字段转换、同步选择、能力差异、原 main 归档／重开和旧协议；空提示词的原 main 接口／进程重开验证与后续 42 项适配检查通过。新增错误曾暴露 ValueError 的 JSON 序列化问题，改用既有 PydanticCustomError；欠费提示初次仍用 429 状态，已保留供应商 403 并复验。Node 四组功能检查及语法通过。现有文档合同 17 项通过；最终 `tools/check_docs.py` 核对 154 份受管文档、659 个本地链接，无错误。11 项本批预览运行文件与当前源码逐字节一致；最终缓存版本为 `20261125.marketing-03`，英文紧凑面板折行后不再与确认按钮重叠，恢复中文深色界面。31 张真实归档逐项读回一致，另一普通账号均被拒绝，普通用户修改平台被拒绝；这些检查没有新增付费 POST。不重跑无关全量回归，不将不同批次重叠用例相加。

资料继续存于同一外部根 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/marketing-mkt01-20261124/`：官网资源索引、真实任务／原回包、全部复杂图片、重建图、鼠标坐标、页面截图、运行文件映射与费用摘要。审核入口仍为 `http://127.0.0.1:18000/`，画布 ID `14a0e44ad8154c01adad4a31efdbf40c`；同一画布已有负责人操作，不重置。下一工作仅在唯一路线图 MKT-01.D 与 MKT-02–07 维护。源码实现、负责人效果认可、合并、正式发行和生产部署分别记录。

<a id="sup-04-s55-live"></a>

## 2026-11-24 SUP-04.S55 账号限制解除后的官方真实样本

负责人在关闭安心体验模式后要求恢复测试，沿用原 10 元总预算。此前失败回执保留，新建两个明确的原持久任务；无自动重试、跨 Key／来源重投或生产配置变更。使用前轮已保存的隔离机加密凭据和自行绘制的 DEMO 商品图，未使用客户素材。

| 原任务 | 请求与真实归档结果 | 完成归档耗时 |
| --- | --- | --- |
| `canvas_img_43541366a60e404285b837d6fa5004ab` | 普通编辑、1K、background=transparent；一张 1200×912 PNG／RGBA，Alpha 0–255，945736 像素完全透明、2944 像素半透明，商品标签保留 | 96.55 秒，单次样本非性能承诺 |
| `canvas_img_91575c6b78304f1a9bba192bbab73d4d` | 分层、1K、max_images=3／text_recognition=true、不传 background；底图及两个前景图层全部归档 | 170.13 秒，单次样本非性能承诺 |

分层底图为 RGB／1175×893，不需伪造透明背景。商品层为 RGBA／807×1300，Alpha 0–255、z_index=1、absolute `[607,78,1093,859]`；文字层为 RGBA／1657×633，Alpha 0–255、z_index=2、absolute `[0,0,803,307]`。normalized 位置同时保留。返回 PNG 的自身像素尺寸与其在底图上的摆放尺寸不同，不能直接用图片固有尺寸覆盖位置矩形。

实际 `static/js/canvas-layer-document.js` 的 `fromOutputs` 使用真实 `image_items`：画板为 1175×893，商品层恢复 `(607,78,486,781)`，文字层恢复 `(0,0,803,307)`，顺序 0／1／2。原 `textLayers` 正确产生两行 `DEMO - BOTANICAL CARE`、`PURE / DAILY`，保留行坐标、Calibri 近似字体及颜色。该验证复用现有函数，不新增前端替代实现；不等于原页面鼠标拖动／视觉已经现场验收。

两次调用均从原 Gateway 的 `/api/canvas-image-tasks` 受理，实际 raw_usage 分别记录 input_images=1、generated_images=1／3。全部四张原产物可读，另一普通账号对任务和媒体均拒绝；重复 request ID 回读原任务。测试结束停用临时真实平台和加密来源后再检查，两项任务及四张产物仍可读取，文件内容与检查副本逐字节一致，没有新生成请求。官方同步 request_id 仅保留诊断，未作异步任务查询。

按[官方公开价格](https://docs.volcengine.com/docs/ark/model-pricing?lang=zh)，两张输入为 0.10 元，四张输出均不超过 2.61M 像素，估算 0.52 元，合计 **0.62 元**；非实际结算账单。此前贞贞最终约 1.75 元的记录保留，总预算 10 元没有扩大。没有更多付费请求，真实来源已停用。

资料沿用同一外部目录 `sup-04-s55-dual-source-20261124/`：`native-live-resumed-verification.json`、`native-real-output-quality.json`、`native-real-final-archive.json` 及四张 `native-live-resumed-*.png`。上一轮 `native-live-verification.json` 的账号上限失败继续保留，没有覆盖成成功。产品业务代码本轮无新增修改；只补真实证据和文档。文档检查与既有文档合同按当前范围运行，不重跑无关全量回归。

**范围结论**：原生方舟 Seedream 5.5 的透明编辑、限量分层、Alpha／顺序／位置／英文 OCR 保存及既有图层文档导入，在本自制商品样本上通过。复杂服装／发丝主体、中文密集海报、大图和原页面视觉拖动仍按后续样本和 MKT-01 验收，不称为即梦全部营销功能已完成。源码、合并、发行及生产部署仍分开，本轮后三项均未执行。

<a id="sup-04-s55"></a>

## 2026-11-24 SUP-04.S55 Seedream 5.5 双渠道与方舟图片执行边界

### 批准、基线与依据

负责人后续明确要求 Seedream 5.5 支持方舟官方与贞贞，避免营销功能绑定单渠道，并提出方舟图片调用应从 main 解耦。本批只扩展该路径，其他供应商待定不阻碍。源码基线 `d8210980d5c773ff91798cac20e8cfb5c14ee92b`，正式 11.3 为 `a5613dabb6307ceeae4d3bdfc67979b78363ccd7`；本地原 Agent／图层／资产等未提交候选保留，没有把 HEAD 当作全部实现。改动前副本和清单在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/sup-04-s55-dual-source-20261124/before/`。

采用[方舟图片生成 API](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh)、[Seedream 5.5](https://docs.volcengine.com/docs/ark/seedream-5-5?lang=zh)及[错误码](https://docs.volcengine.com/docs/ark/error-codes?lang=zh)的当前规则。普通生成支持 1K／1.5K／2K 或合法像素尺寸，总像素 921600–4624220、长短边比不超过 16；最多 10 参考图。分层仅一张原图、auto／分辨率档位、不得传 background；max_images 为含底图的 2–100 张上限，不保证固定图层数。普通透明输出与拆层是不同模式。

### 实现与依赖

| 模块 | 职责及兼容影响 |
| --- | --- |
| `seedream_capabilities.py` | 两渠道共用 5.5 能力与尺寸／参考数规则；普通生成与分层分别声明，不自动截参考图或改画幅 |
| `providers/volcengine_images.py` | 原生请求构造、执行及旧尺寸算法从 main 迁出；正常模型用 native ID，分层用 layer_decomposition 开关；SetLimitExceeded／AccountQuotaExceeded 提示账号处理，不误称稍后重试的流量限制 |
| `providers/zhenzhen.py` | 仍用两个准确渠道名；拆层别名不添加官方专属开关，删除分层 background，保留 PNG／watermark=False；普通 5.5 与官方共享模型规则 |
| `providers/suppliers.py`／能力公开层 | 仅两个已批准供应商的目录、配置预设和能力转接；无插件框架、业务数据库或凭据执行 |
| main 与原素材服务 | 原 facade 只装配端点／鉴权／授权参考图／HTTP client 和结果回调；普通与分层都准备提交副本。当时策略为最长边 1536、单文件 8 MiB、编码总量 32 MiB，不是官方硬限额；缩边／单文件默认值已由 [11 月 28 日原清晰度策略](#reference-quality-20261128)替代，32 MiB 请求预算保留 |
| 原凭据与任务服务 | 方舟复用原公司／部门加密来源和原版本绑定；不新增表、队列、限流或自动换来源重投。同步 request_id 仅诊断，不作可查询任务号；完成结果回读与中断待核对分开 |
| 原设置与共享前端 | 原平台类型增加方舟，复用后端预设、中英文和已有样式。智能画布原生引擎保留实际配置 ID，不再强制回固定 ID；原生 5.5 读取相同参数规则，不提供 4K／无效 quality 选择。分层模型选择读取能力而非只认贞贞名称 |

适配器没有 main／业务权限／数据库／Windows 生命周期反向依赖。服务器或容器可复用协议模块；当前凭据实现仍是 Windows DPAPI，跨系统密钥后端与数据存储部署尚未在本批实现。

### 本地验收及范围

固定 CPython 3.14.6 的开发运行时检查通过，应用无新增依赖；测试工具按现有锁文件安装到外部隔离资料目录。**225 个不同定向用例分批通过**，涉及双渠道构造、原 main 配置／任务路由、旧算法 18 组合对照、旧设置客户端、部门来源、原任务恢复、RGBA 与位置／OCR 元数据。第一次扩展检查有一项旧分层夹具要求 background=transparent，按官方规则修正并保留贞贞原 watermark=False，受影响最终 52 项复验通过；不将首次失败记录覆盖为一遍全绿。实际共享 model-picker／smart-canvas JS 被 Node 调用，新增原生配置 ID 与控件规则通过；既有参数选择脚本及语法检查也通过。

原持久隔离预览只同步 18 个受影响运行文件，用户平台配置／Key／数据库保留。通过真实 Gateway 登录、原 `/api/providers` 与 `/api/canvas-image-tasks`：

- 本机原生协议模拟完成普通透明一张、分层三张；归档保留 Alpha、顺序与 bbox，不把模拟色块当 AI 成品。
- 普通账号不能改供应商设置，另一普通账号不能读取任务／媒体；原生旧智能画布保存重开仍绑定相同配置 ID。
- 实际重启 Gateway／应用后读取原两任务四张产物，新增供应商 POST 为零；旧画布再次重开保持 ID。实际 main 的隔离进程测试还覆盖配置改动后的本地结果回读，无新增请求。
- 账号上限错误模拟经同一任务入口仅一次 POST 返回失败，提示模型暂停、错误码和原 request_id；没有 GET 伪续查或自动重投。

**浏览器／现场边界**：本轮内置浏览器接口返回 `Local browser access is unavailable for this chat`。未绕过接口控制用户浏览器；设置项点击、主题视觉及原页面按钮出图尚未新增现场验收。HTTP 原入口与实际 JS 函数测试不能替代这项验证。此前贞贞原页面证据复用，但不外推为方舟新增 UI 已验收。

### 真实方舟结果与费用

负责人提供凭据后，隐藏终端输入、现有 DPAPI 加密保存，只在隔离库原加密来源执行；源码、命令行、报告不回显密钥。GET `/api/v3/models` 为 200、55 个名称中包含 `doubao-seedream-5-5-261028`。从原持久任务入口唯一一次普通透明编辑使用自行绘制的 DEMO 商品图；返回 HTTP 429，说明账号对该模型达到设置用量上限、服务暂停，要求调整 Safe Experience Mode。该文案与官方 SetLimitExceeded 一致，不能据此认定参数被拒或项目人为限流。

原失败任务 `canvas_img_54eb3f7d0e204d2f9d5fe2d26be8999a` 保留，未自动重试、未提交分层，未生成产物。按[官方定价](https://docs.volcengine.com/docs/ark/model-pricing?lang=zh)预估的两输入／最多四输出上限约 1.02 元只是调用前预算，不是实际扣费；本轮未取得账单，不宣称实付为零。前轮贞贞最终约 1.75 元扣费记录仍保留在 10 元授权内。临时真实平台与来源均停用，原加密版本保留；无生产配置修改。

负责人在得知账号限制后选择“稍后处理，先汇报本地结果”。**真实透明与分层效果验收暂缓**，待负责人恢复账号模型服务；不自动改付费／额度设置。本地开发结果与此待验证项分别交付。

### 资料、状态与收益

资料根 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/sup-04-s55-dual-source-20261124/` 包含改动前副本、JUnit、原 HTTP 验证、实际重启记录、只读模型目录摘要及真实失败结果；加密凭据不作交付附件。审核入口 `http://127.0.0.1:18000/`，保留模拟方舟平台与旧智能画布供继续查看。公开前端资料分析另在 `marketing-layer-research-20261124/public-frontend/`，只匿名读取页面声明的资源，未将完整供应商 JS 复制执行到产品；登录态版本和实际营销 UI 仍待核对。

文档检查覆盖 154 份、646 个本地链接，0 错误；现有文档合同 17 项通过，JS 参数合同和两项语法检查通过。18 个预览运行文件逐字节与当前源码一致，未采用额外哈希流程。验证索引保留初始失败与最终受影响复验，不重复计算为更多已验收业务场景。

收益是共用准确参数规则，减少不支持参数被选中，保持企业并行、原任务身份及全部图层资产，营销功能可选择两个已接入来源。不能据此承诺供应商容量叠加、自动容灾、透明输出稳定性或即梦同等效果。下一步与七项营销路线见唯一路线图；本地实现、合并、正式发行及生产部署仍分别记录，本轮后面三项均未执行。

<a id="sup-03-z"></a>

## 2026-11-24 SUP-03.Z 贞贞固定供应商入口与阶段收口

### 本轮授权和范围

负责人最新三项批注明确：当前只做好贞贞；其他供应商接入待定，不阻碍推进；测试无阻塞后收口并汇报。按同一 SUP-03 登记子编号 Z，沿用原 16 个生产名称和图层拆分能力，不启动其他供应商适配／通用插件框架。源码为 `d8210980d5c773ff91798cac20e8cfb5c14ee92b` 加原候选和本批增量；本轮前源码、文档及后续 UI 样式原件均保存到外部资料，不覆盖既有 Agent／图层／资产修复。

### 实现与模块边界

| 模块 | 本批变化与兼容边界 |
| --- | --- |
| `providers/zhenzhen.py` | 原独立能力／提交／续查模块增加公开 `provider_preset`、显式保存用 `configure_provider`；维护 16 个生产名称加图层拆分共 17 项默认选择。供应商识别支持明确标签、旧 ID／主机和企业代理，不读业务数据库或密钥 |
| main 配置 API | 原配置新增可选 `supplier`；`/api/providers` 返回预设，保存时装配供应商配置，旧设置客户端缺字段时保留原值。读取旧配置只识别标签，原任务恢复不调用配置重写；不改 Schema、归档或来源权限 |
| 原 API 设置 | 新增“平台类型 → 贞贞平台”，地址／型号从后端读取。显式选择时带入原生协议，隐藏单模型错误协议覆盖入口；保存由后端同样使用原生配置。原 ID、已有型号、Key 与部门来源不重建，Key 不完整回显；首次空模型列表带入预设，后续可获取并选择型号 |
| 原样式与语言 | 使用原表单颜色／尺寸、`StudioI18n` 和公共 `studio-select`；补齐新增控件中英文及相关缓存键。首次截图发现窄白色原生 select，已按原输入框修整为满宽，浅／深主题复验 |

`supplier` 表示使用哪一供应商适配，不代替平台实例 ID 或部门来源。保存所选贞贞时协议为原生 OpenAI 兼容形式，具体图片的 JSON／multipart／同步／异步仍由已有准确型号规则负责；不将一个请求格式套给所有型号。`model_protocols` 冲突覆盖在显式保存该供应商时清空。后台三个 Key 仍使用原加密版本和事务冻结，网络执行没有新增并发／RPM 门槛。

### 供应商依据和真实验证范围

本轮通过 GitHub 只读核对，`T8mars/T8-penguin-canvas` main 仍为 `6181ef59a1cad449db7466185020711910624c75`。复用前轮固定源码中的工坊渠道、`models.ts` 和 `proxy.js` 参数依据；不执行该仓库程序，也不把平价小屋／其他域名模型混入工坊规则。17 名称中 10 个能在所缓存两文件直接找到字面名称，其他名称沿用先前生产别名／分层接口依据与本项目已维护合同；不声称客户端两个文件逐字列齐全部型号。

用隔离库原加密凭据只读 GET `https://ai.t8star.org/v1/models`，HTTP 200，目录含 919 个名称，17 项预设均出现；没有 POST、费用或来源启用。目录出现只证明当前 Key 可见此名称，不等于 919／17 个模型的全部生成组合和账号额度都已真实验收。

沿用此前五个常用模型及 8 次付费生成的有效证据，最终扣费增量约 1.75 元、最高期间读数约 2.23 元，均在原 10 元预算内。本轮新增付费生成 0。透明参数与存储链路：既有同步／异步两项原生 PNG 为 RGBA、Alpha 0–255，本轮原归档链再次保留该通道；先前一项原供应商 PNG 就是 RGB，与归档字节相同，保留为上游输出质量例外，不伪造 Alpha、不宣称每次透明效果必然成功。

真实凭据目前仅一枚，无法据此实测多个账号／Key／分组独立额度能否相加。三 Key 新任务分配、并行接线、原版本续查是本批开发验收；独立额度属于供应商账号／部署配置事实，不再列为等待其他供应商才能完成的代码任务。

### 定向与原页面验收

- **207 项 Python 检查分批通过**：147 项设置、准确请求、模型路由和能力目录；60 项凭据、实际 main 重启、结果归档、恢复及已有视频适配。第一批新夹具的目录参数／子进程输出编码、第二批子进程未接入外部 pytest 测试目录的问题已在测试装配中修正，失败项分别复验通过；没有为此修改应用运行时或加测试依赖。不是一次全量回归。三组既有 JS 合同（参数选择、部门凭据 UI、资产整理）通过。
- **API 设置原页面**：管理员从首页原入口新增贞贞，得到 17 项预设，保留原 ID，改为本机代理后保存／重开正确；已保存 Key 输入留空，完整 Key 不回显。原“获取模型”路径将受控图片、`MiniMax-H3` 视频与 `gpt-5.1` 对话正确分类；普通账号 `/api/providers` 被拒绝。新增文案中英文、满宽选择框及浅／深主题／共享下拉交互通过。
- **三 Key 与实际重启**：原管理后台为该新平台创建部门来源和三行模拟 Key，授权普通用户。经典画布三个任务在结果放行前均获得上游 ID，slot 0／1／2；随后反转当前 Key 顺序，重启隔离 Gateway／应用，三任务仍使用原版本对应 Key 的 GET 取回原任务，归档三项，生成 POST 增量 0。其他用户无来源／任务／媒体访问权。
- **其他原入口与透明参数**：智能画布和在线生图各一项归档；GPT Image2.5 的同步提交规则保持，无 async。另经原 Gateway 图片任务入口提交透明参数，传入 `background=transparent`／PNG，归档结果 RGBA、Alpha 0–255，重复 request ID 回读原任务。合计六项模拟产物均保留 Alpha，旧经典画布重开及跨账号拒绝通过，页面脚本错误 0。模拟色块不作为模型视觉质量证明。

页面准备曾因折叠侧栏的隐藏文本、夹具未填 prompt 和启动尚未就绪而失败；改为原按钮／真实输入并确认 GET 200 后复验。共享菜单的 native option 与按钮 role 重名已收窄测试定位。这些记录属于测试装配，产品实际发现的新增 select 样式不一致另行修复并截图复验。

### 收口、审核与后续

本地开发验收已收口，其他供应商待定不阻塞。原 API／模型参数、素材、任务身份与恢复、权限和归档边界继续原模块；没有新增限流、第三方依赖、数据库迁移或自动换 Key 重投。源码提交、正式发行和生产部署仍待原本地审核后的对应授权，未执行 commit／新分支／push／PR 或生产操作。

资料目录：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/provider-zhenzhen-sup03-z-20261124/`，包含本轮前源码、JUnit 及失败项复验、只读供应商目录摘要、固定源码比对、原设置／三 Key／重启／透明归档记录及双语言主题截图。审核入口 `http://127.0.0.1:18000/`，管理员在 API 设置选择“SUP-ZZ 贞贞平台审核（本机模拟）”；普通用户可从画布列表进入“SUP-ZZ 审核”。真实来源保持停用，新建贞贞选择仅预填官方地址，不自动填入真实 Key。

下一开发主线恢复原图层编辑节点需求，再按依赖推进 Agent 可恢复运行、营销功能与服务器／客户端适配。新增贞贞型号按同一模块增量维护，其他供应商接入保持待定；完整顺序只在唯一路线图维护。

<a id="sup-03-3-responses"></a>

## 2026-11-24 SUP-03.3.R Responses 图片原任务恢复与协议抽离

本轮属于已批准 SUP-03，开始前保存本轮源码／文档副本与清单。只读核对远端 main 与本地 HEAD 同为 `d8210980d5c773ff91798cac20e8cfb5c14ee92b`；未提交的 Agent／图层／资产／供应商候选保留。当前生产依据为负责人此前提供的 16 个贞贞模型及前轮真实样本，未读取生产实时配置；没有证据说明生产正在使用 APIMart、Responses 或图像视频代理。APIMart 和图像视频代理未选编码分支保持原实现，不因目录存在扩大重构。

### 缺口、修复与职责

原 Responses 后台 POST 取得原生 `id` 后直接在内存中 GET 轮询，受理记录未在首次查询前保存；进程退出后无法凭已知 ID 可靠续查。迁出该路径时一并修复，符合 SUP-03.C 的原任务恢复边界，不是新增供应商产品。

| 模块 | 本轮职责与兼容影响 |
| --- | --- |
| `providers/responses_images.py` | 迁出既有请求体、RS 画幅提示、后台／SSE／直接返回、响应包装和解析辅助。只依赖标准库、HTTPX；原明确拒绝后的形式切换和 SSE 分片兼容保留，不新增 5xx／未知受理后重投 |
| main | 保留旧包装与供应商／能力／素材装配；后台传入可选受理回调，调用原回执后再查询。查询按 Responses 后台状态区分处理中、完成、失败与待核对 |
| `canvas_image_recovery.py` | 原 `ImageReceiptSink` 保存 ID 和原查询地址，恢复时向原查询函数传入可选地址；原 provider scope、当前用户权限与原凭据版本规则保留 |
| `canvas_task_journal.py` | 对新增私有 `query_endpoint` 沿用原 ID 的不可变合并规则，仍存原 JSON 回执；无 Schema 迁移，无前端敏感投影 |

无新字段的旧回执及旧回调不接收新增参数，仍按原规则续查。当前生成 endpoint 改变不覆盖已保存的原 GET 地址。后台处理中回包即使含预览，也不作为成品归档；完成时复用原全部产物保存。通用 Responses 仍从原任务中心手动续查，没有扩大自动查询名单。原 SSE 分片兼容未在此改变，不把本轮后台预览规则外推为所有流式结果政策。

### 实际验证及限制

1. **前后请求对照 10 组一致**：实际旧 main 函数与新独立模块覆盖同步、后台、SSE、直接返回、503、响应丢失、流中断、未知 HTML、后台失败和既有分片返回。端点／字段／请求次数及输出语义可比较；不含真实网络调用。原 ID 特殊字符编码和先持久化再 GET 属新增修复，由独立用例覆盖。
2. **203 项定向检查分批通过**：138 项参数／独立协议／受理回调／恢复测试；另一组 65 项中先有 64 项通过，新硬退出用例因夹具缺 `static`／`workflows` 目录失败，补齐夹具后该项复验通过。不是一次 203 项全绿命令或全量回归。该新用例在实际 main 写入原 ID／地址／request ID 后 `os._exit(37)`，重启且改变当前 endpoint，仍 GET 原地址；先取得处理中预览不归档，再完成并归档两张 20×16 RGBA，重复核对不重新 POST／GET。
3. **原页面 9 项模拟任务**：Gateway 首页进入经典画布、智能画布、在线生图，三种返回形式各覆盖三处入口。后台一 POST；SSE／直接返回按既有明确拒绝分别为二／三 POST，没有额外业务重投。每项归档一个结果，重复平台 request ID 只回读；两类旧画布保存重开、他人画布／任务／媒体访问拒绝通过，页面脚本错误 0。使用自制色块与纯文本提示，不对外发送素材；参考图字段／顺序由离线合同覆盖，不声称真实图生图效果。
4. **实际隔离进程重启**：原在线任务得到后台 ID 后保持处理中，仅重启本机 Gateway／应用，并将当前生成 endpoint 从 `/custom/responses` 改为 `/changed/responses`。原任务中心“继续查询原任务”仍查询 `/custom/responses/{原ID}`；首次处理中预览未归档，再释放模拟任务后两张成品均归档，普通用户隔离通过，新增生成 POST 0。该记录为既有手动续查，不冒充自动恢复或生产中断演练。

应用及测试使用固定 CPython 3.14.6；原页面复用已有 Python 3.11／Edge 浏览器夹具，不新增应用依赖。最后一次硬退出用例复验结果为 1 passed，记录在 `responses-recovery-final.xml`。实际主机与预览映射分别保存，不将模拟供应商或本机 loopback 归档推断为真实渠道容量。

资料目录：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/provider-compatibility-sup03-3-20261124/`。包括本轮前源码、10 组请求对照、JUnit、原页面任务记录、强制退出和重启后原路径／全产物验证截图。审核入口为 `http://127.0.0.1:18000/`；画布列表选择“SUP-03.3 审核”开头的经典／智能入口，原在线生图可选“Responses 协议模拟（本机）”，色块用于接线验收。本轮付费生成 0，真实测试渠道保持停用，未操作正式生产；没有 commit／分支／push／PR、正式发行或部署。

当前范围本地完成；下一步按唯一路线图 SUP-03.A–D 联合审核已选图片路径和交付清单，复用现有证据。真实透明效果、多个 Key 的独立容量、其他供应商实际路径、图层／Agent 与服务器适配分别保留自身验收范围。

<a id="sup-03-2"></a>

## 2026-11-23 SUP-03.2 通用图片请求编码与素材作用域

本轮沿用已批准的 SUP-03 图片执行抽离，工作编号 SUP-03.2。只读 GitHub 核对 main 与本地 HEAD 同为 `d8210980d5c773ff91798cac20e8cfb5c14ee92b`，保留工作树原有 Agent／图层／供应商候选；正式 11.3 的发行与现场记录沿用原证据，没有本轮发布或生产操作。开发运行时 CPython 3.14.6／固定包检查通过。开始前将原文件副本与差异清单存入外部测试资料，不创建第二份路线图。

### 实现边界与业务收益

| 模块 | 本轮职责及兼容边界 |
| --- | --- |
| `providers/openai_images.py` | 标准 Generations JSON、Edits multipart／无文件 form、Agnes `extra_body` JSON；既有明确拒绝策略。只接端点、鉴权头、参数和素材作用域，无 main／数据库／权限／凭据依赖 |
| `image_reference_preparation.py` | 复用准备副本；旧调用使用授权路径解析回调装配原 image／mask 文件，作用域在编辑 POST 后即释放，异常同样关闭；不跨入供应商协议判断 |
| `main.generate_ai_image` | 保留原签名和 API，选择供应商／模式、验证能力、装配身份／素材和 `image_execution` 结果回调；本轮从 234 行减为 155 行 |
| 原任务／归档服务 | 保留冻结身份、持久回执、部分结果、原任务查询和媒体归属，不重建任务表、队列或归档器 |

这使同协议图片接入可直接复用编码与错误边界，后续模型参数变动不必反复改大型 HTTP 入口。原权限和资源服务继续负责授权，协议模块可独立验证且不依赖 Windows 生命周期，便于后续服务器接线；本批不是服务器／容器交付。未改变 API 正常并行或部门多 Key 分配，没有数据库迁移或新应用依赖。

兼容策略原样保留：只有现有 400／404／405／415／422 加明确 unsupported Images 文本，才允许原协议支持的端点切换；GPT2、比例式编辑或已启用异步端点仍按原规则停止切换。401、429、5xx、解析失败、断线及受理未知不增加生成 POST。该规则是迁移已有行为，不是新增供应商探测或自动重试。

### 验证与未覆盖范围

1. **离线请求前后对照**：外部脚本分别执行本轮前后真实 main 函数的 13 组场景，规范化 multipart boundary 后，端点、字段、文件字节／顺序、错误类别和请求次数一致；每侧 14 个 MockTransport POST。覆盖普通／GPT2 文生图、比例式、Agnes JSON、参考图、mask、明确拒绝、5xx 和响应丢失。对照脚本初次直接比较 Python tuple 与 JSON list，造成假差异，改为统一记录格式后一致，未因此修改产品语义。
2. **定向测试**：175 项通过，构成为 97 参数、18 独立 OpenAI 编码／提交策略、10 素材、6 共同执行、44 实际 main 恢复／结果／止损。新用例覆盖文件在编辑 POST 后关闭、惰性转换只发生在明确拒绝后、Alpha／mask 顺序及模块无业务依赖；不是全量回归。
3. **原页面模拟**：使用已有 Edge／Playwright 夹具，通过 Gateway 根首页进入经典、智能和在线生图。标准与 Agnes 风格两协议各三项，6 项均归档；每项一个模拟提交，重复 request ID 仅回读。两类画布保存重开保持参数，普通用户读取他人任务／媒体／画布被拒绝，JSON 参考图 Alpha 保留，页面脚本错误 0。CLI 已核对登录入口；Browser 插件不可用，复用现有 Python 3.11 浏览器夹具，不改变应用的 3.14 运行时。
4. **受理后重启**：一项通用协议任务得到原供应商 ID 后，重启仅本机隔离 Gateway／应用；原 ID 保持，从原在线任务中心“继续查询原任务”归档一项，供应商生成 POST 增量 0。通用供应商既有策略为手动续查，首轮脚本误等自动恢复，随后改为实际页面入口；未放宽自动续查范围。原6项本轮结果及此前6项真实结果仍可读取。

隔离预览的组合同步／重启命令曾被自动策略拒绝，未执行；核验准确进程身份后分步同步和重启成功。首次恢复脚本在端口就绪前登录失败，确认登录 GET 200 后复验。上述测试准备问题与产品通过证据分开。正式生产地址、真实供应商 Key 和配置未操作；本轮真实付费调用 0，前轮临时真实渠道仍停用。

资料目录：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/provider-compatibility-sup03-2-20261123/`，包含前后源码、请求对照、JUnit、六条原页面记录、重启回读与截图。审核仍使用 `http://127.0.0.1:18000/`，新增 JSON 模拟来源仅指向 `127.0.0.1:13002`；画布列表有“SUP-03.2 审核”开头的标准／JSON 协议、经典／智能四个入口。16 项累计预览运行文件与当前源码逐字节一致，现有文档检查 154 份无错误、文档合同 17 项通过，Git diff 检查无空白错误。SUP-03.2 本地完成；APIMart、Responses 图像工具及图像视频代理编码仍在 main，后续 SUP-03.3 先按实际使用核对范围。合并、正式包和生产部署待负责人按既定先审核要求分别批准。

<a id="asset-1123-and-supplier-followup"></a>

## 2026-11-23 ASSET-1123 与已批准供应商后续实施

本轮范围按[唯一路线图](../roadmap/DEVELOPMENT-ROADMAP-2026-2027.md#provider-compatibility-batches)登记为 ASSET-1123、SUP-02.E 和 SUP-03.1，并补 SUP-01.D 的常用模型真实参数样本。负责人明确批准同渠道多个 Key 的简单录入／首跳分配、图片执行抽离，以及总费用 10 元以内真实测试；不新增 API 限流。以下同日“待沟通”内容保留此前时点，本段更新后续授权和实施状态。

### ASSET-1123 已实现的修复与验证

根因是 shelf 收集素材时直接调用 `root.crypto.randomUUID()`；HTTP loopback 可被浏览器视为可信，普通 LAN HTTP 未提供此 secure-context API。改用原 `CanvasTaskQuery.requestId()` 的 `getRandomValues` 实现，不在全局伪造 crypto。原卡片新增删除／再点击确认，调用现有本人条目 DELETE，使用 `keep_file=true` 保留文件，以免删除库内记录时损坏画布已复用的库文件。当前仅清理库内记录，不代表磁盘回收。

原 `canvas-asset-shelf` JS 合同和 7 项 Python 资产／权限测试通过。使用现有 Edge／Python 3.11 Playwright（Browser 插件不可用），从根首页进入经典／智能画布，在 loopback 和 `asset-lan.test` 两种 origin 共四条流程执行拖入、插回画布、两次点击删除、整页刷新和另一普通账号拒绝。`.test` 通过 Chromium host-resolver 只解析到本机 127.0.0.1，没有代理到生产；浏览器实测 `isSecureContext=false`、`typeof crypto.randomUUID='undefined'`、`getRandomValues='function'`。四条流程通过，页面脚本错误 0；原图与已插入库副本可读。测试准备／重复标题、根页刷新回列表和错误转发 header 的脚本问题已修正，失败演练不是产品通过证据。

### SUP-02.E 与 SUP-03.1 本地范围

`credential_pool.py` 在原加密版本内保存多个 Key；原渠道管理表单按行录入，列表只显示数量并复用中文／英文后台词汇。原部门来源、授权、版本、任务归属和 DPAPI 沿用。每个新平台任务在短事务内读取同版本最后一条不可变快照并冻结下一 slot，同任务多图子调用沿用该 slot；没有每次统计全段历史、网络并发门槛、RPM 或第二套队列。旧单 Key、重复 request ID、并行绑定、重开服务、换 Key 后原任务查询和跨部门拒绝的凭据／权限定向测试共 33 项通过。

原后台创建三个模拟 Key 并授权普通账号，从经典画布一次发起三个任务，完成前全部获得上游 ID，slot 为 0／1／2。更换整个 Key 集合后重启隔离 Gateway／上游，三个原 ID、原 revision 保持，续查并归档三项，新增生成 POST 为零。随后智能画布和在线生图各成功归档一项，新任务绑定新 revision；跨账号任务／媒体访问拒绝。最终源码同步后再用两处入口做冒烟，轮换延续正确、脚本错误 0。模拟证明本地分配与恢复接线，不证明供应商为多个 Key 提供独立额度；没有真实多 Key 容量测试。

`providers/image_execution.py` 只负责共同结果确认、异步持久受理及原任务轮询；供应商执行入口在 `zhenzhen.py`，通用模块没有贞贞依赖。main 的旧函数签名保留，其他请求编码分支仍在 main；模型能力、素材授权、任务数据库和结果归档不进入该模块。最终参数、独立执行、实际 main 恢复／止损／产物及凭据用例合计 172 项通过；后续调整轮换查询后，33 项凭据／权限单独复验通过。迁移时原 AST 合同用例需补入新执行模块依赖，初次测试的 38 个 NameError 属测试装配未更新；补接后通过。对特殊自定义同步／异步端点，按实际响应 request URL 判断异步契约，保留此前行为。

<a id="sup-01-e"></a>

### SUP-01.E 供应商客户端源码交叉核对

负责人提供 `T8mars/T8-penguin-canvas` 作为减少付费试错的依据，固定核对提交 `6181ef59a1cad449db7466185020711910624c75`，不执行其仓库脚本、不增加项目依赖。源码存于本批测试资料的 `supplier-reference/`，后续更新通过准确提交比对，不把动态 main 页面当不变契约。

| 源码依据 | 核对结论及本项目处理 |
| --- | --- |
| [渠道定义](https://github.com/T8mars/T8-penguin-canvas/blob/6181ef59a1cad449db7466185020711910624c75/src/stores/apiKeys.ts#L6) | 工坊 `ai.t8star.org` 与平价小屋 `api.seedance.nz` 分开，不能混用相似型号的参数 |
| [GPT Image2.5 校验](https://github.com/T8mars/T8-penguin-canvas/blob/6181ef59a1cad449db7466185020711910624c75/backend/src/routes/proxy.js#L1534) | 最多 14 参考图，实际像素尺寸而非 auto；倍数 16、最长边 3840、长短边比不超过 3，总像素 655360–8294400。原像素组合规则已一致，本轮补 auto 和参考图上限 |
| [GPT Image2.5 提交](https://github.com/T8mars/T8-penguin-canvas/blob/6181ef59a1cad449db7466185020711910624c75/backend/src/routes/proxy.js#L3132) | 无参考图同步 JSON Generations，有参考图同步 multipart Edits，不附 async；修正本地 flare／sunburst 两款生产名称的新提交，保留原任务续查 |
| [模型目录](https://github.com/T8mars/T8-penguin-canvas/blob/6181ef59a1cad449db7466185020711910624c75/src/providers/models.ts) | 型号、页面可选项和请求字段可交叉核对；客户端保留的少量参考图等页面策略不直接登记为供应商硬上限。未确认的 GPT2.6 工坊契约、Seedream 自定义尺寸与容量保持待核实 |

新增 8 个请求用例覆盖两型号的非法 auto、0／14／15 参考图及已有持久回执场景，和原参数／独立执行测试合计 103 项通过。公共参数组件读取同一能力，JS 检查确认 auto 不可选择；GPT2.6 原异步路径不受此两型号新规则影响。没有为此新增付费请求，源码交叉核对不取代真实效果验收。

原页面复验发现智能画布 `sanitizeSmartApiSelection` 和 `normalizeApiSizeSettings` 会把显式 auto 改为 GPT 默认 4K，导致旧值被静默替换并出现另一种尺寸错误。两处改为仅在未保存分辨率时补默认值，显式旧值由共同能力规则提示修正；新节点原默认规则不变。实际函数的 Node 回归覆盖 auto 保留、人工选 1K 及缺值默认，智能画布 HTML 同步脚本缓存键。初次页面脚本的 JSONL 分行与模态框关闭步骤错误单独修正，不将其失败写成产品通过证据。

最终 Edge 原入口验收通过：经典／智能画布和在线生图对两款型号共六次选择，auto 不作为可用选项；两类旧画布保留 auto 并明确提示，点击生成没有创建平台任务或供应商 POST。人工修正后共完成三项本机模拟生成：经典／智能各一次同步 multipart Edits，在线一次同步 JSON Generations，无 async 查询参数；每项仅一个供应商提交，归档可读、重复 request ID 回读不新增提交，另一普通账号任务／媒体读取拒绝。两类画布修正保存后重开保持 1K，六项此前真实任务仍可读取。页面脚本错误 0；脚本已等待编辑器节点就绪后再操作视口工具，避免在 JS 初始化前点击。该源码修正新增付费调用 0。

本轮现存定向证据合计 187 个不同 Python 检查项（97 参数＋6 执行＋44 恢复／结果／止损＋33 凭据／权限＋7 资产），JS 原合同和文档检查另外登记；44 项在此次模型修正后复验。文档检查覆盖 154 份，文档合同 17 项通过。不是全量回归或生产现场验收。SUP-01.E 本地收口，下一实施编号 SUP-03.2 尚未在本批启动。

### 真实调用与交付分界

预算 10 元以内，测试 Key 仅在本机隔离预览中加密暂存，使用自行绘制的 QA 商品参考图；没有将生产用户素材、生产任务或生产配置迁入测试。以下五个常用型号经原在线入口各完成一项真实任务并归档，重用原 request ID 没有重新生成。

| 模型 | 请求字段／预设 | 实际产物 |
| --- | --- | --- |
| seedream-v5.5 | 1536×1536，1.5K，单参考图 | PNG，1536×1536 |
| gemini-nano-banana-2.1 | 16:9、2K，单参考图；使用命名参数 | PNG，2752×1536 |
| nano-banana-pro-2k | 固定 2K、3:4，单参考图 | PNG，1792×2400 |
| seedream-v5-pro | 1536×1024 维护预设，单参考图 | PNG，1536×1024 |
| gpt-image-2 | 1024×1024，单参考图 | PNG，1024×1024 |

另从原 Gateway 提交一次 Seedream 5.5 `background=transparent` 测试，产物归档成功，但供应商原图为 RGB PNG，Alpha 为全不透明；项目保存字节与原图完全一致。为区分参数／异步能力，另做一项同步和一项异步直连协议对照，两者请求字段一致、明确传 `background=transparent`／`output_format=png`，均获得 RGBA、Alpha 范围 0–255。共 8 次明确的新生成（6 个原 Gateway 任务＋2 个对照），没有 unknown 重投。不能据首次结果认定异步不支持透明，也不能将透明效果标成全部稳定通过；保留未达标样本和原任务 ID，后续按实际提示词／参考图组合补稳定性验收，不伪造 Alpha。

原页面 5 个模型的 6 项产物已归档，2 个协议对照仅保存在测试资料中。本轮真实样本未覆盖另外 11 个生产名称、全部参数组合、大参考图、多 Key 或多人并发。临时付费渠道与来源已在隔离预览停用，原加密版本仍可供已受理任务续查；没有停用供应商 Key。费用按原 Key 的 billing/usage 变化与平台公开兑换系数核对，最终数值见同目录 `budget-final.json`，不从模拟测试推算产能或费用。

验证资料位于 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/asset-1123-and-provider-followup-20261123/`。本轮未 commit、建分支、push、开 PR、合并、发行或操作生产；公开 11.3 不含这些本地修复。现场安装包和生产入口仍待后续分别审批与验收。

<a id="sup-02-no-throttle"></a>

## 2026-11-23 SUP-02 更正：撤销 API 限流，按部门容量扩展讨论

负责人否决将所有用户 API 节点按同供应商主机、提交 2／在途 2／每人 1 限制。该产品决策优先于此前路线图和本地试验，撤销相关调度器、配置面板和接口，不用无限大阈值、默认关闭或独立 Key 名义保留同类门槛。正常 API 多图和多人请求继续原并行执行；ComfyUI 原算力队列不属于本次否决范围。

### 当前实现与验证边界

撤回 `provider_image_queue.py`、`provider_image_queue_api.py`、专为其抽离的 `queue_gateway.py`、后台图片队列脚本及专用调度用例。dispatch、回执、Gateway、Comfy 队列接口和管理页面按本轮前的副本恢复，仅保留独立素材准备摘要的原 journal／任务详情接线。没有恢复整个工作树，原 Agent、图层、SUP-01 及用户其他改动保留。

`image_reference_preparation.py` 继续在原授权链路内准备引用副本；不进入并发准入，不改变调用来源。JSON／multipart 仍保留参数契约、原件和 Alpha。在线上传等待与失败提示、同文件重选和旧智能画布工具条定位保留。断线与不明受理继续按原 ID 续查，不自动换 Key／供应商再提交。此前排队报告与较低峰值不是当前方案的验收证据。

撤限后的 83 项定向测试通过（恢复、派发、素材、本人任务及原 Comfy 队列），6 项既有警告保留。实际 main 的受控屏障通过：两个平台请求各 8 张图，16 个生成 POST 全部到达后才释放任何回包，随后归档 16 个结果；原 request_id 回读没有新增 POST。另一个临时 URL 过期场景明确返回原供应商错误、不自动再提交。应用为 CPython 3.14.6 和固定应用依赖。

已有 Edge／Playwright 从根首页进入经典／智能画布，两个普通账号各提交 4／3 项，7 项均在任何结果完成前获得原供应商 ID，随后归档 7 项；另一账号读取任务／结果被拒绝。素材摘要及原件／Alpha 保留，页面脚本错误 0。原管理后台的 Comfy 设置可正常加载，`imageQueuePanel`、其脚本和 API 图片管理接口移除。测试使用本机回环假供应商，真实付费调用 0，不能据此认定真实账号可达相同或无限产能。文档检查 154 份、0 错误，文档契约 17 项通过，JS 检查与任务中心原用例通过。

该更正的 `browser-verification.json`、`preview-mapping.json` 和 `verification-summary.json` 保存在本小节末尾的资料目录，预览 15 个运行文件与当前源码按字节一致，4 个撤回的运行模块已从隔离副本移除。没有改动生产数据或密钥，旧试验策略文件保留为本地资料且不再被任何运行接线读取。

### 多密钥／多供应商的沟通方案（尚未实施分流）

| 步骤 | 复用与拟增内容 | 需要确认的事实 |
| --- | --- | --- |
| 核实上游容量 | 用现有错误、原 request／task ID 和供应商合同或账号设置分别核对，不从错误峰值倒推硬上限 | 限制按 Key、账号、分组或模型生效；异步在途与 POST/RPM 是否分别计数；高并发是否需账号扩容或 IP 白名单 |
| 部门接入 | 复用 `DepartmentGovernance` 的来源、部门授权、加密凭据版本及 `task_credentials` 绑定；登记部门可用的供应商／账号／Key | 哪些部门、优先模型、目标并行规模；哪些 Key 确认有独立额度；素材是否允许发往新增供应商 |
| 新任务分配 | 在首个生成提交前，从该部门已批准来源选定一个来源并冻结到原任务；后续才按选定的固定映射或负载分配实现 | 是否只用贞贞独立额度，还是同时接入其他供应商；价格、参数、质量及参考图约束分别验收 |
| 联合验收 | 检查各来源实际流量、成功率和耗时、部门越权拒绝、Key 轮换及原任务续查 | 给定样本、渠道、并行目标和费用预算，按测得结果决定扩容；不宣称多建 Key 必然提升容量 |

当前 `accept_context` 选择一个授权来源，不按负载轮换；`prepare_task_binding` 对来源绑定执行仍限定已验证贞贞 HTTP 协议。已有基础不等于多来源分流已经交付，新供应商需要其模型能力与协议适配。一个已发送或是否受理不明的请求仍绑定原来源，不能为了扩容把它自动重投另一个 Key；这与正常新任务的大量并行分别处理。

本轮仅做本地撤限和兼容修复；没有生产操作、付费调用或 GitHub 写入。待沟通的是部门／供应商容量配置与分配规则，原因是影响账号采购、素材外发、模型效果和费用。实现、提交、正式包、生产部署继续分别记录。源码及验证资料保存在 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/provider-compatibility-sup02-20261123-no-throttle/`，上一试验副本留在原资料目录。

<a id="sup-02"></a>

## 2026-11-23 SUP-02 低并发方案的历史演练（已撤回）

> 负责人随后明确否决 API 限流。以下队列、默认低限额、名额释放及排队演练仅保留为历史记录，代码和面板已撤除，不能描述为当前功能或产能验收。当前实现以本文件上方“撤销 API 限流”小节为准。

本轮按负责人继续落地指令实施 SUP-02，并收口 SUP-01 的工具条定位余项。没有提交 GitHub、建分支／PR、生成正式包或修改生产设备。原图层和 Agent 的其他候选保留，没有扩大为全供应商重写、Agent SDK 或分布式 Worker。

### 基线与职责

工作区仍为 `C:/Users/22259/.codex/worktrees/f2ad/26-5-27-无限画布`；本地 HEAD 及本轮只读核对的远端 main 为 `d8210980d5c773ff91798cac20e8cfb5c14ee92b`。正式 11.3 沿用原发行记录中的 `a5613dabb6307ceeae4d3bdfc67979b78363ccd7`，本轮未重装或重发。当前内容必须按工作树差异判断，不能只凭 HEAD／VERSION；原有 Agent、图层、SUP-01 及文档增量保留。

| 模块 | 本批实际改动与边界 |
| --- | --- |
| `provider_image_queue.py` | 单 Upstream 的图片提交／在途名额、用户轮转、模型上限及可选 RPM；只调度未发送成员，事实仍在原任务回执 |
| `canvas_task_journal.py`／dispatch／装配／图片回执 | 原 JSON 增补排队阶段、提交时间、准备摘要和本地释放；内存投影从原记录重建，复用领取、权限、配置绑定和原任务恢复 |
| `image_reference_preparation.py` | 在既有授权读取后准备提交副本，统一 JSON／multipart 的格式、体积和 Alpha，不改原资产或归属 |
| `provider_image_queue_api.py`／`queue_gateway.py` | 原后台限额、本人等待取消和管理员本地释放，复用 Gateway 身份及审计；共用原 Comfy 队列代理传输，不把调度移到 Gateway |
| `generation_tasks.py`／任务中心／后台脚本 | 原任务详情显示等待、准备、在途及素材摘要；原“系统管理 → 算力与队列”管理图片策略，无新增业务页面 |
| main 与原页面 | 只装配准备、实际 POST 钩子和原图片链路；在线页等待上传完成，失败不创建任务，移除后可重选相同文件。智能画布 composer 定位在原模块调整 |

无 SQLite Schema、新应用依赖或外部队列。策略复用原原子 JSON 写入，位置为 `STATE_ROOT/image-queue/policy.json`。当前缓存仅在一个平台 API 请求中复用准备副本；两个画布及在线页的多输出实际创建多个 `n=1` 平台任务，每个任务的供应商提交分别计数、各自准备素材。后端一个 `n>1` 请求的子成员同样逐张排队。

### 四项边界与兼容影响

1. **同步与异步。** 同步结果仍经原归档后成功；异步取得 ID 后先持久受理，再查原 ID。生成完成释放在途额度，本地归档失败仍走原恢复，不再次生成。完整结果类型与协议迁出留给 SUP-03。
2. **提交与在途。** 默认同组提交连接 2、在途图片 2、每人同组 1、RPM 0（未设置）。同一 origin 的来源保守共组，Key 轮换不清空原在途事实；管理员仅对已确认账户关系配置分组。不同域名背后的同一账户不会被自动识别，这些数值是工程策略，供应商硬上限仍未知。准备预留、实际 POST 和已发送在途分开显示，原任务 GET 不计新的生成。
3. **素材。** 提交副本最长边 1536px、单件 8MiB、编码引用合计和实际请求体各 32MiB 是项目策略；不是截图中其他站点上传限额或已确认贞贞限额。合法小 PNG／JPEG／WebP 保留原字节，大图生成副本，透明图保留 Alpha，不截断数量或顺序。公开 URL 的 JSON 模式保留；multipart 远程图先通过原素材导入，过期链接上游明确拒绝时保留错误，不自动续期或重提。
4. **历史恢复。** 新建任务和升级前未领取的旧排队任务都进入同组额度。旧排队只在原 `dispatch_version=1`、无领取标记、无上游 ID 的条件下追加队列字段；原 ID、owner、输入及配置绑定不变。已发送的 accepted／unknown 从原回执计数；新批次中断前未发送的成员标 `not_submitted`，受理成员继续原任务查询。管理员释放只记录本地处理，不证明供应商已取消或退款。

### 实际验证与证据

所有供应商响应均为本机受控模拟，实际模型付费调用 **0**，没有对生产任务做查询或处置。应用为正式策略的 CPython 3.14.6 及锁定应用依赖；浏览器为已有 Edge／Playwright，当前没有 Browser 插件，未新增浏览器依赖。

| 验收项 | 已取得的结果及范围 |
| --- | --- |
| SUP-02.A 原画布并发 | 两个普通账号分别真实登录 Gateway，从首页进入 classic／smart，各提交 4／3 个平台任务；同时在途峰值 2，实际提交连接峰值 1（不冒充已压满提交上限）。Bob 的 2 个等待项从原日志任务页取消，剩余 Alice 4＋Bob 1 共 5 项归档；其他账号读取任务、素材和结果被拒绝 |
| SUP-02.B 故障与恢复 | `canvas_img_6732ecdd86894ae5afd33628d3045eab` 在受理后终止并重启隔离 Upstream，保持 `sup02-c7cffa5e5c494b70916b408536c9ba7d`，恢复及原 request_id 回读均新增 POST 0、归档 1 项。响应丢失与 429 的各 3 成员批次只 POST 1 次，另外 2 个 `not_submitted`；管理员释放仅保留未知／原错误，下一合法任务可执行 |
| SUP-02.C 素材及在线上传 | 3 张 1700×1900 RGBA 原件共 38,815,109 字节，准备为 18,097,427 字节、编码 24,129,974 字节，各 1167×1305 且保留 Alpha，原字节完全相同。在线页从实际文件选择器上传 JPEG 后带图归档；人为保持上传未就绪及注入上传 413 时生成 POST 均为 0，移除后重选同文件成功。坏图、总量、重复引用顺序、PNG／LA／调色板 Alpha 以定向测试验证 |
| SUP-02.D 旧任务与权限 | 只在隔离预览停机后为 `canvas_img_39c953894d7e43a59fa10e61ac217c93` 移除新字段，模拟旧版未领取回执，原派发输入、owner 和 ID 保留。新源码启动后先排队，等待原受理任务 `canvas_img_7a8a3143de9948bea9f306329799c4e7` 完成后仅 POST 1 次，两项均归档，已受理任务重放 0 次。已有恢复回归覆盖旧部分结果、本地归档重试及原查询绑定；Key 轮换分组与临时 URL 过期分别为受控配置测试／模拟 HTTP 400，不是实际供应商轮换与 TTL 验收 |
| 原后台 | 从首页“管理后台 → 系统管理 → 算力与队列”打开图片面板，将提交限额从 2 改 1 后保存回读，再恢复 2；普通账号配置／释放 API 均 403，跨账号取消 404，管理员处理复用原操作日志 |
| SUP-01 定位余项 | 旧智能工作流 `cab9abe234974616b1d71415813cc806` 先适配全部节点，再平移到拥挤位置；1600×1000／1024×768 下鼠标均打开尺寸提示。composer 底边距 dock 约 12px，原 3:8 不变，生成 POST 0 |

素材库／画布选图仍复用已有授权引用及原选择器，未单独重跑全部素材库界面。受控主验证 203 项通过（参数、队列、素材、Comfy 共用代理、任务、恢复与结果）；后续旧排队／非本批供应商修整的队列＋dispatch 34 项通过，临时 URL 过期 1 项通过。两组用例存在重叠，不相加为独立总数。页面联调的脚本错误与控制台 error 均为 0，保留既有 Tailwind 开发警告。旧工作流最初目标在可视区外，补验使用原“适配全部节点”后操作，没有用强制点击或键盘替代鼠标通过。

本轮验收发现并修复三类实际问题：并发懒启动重复 worker；未知成员占额度导致同批未发送成员一直等待；在线预览早于上传完成、移除后同文件无法重选。小图复用原有效编码，保留原编辑路径的 PNG／JPEG 兼容。旧 queued 的接纳限制在原领取栅栏，没有通过重写历史 accepted 或自动重提解决占位。

本地资料位于 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/provider-compatibility-sup02-20261123/`：`baseline.json`、`before/`、`after/`／本轮差异、`affected-tests.txt`、`browser-verification.json`、`online-upload-verification.json`、`restart-verification.json`、`failure-verification.json`、`legacy-queue-verification.json`、`layout-verification.json` 及最终 `validation-summary.json`。浏览器主脚本的旧目标补验单独保留在 layout 记录，不将早期脚本中止写成整脚本一次通过。`supplier-events.jsonl` 只记本机请求／查询及素材尺寸摘要，无 Key 或图像正文；预览源码按 `runtime-files.json` 比对一致，完整新包身份尚不存在。

### 收口与后续

SUP-02 的本地实现与上述模拟范围可供负责人审核。真实渠道小样需要另定模型／模式、素材外发和费用预算；供应商账号硬上限、真实大请求阈值、跨域账户关系及生产负载仍待核实。本轮没有继承此前图层融合的 5 元预算。未来服务器／容器先沿用单一协调进程，逐项验证数据卷、凭据、媒体与备份恢复，多副本／Worker 另验领取及在途协调。

下一顺序仍只见[唯一路线图 4.2.1](../roadmap/DEVELOPMENT-ROADMAP-2026-2027.md#provider-compatibility-batches)：完成负责人页面审核及已选真实链路后执行 SUP-03 图片执行抽离，再按实际路径登记 SUP-04 子编号。原图层／Agent 的专项工作保留原范围，源码提交、正式包与生产部署分别取得对应授权并记录；本地测试通过没有改变生产 11.3 的运行内容。

<a id="sup-01"></a>

## 2026-11-21 SUP-01 生产模型参数一致性（本地候选）

负责人要求继续按原路线落地，本轮只实施 SUP-01 的模型能力、页面选项及新提交校验。共享调用来源排队／素材准备仍为 SUP-02，图片执行链抽离为 SUP-03；图层、Agent 及其他原有未提交增量保留。正式 11.3 没有因此更新，未操作生产主机或供应商 Key。

### 来源、范围与模块

- 工作区为 `C:/Users/22259/.codex/worktrees/f2ad/26-5-27-无限画布`。本轮只读核对 GitHub main 与本地 detached HEAD 均为 `d8210980d5c773ff91798cac20e8cfb5c14ee92b`；开始时已有 54 条未提交文件状态。不能用该 HEAD 表示全部候选源码。
- 仓库外资料位于 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/provider-compatibility-sup01-20261120/`：`baseline.json`、`before/`、`after/`、逐文件 `diff/`、`source-scope.json`、供应商公开文档快照及页面／测试记录。比较以本轮前后副本为准，避免把原图层增量归入 SUP-01。
- 9 份运行文件已与原隔离预览的 `creation-workbench-20261119/app` 逐项内容比对一致：main、贞贞协议、能力模块、公共参数、两类画布脚本及三份 HTML。预览用发行锁定的 CPython 3.14.6；pytest 只安装在外部隔离工具目录，没有改发行依赖。
- `providers/zhenzhen.py` 维护准确名称、参数组合与新增 GPT 编辑编码；`provider_image_profiles.py` 集中后端尺寸验证；`model-picker.js` 集中页面选项及中英文旧值提示。main 只增加校验和能力投影接线（本轮相对快照增加 8 行、移除 3 行），页面沿用原控件和布局。未加入新服务、业务表或队列框架，未提前实施供应商注册层和完整执行器重写。
- 生产名称以负责人提供的 16 个配置为基线，核对供应商公开目录 `/api/models/price`，未读取生产实时配置。本轮维护 ai.t8star.org 工坊规则，没有将这些限制直接套用到平价小屋或其他供应商。

### 本轮维护的模型参数

以下是本地维护契约，文档／请求构造／页面模拟通过与真实渠道通过分别判断。准确名称不改写成相近型号，也不以额外付费提交探测其他端点。

| 准确模型名称 | 本轮规则及兼容影响 |
| --- | --- |
| `gemini-nano-banana-2.1` | 原比例枚举与 1K／2K／4K；原图按实际比例验证 |
| `gemini-nano-banana-2.1-2k` | 补准确名称；同系列比例，固定 2K |
| `gemini-nano-banana-2.1-4k` | 补准确名称；同系列比例，固定 4K |
| `gpt-image-2` | 统一自动／自定义像素与组合校验，保留既有请求路径 |
| `gpt-image-2-all` | 同上，保留既有专用 edits 与受理后原任务查询 |
| `gpt-image-2.5-flare` | 补准确名称及像素规则；参考图走 edits multipart |
| `gpt-image-2.5-sunburst` | 同上，保留准确模型名 |
| `gpt-image-2.6-flare` | 补准确名称及像素规则；参考图走 edits multipart |
| `gpt-image-2.6-sunburst` | 同上，保留准确模型名 |
| `nano-banana-2-2k` | 补准确名称；采用该家族公开比例枚举，固定 2K |
| `nano-banana-2-4k` | 补准确名称；同家族比例，固定 4K |
| `nano-banana-pro` | 原比例枚举与 1K／2K／4K，不再从像素猜测非法自定义比例 |
| `nano-banana-pro-2k` | 原比例枚举，固定 2K，页面档位只读 |
| `nano-banana-pro-4k` | 原比例枚举，固定 4K，页面档位只读 |
| `seedream-v5-pro` | 暂只开放公开客户端的 1024×1024、1536×1024、1024×1536、2048×2048、4096×4096；完整自定义规则待确认 |
| `seedream-v5.5` | 保留本地图层候选的背景／PNG 能力，补 1K／1.5K／2K 和像素尺寸语义；不将 4K 作为可选档位 |

GPT 规则来自供应商公开 API：最长边 3840、宽高为 16 的倍数、长短边最多 3:1、像素总数 655360–8294400；因此 4096×4096 被拦截，合法宽屏组合仍可用。Banana 原图实际为 3:8 或 6:17 时给出不兼容原因，不换成最近比例；旧预设按 16px 取整的兼容保留。固定分辨率由模型决定，不发送可误导的其他 `image_size`。

资料依据：[Banana Pro](https://gpt-best.apifox.cn/api-420361512.md)、[Banana 3.1](https://gpt-best.apifox.cn/api-420646217.md)、[GPT 2](https://gpt-best.apifox.cn/api-447261009.md)、[GPT 2.5 flare](https://gpt-best.apifox.cn/api-515692647.md)、[GPT 2.5 sunburst](https://gpt-best.apifox.cn/api-515693868.md)、[GPT 2.6 文生图](https://gpt-best.apifox.cn/api-534896365.md)／[编辑](https://gpt-best.apifox.cn/api-534982355.md)、[Seedream v5-pro](https://gpt-best.apifox.cn/api-485030908.md)、[供应商公开客户端](https://github.com/T8mars/Comfyui-zhenzhen/blob/main/Comfly.py)及[公开模型目录](https://ai.t8star.org/cn/models)。供应商 API 与客户端的 Seedream 尺寸说明不完整／不一致，当前五个预设是项目明确维护范围，不能声称其他尺寸一定被供应商拒绝；包括 4K 预设在内仍待真实验证。Seedream 5.5 完整像素上限和上传体积没有可靠新证据，本轮不编造阈值。分层模型保留单原图契约，未因目录通用说明而扩成十张图。

### 原页面与定向验证

原页面入口 `http://127.0.0.1:18000/`，两个普通账号通过真实 Gateway 登录。供应商指向本机回环 13002，只保存模拟回执和自有样例图；没有读取真实生成密钥。主审核画布为 classic `9e42ebc2fb9340a0bae7c8d33c79e04f`、smart `b77e24052dba46bbbecac3a0121757d2`，内置浏览器保留 smart 页面。审核标题均为“SUP-01 参数兼容审核 · 类型”。

| 验收项 | 类型与实际结果 | 证据／边界 |
| --- | --- | --- |
| SUP-01.A 原参数入口 | 经典画布、智能画布、在线生图各切换 16 个模型，共 48 次；固定档位、质量、GPT 4K 方形禁选／宽屏可选、Seedream 1.5K、旧值提示通过 | `browser-verification.json`；1600×1000 与 1024×768 截图；普通账号实际页面，没有改版复制界面 |
| SUP-01.B 构造和提交前阻断 | `test_model_request_contract.py` 89 项通过，含 16 名称公开能力、请求编码、非法参数零 HTTP 及共享 Node 选项用例 | `final-request-contract.txt`；纯构造与本地 HTTP 夹具，不表示供应商账号已授权全部型号 |
| SUP-01.C 旧值及权限 | 旧 3:8 参数打开时保留；经典修正保存重开保持型号／画幅／档位；两类画布从原工作流文件入口导入、复制、保存重开均保留旧值／参考图／原结果；两个普通账号验证隔离 | `legacy-workflow-verification.json`：经典 4→8 节点、智能 3→6 节点，额外生成为零；三处跨账号任务／画布 404，媒体 403／404 |
| SUP-01.D 原受理与归档 | 三次模拟生成各新增一次供应商 POST、各归档一项。按相同 request ID 重用并带入当前非法尺寸，仍返回原回执且未新增提交 | classic `canvas_img_cea3352c6bb2429b85dc304799ed991e`；smart `canvas_img_4f303c0ca66244618b16cdff0e969f35`；online `canvas_img_ee183485e3c843aa940d0a714b77da3b` |
| 恢复及受影响增量 | `test_canvas_image_recovery_main.py`、`test_zhenzhen_image_outputs.py`、`test_creation_settings.py` 共 44 项通过 | 包含同步／异步、部分结果、强退后原 ID 查询及归档；旧恢复夹具仅把本来已非法的 GPT 4096 方图请求改为合法 3840×2160，没有移除恢复断言 |
| 前端及环境检查 | 三份 JS 语法、在线 HTML 内联脚本、发行锁定运行时检查通过；页面错误及失败接口均为零 | 已安装 Edge + 现有 Playwright，Browser 插件未提供；保留既有 Tailwind 开发提示，未安装浏览器依赖 |
| 文档及差异检查 | 现有文档检查通过：154 份资料、11 个事实源、21 份冻结资料、0 错误；文档契约 17 项通过；`git diff --check` 通过 | 原文档登记表与导航／Wiki 已同步，没有新建路线图；检查只覆盖文档与差异格式 |
| 真实调用／现场 | 本轮真实付费调用 0，生产操作 0 | 没有使用旧图层融合的 5 元授权；供应商质量、账号容量、所有模型／参数组合及正式安装包现场均待验收 |

预览旧数据库缺少版本元数据曾使来源提示返回 `DEPARTMENT_SCHEMA_UPGRADE_REQUIRED`。只对隔离预览使用现有 `apply_legacy_versioned_migrations` 和正式迁移注册表对齐 Schema 4，保留原账号和成套备份；`preview-schema-alignment.json`、`preview-db-backups/` 保存证据。没有新增应用迁移、变更生产数据或绕过迁移条件。最终页面请求不再出现该 503。

### 状态与下一步

本批源代码和模拟结果用于负责人审核；SUP-01 的真实渠道及所有兼容组合没有被模拟结论代替。旧工作流补验使用独立画布：经典 `27c8a08c708a4498a714b0733b905f9a`、智能 `cab9abe234974616b1d71415813cc806`。智能复制后布局较拥挤，尺寸按钮被底部工具栏遮挡，使用键盘 Enter 打开后不兼容提示正确；此处没有把键盘通过写成鼠标交互已通过。定位修整作为现有工具条的审核余项登记到原路线图，不重做节点。初始化早于画布加载完成的首轮夹具已改为等待准确标题，参数和工作流逻辑未因此变更。

参数契约缺失时记录准确待验证字段。后续按唯一路线图实施 SUP-02 的共享来源提交／在途计数与素材准备，再逐路抽离图片执行链及其他实际路径。原图层和 Agent 候选没有因本批通过而变成正式功能。

本轮没有 commit、push、建 PR、合并、生成正式安装包或生产部署。真实验证先确定渠道、模型／模式、样例及预算；本地页面审核后才能按对应授权进入源码提交和发行，生产升级仍单独安排。

<a id="sup-00"></a>

## 2026-11-20 SUP-00 供应商兼容方案与基线核对

本轮为文档和源码核对，未执行生图、真实供应商请求或生产部署。方案见[ADR-PROVIDER-001](../decisions/ADR-PROVIDER-001-MODEL-COMPATIBILITY-AND-EXECUTION-BOUNDARIES-2026-11.md)，批次及完成条件只见[路线图 4.2.1](../roadmap/DEVELOPMENT-ROADMAP-2026-2027.md#provider-compatibility-batches)。本节以下 2026-10-13 内容保留当时实施范围。

### 来源与差异

| 核对项 | 实际结果与边界 |
| --- | --- |
| 仓库与本地候选 | `MEIS-DaCaiTou/Infinite-Canvas-Enterprise`，工作区 `C:/Users/22259/.codex/worktrees/f2ad/26-5-27-无限画布`，detached HEAD `d8210980d5c773ff91798cac20e8cfb5c14ee92b`；本轮开始时原有 46 条未提交文件状态 |
| 正式包 | GitHub API 的 latest 为 `v2026.11.3`，draft=false、prerelease=false，8 项资产；标签直接指向 `a5613dabb6307ceeae4d3bdfc67979b78363ccd7`，main 为上述 d821098；本轮未重新下载或安装 |
| 与正式版相同的关键模块 | `canvas_task_dispatch.py`、`canvas_task_dispatch_app.py`、`providers/submission.py`、`canvas_image_recovery.py`、`task_credentials.py`、`static/js/model-picker.js`、`static/js/canvas.js` 内容比对一致 |
| 原有候选差异 | `providers/zhenzhen.py`、`provider_image_profiles.py`、`main.py`、`static/js/smart-canvas.js` 等已有本地改动；贞贞能力新增 `seedream-v5.5` 与 `seedream-v5.5/layer-decomposition`，不能写成正式版已覆盖 |
| 预览源码映射 | `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/creation-workbench-20261119/app` 中 main、贞贞模块和智能画布脚本与本工作树三项对应文件一致；此次未运行页面或重测模型 |
| 文档前后记录 | `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/development/provider-compatibility-plan-20261120/` 保存本轮基线、文档前后副本和检查结果，属于本地核对资料 |

### 验收与未覆盖范围

SUP-01 的初始模型清单来自负责人提供的生产配置与排查报告。本轮以正式源码和当前未提交候选离线核对目录命中，未读取生产实时配置、未逐模型调用。下表的“有”仅代表命中专用图片规则；通用路径可能已有成功记录，完整参数、模式与前端一致性仍按 SUP-01 验收。SUP-01 开始时核对配置变化并保留本快照。

| 准确模型名称 | 正式 11.3 专用目录 | 当前本地候选专用目录 |
| --- | --- | --- |
| `gemini-nano-banana-2.1` | 有 | 有 |
| `gemini-nano-banana-2.1-2k` | 无 | 无 |
| `gemini-nano-banana-2.1-4k` | 无 | 无 |
| `gpt-image-2` | 有 | 有 |
| `gpt-image-2-all` | 有 | 有 |
| `gpt-image-2.5-flare` | 无 | 无 |
| `gpt-image-2.5-sunburst` | 无 | 无 |
| `gpt-image-2.6-flare` | 无 | 无 |
| `gpt-image-2.6-sunburst` | 无 | 无 |
| `nano-banana-2-2k` | 无 | 无 |
| `nano-banana-2-4k` | 无 | 无 |
| `nano-banana-pro` | 有 | 有 |
| `nano-banana-pro-2k` | 有 | 有 |
| `nano-banana-pro-4k` | 有 | 有 |
| `seedream-v5-pro` | 有 | 有 |
| `seedream-v5.5` | 无 | 有 |

本地候选另外新增的 `seedream-v5.5/layer-decomposition` 沿用原图层候选范围；其特殊输出属于受影响回归，不据此扩大本批生产模型清单。

| 工作项 | 证据类型 | 实际结果 |
| --- | --- | --- |
| SUP-00.A 版本与候选核对 | 源码及只读 GitHub API | 上表已记录 main、正式标签、工作树差异和三项预览映射；来源判断未触及生产目录 |
| SUP-00.B 方案登记 | 文档审阅 | 四项边界、职责、能力与错误契约已写入 ADR；提议、批准与已有实现分开，四批顺序与稳定编号登记在唯一路线图 |
| SUP-00.C 文档检查 | 文档检查 | `tools/check_docs.py` 通过，154 份文档、11 个事实源角色、21 份冻结资料，0 错误；现有 `test_documentation_contract.py` 17 项通过；`git diff --check` 通过。链接检查为本地链接，业务与外链可用性未在此项验证 |
| 后续原页面联调 | 模拟／页面 | 本轮未执行，SUP-01 至 SUP-04 按各自验收项补齐旧画布、普通用户权限、原任务续查与结果归档 |
| 后续模型与现场验收 | 真实调用／现场 | 本轮未执行；原图层预览的一次 Seedream 5.5 真实融合不作为 16 模型参数或共享 Key 容量验收 |

后续每批在本文件追加 `SUP-编号 + 日期` 小节，记录本批验收项、源码／包与预览身份、原页面路径、账号角色、输入规模、模拟／真实／现场类型、预期／实际结果、生成 POST 与查询次数、回执／归档证据及未验证项。记录脱敏来源引用，密钥和素材正文保留在原凭据／素材系统。当前状态汇总回填 CURRENT，新增工作范围只回填路线图。

---

记录日期：2026-10-13。main 基点 `bc33339fd11df4c0303f29257766f0f2e53560fe`；功能提交 `4bdd9a16074abac86ce47fc1e81b55bfb12cf63c`；[Draft #156](https://github.com/MEIS-DaCaiTou/Infinite-Canvas-Enterprise/pull/156)。本文记录该工程包，不替代 [CURRENT](../CURRENT_PROJECT_STATUS.md) 或[唯一路线图](../roadmap/DEVELOPMENT-ROADMAP-2026-2027.md)。尚未合并 main、未发行。

## 实际问题与模块边界

- 正式 10.1 的后台管理员创建表单缺少后端所需确认，当前 main 已有相应表单。候选补齐重置密码、启用/禁用、软删除和权限覆盖清理的原因/确认；创建管理员仍由现有超级管理员策略保护，普通管理员不因此获得越权能力。软删除不移除客户素材或 Owner 记录。
- 长期供应商适配由项目内置维护。`enterprise/providers/zhenzhen.py` 集中维护模型家族、别名、画幅、分辨率及支持字段，并构造一次提交；`provider_image_profiles.py` 内置能力优先，未知新模型才用临时配置。普通用户无需维护模板。
- 模块接受现有 HTTP client、地址、请求头和已转换参考图，不写数据库/素材目录，不调用 Windows API。鉴权、部分供应商分派、尺寸推断、异步查询、解析及归档仍在 main.py；本包是图像能力和请求构造提取，未完成整个 Provider 体系的模块化。
- 两类画布共用 `static/js/model-picker.js`：节点就地搜索、我的模型批量勾选、常用/全部切换。账号偏好由 `enterprise/user_model_api.py` 和 `user_model_preferences.py` 保存在 DATA_ROOT，不改企业数据库 Schema，不更改已有节点的模型身份或授予管理权限。
- 素材 Chrome 扩展复用已登录平台页的同源请求，只开放 `/api/config` 用户投影及素材导入路径；不读取 JWT、不放宽 CORS/认证。源码版本 1.0.1，未安装/发布扩展。

## 已确认图像契约

依据负责人此前提供的 [Zhenzhen 文档](https://gpt-best.apifox.cn/)、[OpenAPI 目录](https://gpt-best.apifox.cn/llms.txt) 和[供应商公开客户端](https://github.com/T8mars/Comfyui-zhenzhen/blob/main/Comfly.py)；外部接口仍可能演进，本表只描述本提交内置目录。

| 家族及别名 | 该提交的请求差异 |
| --- | --- |
| nano-banana、nano-banana-hd | aspect_ratio；不发送 image_size/quality，hd 固定 4K |
| nano-banana-2、nano-banana-pro | aspect_ratio + 1K/2K/4K image_size，不发送 quality |
| nano-banana-pro-2k、nano-banana-pro-4k | 档位在模型名称固定，不另发 image_size |
| gemini-nano-banana-2.1 | 14 种明确画幅及 auto、1K/2K/4K；9:21 不支持 |
| gemini-3.1-flash-image、gemini-3.1-flash-image-preview | 14 种画幅与 512/1K/2K/4K |
| gemini-3.1-flash-lite-image | 14 种画幅，不发送 image_size |
| gpt-image-2 | 像素 size 与质量；mask 沿用既有 multipart 编辑 |
| seedream-v5-pro | 像素 size，不发送 quality |

上述 12 个模型/别名的文生图和参考图采用已确认 JSON `/v1/images/generations`，参考图放 `image` 数组；失败不探测另一个付费提交入口。以精确 `ai.t8star.org` 或明确 zhenzhen 供应商 ID 选择，不将近似平台/国内服务一概套用。已内置模型优先于历史模板，API 设置的临时兼容面板默认折叠。

## 功能提交的验证

- 请求构造 MockTransport 40 passed：12 个内置模型/别名的文本/参考图、无模板调用、正确字段/Bearer、旧平台协议、错误不重提及其他平台/旧客户端兼容；后续新增头部断言仅重跑对应 1 项，通过。没有付费请求。
- 普通成员真实临时 Gateway 在无手动模板时读取 5 个已选模型能力与 image-params；两类画布实际选择模型，模型默认、512/1:8 及参数标题正确显示。管理员临时面板默认折叠、可展开/折叠。
- 此前有效的 22 项后台/配置检查、18 项正式 10.1 临时包与候选 HTTP 观测、个人偏好/同源边界、实际 JS 请求和模型列表保存/刷新证据继续复用。文档更新不将这些历史证据写成本轮重跑。
- 4bdd9a1 的 [Enterprise/Runtime](https://github.com/MEIS-DaCaiTou/Infinite-Canvas-Enterprise/actions/runs/38351037175) 与[文档](https://github.com/MEIS-DaCaiTou/Infinite-Canvas-Enterprise/actions/runs/38351037192) 三项常规 CI 最终成功；fixed EXE real opt-in 跳过。后续文档提交另看准确 CI。

证据原件保存在仓库外 `D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/product-integration-20261013/`；主要文件为 MODEL-ROUTING-AND-INTEGRATION-REVIEW.md、supplier-http-evidence.json、ci-final-builtin.json 和 GUI PNG，不提交 QA 数据库、账号密钥或服务日志。临时 loopback 服务已停止。

## 未验收与技术债

真实付费调用、供应商其他视频/Flux/BFL/层分解/原生 Google 协议未在本包验收。Chrome 扩展宿主、Photoshop 真实宿主及 PS 企业认证仍有缺口；PS UXP 源码已有资产浏览、置入/打开、PNG 导出、生成/查询/聊天及 WS 接线，不等于真实企业环境全部可用。创建/重置新凭据的 GUI 最终提交未执行，API/真实表单证据不替代该验收。历史 MutationObserver 错误仍在。

main.py 和两类画布大文件仍有耦合。下一次关联业务改动按完整提交/查询/鉴权/错误边界提取 Adapter，新增参数交互尽量共用；不把本包称为完整 Provider 重构，不预建动态插件或通用参数语言。当前单台 Windows 主机；服务器/云和容量保持设计约束，待实际需求实施。

## 2026-10-16 个人模型与工作流可用列表续修候选

Base main `39f4b02d232142c4ede66f0133b759b32178d70f`；独立分支 `codex/model-workflow-selection-20261016`，未合并/发布。个人模型使用现有 `comfy-outputs.css` 弹窗头部、遮罩、主题和圆角按钮，`model-picker.css` 只补搜索、列表和勾选样式。保留节点旁搜索/批选/取消/账号保存，不增加设置页面，不改已有节点模型。

原列表枚举全部内置文件，没有可用状态。配置新增可选 `enabled`；原设置页增加「在画布调用列表中启用」勾选并保存。默认列表只返回启用项，设置页 `include_disabled=true` 查看全部。未配置的 shipped 工作流默认不暴露，历史已配置 fields、用户自定义/覆盖继续可用；明确 false 才停用。停用不删除图或素材，两类画布保留停用/移除工作流原身份并提示改选，不能自动切换执行另一工作流。设置页运行和画布 workflow-custom 提交前检查服务端保存状态。固定本地专用模式继续可用。

「本地」是平台服务端调用已配置的 ComfyUI，不是每位员工电脑执行模型：页面 → `/api/generate` → ComfyUI `/prompt`、`/history` → 平台归档。后端地址复用工作流设置的地址列表与工作流执行后端配置，支持现有完整 HTTP(S) 地址和路径前缀。文生图固定 `Z-Image.json`，细节增强固定 `Z-Image-Enhance.json`（原可选超分接 `upscale.json`），图片编辑固定 `Flux2-Klein.json`，角度控制固定 `2511.json`。工作流名与节点参数仍由程序绑定，页面不能任意替换为另一张图；自定义组合继续使用导入及 ComfyUI 自定义模式，本轮不重构这些入口或增加多机调度。

验证：受影响 overlay/字段契约/账号偏好 9 项通过；随后针对已移除工作流补真实两类画布函数 VM，验证旧身份不改、缺项零加载、目录/详情之间失效仅查一次且不递归重绘。独立审查定位智能画布缺少加载 guard，已修复；经典画布同类问题在 Browser 验证时发现并修复。Browser 使用实际两类画布和设置页、固定隔离 actor + 真实偏好存储，验证搜索、批选、保存、取消、空结果、原模型保持、启停保存及列表同步。1280×720 明/暗主题、390×844 窄屏已截图，深色 checkbox 被既有主题覆盖的问题修复后重验。页面身份、非空、无错误覆盖层和目标交互通过；无新增相关控制台错误，经典画布已有 Tailwind 开发提示保留。

证据：`D:/CodeProject/Infinite-Canvas-Enterprise-Artifacts/model-workflow-selection-20261016/`。不冒充正式 Gateway 登录、真实 GPU/付费生成或客户验收。既有账号隔离/同源验证复用；无 Schema、权限、费用、安装更新或正式 Release 变化。回滚为撤销本 PR；旧程序忽略 enabled 字段，不保证仍隐藏停用项；工作流图及素材字节保持。审查及准确 Head CI 以对应 PR 为准。

## 2026-10-19 贞贞视频协议路由候选

Base main `e0dfa843d4bec3ff9c05a6f2ee25337a3687fc3e`；独立分支 `codex/zhenzhen-video-routing-20261019`，候选不改变正式 10.3。`model_catalog.py` 仅纠正已证实的 MiniMax-H3 与 Kling image 分类；`zhenzhen_video.py` 维护精确 ID 的能力和纯请求/查询构造。未知型号保留现有协议，不从目录出现推断全部兼容。参数、受理 ID 与结果仍沿用现有任务中心、账号隔离和归档，无新 Schema、权限、页面或队列。

| 精确型号 | 选定提交 / 查询 | 当前维护边界 |
| --- | --- | --- |
| grok-imagine-video-1.5 | `/v1/videos` / `/v1/videos/{id}` | seconds 字符串；480/720/1080p，1–15 秒；多参考图最高 720p |
| MiniMax-H3 | 同上 | seconds 字符串；768P/2K，5–15 秒；imageUrls/videoUrls/audioUrls |
| wan3.0-video、wan3.0-video-prime | 同上 | duration 整数；480P/720P/1080P，当前最多30秒；image_urls/video_urls/audio_urls |
| grok-imagine-video | `/xai/v1/videos/generations` / `/xai/v1/videos/{id}` | duration、image 或 reference_images；480/720p，参考图模式最多10秒 |

原始依据：[Grok兼容提交](https://gpt-best.apifox.cn/api-472416532)、[MiniMax](https://gpt-best.apifox.cn/api-495802284)、[Wan3](https://gpt-best.apifox.cn/api-505897644)、[xAI格式](https://gpt-best.apifox.cn/api-498242621)、[参考图限制](https://docs.x.ai/developers/model-capabilities/video/reference-to-video)。供应商文档与公开目录可能演进；API Key 仍从现有管理员配置读取，不落任务回执。每个新协议只提交选定入口一次，不用404、5xx或未知回包探测另一个付费接口。已接受的新回执绑定查询模式；历史 generic/v1/v2 回执继续查原路径，不随新映射迁移。两类画布复用现有选择器/按钮，保留旧参数供显式修改；不支持的选项阻止新开启，已开启的可取消，服务端提交前校验，不静默丢参考素材。

验证：首轮受影响 Python 55 passed；后续边界/旧回执定向36 passed（重叠不相加）；三份 JS 语法通过。Browser 使用隔离 loopback、固定测试身份、模拟供应商和自有视频，1440×1000、1024×768 检查页面身份、非空、无错误覆盖层、控制台与截图。两类实际控件切换模型/参数、禁用不支持项和保存重开通过；经典画布模拟生成/归档通过。Browser plugin 未提供，使用已安装 Edge 的 Playwright，无新依赖。初始夹具返回非MP4字节，改用自有有效MP4后实际video元数据加载通过；隔离目录没有固定Runtime媒体预览工具，`/api/media-preview`仍415，作为缩略图未验收限制保留，不伪报控制台全净。既有Tailwind开发警告保留。

真实验证仅使用自有蓝色立方体提示词：Grok1.5 1秒、MiniMax-H3 5秒768P、Wan3 5秒480P，各一次 POST `/v1/videos`；受理身份写 journal 后故意结束前台轮询，再读原回执 GET 续查并归档本地MP4。三项 succeeded，未再次生成。MiniMax JSON提交本轮真实成功，消除了其文档仅列multipart的兼容疑点。累计用量差额6.670022/总授权10，包含前轮1.300022；不是产品费用账本或逐任务结算。未覆盖原生Grok账号通道、Wan prime、参考音视频/多图、每一分辨率/时长或全部目录模型。

独立 Review 定位并修复经典画布时长blur显示15但仍提交旧60的问题；真实UI与定向复审 `NO_ACTIONABLE_BUGS_FOUND`。技术 Review 不等于 GitHub Approval。回滚撤销本候选；新模式回执需保留当前版本续查，旧程序不能保证识别新模式，不能删除回执或重提替代。证据位于仓库外 `zhenzhen-model-routing-20261019/`，凭据/客户素材不入仓库。准确提交、CI和合并状态见原PR。

## 2026-10-19 图片编辑与图层输出候选

分支 `codex/zhenzhen-image-contracts-20261019` 堆叠于 [#179](https://github.com/MEIS-DaCaiTou/Infinite-Canvas-Enterprise/pull/179) 精确 Head `bd341fb80bdad1e2a8972eb6c31aa03d3c7a2e7e`，不修改 main 或该视频分支。沿用 zhenzhen.py 和既有图片任务/归档；精确新增 `gpt-image-2-all`（JSON文生图 generations、参考图 edits，不支持当前维护范围外的mask）和 `seedream-v5-flash/layer-decomposition`（单原图 generations，image为标量，输出透明PNG）。不猜测名称相似的型号别名，也不强行把所有绘图入口归为一种请求。协议源：[文生图](https://gpt-best.apifox.cn/api-510695314.md)、[JSON编辑](https://gpt-best.apifox.cn/api-513955033.md)、[图层拆分](https://gpt-best.apifox.cn/api-522995149.md)；后者文档仍标developing，不代表上游账号真实开放。

特殊输出复用现有图片结果和任务详情：多个图层分别归档，保留层名、z_index和有限坐标/说明字段；RGBA不转换JPEG。相同像素的不同层不合并，单层同时返回URL/base64只收一次；嵌套result.images和旧URL列表继续兼容。`image_outputs.py` 只做有界元数据提取，任务中心继续先校验已有资源归属。经典画布完成/续查优先image_items并保留旧images fallback；Browser发现智能画布生成/恢复映射只复制尺寸，已沿用既有对象展开写法保留图层字段；结果保存重开、作为后续参考图继续使用现有操作，不新增图层编辑器、PSD合成或页面。无Schema、权限、供应商自动重提、Runtime或安装更新变化。

必要验证：请求构造/旧模型兼容41 passed；图像恢复、实际main归档/重开及任务目录42 passed，修复后同一实际main图层用例1 passed（范围重叠不相加）。新用例涵盖单原图、双参考JSON字段、错误/超时只一次提交、未知字段不落元数据、透明PNG及不同层同像素。首轮新夹具缺kind:image被现有引用筛选拒绝，补足真实客户端字段后通过，保留失败证据。原JS共享查询和视频重开脚本继续通过。

独立Review定位嵌套图层先收裸URL再收对象导致重复归档；修正标量及URL-list两种情况，定向复审 `NO_ACTIONABLE_BUGS_FOUND`，准确Head CI以原PR记录为准。不是GitHub Approval。Browser使用固定隔离身份、MockTransport和自有透明PNG，复用现有两类画布控件；模型选择、双图层输出、名称/层号保存重开、1440×1000与1024×768检查通过，页面身份/非空/无错误覆盖层及控制台无新增运行错误；既有Tailwind提示保留，截图及结果记录仓库外image-browser-qa.json，不替代真实Gateway或上游图层效果验收。

真实 `gpt-image-2-all`：文生图单次生成并归档成功；两张自有96×96色块的JSON编辑单次提交返回HTTP500，无受理ID，保留PROVIDER_SUBMISSION_UNKNOWN，未重复提交或切换付费入口。这一结果不能区分当前账号通道故障与接口多图格式限制，编辑验收仍未通过，不据此宣布全目录可用。累计使用差额6.710022/同一授权总计10，未知编辑保留预留，不将无即时扣费视为未受理；不进行第二次付费探测。图层按输出数量收费且当前证据不能可靠限定上界，未执行付费拆层。既有Nano Banana/Seedream等能力沿用原验证，不假装本轮全部重测。

回滚撤销本包，保留原图片/回执；旧版本可继续读取普通URL但可能不展示层名/元数据。正式Release保持10.3，候选未合并，不操作客户设备。后续先收口编辑可用性和各Draft候选兼容，再按独立授权合并/发行；安装入口修复现场成功与跨版本升级未验收分别保留。

## 2026-10-22 视频成片、预览与运行状态收口

Base为待批准#195 fc5d3a8，独立分支codex/video-results-closeout-20261022；#193/#194已合入main2655bd5，正式版本仍10.4。最小受控复现：`RUNNING + preview_url=preview.jpg + last_frame_url=end.png` 原解析返回两条视频URL，原查询判succeeded。这会导致任务提前结束，甚至下载图片内容保存成MP4。

本包提取既有成片解析到providers/video_outputs，排除明确图片/音频、尾帧及来源身份，成片优先于预览回退。签名无扩展名链接及原数据嵌套保留。失败、排队/运行先于URL判定，已受理预览继续原ID GET；实际image/audio响应不存为MP4并保留原任务。无新Schema/UI/付费接口/重提策略，旧任务/部门归属/费用权限不变。

定向64项通过，最后预览优先级修正后新模块7项通过，重叠不累加。真实main归档用例首轮因夹具误用旧output目录失败，按现有assets/output契约修正后通过；无产品权限放宽。Mock证明一次POST后先保存受理，再原ID GET到真正成片；不是实际账号或GPU验收。准确Review、Head/CI与发行状态记本候选PR。

本轮读取[供应商目录](https://gpt-best.apifox.cn/llms.txt)与[原JSON编辑页](https://gpt-best.apifox.cn/api-513955033)：该页现归“123、未开放”但仍标released，不能据此确定原500根因、请求终态或账号可用性；不再次生成、不批量禁用。此前授权预算累计记录仍为6.710022/10，本轮新增付费0。本机8188无ComfyUI，真实工作流验收保留条件限制；继续实际使用缺口，不扩展RunningHub。


## 2026-10-24 成员管理往返导航修复候选

依据负责人10.7现场截图及复现路径，原成员链接在canvas-list iframe中加载后台，后台返回/又在该frame嵌入index，真实浏览器证实两套侧栏及账号栏。首轮点击项目仍响应，不把现场完全卡死列为受控复现。

修正仅为成员入口和后台返回声明target=_top，同时更新canvas-workspace-boot及其引用的缓存参数；Gateway原守卫隐藏子frame的重复账号栏，仍完整执行权限治理。不添加路由框架、页面、数据库迁移、权限或付费行为。候选版本10.8，准确构建源由Manifest固定；10.7原记录和资产保持。新安装包先按现有离线维护交付，未声明新在线路径；7→8同Schema4维护沿用既有引擎，本轮不重跑完整安装恢复矩阵。

本机真实Edge+既有Python Playwright，1760×960及390×844；现有main/业务/归属/SQLite/Gateway注入、合成身份Cookie。原代码返回后root_shells=2；修正后5次管理员往返、企业项目筛选、网格/列表、两类画布打开、旧嵌入后台返回、负责人独立入口及普通员工403均通过，root_shells及可见账号栏均保持1。补齐夹具原user_model_api后最终无页面/控制台/HTTP错误、无生成POST；此前两次404仅来自夹具缺该路由，不计为产品缺陷。Tailwind自带开发提示保留，无框架错误覆盖层。实际登录、客户设备及完全卡死的其他现场因素未验证。后台/账号栏定向12项通过，新增Node VM执行实际守卫，先在旧代码失败；顶层保留账号栏、子frame隐藏且权限class仍设置。旧手工_run_checks因历史静态字符串缺失报ValueError，原main728b4bc同样失败，未扩修该旧检查。JS语法及文档检查随准确Head记录。独立Review结果为NO_ACTIONABLE_BUGS_FOUND，仅审查本次程序差异及关联路径，不代表排除全部现场因素。

证据和脚本集中仓库外产品artifact根D50，不提交客户原图或浏览器原始输出。合并、正式发布和现场结果按原PR与CURRENT分别更新；撤销本补丁只恢复链接目标/缓存参数，无数据回滚。
