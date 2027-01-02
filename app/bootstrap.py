"""Source installer. This stage must work before the AI environment exists."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from http.client import HTTPConnection, HTTPException

from app.runtime_env import PROJECT_PYTHON, ROOT, child_env

PALLAS_MANAGED_CONFIG_PREPARED_PROTOCOL = 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="安装或检查 Pallas AI 媒体服务")
    for name in ("check-only", "no-start", "managed-config-prepared", "with-media", "remote-only"):
        parser.add_argument(f"--{name}", action="store_true")
    parser.add_argument("--bot-host", default=os.getenv("PALLAS_BOT_HOST") or "localhost")
    parser.add_argument("--bot-port", type=int, default=os.getenv("PALLAS_BOT_PORT") or "8088")
    args = parser.parse_args(argv)
    if not 0 < args.bot_port < 65536 or not args.bot_host.strip() or any(c in args.bot_host for c in "\r\n"):
        parser.error("回调地址或端口无效")
    return args


def run_quiet(args: list[str], *, timeout: float | None = None) -> bool:
    limit = float(os.getenv("PALLAS_BOOTSTRAP_CMD_TIMEOUT_SEC", "900")) if timeout is None else timeout
    try:
        return (
            subprocess.run(
                args,
                cwd=ROOT,
                env=child_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=limit,
            ).returncode
            == 0
        )
    except subprocess.TimeoutExpired:
        return False


def configured_port() -> str:
    if env_port := os.getenv("UVICORN_PORT", "").strip():
        return env_port
    env_file = ROOT / ".env"
    if env_file.is_file():
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                raw = line.strip()
                if raw.startswith("UVICORN_PORT="):
                    value = raw.split("=", 1)[1].strip().strip("\"'")
                    if value:
                        return value
        except OSError:
            pass
    return "9099"


def install(managed: bool) -> bool:
    path = ROOT / ".env"
    if not path.is_file():
        if managed:
            print("缺少已确认的受管 .env", file=sys.stderr)
            return False
        shutil.copyfile(ROOT / ".env.example", path)
    extra = "gpu" if os.getenv("PALLAS_GPU") == "1" else "cpu"
    print(f"正在安装媒体依赖 ({extra})", flush=True)
    locked = ["--locked"] if managed else []
    if not run_quiet(["uv", "sync", *locked, "--all-groups", "--extra", extra]):
        print("uv sync 失败，请检查锁文件和依赖源", file=sys.stderr)
        return False
    if not (ROOT / ".git").exists():
        return True
    try:
        if shutil.which("git") and run_quiet(["git", "submodule", "update", "--init", "--recursive"]):
            return True
    except OSError:
        pass
    if managed:
        print("受管安装失败，请检查 Git 和子模块更新", file=sys.stderr)
        return False
    print("警告：子模块更新失败，媒体功能可能不可用", file=sys.stderr)
    return True


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = parse_args(argv)
    if not shutil.which("uv"):
        print("请先安装 uv", file=sys.stderr)
        return 1
    if not shutil.which("ffmpeg"):
        hint = "winget install --id Gyan.FFmpeg -e" if os.name == "nt" else "apt install ffmpeg 或 brew install ffmpeg"
        print(f"未找到 ffmpeg，唱歌和 TTS 可能不可用。可使用 {hint}", file=sys.stderr)
    try:
        if not args.check_only and not install(args.managed_config_prepared):
            return 1
        if args.check_only and not PROJECT_PYTHON.is_file():
            print("未安装 AI 虚拟环境，无法使用 Redis 客户端")
            health_check(configured_port())
            return 0
        return subprocess.run(
            [str(PROJECT_PYTHON), "-m", "app.bootstrap_runtime", *argv], cwd=ROOT, env=child_env(), check=False
        ).returncode
    except OSError:
        print("无法准备 AI 环境，请检查项目文件和执行权限", file=sys.stderr)
        return 1


def probe_health(port: str, timeout: float) -> bool:
    try:
        connection = HTTPConnection("127.0.0.1", int(port), timeout=timeout)
        try:
            connection.request("GET", "/health")
            response = connection.getresponse()
            return response.status == 200 and isinstance(json.load(response), dict)
        finally:
            connection.close()
    except (OSError, HTTPException, ValueError, OverflowError):
        return False


def health_check(port: str, *, after_start: bool = False) -> bool:
    deadline = time.monotonic() + (3 if after_start else 10)
    while (remaining := deadline - time.monotonic()) > 0:
        if probe_health(port, remaining):
            print("API 健康检查通过")
            return True
        if not after_start:
            break
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    print("API 健康检查失败，请检查 logs/api.log", file=sys.stderr)
    return False


if __name__ == "__main__":
    raise SystemExit(main())
