# 妈妈专属记忆（astrbot_plugin_mama_memory）

为 AstrBot 4.29.3 独立开发的人格、设定、语义检索与长期生活记忆插件。

> 插件显示名称为「妈妈专属记忆」；内部插件标识 `astrbot_plugin_mama_memory`（v1.3.0 起由 `astrbot_plugin_suzhiwan_memory` 更名）。数据目录、配置文件名与 API 路由前缀均随插件名变为 `astrbot_plugin_mama_memory`，升级时需迁移旧数据与配置并移除旧插件目录。

当前版本：`1.3.0`（插件标识更名为 `astrbot_plugin_mama_memory`；管理页统一视觉规范与线性 SVG 图标；保留 1.2.5 的 `_pending_event_checks` 清理，兼容 Story 1.3.0）。

### v1.3.0 更新说明（改名 + 管理页视觉统一）
- **插件标识改名**：`astrbot_plugin_suzhiwan_memory` → `astrbot_plugin_mama_memory`；`metadata.yaml`、`__init__.py`、`core/constants.py`、API 路由前缀、测试与文档同步更新；不保留双名兼容。
- **升级迁移**：把旧数据目录 `data/plugin_data/astrbot_plugin_suzhiwan_memory` 改名为 `data/plugin_data/astrbot_plugin_mama_memory`（或停服后复制），把旧配置 `data/config/astrbot_plugin_suzhiwan_memory_config.json` 复制为 `data/config/astrbot_plugin_mama_memory_config.json`，并移除旧插件目录，避免同一插件被加载两次。
- **管理页统一视觉规范**：与妈妈的故事共用银镜霁蓝 token（浅色基准 + 深色媒体查询），统一字体/字号/字重/行高、圆角/阴影/边框/间距、按钮/输入框/下拉框/标签/弹窗、状态色、加载/成功/警告/错误反馈、空状态与响应式断点（1050/860/720/480）。
- **统一线性 SVG 图标**：24×24 viewBox、1.75 描边、圆头圆角、currentColor，内联 `<symbol>` 雪碧图；侧栏 6 项导航、刷新/保存/弹窗/toast/重要度星级/警告提示全部改用线性 SVG；品牌图标为圆角渐变 tile（星芒 + 倾斜星轨），并作为页面 favicon 内联。
- **反馈升级**：toast 支持 success/warn/error/info 图标提示；刷新、保存设置等按钮增加加载态；弹窗区分普通信息与危险确认（危险态图标与按钮变红）。
- 后端接口、数据库结构与页面既有 ID/交互逻辑保持不变。

上一版 `1.2.4`：修复日记误当当前场景重演：日记注入带时间并标明「前情回顾·已发生，禁止重演」，单轮最多注入 2 条日记；主动事件改为回复后模型复核确认实际发生才标记 triggered，单纯的注入/提及不再推进事件状态；兼容 Story 1.2.3。

上一版 `1.2.3`：银镜霁蓝界面、日记页边批注与批注清理、与 Story 1.2.3 搭配；日记整篇默认已知并在页面正确显示，写入后立即进入设定索引；新建剧本为空白草稿，列表/详情不再被文档区内容覆盖，自动同步只跟随已启用剧本。

历史版本 `0.4.13`（两项功能）。① **可编辑的「当前时间线」**：`session_state` 新增 `timeline_text` 列，管理页「当前剧情状态」多一个「当前时间线」输入框，每轮随「## 当前剧情与知情状态」注入为 `- 当前时间线：…`（仍走 MEM_BLOCK，不影响前缀缓存）；同时把 worldview 锚点里过时的「现在是两人的第一次正式见面……」改成历史背景陈述，并注明「当前进度以时间线 / 场景 / 摘要为准」。② **主线进度三格（上一件 / 现在 / 下一件）**：每轮注入后把本轮实际注入的事件名或「未知事件」写入 `session_state.progress_json`（上一件 = 上一轮的「现在」），下一件用纯读取的 `proactive_events()` 预告；管理页新增「主线进度」三格卡片，QQ 指令 `szw_events`（管理员）可查看文字版。不改事件状态机、不改随机事件调度。逐项见 `CHANGED_FILES_v0.4.13.md`，测试见 `tests/test_v0413_fixes.py`。

上一版 `0.4.12`（三项维护，不改数据库结构与记忆数据）。① 新增 `reply_char_limit`（默认 120，0 = 不限制）：在每轮末尾的「表达格式（每轮必须遵守）」里追加「篇幅（硬性）」一条，整条回复连（）内动作与全部台词合计不超过上限，超出只删减括号描写；② 「可能的发展」事件候选模板去掉「转学」「剪发」等未发生主线节点的点名，改为「尚未发生的主线节点（包括其后继事件）不得提前提及、暗示或当成已定事实」，保留「只围绕 1 条、不串联抢跑」；③ 新增 `free_play_mode`（default / weak / off）控制本轮无事件时「临场自由空间」的文案强度：default 保持原样，weak 只自然接话、不跳时间、不追加新行程，off 不注入该块。逐项修改见 `CHANGED_FILES_v0.4.12.md`，测试见 `tests/test_v0412_fixes.py`。

