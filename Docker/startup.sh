#!/bin/bash

set -e  # 出现错误立即退出
set -o pipefail  # 管道命令错误退出

# 切换到服务器目录
cd /server

# 确保日志目录存在
mkdir -p logs

echo "=== Pallas-Bot AI 启动脚本 ==="

# shellcheck disable=SC1091
if [ -f /server/scripts/cuda_env.sh ]; then
    . /server/scripts/cuda_env.sh
elif [ -f "$(dirname "$0")/../scripts/cuda_env.sh" ]; then
    . "$(dirname "$0")/../scripts/cuda_env.sh"
fi

if type detect_cuda_home >/dev/null 2>&1 && detect_cuda_home; then
    echo "✅ CUDA_HOME=$CUDA_HOME"
fi

# 检查 GPU 可用性
echo "检查 GPU 可用性..."
if nvidia-smi > /dev/null 2>&1; then
    echo "✅ GPU 可用"
    nvidia-smi --query-gpu=name,memory.total --format=csv,noheader
else
    echo "⚠️  GPU 不可用，将使用 CPU 模式"
fi

# 同一事务入口处理下载和解压；失败明确保留旧资产，继续启动供管理端诊断。
if ! /server/.venv/bin/python -c 'from app.media.assets import run_asset_cli; run_asset_cli()'; then
    echo "⚠️ 模型准备未完成，请查看管理端状态"
fi

echo "✅ 模型文件处理完成"

stop_child() {
    local pid="$1"
    local name="$2"
    if kill -0 "$pid" 2>/dev/null; then
        echo "停止 $name (PID: $pid)..."
        kill -TERM "$pid" 2>/dev/null || true
        for _ in $(seq 1 20); do
            kill -0 "$pid" 2>/dev/null || return 0
            sleep 1
        done
        echo "$name 超时，强制 SIGKILL"
        kill -KILL "$pid" 2>/dev/null || true
    fi
}

shutdown_all() {
    echo "正在关闭服务..."
    stop_child "${UVICORN_PID:-0}" "FastAPI"
    stop_child "${CELERY_MEDIA_PID:-0}" "Celery Media Worker"
}

trap 'shutdown_all; exit 0' SIGTERM SIGINT

echo "启动 Celery Worker (media 队列: 唱歌/TTS/chat)..."
CELERY_TASK_PACKAGES="${AI_MEDIA_WORKER_PACKAGES:-sing,tts,chat}" \
    /server/.venv/bin/python -m celery -A app.core.celery worker \
    --loglevel=warning -Q media -n media@%h >> logs/celery-media.log 2>&1 &
CELERY_MEDIA_PID=$!

sleep 5
if kill -0 "$CELERY_MEDIA_PID" 2>/dev/null; then
    echo "✅ Celery Worker (media) 启动成功 (PID: $CELERY_MEDIA_PID)"
else
    echo "❌ Celery Worker (media) 启动失败"
    exit 1
fi

# 启动 FastAPI 服务器
echo "启动 FastAPI 服务器..."
/server/.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 9099 --log-level warning >> logs/uvicorn.log 2>&1 &
UVICORN_PID=$!

sleep 3
if kill -0 "$UVICORN_PID" 2>/dev/null; then
    echo "✅ FastAPI 启动成功 (PID: $UVICORN_PID)"
else
    echo "❌ FastAPI 启动失败"
    stop_child "$CELERY_MEDIA_PID" "Celery Media Worker"
    exit 1
fi

echo "=== 服务已启动 ==="
echo "API 地址: http://0.0.0.0:9099"
echo "Celery (media) PID: $CELERY_MEDIA_PID"
echo "Uvicorn PID: $UVICORN_PID"
echo "================="

while true; do
    if ! kill -0 "$CELERY_MEDIA_PID" 2>/dev/null; then
        echo "❌ Celery Worker (media) 已退出"
        stop_child "$UVICORN_PID" "FastAPI"
        wait "$CELERY_MEDIA_PID"
        exit 1
    fi
    if ! kill -0 "$UVICORN_PID" 2>/dev/null; then
        echo "❌ FastAPI 已退出"
        stop_child "$CELERY_MEDIA_PID" "Celery Media Worker"
        wait "$UVICORN_PID"
        exit 1
    fi
    sleep 2
done
