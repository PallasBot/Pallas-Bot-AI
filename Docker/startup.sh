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

is_valid_pid() {
    local pid="${1:-}"
    [[ "$pid" =~ ^[1-9][0-9]*$ ]]
}

SHUTTING_DOWN=0
CELERY_MEDIA_PID=""
CELERY_FAST_PID=""
UVICORN_PID=""

shutdown_all() {
    if [ "$SHUTTING_DOWN" -eq 1 ]; then
        return 0
    fi
    SHUTTING_DOWN=1
    echo "正在关闭服务..."

    local pids=()
    local names=()
    local idx
    for pair in \
        "${UVICORN_PID}:FastAPI" \
        "${CELERY_FAST_PID}:Celery Fast Worker" \
        "${CELERY_MEDIA_PID}:Celery Media Worker"; do
        local pid="${pair%%:*}"
        local name="${pair#*:}"
        if is_valid_pid "$pid" && kill -0 "$pid" 2>/dev/null; then
            echo "发送 SIGTERM 给 $name (PID: $pid)..."
            kill -TERM "$pid" 2>/dev/null || true
            pids+=("$pid")
            names+=("$name")
        fi
    done

    if [ "${#pids[@]}" -eq 0 ]; then
        return 0
    fi

    # 统一 20s 优雅停机窗口，确保所有子进程并行收到 SIGTERM 并在容器 stop_grace_period 内完成收敛
    for _ in $(seq 1 20); do
        local alive=0
        for pid in "${pids[@]}"; do
            if kill -0 "$pid" 2>/dev/null; then
                alive=1
                break
            fi
        done
        if [ "$alive" -eq 0 ]; then
            return 0
        fi
        sleep 1
    done

    for idx in "${!pids[@]}"; do
        local pid="${pids[$idx]}"
        local name="${names[$idx]}"
        if kill -0 "$pid" 2>/dev/null; then
            echo "$name (PID: $pid) 超时，强制 SIGKILL"
            kill -KILL "$pid" 2>/dev/null || true
        fi
    done
}

trap 'shutdown_all; exit 0' SIGTERM SIGINT

START_FAST_WORKER=1
case "${AI_START_FAST_WORKER:-true}" in
    0|false|FALSE|no|NO|off|OFF)
        START_FAST_WORKER=0
        ;;
esac

FAST_CONCURRENCY="${CELERY_FAST_WORKER_CONCURRENCY:-6}"
if ! [[ "$FAST_CONCURRENCY" =~ ^[1-9][0-9]*$ ]]; then
    echo "⚠️  CELERY_FAST_WORKER_CONCURRENCY=${FAST_CONCURRENCY} 无效，回退默认值 6"
    FAST_CONCURRENCY=6
fi

echo "启动 Celery Worker (media 队列: 唱歌/TTS/遗留 chat)..."
CELERY_TASK_PACKAGES="${AI_MEDIA_WORKER_PACKAGES:-sing,tts,chat}" \
    /server/.venv/bin/python -m celery -A app.core.celery worker \
    --loglevel=warning -Q media -n media@%h >> logs/celery-media.log 2>&1 &
CELERY_MEDIA_PID=$!

sleep 5
if kill -0 "$CELERY_MEDIA_PID" 2>/dev/null; then
    echo "✅ Celery Worker (media) 启动成功 (PID: $CELERY_MEDIA_PID)"
else
    echo "❌ Celery Worker (media) 启动失败"
    shutdown_all
    exit 1
fi

if [ "$START_FAST_WORKER" -eq 1 ]; then
    echo "启动 Celery Worker (fast 队列: 随机播放/点歌, concurrency=$FAST_CONCURRENCY)..."
    CELERY_TASK_PACKAGES="${AI_FAST_WORKER_PACKAGES:-fast}" \
        /server/.venv/bin/python -m celery -A app.core.celery worker \
        --loglevel=warning -Q fast --concurrency "$FAST_CONCURRENCY" \
        -n fast@%h >> logs/celery-fast.log 2>&1 &
    CELERY_FAST_PID=$!

    sleep 3
    if kill -0 "$CELERY_FAST_PID" 2>/dev/null; then
        echo "✅ Celery Worker (fast) 启动成功 (PID: $CELERY_FAST_PID)"
    else
        echo "❌ Celery Worker (fast) 启动失败"
        shutdown_all
        exit 1
    fi
else
    echo "ℹ️  已按 AI_START_FAST_WORKER=${AI_START_FAST_WORKER} 跳过 Celery Fast Worker"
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
    shutdown_all
    exit 1
fi

echo "=== 服务已启动 ==="
echo "API 地址: http://0.0.0.0:9099"
echo "Celery (media) PID: $CELERY_MEDIA_PID"
if is_valid_pid "$CELERY_FAST_PID"; then
    echo "Celery (fast) PID: $CELERY_FAST_PID"
fi
echo "Uvicorn PID: $UVICORN_PID"
echo "================="

while true; do
    if ! kill -0 "$CELERY_MEDIA_PID" 2>/dev/null; then
        echo "❌ Celery Worker (media) 已退出"
        shutdown_all
        wait "$CELERY_MEDIA_PID" || true
        exit 1
    fi
    if [ "$START_FAST_WORKER" -eq 1 ] && is_valid_pid "$CELERY_FAST_PID" && ! kill -0 "$CELERY_FAST_PID" 2>/dev/null; then
        echo "❌ Celery Worker (fast) 已退出"
        shutdown_all
        wait "$CELERY_FAST_PID" || true
        exit 1
    fi
    if ! kill -0 "$UVICORN_PID" 2>/dev/null; then
        echo "❌ FastAPI 已退出"
        shutdown_all
        wait "$UVICORN_PID" || true
        exit 1
    fi
    sleep 2
done