上一版 `0.4.11`（P1-0 基础层）：本轮不新增用户可见指令，而是把记忆插件升级为具备**身份校验、租户隔离、稳定服务契约与审批存储基础**的独立服务：新增 `core/identity.py`、`core/caller_boundary.py`、`core/service.py`、`core/proposal.py`、`core/candidate.py`；Schema 3 → 4（`memories.tenant_key`、`documents.tenant_key`、`document_versions.actor` + 五张新表）；`MemoryService` 全部接口按契约返回统一信封；四份基础人设仍全局唯一；TEST 默认不读正式内容。迁移只对显式指定的数据库副本执行，本轮未触碰正式数据库。`0.4.9` 原说明：在 v0.4.8-fix 基线上新增 **前缀缓存优化（`prefix_cache_mode`，默认开启）**：① 将随剧情动态变化的 `_plot_block`（`current_scene`、`plot_summary`、`updated_at`）从 `CORE_BLOCK` 移入 `MEM_BLOCK`，确保 `req.system_prompt` 中的 `CORE_BLOCK` 100% 静态稳定；② 通过 AstrBot 4.29.3 `TextPart(...).mark_as_temp()` 将 `MEM_BLOCK` 注入 `req.extra_user_content_parts`（附 `<szw_runtime_context>` 非对话声明），不改 `req.prompt`、不写入持久化对话历史；③ `_inject_temp_memory_part` 具备局部异常处理与明确日志诊断，失败或关闭 `prefix_cache_mode` 时自动回退旧模式注入完整 `result.text`，不丢失动态记忆。数据库结构、记忆提取规则、事件池调度规则、知情授权与记忆正文均未改动。逐项修改见 `CHANGED_FILES_v0.4.9.md`，测试见 `TEST_REPORT_v0.4.9.md`。

上一版 `0.4.8-fix` 说明：在 v0.4.8 基础上只修两处：①**重复写入同一份正文不再被当成修改**——`update_memory()` 会逐字段比较库里的旧值，值没变就不推进 `update_seq`（空串与 `NULL`、`1` 与 `True`、`"3"` 与 `3` 都视为相同；确认/归档/撤销/软删除仍然完全不碰序号）；②**历史记忆的新增顺序与更新顺序分开显示**——`create_seq` 为空但升级后确实被改过的旧记录，同时显示「历史记录」和「已修改」，「最近更新」按它的 `update_seq` 正常排序，页面提示文案区分「新增顺序未知 / 更新顺序已知 / 两者都未知」三种情况，且绝不回填 `create_seq`、绝不用现实时间推算。本版是 v0.4.7-fix 之上的小范围定点维护：**记忆库新增顺序与更新记录排序**——记忆新增时分配持久递增的「新增序号」，内容被实际修改时推进独立的「更新序号」（确认、归档、撤销、软删除、查看、筛选都不改序号）；记忆库筛选区新增排序选择器（重要度默认 / 最新新增 / 最早新增 / 最近更新 / 最早更新），列表对旧版本遗留、无序号的行标注「历史记录」并统一排在末尾，对新增后被改过的行标注「已修改」。序号存于 `memories.create_seq / update_seq` 两列，计数器存于 `schema_meta`，重启不重置、迁移不丢失，且完全不使用现实时间。主动事件、提取策略、提示词、知情授权、时间解耦、记忆正文与历史数据均未改动。逐项修改见 `CHANGED_FILES_v0.4.8-fix.md`，测试见 `TEST_REPORT.md`。

上一版 `0.4.7` 的三处维护（主动事件修复、记忆提取省 Token、记忆与现实时间解耦）保持有效：冷却配置 0 不再被改写，关闭主动事件后彻底不注入；自动提取默认关闭，默认最小间隔 600 秒、每小时最多 6 次、累计 5 条才组批调用；新建/更新记忆不再写入现实时间，旧库历史时间字段原样保留。

它不依赖 LivingMemory、Tavern、外部云向量数据库，也不修改 AstrBot 核心源码。核心人格每轮强制注入；动态记忆先检索、再按「角色知情权限」过滤，最后才进入提示词。

## 1. 能力范围

