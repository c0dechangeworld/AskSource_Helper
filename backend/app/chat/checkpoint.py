"""checkpoint saver 的开关与生命周期：只有 lifespan 建，别处只读。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from app.config import Settings

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "var" / "langgraph" / "checkpoints.sqlite3"


@asynccontextmanager
async def open_checkpointer(settings: Settings) -> AsyncIterator[Any]:
    if settings.langgraph_checkpoint_backend == "memory":
        from langgraph.checkpoint.memory import InMemorySaver

        yield InMemorySaver()  # 测试 / 单进程演示
        return
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    path = Path(settings.langgraph_checkpoint_path or DEFAULT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 先 touch 再 chmod：直接 chmod 一个还不存在的文件会 FileNotFoundError
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    async with AsyncSqliteSaver.from_conn_string(str(path)) as saver:
        yield saver
