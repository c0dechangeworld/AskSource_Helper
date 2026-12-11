"""CLI：把整库 Table Profile 导出成 Markdown 文件。

用途：灌向量库前先落一份文件，方便人工检查与离线切分，不必起服务。

用法（在 backend/ 目录下）：
    python -m app.sqlcodeorchestrator.sql                      # 输出到 texttosql_wms.md
    python -m app.sqlcodeorchestrator.sql -o docs/wms.md       # 指定输出文件
    python -m app.sqlcodeorchestrator.sql --per-table          # 每张表一个文件
    python -m app.sqlcodeorchestrator.sql --table po_order     # 只导一张表
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine

from . import profiler
from .config import get_target_database, get_target_url
from .render import render_database, render_table
from .schemas import DatabaseProfile


async def _run(args: argparse.Namespace) -> int:
    database = get_target_database()
    engine = create_async_engine(get_target_url(), pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            if args.table:
                tables = await profiler.list_tables(conn, database)
                comments = {t["name"]: t["comment"] for t in tables}
                if args.table not in comments:
                    print("[texttosql] 表 %s 不存在于库 %s" % (args.table, database))
                    return 1
                profile = await profiler.profile_table(
                    conn, database, args.table, table_comment=comments[args.table] or ""
                )
                out = Path(args.out)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(render_table(profile), encoding="utf-8")
                print("[texttosql] 已写入 %s（1 张表）" % out)
                return 0

            tables = await profiler.profile_database(conn, database)
    finally:
        await engine.dispose()

    if args.per_table:
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        for table in tables:
            (out_dir / ("%s.md" % table.table)).write_text(
                render_table(table), encoding="utf-8"
            )
        print("[texttosql] 已写入 %s/（%d 张表）" % (out_dir, len(tables)))
        return 0

    profile = DatabaseProfile(
        database=database,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        table_count=len(tables),
        tables=tables,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    text = render_database(profile)
    out.write_text(text, encoding="utf-8")
    print("[texttosql] 已写入 %s（%d 张表，%d 字符）" % (out, len(tables), len(text)))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="导出 wms 库的 Table Profile 文档")
    parser.add_argument("-o", "--out", default="texttosql_wms.md", help="输出文件路径")
    parser.add_argument("--table", default=None, help="只导出指定表")
    parser.add_argument(
        "--per-table",
        action="store_true",
        help="每张表单独一个文件（输出路径作为目录）",
    )
    return asyncio.run(_run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
