"""texttosql 的 Pydantic 模型：Table Profile 的结构化表示

这些模型既是 API 的响应体，也是渲染 Markdown 文档的输入。
字段命名与「表描述文档（Table Profile）」的要素一一对应：
表名 + 中文注释、核心字段清单、枚举值说明、关联线索、抽样值。
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ColumnProfile(BaseModel):
    """单个字段的画像"""

    name: str = Field(description="字段名")
    data_type: str = Field(description="数据类型，如 varchar(50) / decimal(8,2)")
    comment: str = Field(default="", description="中文注释，取自 COLUMN_COMMENT")
    nullable: bool = Field(default=True, description="是否允许为空")
    default: str | None = Field(default=None, description="默认值")
    key: str = Field(default="", description="索引标记：PRI / UNI / MUL，空表示无索引")
    extra: str = Field(default="", description="额外属性，如 auto_increment")
    is_primary: bool = Field(default=False, description="是否主键")
    is_foreign: bool = Field(default=False, description="是否外键或推断出的关联字段")
    enum_values: dict[str, int] = Field(
        default_factory=dict,
        description="关键枚举值分布：值 -> 出现次数（仅低基数列才统计）",
    )
    enum_hint: str = Field(default="", description="枚举值的人工说明，如 0草稿/1已审核")
    sample_values: list[str] = Field(
        default_factory=list, description="脱敏后的代表性取值（去重后最多 5 个）"
    )
    # 字段业务/技术分类，由 kind_judge 判定后落库缓存；空串 = 尚未判定。
    # 不要在这里给默认值：空串必须能表示「判官没跑过 / 判官失败且无缓存」，
    # 让 column_kind() 返回 unknown，而不是悄悄退回启发式。
    kind: str = Field(
        default="",
        description="LLM 判定的字段类别：business / technical；空串表示未判定",
    )
    kind_signature: str = Field(
        default="",
        description="判定时的输入签名（含提示词版本）；与当前签名不同才重新判定",
    )


class RelationProfile(BaseModel):
    """关联线索：真实外键或推断出的隐式关联"""

    column: str = Field(description="本表用于关联的字段")
    target_table: str = Field(description="被关联的表名")
    target_column: str = Field(description="被关联的字段名")
    kind: str = Field(description="关系类型：foreign_key（真实外键）/ inferred（命名推断）")
    confidence: float = Field(
        default=0.0, ge=0.0, le=1.0, description="推断置信度；真实外键恒为 1.0"
    )
    evidence: str = Field(default="", description="推断依据，如「列名匹配唯一键 + 数据重叠 92%」")


class SampleRow(BaseModel):
    """一行脱敏后的样例数据"""

    values: dict[str, str] = Field(default_factory=dict, description="字段名 -> 脱敏后的值")


class TableProfile(BaseModel):
    """一张表的完整描述文档"""

    table: str = Field(description="表名")
    comment: str = Field(default="", description="中文表注释")
    summary: str = Field(default="", description="一句话业务含义（有注释时由注释生成）")
    row_count: int = Field(default=0, description="当前行数")
    time_range: str = Field(default="", description="主要时间字段的数据范围，如 2024-12 ~ 2026-12")
    primary_key: list[str] = Field(default_factory=list, description="主键字段列表")
    columns: list[ColumnProfile] = Field(default_factory=list, description="核心字段清单")
    relations: list[RelationProfile] = Field(default_factory=list, description="关联线索")
    samples: list[SampleRow] = Field(default_factory=list, description="抽样值（2~3 行）")


class DatabaseProfile(BaseModel):
    """整个库的画像：给前端列表与全量导出用"""

    database: str
    generated_at: str
    table_count: int
    tables: list[TableProfile] = Field(default_factory=list)