- **核心人格独立保存**：从现有 AstrBot Persona 原样导出的 `assets/persona_core.md`（7229 字，SHA-256 `2245e80a...d34da`），首次运行复制到插件数据目录，之后可单独编辑、导入、版本恢复。
- **固定设定**：世界观、人物关系、表达格式三个可编辑文档；支持导入外部 `.txt/.md`，原文保存、不改写、计算哈希、保留版本。
- **文档更新导入（v0.3.8）**：在文档操作区选新的 `.txt` 直接替换当前文档正文；保留文档 ID、标题、文件路径、分类与权限，不产生重复文档；更新前内容自动进入历史版本；切片与向量全部成功后才提交，失败保留原文档与原索引。
- **详细设定检索（v0.3.0）**：导入的详细档案（人物关系、家庭规则、开放事件池、人格心理等）按标题+段落独立切片，用同一 `bge-m3` 生成 1024 维向量，存于独立 `setting_chunks` 表；每轮按当前话题检索 top-k 片段（默认 3 条、900 字独立预算），与动态记忆、固定注入互不挤占。修改文档只重建该文档索引，启动时后台增量、不阻塞对话。
- **设定知情权限（v0.3.0 / v0.4.0）**：用户可见的文档策略只有 `known`（框架已知）与 `gated`（需授权），`auto` 只是导入时的解析器；片段状态 `inherit/known/gated/cues` 保留在库里，其中 `cues` 在界面上并入「需授权」展示。`gated` 片段在代码层被丢弃（不注入、不摘要、不扩展相邻片段），`cues` 只注入可观察迹象并要求不要断言原因；授权动作写审计表。
- **剧情结束自动解锁（v0.4.0）**：剧情结束时接收信号（`mama_story` 显式上报、后台 inbox、`/szw_plot_end` 命令或管理页补录四通道），把剧情文本按 600 字切成最多 8 段，用 `bge-m3` 在「需授权」片段中召回候选（单档案 ≤4、全局 ≤30），再由当前会话模型逐条判定；解锁要求「引文是剧情原文子串」且「事实复述与片段字面重合 ≥0.35」，只凭宽泛语义相似不会解锁。解锁以 `(档案, 同文片段组)` 为单位整组写入，避免下次重建被保守规则降回 `gated`；每轮锁 `run_key` 幂等，失败不改授权，`/unlocks/revoke` 可按轮回退。事件池片段默认不参与。
- **开放事件池状态机（v0.3.0）**：未识别到触发条件的事件标 `needs_review`；只有 `untriggered/conditions_met` 能作为「尚未发生」的剧情候选，`happened/finished` 不再作为候选；非法状态迁移直接拒绝。
- **语义知识库**：本地 Ollama `bge-m3`（`/api/embed`，1024 维，运行时校验）；SQLite 持久化向量，NumPy 内存矩阵；向量 + 关键词混合检索（0.75 余弦 + 0.25 关键词），去重、阈值、条数限制。
- **动态长期记忆**：后台用当前会话的 DeepSeek（或指定 provider）从对话批量提取；插件负责分类校验、置信度归一化、去重、冲突更新；v0.4.7 起不再按现实时间记录创建/更新时间，也不再按 TTL 自动归档。
- **角色知情权限**：区分客观事实、角色已知、观察/推测；检索命中不等于角色知情；每条记忆记录来源消息、知情状态、可信度、是否长期有效。
- **记忆更新**：完全相同或字面高度相似的内容合并；自动合并只增加证据，不提升角色知情权限；状态变化时旧记忆 `superseded`，新记忆 `supersedes_id` 指向旧记忆，历史保留；删除是软删除，可撤销。
- **记忆库排序（v0.4.8）**：除「重要度」外可按「最新新增 / 最早新增 / 最近更新 / 最早更新」查看；顺序来自持久化的内部序号（`create_seq` / `update_seq`），与系统时间无关。旧版本遗留、没有序号的行显示「历史记录」并排在末尾，不会被伪造成新记忆；新增后又被改过的行显示「已修改」。
- **真实性保护（v0.2.1）**：提示词 + 插件代码双层拦截梦境、假设、玩笑、试探、虚构剧情和未发生计划；反复/多次做梦可作为真实做梦经历保存，梦境内容不会被写成现实；假设判断不依赖模型分类；剧情标记不再覆盖梦境/玩笑/反事实保护；管理页面编辑 content 同样重新执行护栏。
- **知情权限（v0.2.1）**：自动合并只保留原知情状态；普通 `update` 明确拒绝 `knowledge_status`；所有知情变化统一走 `grant_knowledge`，状态更新与 `knowledge_events` 审计在同一事务中提交。
- **Persona 隔离（v0.2.0）**：默认要求 AstrBot 当前 Persona ID 等于目标 ID；缺失 Persona ID 时安全跳过，owner 模式也不再绕过人格校验。
- **管理页面**：总览、人格设定、记忆库、知情权限、检索与注入、设置与备份六个页签；支持测试 BGE-M3、测试语义检索、查看检索/提取日志、预览最终注入文本。
- **备份恢复**：SQLite 一致性快照 + 人格原文 + `settings.json` 打成 ZIP；恢复前自动再备份当前状态。

## 2. 环境要求

| 项 | 要求 |
|---|---|
| AstrBot | 4.29.3（已在 4.29.3 上核查真实插件 API） |
| Python | 3.12 |
| 系统 | Windows 10（当前验证环境） |
| 对话模型 | DeepSeek（AstrBot 当前会话 provider，或单独指定） |
| Embedding | 本地 Ollama，`http://127.0.0.1:11434` |
| Embedding 模型 | `bge-m3`（已安装 `bge-m3:latest`；不会自动下载其他模型） |
| 向量维度 | 1024，运行时校验；不匹配会明确报错并降级 |

依赖：`aiohttp`、`numpy`。AstrBot 运行时通常已自带；如需手动安装：

```powershell
python -m pip install -r requirements.txt
```

## 3. 安装

**先备份，再安装。不要删除或覆盖现有 LivingMemory、知识库、Persona 数据。**

1. 关闭 AstrBot（由你手动操作；安装过程不会自动重启）。
2. 备份 `<ASTRBOT_ROOT>\data` 中至少以下内容：
   - `data_v4.db`（Persona / 会话配置）
   - `kb.db`（现有知识库）
   - `plugin_data\astrbot_plugin_livingmemory`（如果存在）
3. 将本目录整体复制到：
   ```text
   <ASTRBOT_ROOT>\data\plugins\astrbot_plugin_mama_memory
   ```
   最终应存在：
   ```text
   <ASTRBOT_ROOT>\data\plugins\astrbot_plugin_mama_memory\main.py
   <ASTRBOT_ROOT>\data\plugins\astrbot_plugin_mama_memory\metadata.yaml
   ```
