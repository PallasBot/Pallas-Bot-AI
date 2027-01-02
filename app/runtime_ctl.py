"""Native service lifecycle control for source installations."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import redis
from dotenv import dotenv_values

from app.runtime_env import PROJECT_PYTHON, ROOT, child_env

WINDOWS = os.name == "nt"
SERVICES = ("api", "media", "fast")
FORCE_WAIT = 3


def launch(name: str, pidfile: Path, log: Path) -> subprocess.Popen:
    env = child_env()
    if url := env.get("PALLAS_REDIS_URL"):
        env["REDIS_URL"] = url
    python = str(PROJECT_PYTHON) if PROJECT_PYTHON.is_file() else sys.executable
    if name == "api":
        args = [python, "-m", "app.run_api_with_pid", str(pidfile)]
    else:
        env["CELERY_TASK_PACKAGES"] = "fast" if name == "fast" else "sing,tts,chat"
        args = [python, "-m", "celery", "-A", "app.core.celery", "worker", "--loglevel=warning", "-Q", name]
        if name == "fast":
            args.extend(["--concurrency", env.get("CELERY_FAST_WORKER_CONCURRENCY") or "6"])
        args.extend(["-n", f"{name}@%h", f"--pidfile={pidfile}"])
    # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW (constants absent on POSIX).
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200) | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    options = {"creationflags": flags} if WINDOWS else {"start_new_session": True}
    with log.open("ab") as stream:
        return subprocess.Popen(
            args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT, **options
        )


def pid_alive(proc: psutil.Process) -> bool:
    try:
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def owns_process(proc: psutil.Process, name: str, pidfile: Path) -> bool:
    if pidfile.stat().st_mtime + 1 < proc.create_time() or Path(proc.cwd()).resolve() != ROOT:
        return False
    args = proc.cmdline()
    if name == "api":
        return any(
            args[i : i + 2] == ["-m", "app.run_api_with_pid"] and (ROOT / args[i + 2]).resolve() == pidfile.resolve()
            for i in range(len(args) - 2)
        )
    return (
        any(Path(arg).name.split(".")[0] == "celery" for arg in args)
        and "app.core.celery" in args
        and "worker" in args
        and any(args[i : i + 2] == ["-Q", name] for i in range(len(args) - 1))
        and any(
            arg.startswith("--pidfile=") and (ROOT / arg.split("=", 1)[1]).resolve() == pidfile.resolve()
            for arg in args
        )
    )


def service_process(name: str, pidfile: Path) -> psutil.Process | None:
    try:
        raw = pidfile.read_text(encoding="ascii").strip()
        if not raw:
            return None
        if not raw.isdecimal() or not 0 < int(raw) <= 0xFFFFFFFF:
            raise ValueError("invalid pid")
        proc = psutil.Process(int(raw))
        if not pid_alive(proc):
            return None
        if not owns_process(proc, name, pidfile):
            raise ValueError("foreign pid")
        return proc
    except (FileNotFoundError, psutil.NoSuchProcess):
        return None


def has_summary(log: Path, offset: int) -> bool:
    with log.open("rb") as stream:
        stream.seek(max(offset, log.stat().st_size - 65536))
        data = stream.read()
    return b"startup summary:" in data or "启动摘要".encode() in data


def start_one(name: str, pidfile: Path) -> bool:
    if proc := service_process(name, pidfile):
        print(f"[{name}] 已在运行 (PID {proc.pid})")
        return True
    pidfile.parent.mkdir(exist_ok=True, parents=True)
    pidfile.unlink(missing_ok=True)
    log = pidfile.with_name("api.log" if name == "api" else f"celery-{name}.log")
    offset = log.stat().st_size if log.exists() else 0
    wait = int(
        os.getenv("PALLAS_START_WAIT_API_SEC", "20") if name == "api" else os.getenv("PALLAS_START_WAIT_SEC", "90")
    )
    child = launch(name, pidfile, log)
    deadline = time.monotonic() + wait
    while child.poll() is None and time.monotonic() < deadline:
        time.sleep(0.25)
        if proc := service_process(name, pidfile):
            # Worker PID files are created after task imports. INFO may be disabled.
            if name != "api":
                deadline = min(deadline, time.monotonic() + 1)
            if has_summary(log, offset) or time.monotonic() >= deadline:
                break
    still_running = child.poll() is None
    if still_running and (proc := service_process(name, pidfile)):
        print(f"[{name}] 已启动 (PID {proc.pid})")
        return True
    if still_running and isinstance(getattr(child, "pid", None), int):
        send_stop(child.pid, force=False)
    print(f"[{name}] 启动失败，见 {log.name}")
    return False


def send_stop(pid: int, *, force: bool) -> None:
    try:
        if WINDOWS:
            args = ["taskkill", "/PID", str(pid), "/T"]
            if force:
                args.append("/F")
            subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=10)
        else:
            sig = signal.SIGKILL if force else signal.SIGTERM
            if os.getpgid(pid) == pid:
                os.killpg(pid, sig)
            else:
                os.kill(pid, sig)
    except ProcessLookupError:
        pass


def stop_one(name: str, pidfile: Path) -> bool:
    proc = service_process(name, pidfile)
    if proc is None:
        pidfile.unlink(missing_ok=True)
        print(f"[{name}] 未在运行")
        return True
    alive = pid_alive(proc)
    for force, wait in ((False, int(os.getenv("PALLAS_STOP_WAIT_SEC", "20"))), (True, FORCE_WAIT)):
        if not alive:
            break
        send_stop(proc.pid, force=force)
        deadline = time.monotonic() + wait
        while (alive := pid_alive(proc)) and time.monotonic() < deadline:
            time.sleep(0.2)
    if alive:
        print(f"[{name}] 停止失败")
        return False
    if pidfile.exists() and pidfile.read_text(encoding="ascii").strip() == str(proc.pid):
        pidfile.unlink(missing_ok=True)
    print(f"[{name}] 已退出")
    return True


def redis_url() -> str:
    return (
        os.getenv("PALLAS_REDIS_URL")
        or os.getenv("REDIS_URL")
        or dotenv_values(ROOT / ".env").get("REDIS_URL")
        or "redis://localhost:6379/0"
    )


def purge_stale() -> bool:
    try:
        with redis.Redis.from_url(redis_url(), socket_connect_timeout=1, socket_timeout=2) as client:
            pattern = "celery-task-meta-*"
            deleted = {pattern: 0}
            cursor = 0
            while True:
                cursor, keys = client.scan(cursor, match=pattern, count=200)
                if keys:
                    deleted[pattern] += client.delete(*keys)
                if not cursor:
                    break
            for key in ("unacked", "unacked_index"):
                deleted[key] = client.delete(key)
        print(json.dumps({"redis": "configured", "deleted": deleted}))
        return True
    except Exception:
        print(json.dumps({"redis": "configured", "error": "redis_cleanup_failed"}))
        return False


def operate(action: str, name: str) -> bool:
    pidfile = ROOT / (os.getenv("PALLAS_LOG_DIR") or "logs") / f"{name}.pid"
    try:
        if action == "start":
            return start_one(name, pidfile)
        if action == "stop":
            return stop_one(name, pidfile)
        proc = service_process(name, pidfile)
        print(f"[{name}] 运行中 (PID {proc.pid})" if proc else f"[{name}] 未运行")
        return True
    except (OSError, ValueError, OverflowError, psutil.Error, subprocess.SubprocessError):
        print(f"[{name}] 操作失败，请检查进程归属、权限和配置", file=sys.stderr)
        return False


def control(command: str, target: str = "all") -> int:
    targets = SERVICES if target == "all" else (target,)
    if command == "purge-stale":
        return int(not purge_stale())
    if command in ("stop", "restart", "restart-clean"):
        stopped = [operate("stop", name) for name in reversed(targets)]
        if not all(stopped) or command == "stop":
            return int(not all(stopped))
    ok = True
    if command == "restart-clean" and target != "api":
        ok = purge_stale()
    for name in targets:
        if not operate("status" if command == "status" else "start", name):
            ok = False
    return int(not ok)
