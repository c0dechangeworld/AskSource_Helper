"""把 Table Profile 渲染成 Markdown 文档。

为什么要单独渲染一层：灌向量库时按「一张表 = 一段 chunk」切分效果最好，
所以每张表输出一个自包含的小节（表名、注释、字段、枚举、关联、样例），
而不是整库一份长文本。文档头部只放目录，避免切分时把无关表混进同一段。
"""

from __future__ import annotations

import json

from .schemas import DatabaseProfile, TableProfile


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