4. 确认 Ollama 正在运行，且模型可用：
   ```powershell
   ollama list
   curl http://127.0.0.1:11434/api/embed -d '{\"model\":\"bge-m3\",\"input\":[\"测试\"]}'
   ```
5. 由你启动 AstrBot，进入 WebUI → 插件 → 「妈妈专属记忆」→ 管理页面。
6. 在「总览」点「测试 BGE-M3」，确认 `1024` 维正常。
7. 在「设置与备份」确认 `owner_ids` 为 `1035014622`，先点「立即备份」。

也可以直接使用发布 ZIP：解压后应得到 `astrbot_plugin_mama_memory/` 文件夹，再放入 `data/plugins/`。

## 4. 配置

配置文件：`_conf_schema.json`（AstrBot WebUI 插件配置）与数据目录下的 `settings.json`（管理页面运行期覆盖）。页面保存的值优先于插件配置。

### 作用域与安全

| 键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关；关闭后不注入、不提取，数据保留 |
| `owner_ids` | `1035014622` | 允许的 QQ 号，逗号分隔；留空表示不限制，不建议 |
| `scope_mode` | `owner` | `owner` / `persona` / `owner_and_persona` / `all`；除显式关闭人格过滤外，所有模式都校验目标 Persona |
| `persona_filter_enabled` | `true` | 是否要求 AstrBot 人格 ID 匹配；默认开启 |
| `persona_id` | `苏知晚` | **目标 Persona ID**，不是显示名；必须与 AstrBot Persona 的 ID 一致 |
| `allow_unknown_persona` | `false` | 无法取得 Persona ID 时是否仍生效；默认关闭，安全跳过 |
| `inject_in_group` | `false` | 群聊是否注入；默认关闭，避免私密记忆泄露 |
| `learn_in_group` | `false` | 群聊是否提取；默认关闭 |

### 注入预算

| 键 | 默认 | 说明 |
|---|---|---|
| `max_memories` | `6` | 每轮最多注入几条长期记忆 |
| `min_score` | `0.48` | 混合检索阈值；无关文本通常约 0.34，相关示例约 0.57 |
| `memory_char_budget` | `900` | 长期记忆字数上限 |
| `core_char_budget` | `12000` | 核心人格注入上限（不改原文） |
| `setting_char_budget` | `2500` | 固定锚点（世界观 / 人物关系 / 表达格式）上限；导入档案不再走这一层 |
| `history_char_budget` | `500` | 必要历史事件上限 |
| `dedupe_existing_persona` | `true` | 检测到 AstrBot Persona 已是同一份人格时跳过重复核心块 |
| `format_guard` | `true` | 每轮强调全角括号动作、台词不加引号 |

### 详细设定检索（v0.3.0）

| 键 | 默认 | 说明 |
|---|---|---|
| `setting_index_enabled` | `true` | 是否为导入档案建立独立索引 |
| `setting_retrieval_enabled` | `true` | 是否按话题检索详细设定 |
| `setting_top_k` | `3` | 每轮最多注入几个片段 |
| `setting_min_score` | `0.42` | 片段相似度阈值 |
| `setting_retrieval_char_budget` | `900` | 详细设定层独立预算（不挤占固定层） |
| `setting_event_char_budget` | `300` | 「尚未发生」事件候选预算 |
| `setting_chunk_chars` | `480` | 单片段最大字符数 |
| `auto_unlock_enabled` | `true` | 剧情结束后是否自动解锁需授权片段 |
| `auto_unlock_min_score` | `0.42` | 解锁召回相似度阈值（只是召回门槛） |
| `auto_unlock_per_doc` | `4` | 单档案每轮候选上限 |
| `auto_unlock_max_candidates` | `30` | 每轮候选总上限 |
| `auto_unlock_max_per_run` | `12` | 每轮最多解锁多少组片段 |
| `auto_unlock_min_overlap` | `0.35` | 判定复述与片段的字面重合下限 |
| `auto_unlock_include_event_pool` | `false` | 事件池片段是否参与自动解锁 |
| `auto_unlock_judge_timeout` | `60` | 单次判定超时（秒） |

使用步骤：

1. 「人格设定」导入四份档案（类型可选「导入设定」或「开放事件池」，原文原样保存）；
2. 打开「检索与注入」，确认设定文档数/片段数/向量数 > 0，必要时点「重建全部索引」；
3. 回到「人格设定」，逐份设置知情策略：界面上只有「框架已知」和「需授权」两种。导入的档案（`auto`）默认落在「需授权」，暂不注入，等剧情里真正提到后自动解锁；要立刻整体启用就点「整篇设为已知」；
4. 在「检索与注入」用一句真实对话生成预览，检查「详细设定检索明细」里每条片段是「已注入」还是「权限不足」。

剧情结束后的自动解锁（v0.4.0）：默认由「妈妈的故事」在剧情结束时上报信号（也可在「检索与注入 → 剧情解锁」粘贴剧情文本手动补录，或在聊天里执行 `/szw_plot_end <剧情ID>`）。解锁只作用于剧情里实际出现/提到的片段，判错的可以在同一面板「回退」那一次解锁。要临时关掉自动解锁，把配置项 `auto_unlock_enabled` 设为 false 即可。

