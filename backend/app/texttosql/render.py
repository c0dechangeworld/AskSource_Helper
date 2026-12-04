"""把 Table Profile 渲染成 Markdown 文档。

为什么要单独渲染一层：灌向量库时按「一张表 = 一段 chunk」切分效果最好，
所以每张表输出一个自包含的小节（表名、注释、字段、枚举、关联、样例），
而不是整库一份长文本。文档头部只放目录，避免切分时把无关表混进同一段。
"""

from __future__ import annotations

from .schemas import DatabaseProfile, TableProfile


def render_table(profile: TableProfile, *, heading_level: int = 2) -> str:
    """渲染单表小节。"""
    h = "#" * heading_level
    lines: list[str] = []
    lines.append("%s %s" % (h, profile.summary))
    lines.append("")

    lines.append("- 表名：`%s`" % profile.table)
    lines.append("- 中文注释：%s" % (profile.comment or "（无）"))
    lines.append("- 数据量：%s 行" % format(profile.row_count, ","))
    if profile.primary_key:
        lines.append("- 主键：%s" % "、".join("`%s`" % k for k in profile.primary_key))
    if profile.time_range:
        lines.append("- 主要时间范围：%s" % profile.time_range)
    lines.append("")

    lines.append("%s# 字段清单" % h)
    lines.append("")
    lines.append("| 字段 | 类型 | 中文含义 | 说明 |")
    lines.append("| --- | --- | --- | --- |")
    for column in profile.columns:
        marks: list[str] = []
        if column.is_primary:
            marks.append("主键")
        if column.is_foreign:
            marks.append("关联字段")
        if not column.nullable:
            marks.append("非空")
        if column.default is not None:
            marks.append("默认 %s" % column.default)
        if column.enum_hint:
            marks.append("枚举 " + column.enum_hint)
        elif column.enum_values:
            marks.append(
                "取值 "
                + "、".join(
                    "%s(%d)" % (k, v) for k, v in list(column.enum_values.items())[:8]
                )
            )
        if column.sample_values:
            marks.append("样例 " + " / ".join(column.sample_values[:3]))
        lines.append(
            "| `%s` | %s | %s | %s |"
            % (
                column.name,
                column.data_type,
                column.comment or "（无注释）",
                "；".join(marks) if marks else "",
            )
        )
    lines.append("")

    lines.append("%s# 关联线索" % h)
    lines.append("")
    if profile.relations:
        lines.append("| 本表字段 | 关联表.字段 | 类型 | 置信度 | 依据 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for relation in profile.relations:
            kind = "外键" if relation.kind == "foreign_key" else "推断"
            lines.append(
                "| `%s` | `%s.%s` | %s | %.2f | %s |"
                % (
                    relation.column,
                    relation.target_table,
                    relation.target_column,
                    kind,
                    relation.confidence,
                    relation.evidence,
                )
            )
    else:
        lines.append("未发现外键或可推断的关联字段。")
    lines.append("")

    lines.append("%s# 样例数据（已脱敏）" % h)
    lines.append("")
    if profile.samples:
        keys = list(profile.samples[0].values.keys())
        lines.append("| " + " | ".join("`%s`" % k for k in keys) + " |")
        lines.append("| " + " | ".join("---" for _ in keys) + " |")
        for sample in profile.samples:
            lines.append("| " + " | ".join(sample.values.get(k, "") for k in keys) + " |")
    else:
        lines.append("（无样例数据）")
    lines.append("")

    if profile.notes:
        lines.append("%s# 补充说明" % h)
        lines.append("")
        for note in profile.notes:
            lines.append("- %s" % note)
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
