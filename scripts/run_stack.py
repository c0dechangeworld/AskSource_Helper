#!/usr/bin/env python3
"""AskSource_Helper 本地开发启动器：auth + app + frontend。

codereact 沙箱不在这里拉起：它走 Docker 部署（backend/codereact/deploy/），
app 通过 CODEREACT_MCP_URL 连过去；沙箱没起时 app 只是不挂 analyze_data 等工具。

启动顺序：
  1. auth（8001）—— app 鉴权靠转发 /auth/introspect；
  2. app（8000）—— 主服务（启动时会预热模型池，健康检查要等十几秒）；
  3. frontend（5173）—— Vite dev server，代理到 8000 / 8001。

用法：
    ./start_all.sh                        # 全栈启动
    ./start_all.sh --no-frontend          # 只起两个后端
    ./start_all.sh --services app,auth    # 只起指定的服务
    ./start_all.sh --no-reload            # 关闭 uvicorn 热重载

  环境变量：AUTH_PORT / MAIN_PORT / FRONTEND_PORT / RELOAD=0。

Ctrl+C 或 PyCharm 的 Stop 会整组回收所有子进程（含 --reload 派生的 reloader），
不会留下占着端口的孤儿进程。
"""

from __future__ import annotations

import argparse
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"

ALL_SERVICES = ("auth", "app", "frontend")
DEFAULT_PORTS = {"auth": 8001, "app": 8000, "frontend": 5173}

if sys.stdout.isatty():
    C_RESET, C_INFO, C_OK, C_WARN, C_ERR = "\033[0m", "\033[36m", "\033[32m", "\033[33m", "\033[31m"
else:
    C_RESET = C_INFO = C_OK = C_WARN = C_ERR = ""


def info(msg: str) -> None:
    print(f"{C_INFO}[SUP] {C_RESET} {msg}", flush=True)