更新已有档案（v0.3.8）：在「人格设定」左侧选中档案 → 编辑器底部「更新导入」→ 选择新版 `.txt` → 核对预览后确认。更新后文档 ID、标题、路径、分类与权限不变；若该档案是「整篇设为已知」，更新后仍保持已知；逐片段单独授权会按既有规则降级并写入授权日志（可在「检索与注入」查看）。更新后新写入的段落回到「需授权」，等下一次剧情提到。更新失败会在弹窗中给出原因，旧正文与旧索引保持可用。

### 提取

| 键 | 默认 | 说明 |
|---|---|---|
| `extraction_enabled` | `false` | 后台提取总开关；关闭时完全不调用模型 |
| `extraction_provider_id` | `""` | 留空用当前会话 provider；可填 AstrBot provider ID |
| `extraction_min_interval` | `600` | 同一会话两次调用最小间隔秒数；默认 10 分钟 |
| `extraction_max_per_hour` | `6` | 每会话每小时模型调用上限；0 不限 |
| `extraction_batch_size` | `5` | 累计多少条合格对话才组批调用一次；1–20 |
| `extraction_max_retries` | `1` | 单批解析失败最多重试次数；上限 2 |
| `extraction_timeout` | `60` | 后台提取超时，不影响聊天 |

批量提取只在下一条活跃消息到来、且累计达到 `extraction_batch_size` 时触发；不足阈值时只在内存里保留待处理状态，不发起任何定时后台调用。被最小间隔或每小时上限拦下时，候选退回待处理，不消耗模型调用。

### Embedding 与生命周期

| 键 | 默认 | 说明 |
|---|---|---|
| `embedding_url` | `http://127.0.0.1:11434` | Ollama 地址 |
| `embedding_model` | `bge-m3` | 只接受 `bge-m3` / `bge-m3:latest` |
| `embedding_dim` | `1024` | 运行时校验 |
| `embedding_timeout` | `8` | 超时后降级，不阻断聊天 |
| `keyword_fallback` | `true` | Ollama 不可用时关键词检索 |
| `temporary_ttl_hours` | `24` | 历史配置项；v0.4.7 起不再据此生成到期时间 |
| `observation_ttl_days` | `14` | 历史配置项；v0.4.7 起不再据此生成到期时间 |
| `backup_keep` | `10` | 保留备份数量 |

## 5. 数据目录

默认：

```text
<ASTRBOT_ROOT>\data\plugin_data\astrbot_plugin_mama_memory\
├─ memory.db                 # SQLite：文档、记忆、切片、历史、日志、任务、会话状态
├─ settings.json             # 管理页面运行期覆盖（可不存在）
├─ persona\
│  ├─ core_persona.md        # 核心人格原文
│  └─ imported\              # 导入设定原文
├─ backups\                  # backup_*.zip
├─ logs\
└─ exports\
```

开发/测试可用环境变量 `SUZHIWAN_DATA_DIR` 指向独立目录，避免污染正式数据：

```powershell
$env:SUZHIWAN_DATA_DIR = "C:\temp\szw-test"
```

`memory.db` 主要表：

- `documents` / `document_versions`：人格与设定文档、版本
- `setting_chunks`：详细设定片段与 1024 维向量（v0.3.0）
- `setting_index_meta`：每文档索引状态、内容哈希、片段/向量数（v0.3.0）
- `setting_knowledge_events`：设定层知情授权审计（v0.3.0）
- `memories`：记忆主表（内容、分类、来源、知情、可信度、有效期、状态）
- `memory_chunks`：向量切片（文本、float32 BLOB、维度）
- `memory_history`：修改历史
- `knowledge_events`：知情状态变更
- `retrieval_logs`：每轮检索与最终注入
- `extraction_logs` / `extraction_jobs`：提取日志与幂等队列
- `session_state`：当前剧情/场景
- `rate_limits`：限流

## 6. 记忆模型

### 分类

`habit` 长期习惯、`preference` 长期喜好、`experience` 人物经历、`relationship` 人际关系、`shared_event` 重要共同事件、`long_term_intent` 明确长期意愿、`temporary_state` 临时状态、`unconfirmed` 待确认。

### 知情状态

- `told`：伽伽亲口告诉苏知晚
- `witnessed`：苏知晚亲眼所见/亲耳所闻
- `confirmed`：已确认
- `inferred`：苏知晚推测，尚未确认
- `unknown`：客观事实，苏知晚不知道

### 确认状态

`confirmed` 已确认、`observation` 暂存观察、`pending` 待确认。

### 注入规则

1. 核心人格（最高优先级，始终注入；不依赖检索）
2. 当前剧情与知情状态
3. 与当前对话相关的长期记忆
4. 必要历史事件

过滤规则：

- `told/witnessed/confirmed` + `confirmed` → 「你已知的长期记忆」
- `inferred` / `observation` / `pending` + 有 `observable_cues` → 「你注意到但尚未确认」，只注入迹象
- `unknown` + 有 `observable_cues` → 只注入迹象
- `unknown` 且没有迹象、`temporary_state`、`unconfirmed` → 不进入长期记忆区
- 检索命中只代表「候选」，不代表角色获得知情权限

## 7. 备份与恢复

页面「设置与备份」：

