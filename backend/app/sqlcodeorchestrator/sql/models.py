"""TextToSQL 表描述文档 ORM 模型

把目标业务库（默认 wms）的 Table Profile 落库到 asksource_helper 主库，
替代 app/sqlcodeorchestrator/sql/service.py 里进程内的 600 秒内存缓存，使画像跨重启可用。

使用 app 服务自己的 Base（与 auth 相互独立），迁移链见 backend/app/alembic/。
画像数据来自目标库，本表只存「扫描结果」，不参与目标库的读写。
"""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, String, UniqueConstraint, func
from sqlalchemy.dialects.mysql import BIGINT, MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class TextToSqlTableDoc(Base):
    """一张目标表的描述文档：结构化画像 + 渲染好的 Markdown"""

    __tablename__ = "texttosql_table_docs"
    __table_args__ = (
        # 一表一份：同一目标库内表名唯一，同时是「按库+表名查」的主查询路径
        UniqueConstraint(
            "database_name", "table_name", name="uq_texttosql_table_docs_db_table"
        ),
    )

    id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=True)
    # 目标库名（如 wms）：同一实例下可能有多个被分析的库
    database_name: Mapped[str] = mapped_column(String(64))
    table_name: Mapped[str] = mapped_column(String(128))

    # 整份 TableProfile（字段 / 枚举 / 关联 / 脱敏样例）
    profile_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # 渲染好的表描述文档：详情页与 Markdown 接口都直接返回它
    markdown: Mapped[str] = mapped_column(MEDIUMTEXT, default="")
    # 结构指纹：列/类型/注释等规范化后的 sha256，用于增量重建时跳过未变的表
    schema_fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )
    # 已成功同步到 Milvus 的那一版结构指纹；与 schema_fingerprint 不等说明
    # 画像已更新但向量还没同步（上次失败或从未同步），下次刷新必须补上。
    vector_fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )
    # 字段级索引的独立指纹：表级与字段级各自推进，任一侧失败只补那一侧。
    # 空串天然表示「从未同步」，首次刷新会当作待同步，不回填。
    column_vector_fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )

    generated_at: Mapped[datetime] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<TextToSqlTableDoc id={self.id} "
            f"db={self.database_name!r} table={self.table_name!r}>"
        )


class TextToSqlJudgeAlert(Base):
    """字段类别判官的失败告警。

    判官不做静默降级：主备模型都不可用、或回复格式不合规时，
    字段保持 unknown 并在这里留一条记录，管理员据此改配置 / 提示词 / 解析代码。
    只追加不更新：同一张表反复失败要能看出历史。
    """

    __tablename__ = "texttosql_judge_alerts"

    id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=True)
    database_name: Mapped[str] = mapped_column(String(64))
    table_name: Mapped[str] = mapped_column(String(128))
    # primary / backup：失败发生在哪一级
    role: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(128), default="")
    # unavailable（模型不可用）/ format（回复格式不合规，需要改提示词或解析代码）
    error_type: Mapped[str] = mapped_column(String(32))
    message: Mapped[str] = mapped_column(String(512), default="")
    # 模型原始回复片段：格式错误时管理员要看它才能定位提示词问题
    raw_response: Mapped[str] = mapped_column(MEDIUMTEXT, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"<TextToSqlJudgeAlert id={self.id} table={self.table_name!r} "
            f"role={self.role!r} type={self.error_type!r}>"
        )




