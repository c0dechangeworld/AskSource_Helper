"""把 Table Profile 渲染成 Markdown 文档。

为什么要单独渲染一层：灌向量库时按「一张表 = 一段 chunk」切分效果最好，
所以每张表输出一个自包含的小节（表名、注释、字段、枚举、关联、样例），
而不是整库一份长文本。文档头部只放目录，避免切分时把无关表混进同一段。
"""

from __future__ import annotations

import json

from .schemas import DatabaseProfile, TableProfile

# ---------------------------------------------------------------- 两级召回文档

# 一级表摘要 / 二级字段文档的字符上限（入库前还会按字节上限再截一次）
SUMMARY_MAX_CHARS = 1200
COLUMN_DOC_MAX_CHARS = 800
SUMMARY_MAX_FIELDS = 10
SUMMARY_MAX_RELATIONS = 8

# 注释里命中这些词的字段优先进入「关键字段」
_BUSINESS_HINTS = (
    "金额", "数量", "单价", "状态", "类型", "单号", "编号", "名称",
    "日期", "时间", "客户", "供应商", "仓库", "部门", "物料", "批次",
)

# kind_judge 判定结果里允许出现的类别；relation 由数据库事实（外键 / 推断关联）决定，
# 不交给模型判。
JUDGED_KINDS = ("business", "technical")


def column_kind(column) -> str:
    """字段分类：relation（数据库事实） > 判官缓存 > unknown。

    不再有字段名黑名单兜底：判官失败时宁可返回 unknown 并告警，
    也不要悄悄按命名规则猜——那正是要淘汰的启发式。
    unknown 在下游按「非技术字段」处理（不进 technical 降权），
    保证判官没跑过时字段仍可被检索到。
    """
    if column.is_foreign:
        return "relation"
    kind = (getattr(column, "kind", "") or "").strip().lower()
    if kind in JUDGED_KINDS:
        return kind
    return "unknown"