- **立即备份**：生成 `backups/backup_YYYYMMDD_HHMMSS_<label>.zip`，包含 `memory.db`、`persona/`、`settings.json`、`manifest.json`。
- **恢复**：先自动创建 `pre_restore` 备份，再以「旁路临时文件 + 原子替换」方式替换数据库与人格文件；恢复成功后重新打开数据库、在同一个写事务里推进缓存代际并提交，然后**由恢复接口自身**失效设定检索 / 记忆 / 检索器缓存，最后重载设置。恢复失败（非法备份、备份缺库、替换或重开失败）会明确报错，且不会破坏原数据库。

手动备份：停止 AstrBot 后复制整个数据目录即可。手动恢复：停止 AstrBot，用备份目录覆盖数据目录，再启动。

## 8. 命令

管理员命令：

- `/szw_status`：查看记忆数量、设定索引统计、Embedding 状态、作用域与提取开关。
- `/szw_reindex`：为尚未生成向量的有效记忆重建索引（最多 200 条）。
- `/szw_setindex`：查看设定索引状态；`/szw_setindex rebuild` 强制重建全部设定索引（不影响原始文档）。
- `/szw_plot_end <剧情ID>`（v0.4.0）：手动补录一次剧情结束，把当前会话历史当作剧情文本，匹配并解锁「需授权」片段；用于「妈妈的故事」尚未上报信号时的兜底。

## 9. 测试

自动化测试：

```powershell
cd astrbot_plugin_mama_memory
python -m pytest tests -q
```

测试依赖 AstrBot 源码：运行前将环境变量 `ASTRBOT_ROOT` 指向 AstrBot 根目录，或用 `python -m pytest tests -q` 在包含 `astrbot/` 的工作区中运行。

QQ 实际对话测试清单见 `TEST_REPORT.md` 第 12.1 节。真实 QQ / Breeze 语音测试需在安装并由你重启 AstrBot 后执行；本次开发未擅自重启 AstrBot，也未写入正式插件目录。

## 10. 已知限制

1. **提取质量依赖 DeepSeek**：模型可能漏提、误提或输出不合法 JSON；插件会重试一次并记录失败，不影响聊天。
2. **秘密判断依赖提示词与模型**：插件会强制过滤 `unknown` 内容，但「是否应该标为 unknown」仍由提取模型判断；重要秘密建议在页面手动核对知情状态。
3. **现有知识库未自动合并**：AstrBot 三份苏知晚知识库仍由原知识库工具检索，本插件不读取、不修改；如需纳入，请在「记忆库」手动新增并设为 `unknown`，再补可观察迹象。
4. **不读取 LivingMemory 数据**：两个插件数据完全隔离，互不迁移。
5. **核心人格可能重复**：`dedupe_existing_persona` 用签名行匹配；若现有 Persona 与原文件差异很大，会再注入一份核心人格。可在页面关闭去重或调整。
6. **SQLite 单机单实例**：适合本机 AstrBot；不要多个 AstrBot 进程共享同一数据目录。
7. **关键词降级质量有限**：Ollama 不可用时仍可检索，但召回率低于向量检索；恢复 Ollama 后建议 `/szw_reindex`。
8. **临时状态不进入长期区**：`temporary_state` 只保留 24 小时用于后台查看，不注入长期记忆；这是有意设计。
9. **备份 ZIP 不含向量之外的插件代码**：只备份数据，不备份程序；升级/回滚请同时保留插件目录。
10. **没有多用户隔离**：默认只在 `owner_ids` 且目标 Persona 匹配时注入；群聊默认不注入、不学习。
11. **导入档案默认需授权（v0.3.0 / v0.4.0）**：`auto` 策略下，导入设定 / 开放事件池默认 `gated`，装好后不会自动注入，需要等剧情提到被自动解锁，或在「人格设定」点「整篇设为已知」；这是刻意的安全默认。
12. **自动解锁依赖模型判定**：召回靠 `bge-m3`，是否解锁仍由当前会话模型复述事实，再由插件校验引文与字面重合；模型判错时可以在「剧情解锁」面板按 `run` 回退。剧情文本超长只取前 8 段（每段 600 字），更靠后的内容当轮不参与匹配。
13. **设定检索切片是启发式**：按标题与空行切分，没有语义分段模型；极长单段会被硬切，可能切断句子。
14. **事件条件是文本匹配**：插件只识别「触发条件」类文本行并维护状态，是否真的满足条件仍由模型结合剧情判断。

## 11. 独立性与保护

- 不依赖 `astrbot_plugin_livingmemory`、Tavern、任何外部云向量库。
- 不修改 AstrBot 核心源码、DeepSeek 模型配置、Breeze 语音插件。
- 不覆盖/删除现有 Persona、知识库、LivingMemory 数据。
- 所有数据在插件自己的 `plugin_data/astrbot_plugin_mama_memory`。
- 开发与自动化测试全部使用 `SUZHIWAN_DATA_DIR` 临时目录；未在正式数据目录做破坏性测试。

## 12. 升级与回滚指南（v0.3.2）

### 12.0 v0.4.0 升级要点（本版）

