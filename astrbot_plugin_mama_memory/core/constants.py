"""妈妈专属记忆（astrbot_plugin_mama_memory）- 常量定义。

注：「妈妈专属记忆」是面向用户的显示名称；插件内部标识 PLUGIN_NAME
与目录/包名/数据目录保持 astrbot_plugin_mama_memory 不变。
"""

from __future__ import annotations

PLUGIN_NAME = "astrbot_plugin_mama_memory"
# 面向用户的显示名称（metadata.yaml display_name 与管理页面保持一致）。
PLUGIN_DISPLAY_NAME = "妈妈专属记忆"
PLUGIN_VERSION = "1.3.0"
# v1.2.4：日记属于第一人称前情回顾，单轮最多注入 2 条，避免当事当日记整篇回灌上下文。
DIARY_RECALL_MAX_CHUNKS = 2
# v0.4.8：memories 新增两列可空序号（create_seq / update_seq），属向后兼容的
# 增量列迁移（ALTER TABLE ADD COLUMN + IF NOT EXISTS 索引，可重复执行），
# 与既有 knowledge_policy、chunk_uid 等列迁移同一套机制，因此不改变 schema_version。
SCHEMA_VERSION = 4

# v0.3.6（DEF-2）：设定检索缓存的**持久化代际标记**键名。
# 存放于 schema_meta（key/value 表），只新增一行，不改变任何表结构，
# 因此 SCHEMA_VERSION 保持 3，属于向后兼容的增量迁移。
# 语义：任何会改变「设定检索结果或片段权限」的成功写操作，都必须在
# **同一事务内**把该值 +1；每个进程在使用缓存前后都必须读取它，
# 一旦发现与自己建缓存时记录的值不同，立即作废旧缓存并重建。
SETTING_CACHE_GENERATION_KEY = "setting_cache_generation"

# 记忆分类：英文码用于存储，中文用于展示。
CATEGORY_LABELS: dict[str, str] = {
    "habit": "长期习惯",
    "preference": "长期喜好",
    "experience": "人物经历",
    "relationship": "人际关系",
    "shared_event": "重要共同事件",
    "long_term_intent": "明确的长期意愿",
    "temporary_state": "临时状态",
    "unconfirmed": "待确认信息",
}
CATEGORY_CODES = tuple(CATEGORY_LABELS.keys())

# 长期类别：只有这些类别可以进入长期人设参考区。
LONG_TERM_CATEGORIES = {
    "habit",
    "preference",
    "experience",
    "relationship",
    "shared_event",
    "long_term_intent",
}

SUBJECT_LABELS: dict[str, str] = {
    "gaga": "伽伽",
    "suzhiwan": "苏知晚",
    "both": "两人共同",
    "other": "其他人",
    "unknown": "未指明",
}

# 知情状态：决定这条记忆能否被角色当作“我知道的事”说出来。
KNOWLEDGE_LABELS: dict[str, str] = {
    "unknown": "角色尚不知情（客观事实）",
    "told": "伽伽亲口告知",
    "witnessed": "角色亲眼所见/亲耳所闻",
    "inferred": "角色推测，尚未确认",
    "confirmed": "已确认",
}
KNOWLEDGE_CODES = tuple(KNOWLEDGE_LABELS.keys())
KNOWN_STATUSES = {"told", "witnessed", "confirmed"}

REVIEW_LABELS: dict[str, str] = {
    "confirmed": "已确认",
    "observation": "暂存观察",
    "pending": "待确认",
}
REVIEW_CODES = tuple(REVIEW_LABELS.keys())

STATUS_LABELS: dict[str, str] = {
    "active": "有效",
    "superseded": "已被更新",
    "archived": "已归档",
    "deleted": "已删除",
}
STATUS_CODES = tuple(STATUS_LABELS.keys())

TIME_PRECISION_LABELS: dict[str, str] = {
    "exact": "精确时间",
    "date": "日期",
    "month": "月份",
    "year": "年份",
    "period": "模糊时期",
    "unknown": "时间不明",
}

DOC_KIND_LABELS: dict[str, str] = {
    "core_persona": "核心人格",
    "worldview": "固定世界观",
    "relations": "人物关系",
    "format_rules": "表达格式",
    "setting": "导入设定",
    "event_pool": "开放事件池",
    "diary": "日记",
}

DOC_KINDS = tuple(DOC_KIND_LABELS.keys())

# 已退役的三份内置锚点文档：不再创建、固定注入或参与设定索引；
# 仅保留这组 ID 用于兼容旧数据库时把它们排除在索引之外。
RETIRED_ANCHOR_DOC_IDS: tuple[str, ...] = (
    "worldview",
    "relations",
    "format_rules",
)

# 固定注入层只保留核心人格；其余文档一律进入设定检索层。
ANCHOR_DOC_IDS: tuple[str, ...] = ()

# v0.4.1：固定注入层的完整文档集合；1.2.0 起只保留 core_persona。
FIXED_INJECT_DOC_IDS: tuple[str, ...] = ("core_persona",) + ANCHOR_DOC_IDS

# 保留常量以兼容旧代码；当前固定锚点已清空，不再有硬性锚点文档。
HARD_RULE_DOC_ID = "format_rules"