def _clip_text(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _summary_fields(profile: TableProfile) -> list:
    """选出最能代表这张表的字段，最多 SUMMARY_MAX_FIELDS 个。

    排序意图：已判定的业务字段 > 未判定的字段 > 技术字段。
    unknown 排在 technical 之前：判官没跑过时字段仍要能被检索到，
    但不能让它们挤掉已确认的业务字段。
    """
    picked: list = []
    seen: set[str] = set()

    def add(column) -> None:
        # 主键已单独写在「主键」行；只有主键同时是关联字段时才在关键字段里保留
        if column.is_primary and not column.is_foreign:
            return
        if column.name not in seen:
            seen.add(column.name)
            picked.append(column)

    def is_business(column) -> bool:
        return column_kind(column) == "business"

    def is_not_technical(column) -> bool:
        return column_kind(column) != "technical"

    for column in sorted(profile.columns, key=lambda item: item.name):  # 关联字段优先
        if column.is_foreign:
            add(column)
    for column in sorted(profile.columns, key=lambda item: item.name):  # 有枚举说明的业务字段
        if column.enum_hint and is_not_technical(column):
            add(column)
    for column in sorted(profile.columns, key=lambda item: item.name):  # 注释命中业务词
        comment = column.comment or ""
        if is_not_technical(column) and any(word in comment for word in _BUSINESS_HINTS):
            add(column)
    for column in sorted(profile.columns, key=lambda item: item.name):  # 已判定的业务字段
        if is_business(column):
            add(column)
    for column in sorted(profile.columns, key=lambda item: item.name):  # 未判定的字段兜底
        if column_kind(column) == "unknown":
            add(column)
    return picked[:SUMMARY_MAX_FIELDS]


def _summary_field_label(column) -> str:
    """关键字段的展示文本：注释（缺失时用类型）+ 枚举说明。"""
    detail = (column.comment or column.data_type).rstrip("。")
    if column.enum_hint:
        detail = "%s %s" % (detail, column.enum_hint)
    return "%s(%s)" % (column.name, detail)


def render_table_summary(profile: TableProfile) -> str:
    """一级召回用的精简表描述：只讲表是什么、主键、关键字段、关联。

    不放完整字段清单、枚举分布、抽样值、行数与时间范围：这些是数据维度，
    每天变化会让内容哈希无意义抖动，样例还会随文档发给外部 embedding 服务。
    """
    title_summary = (
        "%s —— %s" % (profile.table, profile.comment)
        if profile.comment
        else profile.table
    )
    lines = ["表 %s" % title_summary]
    # profiler 生成的 summary 就是「表名 —— 表注释」，与标题相同；
    # 只有 summary 变成真正的业务描述句时才输出，避免同一句注释被 BM25 算两遍
    if profile.comment and profile.summary and profile.summary != title_summary:
        lines.append("业务：%s" % profile.summary.rstrip("。"))
    if profile.primary_key:
        lines.append("主键：%s" % "、".join(profile.primary_key))

    fields = _summary_fields(profile)
    if fields:
        lines.append(
            "关键字段：%s"
            % "、".join(_summary_field_label(column) for column in fields)
        )

    if profile.relations:
        # 按目标表/列排序，不沿用 infer_relations 的 confidence 顺序：
        # 置信度由数据重叠算出，每天可能变，会改变关联行顺序导致表级哈希抖动
        relations = sorted(
            profile.relations,
            key=lambda item: (item.target_table, item.target_column, item.column),
        )[:SUMMARY_MAX_RELATIONS]
        lines.append(
            "关联：%s"
            % "；".join(
                "%s -> %s.%s"
                % (relation.column, relation.target_table, relation.target_column)
                for relation in relations
            )
        )
    return _clip_text("\n".join(lines), SUMMARY_MAX_CHARS)


def render_column_doc(profile: TableProfile, column) -> str:
    """二级召回用的字段描述：自带表上下文，不写样例与枚举计数。"""
    head = "表 %s%s 字段 %s" % (
        profile.table,
        "（%s）" % profile.comment.rstrip("。") if profile.comment else "",
        column.name,
    )
    flags = [column.data_type]
    if not column.nullable:
        flags.append("非空")
    if column.key:
        flags.append("索引 " + column.key)
    if column.default is not None and column.default != "":
        flags.append("默认 " + str(column.default))
    if column.extra:
        flags.append(column.extra)

    lines = [head, "类型：%s" % "，".join(flags)]
    if column.comment:
        lines.append("含义：%s" % column.comment.rstrip("。"))
    if column.enum_hint:
        lines.append("枚举：%s" % column.enum_hint)

    relation = next(
        (
            item
            for item in sorted(
                profile.relations,
                key=lambda rel: (rel.target_table, rel.target_column),
            )
            if item.column == column.name
        ),
        None,
    )
    if relation is not None:
        lines.append(
            "关联：%s -> %s.%s（%s）"
            % (
                relation.column,
                relation.target_table,
                relation.target_column,
                "外键" if relation.kind == "foreign_key" else "推断关联",
            )
        )
    return _clip_text("\n".join(lines), COLUMN_DOC_MAX_CHARS)


def _column_line(column) -> str:
    """一行描述一个字段：`name` (类型, 非空[PRI])：中文注释 + 枚举/默认值"""
    flags: list[str] = []
    if not column.nullable:
        flags.append("非空")
    key = (column.key or "").strip()
    if key:
        flags.append(key)

    meta = column.data_type
    if flags:
        meta = "%s, %s" % (meta, "[" + "/".join(flags) + "]")

    detail: list[str] = []
    if column.comment:
        detail.append(column.comment.rstrip("。"))
    if column.enum_hint:
        detail.append("取值 " + column.enum_hint)
    elif column.enum_values:
        detail.append(
            "取值 "
            + " / ".join("%s(%d)" % (k, v) for k, v in list(column.enum_values.items())[:8])
        )
    if column.default is not None and column.default != "":
        detail.append("默认 %s" % column.default)

    text = "：".join(["`%s` (%s)" % (column.name, meta)] + detail)
    return "- " + text


def render_table(profile: TableProfile, *, heading_level: int = 2) -> str:
    """渲染单表文档：标题 / 核心字段清单 / 关联线索 / 抽样数据。

    格式刻意保持紧凑——一张表 = 一小节，字段一行一个，样例用 JSON 块，
    这样既能直接灌向量库切 chunk，人工阅读也不必横向扫多列表格。
    """
    h = "#" * heading_level
    lines: list[str] = []

    title = profile.table
    if profile.comment:
        title = "%s —— %s" % (profile.table, profile.comment)
    lines.append("%s 表名：%s" % (h, title))
    lines.append("")

    lines.append("%s# 核心字段清单" % h)
    lines.append("")
    if profile.columns:
        for column in profile.columns:
            lines.append(_column_line(column))
    else:
        lines.append("- （未识别到字段）")
    lines.append("")

    lines.append("%s# 关联线索" % h)
    lines.append("")
    if profile.relations:
        for relation in profile.relations:
            if relation.kind == "foreign_key":
                note = "外键"
            else:
                note = "隐式关联推断"
                if relation.confidence:
                    note += " %.0f%%" % (relation.confidence * 100)
            line = "- `%s` -> `%s.%s`（%s）" % (
                relation.column,
                relation.target_table,
                relation.target_column,
                note,
            )
            if relation.evidence:
                line += "：%s" % relation.evidence
            lines.append(line)
    else:
        lines.append("- 未发现外键或可推断的关联字段")
    lines.append("")

    lines.append("%s# 抽样数据（已脱敏/截断）" % h)
    lines.append("")
    if profile.samples:
        payload = [sample.values for sample in profile.samples]
        lines.append("```json")
        lines.append(json.dumps(payload, ensure_ascii=False, indent=2))
        lines.append("```")
    else:
        lines.append("（无抽样数据）")
    lines.append("")
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_database(profile: DatabaseProfile) -> str:
    """渲染整库文档：目录 + 逐表小节。"""
    lines: list[str] = []
    lines.append("# 数据库 `%s` 表结构说明" % profile.database)
    lines.append("")
    lines.append("- 生成时间：%s" % profile.generated_at)
    lines.append("- 表数量：%d" % profile.table_count)
    lines.append("")
    lines.append("## 表目录")
    lines.append("")
    for table in profile.tables:
        lines.append(
            "- `%s` —— %s（%s 行）"
            % (table.table, table.comment or "无注释", format(table.row_count, ","))
        )
    lines.append("")
    for table in profile.tables:
        lines.append(render_table(table, heading_level=2))
    return "\n".join(lines).rstrip() + "\n"