- **主题**：档案知情机制改为「框架已知 / 需授权」两态 + 剧情结束自动解锁，取消「整篇收回」。
- **数据库只增表**：Schema 仍为 3，只新增 `setting_unlock_runs`（每次剧情结束的处理记录）与 `setting_unlocks`（片段级解锁依据，含 `revoked_at`）；不改既有表、不删列、不动 `schema_meta`，v0.3.1–v0.3.8 数据库原地打开。
- **索引与授权原样保留**：现有 206 片段、`chunk_uid`、向量、`content_hash`、文档策略与片段级授权记录全部不动；升级不改写任何授权状态，升级前后同一段对话的注入文本逐字相同。
- **`cues` 历史数据**：数据库值保留，原有的「仅迹象」注入逻辑照旧；只是界面上不再单列，并入「需授权」展示。
- **「整篇收回」**：界面入口删除，后端 `/settings/grant` 对文档级 `gated` 直接返回错误并提示替代做法；已有历史授权记录不删除（保留审计），档案删除功能不变。
- **回滚**：v0.4.0 → v0.3.8 可直接用旧 ZIP 原地打开（新增两表对旧版无害）；回滚后自动解锁与解锁面板消失，已解锁的片段仍按普通 `known` 生效。

### 12.0a v0.3.8 升级要点

- **主题**：文档「更新导入」，只新增手动入口，不做自动同步/批量更新。
- **数据库零结构变更**：Schema 仍为 3，不新增/删除表、列、索引与 `schema_meta` 键；v0.3.1–v0.3.7 数据库原地打开，文档、片段、`chunk_uid`、权限、审计、版本、代际值逐项保留。
- **无需管理员迁移动作**：所有文档策略、片段授权、历史版本与检索行为保持不变；不产生任何授权提升。
- **更新语义**：文档 ID、标题、文件路径、分类、权限、索引/检索开关全部保留；更新前正文自动进入既有历史版本；新内容重新切片与向量化后才替换旧索引。
- **权限边界**：整篇统一 `known` / `gated` 会随正文更新保留；逐片段混合授权按既有规则降级为跟随文档策略并写入授权日志。
- **失败安全**：文件处理、分块、向量或提交任一失败都保留原文档与原索引，并明确报错；不会出现「正文已换、索引没换」。
- **回滚**：v0.3.8 → v0.3.7 可直接用旧 ZIP 原地打开（无任何新增结构）；回滚后「更新导入」按钮消失，已更新的正文与版本仍按普通文档存在。

### 12.0a v0.3.7 升级要点

- **主题**：备份恢复事务与缓存一致性（DEF-4 / DEF-5），无新功能。
- **恢复后的代际更新改在数据库事务内提交**：不再出现「代际写入留下隐式未提交事务」导致的 `cannot start a transaction within a transaction` 与 RESERVED 锁滞留；恢复后立即授权、撤权、改事件状态均可正常执行。
- **恢复接口自身负责缓存失效**：直接调用底层 `backup.restore()` 也会立即失效 `setting_index` / `memory_store` / `retriever`；页面路径只做兜底，不会重复失效。
- **代际防碰撞**：恢复后代际取 `max(恢复后库内, 备份内, 恢复前) + 1`，不会与恢复前进程缓存的代际数值相等，避免「恢复后仍注入已撤销秘密」。
- **恢复更安全**：数据库文件改为「旁路临时文件 + 原子替换」，复制/替换失败时原库保持可用；替换前先 WAL checkpoint，不丢已提交数据。
- **数据库零结构变更**：Schema 仍为 3，不新增键；v0.3.1–v0.3.6 数据库原地打开、逐表一致、代际值不被重置（v0.3.6 的既有代际原样保留）。
- **回滚**：v0.3.7 → v0.3.6 可直接用旧 ZIP 原地打开（无任何新增结构）。

### 12.0b v0.3.6 升级要点

- **数据库零结构变更**：Schema 仍为 3，只在 `schema_meta` 新增一行 `setting_cache_generation`（首次打开自动补种，值为 `0`）；已有代际值不会被重置。
- **无需管理员迁移动作**：所有文档策略、片段知情状态、审计记录、记忆与版本历史原样保留；不产生任何授权提升。
- **升级后建议**：无需额外操作。若你曾在旧版本执行过「备份恢复」，升级后首次检索会自动使用恢复后的真实权限状态。
- **回滚**：v0.3.6 → v0.3.5 可直接用旧 ZIP 原地打开（多出的 meta 行对旧版无害，旧版不读取它）。

### 12.0c v0.3.2 升级要点

- **数据库零结构变更**：Schema 仍为 3；v0.3.1 数据库原地打开，文档、片段、`chunk_uid`、授权记录、审计日志、文档版本逐项保留（已用真实 v0.3.1 数据目录副本验证 282 片段/8 文档/20 版本/3 审计全部一致）。
- **无需管理员迁移动作**：v0.3.1 已完成策略收口的档案保持原状，不会因本版升级被自动授权或取消授权。
- **页面交互**：iframe 内不再调用原生弹窗；「整篇设为已知」「重建索引」「删除」「恢复备份」等操作统一使用页内弹窗，取消不产生任何授权或数据变更。
- **TXT 导入**：人格设定页「导入设定」新增「上传 TXT 文件」；支持 UTF-8 / UTF-8 BOM / GB18030，单文件上限 2,000,000 字符（约 6 MB），先预览后确认，导入为独立新档案并保留版本历史。

### 12.1 升级后需要管理员动作

v0.3.1 的策略语义在本版保持不变（用户导入档案 auto → gated）。若你尚未完成 v0.3.1 的授权确认，仍需：