def ok(msg: str) -> None:
    print(f"{C_OK}[OK]  {C_RESET} {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"{C_WARN}[WARN]{C_RESET} {msg}", flush=True)


def err(msg: str) -> None:
    print(f"{C_ERR}[ERR] {C_RESET} {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 环境探测


def require_python() -> Path:
    venv_python = BACKEND / ".venv" / "bin" / "python"
    python = venv_python if venv_python.exists() else Path(sys.executable)
    if not python.exists():
        raise SystemExit("未找到可用的 Python，请先安装 Python >= 3.10 或创建 backend/.venv")
    return python


def ensure_backend_deps(python: Path) -> None:
    """缺依赖时自动 pip install -e .，避免第一次一键启动直接失败。"""
    probe = subprocess.run(
        [str(python), "-c", "import fastapi, uvicorn, sqlalchemy, aiomysql"],
        cwd=str(BACKEND),
        capture_output=True,
    )
    if probe.returncode == 0:
        return
    warn("后端依赖不完整，开始安装 (pip install -e .) ...")
    subprocess.run([str(python), "-m", "pip", "install", "-e", "."], cwd=str(BACKEND), check=True)
    ok("后端依赖已就绪")


def ensure_frontend_deps() -> None:
    if not shutil_which("node") or not shutil_which("npm"):
        raise SystemExit("未检测到 node / npm，无法启动前端（请安装 Node.js >= 18）")
    vite = FRONTEND / "node_modules" / ".bin" / "vite"
    if vite.exists():
        return
    warn("前端依赖缺失，开始安装 (npm install) ...")
    subprocess.run(["npm", "install"], cwd=str(FRONTEND), check=True)
    ok("前端依赖已就绪")


def shutil_which(cmd: str) -> str | None:
    from shutil import which

    return which(cmd)


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((host, port)) == 0


# ---------------------------------------------------------------- 服务定义


@dataclass
class Service:
    name: str
    label: str
    cmd: list[str]
    cwd: Path
    port: int
    env: dict[str, str] = field(default_factory=dict)
    health_url: str | None = None
    health_headers: dict[str, str] = field(default_factory=dict)
    ready_timeout: float = 30.0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def build_services(selected: list[str], reload: bool) -> list[Service]:
    python = require_python()
    services: list[Service] = []

    for name in ALL_SERVICES:
        if name not in selected:
            continue

        if name in {"auth", "app"}:
            port = int(os.getenv("AUTH_PORT" if name == "auth" else "MAIN_PORT", DEFAULT_PORTS[name]))
            app_spec = "auth.main:app" if name == "auth" else "app.main:app"
            cmd = [str(python), "-m", "uvicorn", app_spec, "--host", "127.0.0.1", "--port", str(port)]
            if reload:
                cmd.append("--reload")
            services.append(
                Service(
                    name=name,
                    label="AUTH" if name == "auth" else "APP",
                    cmd=cmd,
                    cwd=BACKEND,
                    port=port,
                    env=(
                        {
                            # langgraph 在 import 时读 os.getenv，必须进进程环境而不是 app/.env
                            "LANGGRAPH_STRICT_MSGPACK": os.getenv(
                                "LANGGRAPH_STRICT_MSGPACK", "true"
                            )
                        }
                        if name == "app"
                        else {}
                    ),
                    health_url=f"http://127.0.0.1:{port}/health" if name == "auth" else f"http://127.0.0.1:{port}/",
                    ready_timeout=90.0 if name == "app" else 30.0,  # app 启动要预热模型池
                )
            )

        elif name == "frontend":
            port = int(os.getenv("FRONTEND_PORT", DEFAULT_PORTS[name]))
            # 显式绑定 127.0.0.1：vite 默认只监听 localhost(::1)，会导致 127.0.0.1 访问不通，
            # 也让端口探活误判；统一到 127.0.0.1 与其余服务保持一致。
            services.append(
                Service(
                    name="frontend",
                    label="WEB",
                    cmd=[
                        "npm",
                        "run",
                        "dev",
                        "--",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port),
                        "--strictPort",
                    ],
                    cwd=FRONTEND,
                    port=port,
                    ready_timeout=60.0,
                )
            )

    return services


# ---------------------------------------------------------------- 进程管理


def pump(prefix: str, stream) -> None:
    try:
        for line in stream:
            print(f"{prefix} {line}", end="" if line.endswith("\n") else "\n", flush=True)
    except (ValueError, OSError):
        pass


@dataclass
class Running:
    """一个已启动的服务：保留 pgid，父进程被外部杀掉后仍能回收它的子进程。

    uvicorn --reload 的 reloader 会再 spawn 一个 worker；worker 与 reloader 同属
    一个进程组。只按 `Popen.poll()` 判断会漏掉「reloader 被 SIGKILL、worker
    还活者占端口」这种情况，所以 pgid 必须在启动时记下来。
    """

    service: Service
    proc: subprocess.Popen
    pgid: int

    @property
    def exited(self) -> bool:
        return self.proc.poll() is not None


def spawn(service: Service) -> Running:
    env = {**os.environ, "PYTHONUNBUFFERED": "1", **service.env}
    proc = subprocess.Popen(
        service.cmd,
        cwd=str(service.cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,  # 独立进程组：停止时整组回收
    )
    threading.Thread(target=pump, args=(f"[{service.label}]", proc.stdout), daemon=True).start()
    return Running(service=service, proc=proc, pgid=os.getpgid(proc.pid))


def terminate(procs: list[Running]) -> None:
    """整组回收：先 SIGTERM 让 uvicorn 优雅退出，超时再 SIGKILL。

    即使父进程已退出也要对 pgid 动手——reload 模式下的 worker 可能还活着。
    """
    for item in procs:
        try:
            os.killpg(item.pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

    deadline = time.time() + 6
    while time.time() < deadline and any(not item.exited for item in procs):
        time.sleep(0.1)

    for item in procs:
        try:
            os.killpg(item.pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            item.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def probe(service: Service) -> bool:
    if not service.health_url:
        return True
    request = urllib.request.Request(service.health_url, headers=service.health_headers)
    try:
        with urllib.request.urlopen(request, timeout=1.5) as response:
            return 200 <= response.status < 400
    except (urllib.error.URLError, OSError, ValueError):
        return False


# ---------------------------------------------------------------- 主流程


def main() -> int:
    parser = argparse.ArgumentParser(description="AskSource_Helper 本地开发启动（auth / app / frontend）")
    parser.add_argument(
        "--services",
        default="all",
        help="逗号分隔：auth,app,frontend；默认 all",
    )
    parser.add_argument("--no-reload", action="store_true", help="关闭 uvicorn 热重载")
    parser.add_argument("--no-frontend", action="store_true", help="跳过前端")
    args = parser.parse_args()

    if args.services in {"all", ""}:
        selected = list(ALL_SERVICES)
    else:
        selected = [part.strip() for part in args.services.split(",") if part.strip()]
        unknown = [name for name in selected if name not in ALL_SERVICES]
        if unknown:
            err(f"未知服务：{', '.join(unknown)}（可选：{', '.join(ALL_SERVICES)}）")
            return 2
    if args.no_frontend:
        selected = [name for name in selected if name != "frontend"]

    reload = not args.no_reload and os.getenv("RELOAD", "1") != "0"

    # ---------- 预检：依赖、端口 ----------
    python = require_python()
    ensure_backend_deps(python)
    if "frontend" in selected:
        ensure_frontend_deps()

    services = build_services(selected, reload)
    if not services:
        err("没有任何可启动的服务")
        return 1

    busy = [f"{svc.label} {svc.url}" for svc in services if port_in_use(svc.port)]
    if busy:
        err("以下端口已被占用，请先停掉旧进程：\n  " + "\n  ".join(busy))
        err("排查：lsof -nP -iTCP:<端口> -sTCP:LISTEN")
        return 1

    if ("app" in selected or "auth" in selected) and (
        os.getenv("MAIN_PORT", "8000") != "8000" or os.getenv("AUTH_PORT", "8001") != "8001"
    ):
        warn("前端 vite.config.ts 把代理写死到 8000/8001，改端口后前端需同步配置")

    # ---------- 逐个启动并等待就绪 ----------
    procs: list[Running] = []
    stop = threading.Event()

    def on_signal(signum, _frame) -> None:  # noqa: ANN001 - signal handler 签名固定
        info(f"收到信号 {signum}，正在停止全部服务 ...")
        stop.set()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    # PyCharm 关掉 Run 终端时发的是 SIGHUP，不接住就会漏清理、留孤儿进程
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, on_signal)

    for service in services:
        if stop.is_set():
            break
        info(f"启动 {service.label} {service.url} ...")
        item = spawn(service)
        procs.append(item)
        proc = item.proc

        if service.health_url:
            deadline = time.time() + service.ready_timeout
            ready = False
            while time.time() < deadline and not stop.is_set():
                if proc.poll() is not None:
                    err(f"{service.label} 启动失败（code={proc.returncode}），终止其余服务")
                    terminate(procs)
                    return proc.returncode or 1
                if probe(service):
                    ready = True
                    break
                time.sleep(0.3)
            if ready:
                ok(f"{service.label} 就绪：{service.url}")
            else:
                # 继续启动后续服务让用户看到完整日志（app 偶尔只是模型池预热慢）
                warn(f"{service.label} 在 {service.ready_timeout:.0f}s 内未就绪，继续启动后续服务")

    # ---------- 汇总 ----------
    print()
    for item in procs:
        ok(f"{item.service.label:<4} {item.service.url}")
    extra = ""
    if any(item.service.name == "frontend" for item in procs):
        extra = "\n 前端入口：http://127.0.0.1:" + str(
            next(item.service.port for item in procs if item.service.name == "frontend")
        )
    info(f"全部服务已启动{extra}\n  按 Ctrl+C 停止（会整组回收子进程）")

    # ---------- 监控：任一服务退出即全停 ----------
    exit_code = 0
    while not stop.is_set():
        for item in procs:
            code = item.proc.poll()
            if code is not None:
                err(f"{item.service.label} 已退出（code={code}），停止其余服务")
                exit_code = code or 1
                stop.set()
                break
        time.sleep(0.2)

    terminate(procs)
    info("已全部停止")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
