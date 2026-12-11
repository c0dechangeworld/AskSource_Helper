#!/usr/bin/env python3
"""本地全栈调试启动器：auth + app 在同一进程里跑，前端 Vite 作为子进程。

为什么后端同进程：OpenIDEA 的一个调试配置只对应一个 DAP 会话，Debug 按钮只能挂上
一个进程。两个服务的 Server 各放一个线程、各跑一个事件循环，调试器挂在这个进程上，
断点落在 app/ 或 auth/ 里都会停。生产/联调仍走 start_all.sh（三个独立进程）。

为什么前端是子进程：Vite 属于 Node 生态，挂进 Python 调试器没有意义；它只要活着，
前端就能连上 8000/8001。

用法（工作目录必须是 backend/）：
    python scripts/debug_stack.py                       # 8001 + 8000 + 5173
    python scripts/debug_stack.py --no-frontend         # 只起两个后端
    python scripts/debug_stack.py --services app        # 只起主服务（+ 前端）
    AUTH_PORT=9001 FRONTEND_PORT=15173 python scripts/debug_stack.py

后端端口被本项目的旧进程占着时会先清掉，规则与 run_debug_service.py 一致；
前端端口被占用时不抢占，只提示并跳过，避免误杀别的 vite。
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path

import uvicorn

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))  # 仓库根
sys.path.insert(0, os.path.dirname(_HERE))  # backend/：让 app.* / auth.* 可导入
sys.path.insert(0, _HERE)  # scripts/：让 run_debug_service 可导入

from run_debug_service import free_port_if_ours  # noqa: E402  （同目录脚本）

SERVICES = {
    "auth": ("auth.main:app", int(os.getenv("AUTH_PORT", "8001"))),
    "app": ("app.main:app", int(os.getenv("MAIN_PORT", "8000"))),
}
FRONTEND_DIR = Path(_ROOT) / "frontend"
FRONTEND_PORT = int(os.getenv("FRONTEND_PORT", "5173"))
_frontend: subprocess.Popen | None = None


def port_busy(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def pump(prefix: str, proc: subprocess.Popen) -> None:
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            print(f"{prefix} {line}", end="" if line.endswith("\n") else "\n", flush=True)
    except (ValueError, OSError):
        pass


def stop_frontend() -> None:
    """连同 npm 拉起的 node 一起收掉（子进程单独一组）。"""
    global _frontend
    proc, _frontend = _frontend, None
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=5)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


def start_frontend(host: str, port: int) -> None:
    global _frontend
    if not FRONTEND_DIR.is_dir():
        print(f"[debug-stack] 跳过前端：{FRONTEND_DIR} 不存在", file=sys.stderr, flush=True)
        return
    npm = shutil.which("npm")
    if npm is None:
        print("[debug-stack] 跳过前端：PATH 里没有 npm", file=sys.stderr, flush=True)
        return
    if not (FRONTEND_DIR / "node_modules").is_dir():
        print(
            "[debug-stack] 跳过前端：缺 node_modules，先 cd frontend && npm install",
            file=sys.stderr,
            flush=True,
        )
        return
    if port_busy(port):
        print(
            f"[debug-stack] 跳过前端：{host}:{port} 已有进程在听（可能是已在跑的 vite）",
            flush=True,
        )
        return

    # 与 scripts/run_stack.py 的启动参数保持一致：显式绑 127.0.0.1，
    # vite 默认只监听 localhost(::1) 会让 127.0.0.1 访问不通。
    _frontend = subprocess.Popen(
        [npm, "run", "dev", "--", "--host", host, "--port", str(port), "--strictPort"],
        cwd=str(FRONTEND_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    atexit.register(stop_frontend)
    threading.Thread(target=pump, args=("[WEB]", _frontend), daemon=True).start()
    print(f"[debug-stack] frontend -> http://{host}:{port}", flush=True)


def serve(
    name: str,
    app: str,
    host: str,
    port: int,
    errors: list[BaseException],
    servers: list[uvicorn.Server],
) -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, reload=False))
        servers.append(server)
        loop.run_until_complete(server.serve())
    except BaseException as exc:  # 让主线程感知子线程的启动失败
        errors.append(exc)
        print(f"[debug-stack] {name} 启动失败: {exc!r}", file=sys.stderr, flush=True)
    finally:
        asyncio.set_event_loop(None)
        loop.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--services", default="auth,app", help="auth,app 的组合")
    parser.add_argument("--auth-port", type=int, default=SERVICES["auth"][1])
    parser.add_argument("--main-port", type=int, default=SERVICES["app"][1])
    parser.add_argument("--frontend-port", type=int, default=FRONTEND_PORT)
    parser.add_argument("--no-frontend", action="store_true", help="不启动 Vite")
    args = parser.parse_args()

    wanted = [s.strip() for s in args.services.split(",") if s.strip()]
    unknown = [s for s in wanted if s not in SERVICES]
    if unknown:
        raise SystemExit(f"未知服务: {unknown}（可选 auth/app）")

    ports = {"auth": args.auth_port, "app": args.main_port}
    targets = [(name, SERVICES[name][0], ports[name]) for name in wanted]

    for _name, _app, port in targets:
        # 上一次全栈调试（debug_stack.py）或 start_all.sh 拉起的同名服务都算自己人，
        # 直接接管端口；其它程序占着则报错退出，不误杀。
        free_port_if_ours(
            port,
            "debug_stack.py",
            ("app.main:app", "auth.main:app", "run_stack.py"),
        )

    servers: list[uvicorn.Server] = []

    def shutdown(*_: object) -> None:
        for server in servers:
            server.should_exit = True
        raise SystemExit(0)

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, shutdown)

    if not args.no_frontend:
        start_frontend(args.host, args.frontend_port)

    errors: list[BaseException] = []
    threads = [
        threading.Thread(
            target=serve,
            args=(name, app, args.host, port, errors, servers),
            name=name,
            # 守护线程：主线程收到 SIGTERM 后进程要能立刻退出，不能被 server 线程拖住
            daemon=True,
        )
        for name, app, port in targets
    ]
    try:
        for t in threads:
            t.start()
            print(f"[debug-stack] {t.name} -> http://{args.host}:{ports[t.name]}", flush=True)
        for t in threads:
            while t.is_alive():
                t.join(0.5)
                if errors:
                    return 1
    except KeyboardInterrupt:
        print("[debug-stack] 收到 Ctrl+C，退出", flush=True)
    finally:
        stop_frontend()
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