1. **《苏知晚｜人物关系与成长档案》（relations+auto）**：解析结果 known → gated，内容停止注入，直到你在「人格设定」中显式授权（整篇设为已知，走 `grant_document`，留审计）。这是**有意的保守行为**。
2. **《苏知晚｜家庭规则与生活场景档案》（worldview+auto）**：同样变为 gated；该档案属框架设定，确认后请在页面显式授权为 known。
3. **《潘海伽｜人格与心理档案》**：已是显式 gated，不受影响。
4. **《苏知晚与伽伽｜开放式事件池》（误以 setting 类型导入）**：功能失效状态不变（无泄露）；建议在「检索与注入」面板对黄色警告档案点「一键修正为开放事件池」，恢复事件状态机。

打开「检索与注入」页面时，顶部横幅会实时列出所有「auto 导入档案、且新旧解析结果不同」的档案；显式授权后该档案自动从横幅消失。系统不会自动批量授权，也不会迁移时改写任何 kind。

### 12.2 升级步骤

1. 升级前照例备份数据目录（页面「立即备份」或手工复制 `plugin_data/astrbot_plugin_mama_memory`）。
2. 关闭 AstrBot，用 v0.3.2 目录/ZIP 覆盖插件目录（数据目录不动）。
3. 启动后首次 `_bootstrap_setting_index` 增量 sync 与 v0.3.1 一致；内容未变的档案直接跳过，不产生额外审计。
4. 检查横幅提示，逐份显式授权；抽查「授权日志」中的降级记录（含 old/new chunk_uid 与状态变化）。

### 12.3 回滚方案与前置检查

- **数据回滚**：v0.3.2 → v0.3.1 / v0.3.0 / v0.2.3 均可直接用旧版 ZIP/目录原地打开（Schema 3 未变），无需任何数据操作。
- **事务语义**：v0.3.2 仅把「状态 + 审计」包进同一事务；回滚到 v0.3.1 会恢复旧的分离写入顺序（功能可用，但极端写失败时审计原子性回到旧水平）。
- **语义回滚警示（回滚前置检查，必读）**：回滚到 v0.3.0 会恢复「relations+auto → known」的旧语义。**回滚前必须确认心理档案策略为显式 gated**，否则回滚即重新暴露泄露。
- 升级前备份（backups 机制）可直接用于回滚恢复。

## 13. P1-0 基础层（v0.4.11）

> 本节只描述已实现的基础能力；P1-A（`/成长` 指令、Outbox 通知）与 P1-B（模型候选生成）未实现。

### 13.1 身份与角色

- 只接受完整三段私聊 UMO：`platform_id:FriendMessage:QQ号`。群聊、OtherMessage、缺段、多段、控制字符、非数字 QQ、未登记平台一律拒绝。
- `PROD_OWNER` = 平台属于 `prod_platform_ids` **且** QQ 属于 `persona_owner_ids`；`PROD_STORY` = 正式平台但非审批人；`TEST` = 平台属于 `test_platform_ids`。
- `owner_ids` 仍是旧的注入开关（fail-open），**不参与**审批授权。审批只认 `persona_owner_ids`（空 = 无人可批）。

### 13.2 配置键（只读插件配置）

| 键 | 默认 | 作用 |
|---|---|---|
| `prod_platform_ids` | 空 | 正式平台 ID，逗号分隔；空 = 全部拒绝 |
| `test_platform_ids` | 空 | TEST 平台 ID，逗号分隔 |
| `persona_owner_ids` | 空 | 可审批/撤回的 QQ 号，逗号分隔 |
| `tenant_self_ids` | 空 | 可选交叉校验：`dafeiyu=123456,dafeiyu2=654321` |
| `service_client_modules` | `astrbot_plugin_mama_story` | 允许获取服务句柄的模块（点号前缀） |
| `test_persona_read` | `false` | TEST 是否可只读四份基础人设 |
| `legacy_memory_owner_platform_id` | 空 | `tenant_key=''` 历史记忆的唯一可读平台；空 = 无人可读 |

### 13.3 服务调用

```python
meta = context.get_registered_star("astrbot_plugin_mama_memory")
svc = meta.star_cls.get_service()      # 不在 allowlist / 未初始化 / 已关闭 → None
if svc is not None:
    result = svc.get_persona_snapshot(handle, umo)
```

`get_service()` 自己读调用栈，不接受 `plugin=` 自报。所有方法首参 `handle`，返回统一信封 `{code, reason_code, reason, data, changed, idempotent_replay}`；写方法必须在活跃消息事件内调用。

### 13.4 诚实的边界声明

同进程 Python 无法提供密码学意义的调用方认证。本实现只阻断**直接调用**（栈来源 + 一次性句柄），挡不住借道调用、`gc`/`ctypes` 内存级窃取与 `sys.settrace` 伪造。它降低误用面，不构成强隔离。

### 13.5 数据与迁移

- Schema 4 新表：`persona_proposals`、`memory_candidates`、`audit_events`、`persona_proposal_events`、`idem_ops`。
- `memories.tenant_key` 默认 `''`；历史 9 条不迁移、不回填、不认领。
- 迁移在 `Database` 首次打开旧库时执行：先用 `Connection.backup()` 备份、`integrity_check`、检测活跃重复 hash（决定唯一/普通索引），再单事务建表加列；失败整体回滚并抛出，插件不会带半迁移状态启动。
- 正式库迁移不在本轮执行；只允许对副本运行 `tools/migrate_v4.py`。
