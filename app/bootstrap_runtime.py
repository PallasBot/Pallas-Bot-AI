"""Post-sync bootstrap, executed in the AI project interpreter."""

import argparse
import os
import shutil
import sys
import time
from pathlib import Path

import redis
from dotenv import dotenv_values, set_key

from app.bootstrap import health_check, parse_args, run_quiet
from app.runtime_ctl import control, redis_url


def verify_managed(args: argparse.Namespace) -> bool:
    try:
        from app.core.config import Settings  # noqa: PLC0415

        settings = Settings()
        values = {k.lower(): v for k, v in dotenv_values(".env").items()}
        tokens = {str(values[k]).strip() for k in ("pallas_ai_api_token", "api_bearer_token") if values.get(k)}
        return (
            len(tokens) == 1
            and bool(settings.api_bearer_token.strip())
            and settings.api_bearer_token.strip() in tokens
            and settings.callback_host == values.get("callback_host") == args.bot_host
            and settings.callback_port == int(values.get("callback_port") or 0) == args.bot_port
            and settings.celery_task_packages.strip().lower()
            == str(values.get("celery_task_packages")).strip().lower()
            == "all"
            and settings.redis_url == values.get("redis_url") == redis_url()
        )
    except Exception:
        return False


def configure(args: argparse.Namespace) -> None:
    path = Path(".env")
    if dotenv_values(path).get("CALLBACK_HOST") in (None, "", "localhost"):
        set_key(path, "CALLBACK_HOST", args.bot_host, quote_mode="never")
    set_key(path, "CALLBACK_PORT", str(args.bot_port), quote_mode="never")
    set_key(path, "CELERY_TASK_PACKAGES", "all", quote_mode="never")


def ping() -> bool:
    try:
        with redis.Redis.from_url(redis_url(), socket_connect_timeout=1, socket_timeout=1) as client:
            return bool(client.ping())
    except Exception:
        return False


def docker_redis() -> bool:
    if not shutil.which("docker") or not run_quiet(["docker", "info"]):
        print("请启动 Docker 或 Docker Desktop，也可自备 Redis 并设置 REDIS_URL", file=sys.stderr)
        return False
    if not run_quiet(["docker", "compose", "-f", "docker-compose.4.0-ci.yml", "up", "-d", "redis"]):
        return False
    for _ in range(30):
        if ping():
            return True
        time.sleep(1)
    return False


def prepare(args: argparse.Namespace) -> int:
    managed = args.managed_config_prepared
    if not args.check_only:
        if managed:
            if not verify_managed(args):
                print("受管配置与实际运行设置不一致", file=sys.stderr)
                return 1
        else:
            configure(args)
    ready = ping()
    if not ready and not (managed or args.check_only or os.getenv("PALLAS_SKIP_REDIS") == "1"):
        ready = docker_redis()
    if not ready:
        print("已配置 Redis 不可达", file=sys.stderr)
        if managed and not args.check_only:
            return 1
    port = os.getenv("UVICORN_PORT") or dotenv_values(".env").get("UVICORN_PORT") or "9099"
    if args.check_only:
        health_check(port)
        return 0
    if args.no_start:
        return 0
    started = control("start", "all") == 0
    if not started:
        print("部分服务启动失败", file=sys.stderr)
    healthy = health_check(port, after_start=True)
    return int(managed and not (started and healthy))


if __name__ == "__main__":
    try:
        raise SystemExit(prepare(parse_args()))
    except (OSError, ValueError):
        print("安装失败，请检查 .env 和本机运行环境", file=sys.stderr)
        raise SystemExit(1) from None
