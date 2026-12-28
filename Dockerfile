# CUDA 镜像标签默认与 scripts/lib/cuda.env 一致；构建时可 --build-arg 覆盖。
ARG CUDA_IMAGE_TAG=12.8.1
ARG CUDA_VERSION=12.8

# 多阶段构建 - 构建阶段
FROM nvidia/cuda:${CUDA_IMAGE_TAG}-devel-ubuntu22.04 AS builder

ARG CUDA_IMAGE_TAG
ARG CUDA_VERSION

ENV DEBIAN_FRONTEND=noninteractive
ENV PIP_NO_CACHE_DIR=1
ENV UV_CACHE_DIR=/tmp/uv-cache

# 安装构建依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    software-properties-common \
    && add-apt-repository -y ppa:deadsnakes/ppa \
    && apt-get update && apt-get install -y --no-install-recommends \
    python3.12 \
    python3.12-dev \
    python3.12-venv \
    python3-pip \
    build-essential \
    pkg-config \
    git \
    && ln -sf /usr/bin/python3.12 /usr/bin/python \
    && pip3 install --no-cache-dir uv \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /tmp/* \
    && rm -rf /var/tmp/* \
    && rm -rf /root/.cache

WORKDIR /build

# 复制依赖文件
COPY pyproject.toml uv.lock ./
ARG PALLAS_AI_VERSION

# 创建虚拟环境并安装依赖
RUN uv venv --python 3.12 \
    && SETUPTOOLS_SCM_PRETEND_VERSION_FOR_PALLAS_BOT_AI="${PALLAS_AI_VERSION#v}" uv sync --locked --all-groups --extra gpu \
    && find /build/.venv -name "*.pyc" -delete \
    && find /build/.venv -name "__pycache__" -type d -prune -exec rm -rf {} + \
    && rm -rf /tmp/uv-cache \
    && rm -rf /root/.cache

# 运行时阶段
FROM nvidia/cuda:${CUDA_IMAGE_TAG}-runtime-ubuntu22.04 AS runtime

ARG CUDA_IMAGE_TAG
ARG CUDA_VERSION
ARG BUILDKIT_INLINE_CACHE=1

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV CUDA_VISIBLE_DEVICES=0
ENV PATH="/server/.venv/bin:$PATH"

LABEL org.opencontainers.image.title="Pallas-Bot AI"
LABEL org.opencontainers.image.description="AI-powered bot with chat, singing, and TTS capabilities"
LABEL org.opencontainers.image.vendor="Pallas-Bot"
LABEL org.opencontainers.image.version="latest"
LABEL org.opencontainers.image.cuda.version="${CUDA_VERSION}"

# 只安装运行时依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    software-properties-common \
    && add-apt-repository -y ppa:deadsnakes/ppa \
    && apt-get update && apt-get install -y --no-install-recommends \
    python3.12 \
    python3.12-venv \
    wget \
    curl \
    aria2 \
    unzip \
    ffmpeg \
    libsndfile1 \
    git \
    && ln -sf /usr/bin/python3.12 /usr/bin/python \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /tmp/* \
    && rm -rf /var/tmp/*

WORKDIR /server

# 从构建阶段复制虚拟环境
COPY --from=builder /build/.venv /server/.venv

# 创建必要的目录
RUN mkdir -p logs resource/chat/models resource/sing/models resource/tts

# 复制应用代码
ARG PALLAS_AI_VERSION
ENV PALLAS_AI_VERSION=${PALLAS_AI_VERSION}
COPY app/ ./app/
COPY pyncm_async/ ./pyncm_async/
COPY Docker/ ./Docker/
COPY scripts/cuda.env scripts/cuda_env.sh ./scripts/
COPY .env* ./

# Git相关操作
COPY .git* ./
RUN if [ -f .gitmodules ]; then \
        git init \
        && git config --global --add safe.directory /server \
        && git submodule update --init --recursive || true; \
    fi \
    && chmod +x /server/Docker/startup.sh /server/Docker/downloader.sh

CMD ["/server/Docker/startup.sh"]