# ---------- v0.3.0 设定索引 ----------
# 文档知情策略：known=框架设定，可直接引用；gated=需授权，默认不注入内容。
DOC_POLICY_LABELS: dict[str, str] = {
    "auto": "自动（按类型）",
    "known": "框架已知",
    "gated": "需授权",
}
DOC_POLICY_CODES = tuple(DOC_POLICY_LABELS.keys())

# 内置锚点文档（id 与 kind 同名）在未显式设置策略时的默认值。
# v0.3.1 语义变更：这张表只描述内置锚点（id 恰好是 worldview/relations/
# format_rules 的文档）的默认策略；一切用户导入档案（id 是 uuid）的
# auto 一律解析为 IMPORTED_DEFAULT_POLICY，与 kind 无关。
AUTO_POLICY_BY_KIND: dict[str, str] = {
    "core_persona": "known",
    "diary": "known",
    "worldview": "known",
    "relations": "known",
    "format_rules": "known",
    "setting": "gated",
    "event_pool": "gated",
}

# 用户导入档案 auto 策略的解析结果：永远保守（gated），无论导入时选了哪种类型。
# 这是 v0.3.1 的 P0-1 修复：心理类档案以 relations+auto 导入时不再被解析为 known。
IMPORTED_DEFAULT_POLICY = "gated"

# 片段知情状态：inherit=跟随文档策略。
CHUNK_KNOWLEDGE_LABELS: dict[str, str] = {
    "inherit": "跟随文档",
    "known": "已允许引用",
    "gated": "需授权（不注入内容）",
    "cues": "只注入可观察迹象",
}
CHUNK_KNOWLEDGE_CODES = tuple(CHUNK_KNOWLEDGE_LABELS.keys())

# 事件状态：检索到不等于已发生。
EVENT_STATUS_LABELS: dict[str, str] = {
    "needs_review": "待确认（缺少触发条件）",
    "untriggered": "未触发",
    "conditions_met": "条件满足",
    "triggered": "已触发",
    "happened": "已发生",
    "finished": "已结束",
    "abandoned": "已废弃",
}
EVENT_STATUS_CODES = tuple(EVENT_STATUS_LABELS.keys())

# 允许的状态迁移；其余一律拒绝，避免把未发生的事件标记成已发生。
EVENT_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "needs_review": ("untriggered", "abandoned"),
    "untriggered": ("conditions_met", "abandoned"),
    "conditions_met": ("triggered", "abandoned", "untriggered"),
    "triggered": ("happened", "abandoned"),
    "happened": ("finished",),
    "finished": (),
    "abandoned": (),
}

# 只有这些状态允许作为「尚未发生的剧情候选」进入提示词。
EVENT_INJECTABLE_STATUSES = {"untriggered", "conditions_met"}

# 注入标记：用于识别并替换上一轮注入块，避免同一请求重复叠加。
CORE_BEGIN = "<!-- SZW_CORE_BEGIN -->"
CORE_END = "<!-- SZW_CORE_END -->"
MEM_BEGIN = "<!-- SZW_MEM_BEGIN -->"
MEM_END = "<!-- SZW_MEM_END -->"

# 各分类的默认长期属性。
CATEGORY_LONG_TERM_DEFAULT: dict[str, bool] = {
    "habit": True,
    "preference": True,
    "relationship": True,
    "long_term_intent": True,
    "experience": True,
    "shared_event": True,
    "temporary_state": False,
    "unconfirmed": False,
}

# 提取结果的硬性上限，防止单轮写入过多。
MAX_EXTRACTED_PER_TURN = 5
MAX_MEMORY_CONTENT_CHARS = 400
MIN_MEMORY_CONTENT_CHARS = 2

# ---------- v0.4.0 剧情自动解锁 ----------
# 解锁不是第三种知情状态：它只把片段从 gated 写成显式 known，
# 存储值仍是 known/gated/inherit/cues 四种（cues 为历史只读态）。
UNLOCK_RUN_STATUSES: tuple[str, ...] = (
    "queued",
    "running",
    "done",
    "failed",
    "rejected",
    "interrupted",
    "skipped",
)
UNLOCK_TERMINAL_STATUSES = {"done", "failed", "rejected", "skipped"}
UNLOCK_SOURCE_CODES: tuple[str, ...] = ("mama_story", "manual", "api")
UNLOCK_ACTOR = "plot_auto"
UNLOCK_MANUAL_ACTOR = "plot_manual"

UNLOCK_LABELS: dict[str, str] = {
    "queued": "排队中",
    "running": "判定中",
    "done": "已完成",
    "failed": "失败",
    "rejected": "已拒收",
    "interrupted": "已中断",
    "skipped": "已跳过",
}

# 剧情文本与判定规模上限：宁可少匹配，也不拿尾部无关内容去猜。
UNLOCK_MIN_TEXT_CHARS = 30
UNLOCK_MAX_TEXT_CHARS = 200_000
UNLOCK_SEGMENT_CHARS = 600
UNLOCK_MAX_SEGMENTS = 8
UNLOCK_JUDGE_TEXT_CHARS = 6_000
UNLOCK_MAX_ATTEMPTS = 3
UNLOCK_STALE_RUN_SECONDS = 600
