# Infinite Canvas Enterprise 代码与数据边界

更新时间：2026-12-12

从[常规修改区域](#1-常规修改区域)和[高影响区域](#2-高影响区域)查责任边界。三层空间与媒体归档的数据流见[当前架构](ARCHITECTURE.md)。

- 本机 `data/*.json.lock`、`data/canvas-tasks/` 和根目录 `_self_restart.*` 由运行时产生。任务回执用于恢复，不可作为缓存批量删除。依赖锁与配置示例仍受版本管理。
- Windows 发行内容由 [载荷策略](release/windows/release-payload-policy.json) 选择。区分仓库开发文档和随包指南，保留许可证、固定入口与正式脚本。

<details>
<summary>历史变更与对应模块的约束（按记录日期阅读）</summary>

2026-12-04 功能默认模型：`model-picker.preferredTaskModel` 从功能模块按能力筛过的启用配置中选择对应 Seedream 营销默认，不自动回退其他模型系列；网站内部 OCR 型号未公开，当前识别兼容单列。函数不请求供应商、不读凭据、不修改配置或任务。各模块优先保留功能自身的明确草稿／设置，原任务查询与提交快照不受默认更新影响；缺 Key 与授权仍由原来源预检拒绝，透明图层按能力单独选择。[官网依据与验证](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#new-device-closeout-20261204)

2026-12-04 累计审查补正：Node 自动合成保存先固定原节点对象、草稿和文档，等待绘图后仍属同一对象／草稿才进入原宿主提交。全屏 Editor 的合并／保存固定源节点与文档，并以打开代次识别当前窗口；旧操作不得回填、关闭或修改新打开画板的忙碌／错误状态。宿主仍负责上传后的原节点／画布身份核对、任务和保存，不新增任务表或保存系统。[定向验证与交接](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#cumulative-pr-handoff-20261204)

2026-12-03 MKT-01 徽章缩放更正：节点内徽章与原节点删除入口随世界缩放，仅浮层列表留在屏幕坐标；选框控制点／Hover描边原有补偿保留。Node不再将控制点变量写到父节点，避免误用于图内按钮；不新增第二套缩放计算或改动文档。更正下方上一轮“按屏幕尺寸排布”的表述。[原因与实测](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-layer-badge-zoom-20261203)

2026-12-03 MKT-01 节点图层浮层：新 `canvas-layer-popover.js` 只承担节点旁列表展示、悬停框、开闭与窗口边缘定位，Node 使用现有 adapter 装配；列表从 Session.doc.layers 逆序投影，不改底层绘制顺序，不新建图层状态源。显隐复用 Session.action/history 和现有草稿保存；只有UI展开／悬停留在会话内。浮层独立于缩放世界和选中态，点击自身工具栏保持，空白点击与拖动分开；全屏／智能改图／日志暂停交互与Esc。现有整节点删除入口仅移位，自动／手动画幅及素材路径保持。[本轮规则与验收](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-node-layer-popover-20261203)

2026-12-03 MKT-01 状态更正：沿原 `doc.boardSizing.mode`，Surface 仅对手动画幅装配的节点内移出手势应用距离判断；自动画幅无论拖多远都走原 Document.reframe。现有拖外框动作切手动，Session 历史及文档保存恢复该状态，不新建节点类型或第二套模式。adapter.detach 不再计算无效的自动收拢。下方上一轮无条件移出描述由本条更正。[明确依据](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-layer-board-modes-20261203)

2026-12-03 MKT-01 图层转移：`canvas-layer-layout` 只计算屏幕距离与接收落点，`Surface` 复用原指针手势区分近边编辑和明确移出，只有节点内装配移出回调；全屏保持裁切编辑。`Node` 复用 Document 提取／放置、原上传和 Session 忙碌保护，普通图片移动不生成替代像素，复杂层仅生成显示预览、原编辑片段保留；失效旧节点不得写回同 ID 新节点。SmartCanvas adapter 只协调原节点集合、连线、草稿、收拢与一次画布撤销，悬停／释放共用接收目标判断。外层描边改 outline，不占内容尺寸；不新增任务、供应商、存储、数据表或普通画布装配。此前“所有越界不移出”由本条修订。[依据与实操](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-layer-transfer-20261203)

2026-12-03 MKT-01 日志遮罩：SmartCanvas 样式按现有 `smartLogModal.open` 隐藏 body 外挂图层 Portal，使用 visibility 保留原控件尺寸测量；adapter 只报告日志是否阻塞交互，Node 手势／快捷键及外层画布快捷键复用该开关，不重建 Session、不清提示词、不新增弹窗状态或修改日志／任务数据。普通画布不装配此修改。[验证记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-layer-log-overlay-20261203)

2026-12-03 MKT-01 自动外框续修：Document 的 `reframe` 计算可见图层旋转后边界、重定文档原点并保留完整素材；可选 `boardSizing` 仅存自动／手动和最小尺寸，旧文档默认自动，无数据库迁移。Surface 在节点内以手势开始时的屏幕和文档重算，Node 按原比例同步节点位置／尺寸，原 adapter 发布实时草稿并刷新连接线。Session 历史同时恢复节点已有或缺省的几何参数。全屏原位编辑仍沿既有裁切展示，手动调整画幅记为固定，不将自动框替换成视觉装饰。无普通画布、生成链路或供应商变更；本条修正下文将所有节点外框固定的旧假设。[当前依据](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-layer-auto-bounds-20261203)

2026-12-03 MKT-01 固定画幅：Document 继续持有原素材、画板尺寸、完整图层坐标和顺序；Session 共用选中／历史，导入空画板也保留既定尺寸。Surface 用每层显示容器裁切，只有当前移动层在拖动时显示越界部分；选框独立呈现，鼠标释放不再触发旧 B1 的移出节点操作。角外旋转与等比缩放使用 Document 的几何计算，Node／Editor 只同步控件与原保存 adapter；全屏恢复键盘焦点，外层画布在编辑器打开时不处理节点快捷键。无新数据表、任务接口、供应商规则或普通画布装配。早前 B1 的移出工具与记录不再代表普通图层拖动行为。[当前交互记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-layer-artboard-20261203)

2026-12-02 MKT-03 贞贞文字定位：现有 `providers/image_text` 只为 `qwen3-vl-plus` 构造官方聊天文字定位请求，并将 0–999 的 `bbox_2d`／`text_content` 转为原行编辑器坐标；原始行与位置保存在原结果，缺项不补造。main 仅装配请求和转换，通用聊天／原 OCR 型号不变；Qwen3-VL 不误进仅供 OCR 型号的原生任务。前端只增加既有配置中的可选型号和提示，不认识新凭据或供应商路由；原 LLM 任务继续负责身份、受理、失败、保存与只读恢复，没有新 SDK／表／队列或普通画布入口。外部审核转发端只用于一次真实页面验证，已停用，不成为产品运行模块。[实际结果与剩余差距](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-03-qwen3-spotting-live-20261202)

2026-12-02 MKT 提交与定位：`Editor.submitImage` 在异步前取得文档／设置快照，`createNode` 的可选初始化仅在首次渲染前补派生来源和表单字段；生成任务仍由原 adapter 提交，原图和图层不重绘／粘贴。`providers/qwen_ocr` 是图片文字用途的薄协议适配，只接受用户明确配置的官方 HTTPS 主机并向同主机请求，不将中转 Key 改投官方；复用现有 OpenAI 平台／凭据／LLM 任务与 `image_text` 业务校验，普通聊天和其他渠道保持原链路。原生像素先旋转再归一化，原文字／位置与请求信息写入原结果正文，不新增表／队列／SDK／协议枚举。没有普通画布新入口；测试夹具和本机接收端留在外部开发目录并已停用，不进入产品。[接线与验证](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-submission-native-ocr-20261202)

2026-12-01 同图真实核验不改产品模块：独立画布沿现有 LLM／图片任务、凭据与归档提交 2 OCR＋1 融合；外部开发目录的短期本机转发仅保留本批完整回包，额度用尽后关闭、provider 与来源停用，不进入产品架构。格式／范围校验不等于文字位置真实；聊天输出本次无 `ocr_result`，不能伪称解析遗漏。官网 `/mweb/v1/ocr` 与 ImageFusion 是观察到的服务能力，不直接当作贞贞／方舟已公开参数。未来专用定位适配仍应复用原凭据／任务和行编辑器，不增加第二账本或将普通生成冒充自然融合已达标。[证据和后续条件](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-ocr-fusion-live-20261201)

2026-12-01 MKT 等待与失败反馈：`providers/image_text.result_error` 只校验已收到的文字及位置，不修造文本或发网络请求；原 `CanvasLLMTasks` 用显式可选 `image_text_recognition` 区分本业务与通用聊天，先归档原正文再判定业务失败。旧记录公开视图及任务中心复用同一校验，不改原正文／usage，不将这类失败恢复成成功。`canvas-image-text` 管理日志互斥、失败草稿及明确重识别确认；原任务客户端继续负责提交与查询。SmartCanvas 原派生入口只增加已有来源预检、空等待、固定预留尺寸与原位置回填；Editor／SmartEdit 只同步等待呈现及工具禁用状态。无新表、调度、供应商或普通画布入口。[模块与验收](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-ui-failure-waiting-20261201)

2026-12-01 MKT-03 缺字回执：`providers/image_text` 仅调整单次 OCR 提示，要求 Qwen 原有 `text`／`rotate_rect` 同时返回；不新增调用或第二次识别。`canvas-image-text` 兼容本入口归一化坐标下的四角与旋转框，对缺少文字的回执明确报错；保持原任务 ID、原文档与已有 LLM 查询、图片生成链路，不从坐标补造文字、不扩大到原生 DashScope 像素坐标、普通画布或供应商配置。[排查和验证](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-03-missing-text-20261201)

2026-12-01 MKT-03.C：智能画布原 `createLayerResultNode` 保存 `sourceNodeId`，原分离／派生入口在构造结果时传入所选原图的 `runInputRefs` 快照；定位 PNG 仍只进入真实请求，原图快照只用于既有预览。没有改动对比滑杆、比较规则、缩放或主图样式。可选节点字段沿原画布 JSON 持久化，没有新表、迁移、任务或存储层。本次已受理结果仅在独立 QA 画布补上已知同源关联，原供应商回执和图片不改，不批量猜测修复历史来源。[真实验证](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-03-c-20261201)

2026-12-01 MKT-01.D2 像素边界：仅在 `canvas-layer-smart-edit.drawEditMask` 修正归一化矩形到像素边缘的浮点舍入，避免精确边界多清除相邻一列／行；真实小数边缘仍向外覆盖所选像素。供应商输出的图层顺序、图像内容和原生整层回填保持；不通过通用自动重排或后端贴片掩盖已有遮挡质量问题。本轮层序对照只在独立 QA 画布和外部证据目录，无模型、任务、存储或普通画布扩展。[排查记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-01-d2-fidelity-20261201)

2026-11-30 MKT-03.B 只装配智能画布：`providers/image_text.py` 维护精确 Qwen OCR 型号、单原图请求和回复长度；main 只沿原 LLM 入口接线，文字正文先由原 `CanvasLLMTasks` 持久保存，再由独立 `canvas-image-text` 解析文字位置、管理逐行草稿及选中联动。兼容本模块明确要求的 0–1000 坐标和实际返回的旋转矩形，不把 DashScope 绝对像素响应默认为相同单位。原图尺寸通过既有原图读取器取得，不从缩略图推断。文字生成先复用原图加载／上传，按已修改行制作同尺寸定位 PNG，再沿原图片任务、派生节点和归档执行；不硬贴文字或重绘用户原图。普通画布不加载或安装新组件。没有新任务表、存储服务、SDK 或供应商固定路由。[实现与真实识别证据](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-03-b-20261130)

2026-11-30 MKT-01.D2 周边参照：全屏智能改图复用原 `CanvasLayerSurface` 画板，仅由 `canvas-layer-viewport` 映射所选层与原画板视图；标记层裁切在编辑舞台内。`canvas-layer-editor` 负责周边平移／滚动、退出命中与原视图恢复，编辑时禁止普通图层移动；`canvas-layer-smart-edit` 的所选层原图、标记、任务及整层回填保持既有链路，不将周边层合成后提交，不增加新任务／存储／供应商或统一抠图步骤。[本次验证](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-01-d2-layer-context-20261130)

2026-11-30 MKT-01.D2：SmartEdit 只对已声明支持 edits／mask 的模型且全部标记为矩形时生成同源尺寸的 PNG 遮罩，透明区域可编辑、其余不透明；经原素材上传以 `role=mask` 进入既有图片 edits 分支，不增加任务、存储或后端贴片。点标记、混合标注沿原定位图路径，方舟原生坐标路径优先。`providers/zhenzhen.py` 仅给精确 GPT Image 2.6 Flare／Sunburst 公开的透明背景能力补旗标，不把它泛化到其他分组或普通 5.5。结果仍直接引用归档整图，不复用旧 Alpha 或把矩形硬贴回原图。真实三次质量证据与新遮罩本机请求证据分列。[本批记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-01-d2-quality-20261130)

2026-11-29 MKT-01.D2 标记拖动：`canvas-layer-annotations` 扩展标记命中、归一化移动和角点缩放几何，不读取编辑会话或历史。`canvas-layer-smart-edit` 原指针事件负责预览手势、松手入一次历史和取消恢复；提示词组件继续按原标记 ID 刷新缩略图。标记仍是临时修改指示，模型参数、任务、图层文档和保存契约沿用原服务。[实施与验证](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-01-d2-marker-drag-20261129)

2026-11-28 MKT-01.D2：`canvas-layer-smart-edit` 只生成完整源图／定位提示、呈现等待和校验已归档图的尺寸比例及透明度，`applyResult` 直接引用归档资源并沿原历史入一层。选框只用于定位，新任务不生成矩形贴片或复用旧 Alpha；`canvas-layer-edit-result` 留给历史已受理的 `regionEdit` 配方。方舟 5.0 精确型号的坐标及单张透明参考能力留在供应商适配，透明输入复用参考图准备的解码元数据。画布 adapter 只协调原任务回填、源校验和保存。已有图层文档无需迁移。[D2 实施记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-01-d2-20261128)

2026-11-28 SUP-03.Z 参考图清晰度：`ImageReferencePreparation` 只准备本批授权输入，原文件满足已声明限制时直接复用字节，必要格式／方向转换保留分辨率，模型输入像素／文件限制才允许缩小；批内缓存、原素材和 Alpha 保留。方舟原生 5.5 的 `reference_input` 与输出 `size_rules` 分列，旧工坊没有完整声明的输入上限不从其他渠道推定。main 装配原能力和可选 Journal 回调，既有 JSON 分支复用准备结果；32 MiB 编码／请求预算仍是项目门禁，超限在 HTTP 提交前停止，不自动降画质或截断素材。任务中心只呈现原 `image_preparation.items` 的可选处理原因及原始／提交尺寸，兼容历史记录；没有新任务、存储、供应商或重试系统。

2026-11-28 SUP-03.Z.O 智能生成反馈：原输出呈现模块新增纯函数 `smartEntries`，只读取原 pendingTasks／图片的可选 canvasTaskId、outputOrder，计算结果格与显示顺序；没有新任务表、调度或请求。SmartCanvas 原回执入口补齐这些可选图片元数据，继续使用原查询、去重、归档和保存；正常过程明细不渲染，异常查询仍保留。新节点数量默认为 1，旧节点显式数量不迁移或覆盖。弹层定位继续复用 `StudioDropdowns`；本批样式只作用于智能生成底栏和下拉，不改原预览、对比、主图或提示词功能。

2026-11-27 输入切换深色后续：两类画布仅新增现有 `theme-dark` 下的局部 CSS，HTML 仅更新 CSS 缓存键；经典与智能的业务 JS 均不改。经典全局预览图片强制规则仅在 `#outputCompareSources` 内限定覆盖；智能保留原横向选择／对比开关，不把主题配色扩成布局或比较逻辑重构。白天、滑杆、主图／缩放及提示词栏沿用原实现。

2026-11-27 SUP-03.Z.O UI 后续：运行时代码仅允许调整 `renderOutputCompareSources`、胶囊自身事件与 `.output-compare-source*` 样式，HTML 只改缓存键。原滑杆事件／对比模式、主图／缩放和提示词栏源码及样式与本轮改前副本一致；切源只更新原输入 src、aria-pressed 及锚点缩略图／计数，保留抽屉 DOM／纵向滚动位置，不调用重置缩放或切换模式。展开动画、透明桥接和箭头旋转由胶囊 CSS 负责；全局主题强制滚动条规则仅在胶囊内覆盖，未修改 theme.css。

2026-11-27 SUP-03.Z.O：`canvas-output-presentation.js` 只计算原输出／待完成条目的显示顺序、任务对应、冻结模型和输入快照；新 API 图片提交先给原 pending 分配可选 outputOrder，结果保留在原 run JSON，无新任务表或 Schema。canvas.js 仍负责原任务轮询、保存及预览事件，局部刷新只替换状态／耗时徽标并保留媒体 DOM；部分产物与原任务的查询按钮共用同一结果卡。多图对比只读取本次 run.refs、旧单图映射作兼容，不读取当前生成器替换历史输入，不发模型请求。官方兜底是提案，若后续批准，SDK 只能进入原供应商适配器内部，凭据、受理、归档和未知结果续查保持原边界。

2026-11-27 SUP-03.Z.T：`canvas_image_recovery.image_task_timing` 只投影原服务端创建／结果／子回执完成时间，不以查看或续查更新时间结算；没有新表或重写旧任务。原 GET／手动续查增加可选 timing，`canvas-task-query` 统一换算并兼容旧服务端原时间字段；两类画布各自回填原输出和日志，多张恢复取最早开始与最晚完成。`ImageReceiptSink` 扩展请求追踪头读取，仍与可续查的 upstream_task_id 分离；任务中心不因同步图片无异步 ID 误示异常。模型、凭据、并发、生成提交和权限边界不变。

2026-11-27 生成面板跟随：`canvas-composer-layout.js` 只将节点世界坐标投影到屏幕锚点并给出面板宽度，不管理选择、草稿、请求或持久化。SmartCanvas 继续负责原选择／视口事件，将 composer 固定挂载于 shell、独立于 world 重绘；引用菜单在同一屏幕坐标下定位，dock 显式聚焦时才转换回世界坐标。模型协议、素材、任务恢复与服务端权限不进入布局模块。

2026-11-27 SUP-04.VID 开关反馈：ModelPicker 共用服务端能力计算开关可见性及当前有效参数；两类画布只呈现受支持开关，并使用同一有效参数构造请求、首尾帧角色及可信素材引用。过滤不修改原画布保存值；切回支持的模型恢复其原开启状态。协议、凭据、任务、数据结构与后端严格校验不因本次前端呈现调整而改变。

2026-11-26 SUP-04.VID：供应商身份互斥及明确协议命名复用既有 supplier 边界；视频精确型号的能力、请求与查询构造独立于凭据、任务和数据库。素材准备复用现有作用域／本地文件解析，负责读格式、尺寸／时长并准备该供应商需要的引用，不允许素材错误后再发生成 POST。大型 main 只注入素材、受理和归档能力；模型选择器从同一公开能力生成两类画布的约束，旧画布值不被默默改写，既有视频回执按原查询模式恢复。没有新的并发／RPM 限制、任务表或生产配置变更。范围与费用边界见[同一路线图 VID](docs/roadmap/DEVELOPMENT-ROADMAP-2026-2027.md#zhenzhen-video-compatibility)。

MKT-01.B4 后续反馈：Surface 统一普通文字入口，输入期间隐藏重复预览，失焦只提交当前文字／草稿，不替换尚待 click 的工具栏；Editor 选中状态仅更新悬浮工具和侧栏。Session 的 action 可显式传目标层 ID，旧调用默认选中层，行显隐不隐式改变选择。SmartEdit 取消后销毁临时标记、输入与历史，取消状态在输入回调前失效，不再缓存同页改图草稿；正常文档及已受理任务继续原服务。全屏呈现上下文只协调侧栏点击和生命周期，不管理任务或复制供应商协议。负责人本轮取消清空要求替代历史草稿恢复约定，准确验证追加[原 B4 记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-01-b4)。

2026-11-26 MKT-01.B4：`canvas-layer-viewport` 只计算适配、聚焦、缩放锚点、滚轮和快捷键；`canvas-layer-annotations` 只负责共用色板、透明文字输入及文字几何，不读取任务、凭据或数据库。Editor 提供全屏呈现上下文（挂载、视口、包含范围、历史同步和生命周期），SmartEdit 仍是同一业务编辑器；上下文不序列化到画布或模型请求。普通文字写 LayerDocument，临时改图指示留在 SmartEdit，二者复用输入组件但不混用撤销历史。旧文字缺省字重／行高保持，新文字可选 600／1.25；图片原素材、原 API、任务与回填接口不变。见[原 B4 记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-01-b4)。

2026-11-26 MKT-01.B3：`canvas-layer-export` 只做原图层文档的 ZIP 条目、栅格化及 PSD 输出，图片读取、上传与下载由原 adapter 注入，不认识供应商、任务、凭据或数据库。Editor 负责全屏头部、单一活动弹层与明确生成动作；本地 merge 和 AI fusion 分流继续原任务接口。PSD 固定 MIT 编码库仅导出时加载，字体／标注栅格化，原文件与可编辑文档保持；没有 PSD 导入或新存储格式。[原 B3 实施与验证](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-01-b3)。

2026-11-26 MKT-01.D1：`canvas-layer-edit-result` 只合成明确矩形内的生成像素，保留源尺寸／框外像素及透明源轮廓，不调用供应商或写任务。SmartEdit 通过原上传保存派生 PNG，原 `layerEditTarget` 保存可选区域／源快照与派生资产，adapter 沿原任务完成钩子幂等回填、撤销与保存；原模型输出及任务归档不被改写。点／画笔等不明确范围不自动猜 mask。`creation_settings` 根据共同能力分别判定透明和不透明，贞贞普通 5.5 的透明字段按两次 RGB 证据关闭，不影响方舟、分层或旧回执续查。复杂分层保留遮挡组是明确提示词方案，不通过排序或补图伪造独立人物精度。准确边界见[原 D1 记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-01-d1)。

2026-11-26 同 MKT-01.B2：`canvas-layer-smart-prompt` 只维护行内引用、光标和显示缩略图／预览；通过回调使用改图组件的临时标记和历史。提交继续输出原文字及坐标契约，不创建富文本后端或新任务接口。官网演示视频是独立说明素材，不进入生成请求。

MKT-01.B2：独立 `canvas-layer-smart-edit` 维护聚焦编辑会话、临时指示、模型参数控件及输出 Alpha 校验；Document／Session 仍维护实际画板和撤销，原位／全屏入口只打开该组件。智能画布 adapter 装配视口、共同尺寸函数、原图片 API 和结果回填；`layerEditTarget` 是既有节点 JSON 中的可选回填信息，复制不携带。原任务／凭据／权限／归档服务不变，不建立第二套调度或协议。透明源实际返回不透明图则保留独立结果并提示，不覆盖原层；源已换图同样不覆盖。组件不把即梦内部协议或未知私有提示词传给供应商。

MKT-01.B1 的移出不再将显示尺寸的 PNG 作为新源图。Document 保持原素材和独立图层片段；Node 决定原图直用或效果预览，adapter 将原片段存入现有节点 JSON 的 `layerElement`。移回时仅匹配当前预览 URL 后恢复原素材及参数，不持有源节点 ID／父子关系；旧节点没有该字段仍按普通图片处理。位置／大小按内容区和松手几何转换，原始像素不参与反复重采样；模型协议、任务／素材权限和数据库边界不变。

MKT-02.D1／MKT-01.B1：公共下拉控件负责菜单与原 select 的逻辑归属，营销模块只判断面板外部点击并报告开关；智能画布 adapter 协调生成器互斥、选中集合、布局和剪贴板引用。图层 Surface 只识别手势及框外释放，Document 计算提取边界并保留 Alpha／旋转／裁剪，Node 组织本地 PNG 上传与撤销，adapter 生成独立普通图片和持久草稿。复用原素材权限／保存／归档，无新模型调用、协议、数据库或绑定体系；拖入／拖出都是移动，两侧更新采用画布整体撤销，不增加图片副本；明确素材导入与主动复制仍为各自入口。

2026-11-25 MKT-02：多尺寸规划／UI 留在独立模块，营销菜单仅装配 actions；智能画布 adapter 负责原节点、连线与任务接线，不复制协议或存储。个人尺寸 HTTP adapter 依赖 Gateway 身份与小型 preset 领域服务，后者仅依赖原 JSON 工具和数据根。模型组合约束复用 model-picker，授权提示复用 CallSourceHint，服务端校验仍为最终边界；不为新功能再造队列／凭据／执行框架。真实效果与纯协议夹具分开，范围和验收见[原记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#mkt-02)。

MKT-01：营销拆分 UI 只依赖公开模型能力与原画布 adapter；供应商回包命名统一留在 `providers/zhenzhen.py`，不得将 zindex／boundingBox 等字段判断复制到前端。方舟空提示词只适用于分层，普通生图非空要求继续；官网服务端预设未知，不新增伪装成官方的隐藏提示词。全部图层、Alpha 与原位置按实际回执保存，异常质量如实展示；不丢弃超过用户期望数目的已付费产物。素材及任务归属仍由原服务处理，无 Schema、密钥存储或 API 并行策略变更。质量效果、源码审核、合并、发行及生产状态见原事实源。

SUP-04.S55：`seedream_capabilities.py` 只定义 Seedream 5.5 的模型规则；`providers/suppliers.py` 只登记两个已选供应商的识别／预设／能力；`providers/volcengine_images.py` 处理方舟图片编码、HTTP 执行、错误转换和旧尺寸算法，不导入 main、数据库、凭据或本地资源路径。main 通过原素材与身份服务装配，原任务服务保存结果。官方同步请求的 request_id 仅作诊断，不伪造异步查询；贞贞仍保留既有任务 ID 协议。账号 SetLimitExceeded 不转换为可稍后重试的流量限额。凭据权限、原版本绑定和用户并行仍在原服务，禁止自动换源／换 Key 重投。模块可独立部署于服务器进程，但现有 DPAPI 凭据后端仍绑定 Windows 身份，容器迁移须另行处理，不能由本次协议抽离推断已可直接迁库。

SUP-03.Z：贞贞预设、原生配置和供应商识别留在原 `providers/zhenzhen.py`。`supplier` 标签不能取代／重命名平台实例 ID、部门来源或原任务凭据绑定；原设置 API 只在保存时装配配置。前端读取后端预设，不复制参数表，不回显完整密钥；原 API 设置与部门密钥入口继续原权限。旧客户端缺标签时保留已存选择，无数据库迁移。其他供应商接入待定，不把它们的资料或真实验证作为当前收口前置；原协议代码保留。

SUP-03.3.R：Responses 协议模块只构造／传输／转换状态，通过受理回调连接原回执服务，不能访问业务存储、凭据或画布。后台原任务 ID 与可选私有 `query_endpoint` 在首次查询前写入原回执，两者不可被后续配置或回包覆盖；原凭据／provider scope 校验继续由原服务维护，原字段缺失时保留旧路径。当前配置的生成地址改变不能迫使已受理任务改查新路径或重投。后台处理中预览不交付成品归档；SSE 原分片兼容保留，未在此重写。原页面、跨账号和实际 main 中断验证见[集成记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#sup-03-3-responses)。

SUP-03.2 当前边界：`providers/openai_images.py` 只构造标准 Images／Agnes JSON 请求并执行原明确拒绝兼容规则，不导入 main、业务数据库、凭据或路径。原 `image_reference_preparation.py` 通过授权解析回调装配 image／mask；文件作用域只覆盖编辑 POST，后续 JSON 转换仍由素材服务完成。main 继续装配身份、能力、供应商分派和原共同结果服务；回执／权限／归档不搬进适配器。API 正常并行与原部门多 Key 冻结不变。实现和验证见[原集成记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#sup-03-2)。下方同日 SUP-02“部门方案待选”为此前时点，后续授权见 CURRENT。

SUP-02 更正：撤除本轮新增 API 限流／图片队列及面板，原 dispatch、回执、Gateway 与 Comfy 队列传输恢复原边界。只保留 `image_reference_preparation` 的授权输入副本、原 journal 素材摘要与任务详情显示；不覆盖原资产，不新增 API 并发门槛。在线上传就绪／失败处理和 composer 定位保留。部门多来源分配待负责人选择方案；已有来源绑定不等于动态分流。准确范围见[更正记录](docs/ops/PRODUCT-INTEGRATION-FIXES-2026-10-13.md#sup-02-no-throttle)。

在线历史小卡片使用 `media-preview` 和共享窗口组件。批量选择由历史记录维护，原 URL 供大图、下载和复用。Gateway 检查原媒体权限。预览端点维护冷构建并发、共享和缓存发布。历史写入归 `history_records`，沿用现有文档锁和单文件原子替换。历史查询在当前授权内处理在线页游标，SQLite 投影仍可重建。画布版本投影只缓存元数据，完整读写保留现有冲突及锁边界。`runtime/performance.py` 仅汇总运行计时，健康判断和任务派发分别由原组件维护。具体结果见[收敛记录](docs/ops/DEVELOPMENT-CONVERGENCE-2026-10-30.md#2026-11-05-历史画布与运行诊断perf1105)。

本地输入修复候选：`comfy-workflow-fields` 继续集中字段推断、输入来源映射、缺失/多余媒体校验和两类画布共享选项；`media_index` 仅选择连接来源，不重写图。`comfy_input_images` 只处理原上传接口收到的提交字节，不读取资产路径、不写原图、不管理权限或收费任务；线程内最多并行处理两张可选优化图，关闭时不解码。设置页只读加载与远端定义等待分离，超时不扩展到生成调用。经典视频输出单击内联播放，双击复用原大预览，普通图片预览行为保留。准确候选状态见[当前状态](docs/CURRENT_PROJECT_STATUS.md)。

图片编辑偏好由 `image-edit-preferences` 维护两类编辑器共用的浏览器本地笔刷尺寸，不保存图片、权限或业务数据；裁剪约束继续归原编辑器，仅预设选择基于原图边界重新适配。经典输出拖放沿用现有素材引用载荷，视频/音频进入原媒体输入节点，文本经 ComfyOutputs.text 读取完整正文后进入原提示词节点。读取失败不创建空节点，切换画布不接收旧异步结果；原结果、任务、授权及保存服务不另复制。节点/结果身份仍由原媒体保留器维护，播放替换和重绘不依赖封面元素的旧事件绑定。

首尾帧只在现有 comfy_workflow/ComfyWorkflowFields 内维护已核验的原生 MiniMaxH3ImageToVideo 契约：get_workflow 只读补全直接 LoadImage 的字段，服务端按配置/所选模式构图，授权继续检查实际启用的上传名；不猜测任意自定义图或改写模板。两类画布共用模式和来源绑定，只有提交快照中的可选端口被移除，仍经原任务链路。共享 studio-select 只改展示宽度，保留原 select 值/change 事件和画布移动收起行为。

2026.11.1管理员释放：CanvasTaskJournal.release_comfy_slot在原记录锁/原子JSON写入中记录queue_release，仅接受failed且recovery_required的Comfy旧任务，幂等且保留错误、prompt_id和结果。ComfyQueue用该标记从个人/本地名额统计排除并立即唤醒派发；真实远端队列仍计入算力容量，原任务续查保留。原管理员API验证系统角色，可信Gateway身份写处理人，复用现有审计；普通回执只暴露queue_released布尔，不暴露管理员ID。运行/平台排队仍使用原取消API，不另建任务账本或备份流程。

COMFY1103：ComfyClient只分类明确连接未建立（Requests ConnectTimeout/urllib3 NewConnectionError），原runner写failed/not_submitted并释放原Queue名额；回包丢失/重置等未知受理保持核对，绝不重发。GenerationTaskRepository复用public_comfy_task投影本人取消能力，TaskCenter经原owner-scoped取消API操作；经典节点只打开同一任务中心，两类画布不新增任务/保存器。输出DOM移除不改变服务器任务。历史未知回执不按宽泛错误字符串自动清理，生产定点处置与本地代码验证分开。


## 2026-11-02 只读集合查询与缓存维护

`history_query_index`是可删除重建的历史查询投影，不是新的业务数据库。Gateway启动/关闭`HistoryQueryCache`；原history分页在feature/resource门禁后尝试有效索引，源超过原解析缓存预算8MiB才启用；小历史继续原内存缓存。缺失/陈旧/不可读索引退回当前JSON，仅成功的JSON页触发后台维护。复用本次已解析的原始快照，最多一个构建且不排队，完成修订不重复构建；失败退避30秒，关闭等待当前构建。不定时扫描、不新增生成任务或业务写入器。

源修订变化即拒绝旧索引，旧cursor仍返回409；真正不可读的源仍503，不以缓存掩盖。索引发布复用document_lock和原子替换，所有读取关闭SQLite句柄后再释放同一锁；失败保留原件，未知目标文件不覆盖。索引不存归属授权，当前可见ID只在连接内存临时表参与计数和分页；原Gateway身份标注/权限过滤及collection_query契约共用。缓存位于CACHE_ROOT/queries/history-v1.sqlite3，含历史内容，按业务数据保护；`ENTERPRISE_HISTORY_QUERY_INDEX_ENABLED=false`重启Gateway可回退。增量维护和全量JSON写入优化尚未完成，校对工具继续可用。

`collection_query`只读取原history.json/asset_library.json并保存可丢弃的解析树/历史身份及条目位置查询，负责分页参数、排序和源修订游标；不写业务文件、缓存授权、调用生成或清理媒体。AUTH1103的LibraryLookup归原文件快照维护，沿用8MiB源缓存预算，超预算临时构建；保留重复/缺失ID、旧categories、显式空libraries与容器顺序。`db.asset_library_query_snapshot`在一个只读事务按用户授权找到保守候选，只补候选及目录容器归属，SQL按400项分批；不改变原ID→资源归属→最新旧item资源关联的优先级。`interceptors`继续原门禁，再将候选交给原filter_asset_library，授权后才计数/分页。旧完整GET、管理员、写入继续原asset_library_ownership_snapshot。当前本人授权很多、冷/超预算JSON、管理员及写入的规模成本仍存在；不新增表、事实源或授权缓存。

在线页、角色选择器三来源及两类画布整理侧栏共用原分页能力；失败保留卡片、选择与原cursor，409后刷新，不自动收费重提。`catalog=1`投影授权后的目录计数/封面；整理去重/撤销通过`item_id`或`match_url`精确查询定位。11-02 COLD1102将可选catalog扩展到原资产写入：归属登记、权限过滤及事件处理完成后才精简公开library及别名，保留操作结果item；旧调用和上游内部响应仍完整，不新建保存器。

`local_uploads`集中原命名/类型判断与轻量文件元数据读取；UPLOAD1102普通用户只探测当前授权的上传路径（限定原上传根，排除隐藏/越界路径），管理员用DirEntry扫描；原完整上传管理仍读尺寸/旁车。Gateway覆盖内部来源提示，上游仅提供画布输入参考，Gateway合并授权上传元数据后再次过滤/分页；旧上游完整包继续兼容，根不可读报503，不误显空库。不导入main到Gateway、不缓存授权或新建索引，读工作继续在原线程池。上传cursor仍为实时keyset，新增到游标前的项刷新可见，不是冻结快照。

WINDOW1102的`media-grid-window`只维护视口卡片、少量预留行、精确行占位和滚动/resize监听；不发送API、授予权限或保存数据。侧栏和角色选择器通过key/create/update/release回调复用它，各自保留分页、筛选、选择、键盘和原画布适配器。离屏/移除/关闭暂停媒体并撤掉src，不缓存离屏DOM；容器销毁断开Observer/监听。侧栏图像/视频/音频在同一响应式断点使用相同媒体高度，防止混合行定位漂移；选择器Home/End/方向键按已加载元数据索引定位再挂载。分页仍手动，不因滚动自动请求；元数据和浏览器缓存仍可增长。

企业规模验证区分三项：单页/视口资源体量，多账号当前权限，服务器并发处理成本。只读投影不得缓存授权或绕过原门禁；局部闭环ASGI测量不等于TCP/TLS、真实媒体、写入和50账号容量。已测一万资产时归属全读/过滤仍存在并发成本，后续按同一授权契约推进查询边界；不靠新增全局锁、通用插件或直接增加Worker掩盖该成本。

POST `/api/canvas-assets/context`只读本批图片的项目关系，复用`ResourceReferenceIndex`与原提取函数；Gateway每次重查画布归属，跳过通用POST任务/资源登记。关联失败不推进来源cursor；旧服务器404/405才回原索引，网络或权限错误不回退。COLD1102把同一遍历/去重/类型规则集中到`iter_canvas_media_entries`，图片URL轻读不构造完整资产记录、名称或ID，完整管理响应兼容。缓存有界、可重建；首次仍扫描画布。维护者同时验证当前授权、旧输入图保留及两类画布，不新增资产事实源。

运行维护者负责`runtime/child.py`的HTTP排空参数：明确停机后最多等待8秒仍未结束的HTTP请求，随后取消请求并进入原lifespan清理；现有监督器仍等待10秒并保留强停后备。正常请求超时、任务Journal和供应商受理恢复未改；不得把这项上限写成所有生命周期故障已解决，未知收费请求仍不得自动重提。

侧栏/选择器只通过既有画布缩略图帮助函数读取240/320px预览，目录封面96px；原URL与原始尺寸保留，明确复用/确认时才加载原图。侧栏重绘/关闭释放媒体源和本轮DOM监听；不新建缩略图、资源或保存服务。当前维护者维护查询/授权、原图尺寸和两类消费者契约，证据集中在[原收敛记录](docs/ops/DEVELOPMENT-CONVERGENCE-2026-10-30.md)。

## 2026-10-31 历史元数据与列表失败边界

`enterprise/history_records.py`只负责现有history.json的读取、追加和元数据删除，复用`local_json`跨进程document_lock/原子替换。Gateway在同一删除锁内校验原历史归属；模块不认识账号、不授予资源权限、不清理媒体，也不执行供应商。上游生成已成功但历史不可写时保留结果/原任务身份并返回warning，不以报错触发重复付费；未建立自动补档系统。原企业删除入口已保留字节，本批统一其读改写协调及原始兼容入口，不能将后者旧行为写成企业现网已复现。

画布列表上游只在内部返回不可读ID，Gateway按原归属转换成数量并移除ID，前端复用原加载/失败/重试状态；两类编辑器的节点和保存协议不变。索引/摘要仅是后续可重建查询投影，不取代授权或直接触发回收。维护者与定向证据见[收敛记录](docs/ops/DEVELOPMENT-CONVERGENCE-2026-10-30.md)。主目录已快进GitHub main，当前候选与预览仍独立。

## 2026-10-31 收口与服务器化的直接边界

当前文档只在CHAR1011开发候选维护；默认聊天旧检出、manual-acceptance运行副本、main和发行包分别记录。本轮已修智能画布冲突与资产批量删除的直接失败路径：两类画布复用同一canvas-conflict-draft会话草稿/UI与原版本API；素材删除先经原local_json/CAS提交目录，再清理库内副本，失败保留可恢复字节。未新建保存器或资源账本，跨介质中断恢复仍另列。团队服务器/桌面共享业务服务，操作系统凭据、启停、文件桥接留在适配层。模块提取只覆盖本次相关业务，不建立第二套资源/任务/保存事实源。角色/资产部门共享和PS回写仍按真实接口与生命周期推进，不因新侧栏存在宣称已完成。


## 2026-10-31 拖拽整理预览

`canvas-asset-shelf.js/css`集中维护库选择、目录请求、拖动来源与落点、取消和撤销。两类编辑器提供媒体列表、原插入能力及原节点拖动的预览/落下钩子；命中侧栏由编辑器恢复节点位置，未命中继续原移动，侧栏不改画布JSON。智能多图拆出收藏只恢复本次源项/临时节点，不用旧整页快照覆盖新任务结果。画布来源不新增副本，库内来源明确拖回才插入。

读写继续走原asset-library和Owner/资源授权；库选择仅展示Gateway已允许的目录，`reference_shelf_owner`不能替代授权。同账号不同库名支持多产品库，同账号同名复用；取消表单不写请求。图片/视频/音频共用原媒体分类和副本，整理显式`classify=false`。移动只改元数据，撤销收藏使用`keep_file=true`保留可能被画布引用的字节。没有新资源、任务、保存系统或共享策略；准确边界、责任和回退见[预览记录](docs/ops/ASSET-SHELF-PREVIEW-2026-10-31.md)。

## 2026-10-30 资源与本机保存收敛

`media_download`只处理不可信媒体GET的地址和连接，授权仍由interceptors维护；不改变已配置Comfy/供应商客户端。`media_response`只隔离可变媒体响应，不作用于应用HTML。`workflow_archive`只有用户工作流展开限额，不接管素材存储或发行包校验。

`local_json.document_lock`为原JSON读改写增加跨进程协调，继续使用原子替换；不是数据库/文件的通用事务。画布meta/touch/删除/恢复与管理员项目调整复用它。`canvas-conflict-draft`只提供冲突会话草稿及恢复UI，服务端仍走原画布API，两类画布没有第二个保存系统。适用版本和余项见[收敛记录](docs/ops/DEVELOPMENT-CONVERGENCE-2026-10-30.md)。

## 2026-10-27 本地保存与传输模块

`local_json`不识别用户、画布或任务，调用方传入已验证路径并保留现有锁；既有任务journal的受理/恢复写入不更换。`proxy_transport`不做授权、模型选择或任务重提，Gateway继续决定是否过滤响应，interceptors负责对话/素材归属。运行环境校验只读取原发行policy和锁文件，不维护第二份应用版本表。大文件上传目前按实际请求字节设256MiB总上限，Comfy/AI素材单文件50MiB；是有界缓冲，尚未宣称上传端到端零拷贝。

`canvas-save-navigation`只等待现有编辑器保存并决定是否执行返回动作；两类编辑器继续拥有草稿/冲突/重试语义。不是第二个保存器，不通过关闭页面时的异步请求冒充保存确认。

项目已独立演进，不再把 `main.py`、`static/` 或 `workflows/` 视为永远禁止修改的“上游覆盖区”。所有产品代码都可在明确需求、测试和迁移计划下修改；风险边界取决于职责、数据兼容性和发布影响。

## 2026-10-26 本地队列模块

`enterprise/comfy_queue.py`负责ComfyUI限额与公平派发；`comfy_queue_api.py`负责后台/个人API适配；原dispatch/journal负责输入、受理和重启边界，原Comfy恢复/取消负责已受理身份。`static/js/admin-comfy-queue.js`与对应CSS只负责管理视图，输出状态继续由canvas-comfy-tasks维护。main只组合这些模块及兼容原同步响应，不新增通用调度框架或改动其他供应商执行。

</details>

## 1. 常规修改区域

| 区域 | 主要职责 |
| --- | --- |
| `enterprise/` | Gateway、认证授权、管理、数据、Runtime、Release/Update、领域服务 |
| `enterprise-static/` | 企业登录、管理、个人中心和更新体验 |
| `enterprise/tests/` | 单元、集成、故障注入、浏览器和生命周期验证 |
| `docs/`、根目录权威文档 | 当前状态、架构、路线、ADR、实施与验收记录 |
| `.github/workflows/` | CI 检查与构建门禁 |

修改这些区域仍需遵守业务兼容、权限和数据迁移要求，不能因为它们是“企业目录”就降低审查强度。

## 2. 高影响区域

| 区域 | 主要风险 | 最低要求 |
| --- | --- | --- |
| `main.py` | 核心 API、业务生命周期、任务/资源数据 | 接口/任务/启动回归，说明数据兼容 |
| `static/` | 旧版视觉和交互、缓存、浏览器兼容 | 同尺寸视觉对照、关键交互与权限回归 |
| `workflows/`、Provider 适配 | 外部调用、费用、幂等、隐私 | 真实或受控沙箱闭环、超时/未知结果测试 |
| `enterprise/db.py`、`enterprise/migrations/` | schema、事务、恢复 | migration + backup/restore + failure injection |
| `enterprise/runtime/` | 进程所有权、重启、停机 | 生命周期、阻塞、断网、重启和状态恢复 |
| `enterprise/release/`、`enterprise/ops/update/`、`enterprise/update_api.py` | 安装和在线升级 | Manifest/哈希、源版本、恢复和权限测试 |
| `release/`、启动/停止脚本 | 客户安装和运维 | 可复现打包、原位升级、回滚说明 |

这些文件可以修改，但必须小步、可审查、可回滚；不得继续用“等待上游修复”作为阻断本项目演进的理由。

## 3. 不得提交的内容

- `enterprise.env` 或任何真实环境配置。
- API key、Token、Cookie、Authorization、私钥、真实密码。
- `API/.env`、客户日志原件、客户数据库和客户素材。
- `data/`、`assets/`、`output/`、本地缓存、Runtime state/log、临时诊断包。
- 本机 Python/Node 运行时、构建缓存和未批准的大型二进制。

测试夹具必须脱敏、最小化并可从仓库重建。

## 4. 领域放置原则

- HTTP/WebSocket 入口只做协议适配和调用编排，不承载越来越多业务判断。供应商改动按提交、查询、鉴权、错误处理的完整边界逐步提取；#156 图像目录/请求构造只是该边界的一部分。两类画布新增参数逻辑优先进入共用模块；不把每个小函数拆成独立框架。
- 授权放入可复用 Policy；UI、API、Worker、Update、MCP 使用同一语义。
- 业务命令放入 Application Service；数据库/文件/Provider 放入 Adapter 或 Repository。
- 资源字节与元数据分离；路径通过 Storage Adapter 解析。
- 任务受理、执行、对账和费用记录属于持久业务域，不使用进程内字典作为事实源。
- 新增表前先定义 schema version、升级、备份、恢复和旧版本兼容。
- C# 仅薄入口/系统交互，安装器编排；Python 共用业务/更新/迁移，不按应用版本复制实现。
- C6 `install_upgrade` 的离线维护复用共享单跳引擎；原生文件恢复必须核验原对象和作业，不用进度、锁龄或 PID 缺失授权接管。成功激活后的登记恢复不回退数据库。Windows 登记/包装进程解析在 `runtime/windows_install_registration.py`、`runtime/windows_setup_source.py`，请求暂停在跨平台 `runtime/install_maintenance.py`。
- `install_upgrade_support`仅负责旧维护缓存的只读观察与分类，不写登记、不调度升级或执行旧安装器。`install_upgrade`在完整来源/身份校验后决定能否重建，沿用原四文件计划、保留对象与恢复；目标发布/最终登记仍用严格验证。Setup只呈现状态和编排，不另建修复引擎。安装维护开发者同时维护分类、竞态/占用/恢复测试及Wiki契约，发行维护者核验实际Setup和登记时序。
- Windows Registry、Job Object、KnownFolder、文件 handle 及安装/卸载 GUI 是平台适配能力；业务模型、API、权限、Repository、Storage Adapter 及数据恢复契约应跨部署形态复用。不得给核心业务新增固定盘符或桌面交互前置。Linux/服务器支持须以依赖调查和真实运行验证判断，不能仅凭接口分层宣称完成。
- `tools/check_docs.py` 是只读开发检查，不是 Runtime；文档整改不夹带产品权限或迁移改动。

### 4.1 低耦合、高内聚的落实方式（2026-10-24）

- 以业务职责组织模块：页面负责呈现和交互，入口负责协议适配，对应领域服务负责业务规则，存储和供应商适配负责各自外部边界。共享行为由明确接口复用，不由页面脚本跨模块修改状态或直接决定权限/费用。
- 新需求先指出涉及哪些模块、现有接口及直接影响面；相关逻辑集中维护，避免组织、凭据、费用、任务和画布渲染继续混入同一大函数或依赖隐式全局状态。
- 修改旧代码时整理与本任务直接相关的完整职责边界，并覆盖受影响调用方；不为本轮功能预建框架、任意拆碎文件或进行无关全仓重构。
- 页面改动进入既有主题和组件体系，先在固定开发预览中与负责人确认效果；未验收的交互修订保持本地，不借正式发版开展试错。

### 4.2 持续新增功能的架构边界（2026-10-28）

- 本次网站/平台客户端与角色造型室评估见 [架构专项评估](ARCHITECTURE.md#71-2026-10-28-持续迭代网站与客户端专项评估)。现有模块化单体方向继续有效，文档中的模块规划不能冒充已完成的代码解耦。
- 新增复杂功能在原PR说明中交代领域归属、唯一数据源、现有素材/任务/API复用、权限与版本兼容、必要验证，不增加独立审批或第二份任务表。功能开发者维护边界及契约，评审者核对真实依赖，负责人确认产品效果。
- 角色造型室由独立UI/编辑会话、角色服务/仓储与能力适配组成；两类画布只接明确的素材选择、节点/组创建、任务详情等接口。禁止将整个新编辑器继续放入canvas.js/smart-canvas.js，或另建角色专用任务事实源。
- 既有单实例JSON锁和内存调度不具备分布式互斥语义；多实例必须先解决共享任务领取、恢复和事件协调。多客户端保存先验证版本冲突，不以自动提高基线重试旧快照替代冲突处理。
- 浏览器与平台客户端共用业务API、服务端权限和资源身份。桌面壳只增加受限文件/下载/缓存等本机能力；Windows服务启动/安装入口不等于已具备员工客户端。
- 新界面只展示真实可用的处理能力。人像精修、塑形、换装和语音须分别验证引擎/模型及预览/生成效果，不能用无实际处理的参数控件充当完整功能。
- 创建/导入由独立`character-creation-view`与`character-creation-task`承担：前者呈现流程，后者仅缓存本人回执并调用原图片任务；角色服务只校验/保存引用和创建去重，禁止在前端保存密钥、在角色仓储调度供应商，或在查询失败后自动重新提交收费请求。
- 本地角色库已按上述边界落在`character_api.py`→`characters.py`→`character_repository.py`；共用角色会话、`character-library-view`展示、`character-carousel`控制与独立预览渲染器，经`selection/insert`适配器连接原画布。个人元数据只写DATA_ROOT，使用原`local_json`和版本比较；原子写入不代表多进程事务。2026-10-29按负责人要求迁入解析后的前端预览模块，原站打包启动/监控/API不接入；代码及模型/参考内容的来源和正式分发限制单独登记，不混入Three的MIT许可。实际实现及未完成生命周期见[架构7.6](ARCHITECTURE.md#76-2026-10-28-角色库本地实现与资源复用)。

## 5. 临时产物与清理

构建、下载资产、安装副本和诊断原件集中到项目 artifact 根或受管工作区，不散落盘符根目录。清理前核验绝对目标、归属、进程/指针/恢复作业引用；只处理本项目拥有且可删除的对象。其他项目、用户素材、真实数据库与有效备份不能因“整理目录”删除。

## 6. 历史来源

`docs/upstream/` 记录截至 2026.07.6 的历史来源和同步审计。它不再规定文件修改权限，也不要求后续 PR 执行上游 merge/rebase/sync。若未来引入第三方代码更新，应作为新的依赖升级任务，明确许可证、差异、测试和回滚。

## 7. 变更前检查

1. 任务属于哪个固定路线阶段？前置阶段是否完成？
2. 当前 Base/Head/PR 是否与任务一致？
3. 是否改变 schema、资源标识、任务状态或权限语义？
4. 现有客户如何升级，失败如何恢复？
5. 需要哪些自动测试、故障注入和人工验证？
6. 是否错误地把分支、Release 或单设备结果写成主线/生产事实？

C7 `ops/update/sequence.py` 只协调已声明路径，逐跳消费共享 MVP 与 C6 原生对象事务；数据库操作仍由版本化引擎实施，原生注册表更新只在 `runtime/windows_install_registration.py` 中操作已核验本实例 DisplayVersion。恢复/暂停标记不授权删除客户数据，进度状态不授权跳步或恢复旧快照。源码与限定证据见 [C7 记录](docs/ops/ONLINE-UPGRADE-SEQUENCE-2026-10-12.md)。

2026-10-15 前端增量约束：沿用当前页面的主题变量、字体、圆角、面板、按钮和交互层级。新的文本结果视图与已有日志/错误详情保持一致，设置页和两类画布共用 static/css/comfy-outputs.css；不得以临时原生控件、散落硬编码样式另立视觉体系。页面/交互变更先告知负责人方案，再按实际页面路径验收。

2026-10-20 已批准候选的限定增量：`install_database_preparation` 只为 C6 离线升级处理 WAL=0、SHM=32768 的既有成对残留。只读资格与写连接分开，实际 SQLite 处理由原 `install_upgrade` 计划、kernel lease 和启动 fence 保护，并在 SQLite 互斥内重新核验；默认生命周期检查仍拒绝旁路文件。非空 WAL、journal、未知对象/锁与不能证明一致性的状态继续阻断，不手工删除日志、不恢复旧数据库、不替代版本化迁移。新能力以候选 PR 为准，不视为正式 v2026.10.3 已具备。

## 2026-10-29 角色编辑与分类资产

`character-editor-view`维护三栏界面、编辑历史与当前图片；`character-assets-view`维护类别和预览，`character-design`维护纯词汇/构图规则；`character-image-action`只适配原图片任务与显式采用，创建/编辑/类别回执按账号分离。Studio仍为资料保存/上传/画布适配的唯一编排入口。服务端`character_design`只验证参数结构，`characters`重查媒体和版本，Repository原子保存；不复制权限、素材存储或任务事实源。前端维护者同步两类画布接线、主题与任务边界，领域维护者维护兼容/授权/冲突测试；实时预览和音色未接入时必须明确说明，不能仅提供控件即宣称实现。详见[实施记录](docs/ops/CHARACTER-EDITOR-ASSETS-2026-10-29.md)。


2026-10-30续修边界：`character-retouch-preview.js`负责本地预览生命周期和参数，编辑器负责原图/像素保存及异步草稿一致性；`character-asset-batch.js`只串行编排原图片回执，未知中断不自动重提；`character-voice-view.js`管理试听与采用。服务端`character_voice_tasks.py`复用共享journal/dispatcher、凭据绑定及原媒体授权；`character_media.py`仅解析规范、真实存在的公开内置角色图片，供main的JSON/multipart参考图转换共用，通用资源删除逻辑不接入此解析器。schema1可选`design.preview_source`及`voice.url`独立授权，无SQLite迁移。原预览资源完整随包，开发机已验证像素保存、主题/窄窗口及真实兼容语音；资产流程与剩余效果边界见[本轮记录](docs/ops/CHARACTER-EDITOR-ASSETS-2026-10-29.md)，不将本地检查写成正式发行或参考站私有算法一致。

2026-10-30工作台续修：原预览引擎输出已检测人脸框只读信息，`character-retouch-preview.js`按公开模块802379计算显示取景，`character-editor-view.js`仅消费变换并呈现渐隐/模糊。显示变换不进入导出像素或业务数据，无额外推理、任务接口或凭据依赖；原接口与回执语义保持原边界。

角色库完整入口修复：`CharacterLibraryView.resetHome/clearFilters`仅管理展示与筛选，普通工具栏打开恢复完整轮播；Studio保留脏草稿和创建/任务恢复上下文。相邻选中变化不销毁人体，轮播重建及关闭统一释放。角色资料、媒体权限和原任务账本不因展示重置改写。

角色导入资产选择由`character-asset-picker.js/css`独立负责：只读取现有已授权的画布索引、生成历史、保存素材和登记上传，管理当前选择/项目过滤/排序并向宿主返回确认图片。`character-creation-view`负责入口返回目的地及后续导入确认，Studio仍负责原会话；选择器不保存角色、不调用供应商、不复制素材/权限服务。未知项目关联不猜测为当前项目，取消后迟到读取不能复活页面；完整资产管理写入另属独立增量。
