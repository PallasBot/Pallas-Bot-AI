<div align="center">
  <img alt="Pallas-Bot-AI 品牌头像" src="./docs/assets/brand-avatar.png" width="220" height="220" />
  <h1>Pallas-Bot-AI</h1>

  <p><b>给牛牛添上唱歌和说话的本事。</b><br>
  Pallas-Bot 可选的媒体运行时，负责翻唱、点歌和语音合成。</p>

[![最新版本](https://img.shields.io/github/v/release/PallasBot/Pallas-Bot-AI)](https://github.com/PallasBot/Pallas-Bot-AI/releases/latest)
[![license](https://img.shields.io/badge/license-AGPL3.0-FE7D37)](./LICENSE)
[![python](https://img.shields.io/badge/Python-3.12-blue)](https://www.python.org/)
[![stars](https://img.shields.io/github/stars/PallasBot/Pallas-Bot-AI?style=social)](https://github.com/PallasBot/Pallas-Bot-AI/stargazers)

[Bot 主仓](https://github.com/PallasBot/Pallas-Bot) · [文档站](https://PallasBot.github.io/Pallas-Bot-Docs/) · [AI Runtime 安装](https://PallasBot.github.io/Pallas-Bot-Docs/maintainer/install/ai-runtime) · [反馈问题](https://github.com/PallasBot/Pallas-Bot-AI/issues)
</div>

## 🐮 牛牛多了什么本事？

安装 [Pallas-Bot](https://github.com/PallasBot/Pallas-Bot)、官方扩展 [pallas-plugin-ai-media](https://github.com/PallasBot/Plugin-Ai-Media)，并准备好本服务和对应资源后，牛牛可以：

| 在群里发送 | 牛牛会做什么 |
| --- | --- |
| `牛牛唱歌 晴天` | 用配置好的音色翻唱指定歌曲 |
| `牛牛点歌 晴天` | 播放网易云音乐原曲 |
| `牛牛唱歌` | 从已有翻唱缓存中随机播放一首 |
| `牛牛说 你好呀` | 把空格后的文字读出来 |

普通聊天、记忆和工具调用由 Bot 内核直接连接模型提供方，**不需要部署本服务**。本仓还保留可选的遗留 RWKV 酒后对话，和普通 LLM 聊天是两条独立路径。

## 🚀 怎么接入？

最低支持 [Pallas-Bot v4.5.0](https://github.com/PallasBot/Pallas-Bot/releases/tag/v4.5.0)（`d9b0e687`），完整提交号见 [兼容性清单](release-manifest.json)。该版本可手动配置媒体服务。下文的受管安装增强、专用 Redis、任务进度与快速队列日志预计随 Bot v4.6.0 和配套 WebUI 提供。

### 本机源码部署：从 Bot 控制台安装

1. 部署 [Pallas-Bot](https://PallasBot.github.io/Pallas-Bot-Docs/guide/quickstart) 并安装媒体插件，打开 **数据 → 媒体 → 媒体服务**。
2. 选择「下载并安装」，预览安装计划。核对 Redis 来源、磁盘空间和所需资源。唱歌和语音合成需要 `ffmpeg`；使用 GPU 时还要检查 NVIDIA 驱动。
3. 确认计划，允许安装器准备连接凭据并启动服务。查看能力自检结果，按提示补齐模型并配置音色。
4. 在测试群发送上表中对应的命令，确认收到音频。首次试唱请带上歌名，随机播放需要已有翻唱缓存。

**Redis 怎么选？** 已有 Redis（包括 Docker 实例）时，在 AI 服务的 `.env` 中显式设置 `REDIS_URL`，再重新预检。安装器优先使用该连接，不会自动沿用 Bot 的全局 Redis。没有现成实例时，Debian 13 amd64 上以非 root 身份运行的本机受管安装可在预检通过后创建专用 Redis；其他环境请自行提供 Redis。详见 [AI Runtime 安装指南](https://PallasBot.github.io/Pallas-Bot-Docs/maintainer/install/ai-runtime)。

### Docker 或远程部署：连接已有服务

在运行 AI 服务的环境中配置 Redis，将 `PALLAS_AI_API_TOKEN` 与 Bot 控制台「媒体服务」中的 Bearer Token 设为同一值。将 `CALLBACK_HOST` / `CALLBACK_PORT` 指向 AI 服务能访问的 Bot 地址。跨容器或跨机器时，`localhost` 只指向当前环境。

> [!IMPORTANT]
> 部署前请按 [部署指南](docs/Deployment.md) 选择 CPU 或 GPU 环境，并在目标设备上验证实际推理。

Docker 稳定镜像 `pallasbot/pallas-bot-ai:latest` 对应已发布版本；开发分支镜像需要手动触发构建，不能保证与最新提交同步。仓库根目录的 `docker-compose.yml` 提供独立的 AI 服务与 Redis 编排（通过 `PALLAS_AI_IMAGE_TAG` 指定镜像标签，默认 `latest`；内置 `media` 与 `fast` 双 worker 需 `v4.1.18+` 或从当前源码构建的镜像）；Bot 容器接入请参考 [Bot Docker 部署指南](https://PallasBot.github.io/Pallas-Bot-Docs/maintainer/deploy/docker)、`deploy/docker-compose.bot-join-ai.example.yml` 和 [AI 部署说明](docs/Deployment.md)，按实际环境核对网络、回调与鉴权。

## 🛠️ 管理与排障

在 Bot 控制台打开 **数据 → 媒体**，先看「媒体任务」中的排队状态、执行阶段和结果，再按问题选择「运行日志」来源：

| 问题 | 日志来源 |
| --- | --- |
| 服务启动失败、请求未到达或鉴权失败 | Web 服务（`uvicorn`） |
| 翻唱、语音合成或模型加载失败 | 媒体队列（`celery-media`） |
| 点歌或随机播放没有响应 | 快速队列（`celery-fast`） |

在已安装的 AI Runtime 目录中，可以使用统一入口管理 API 和两个 worker：

```bash
uv run pallas-ai status
uv run pallas-ai start
uv run pallas-ai restart media
uv run pallas-ai restart fast
uv run pallas-ai stop
```

源码部署的日志位于 `logs/`。使用默认端口时，可在 AI 服务所在机器检查 API 是否响应：

```bash
curl -s http://127.0.0.1:9099/health | python3 -m json.tool
```

健康检查仅说明服务能够响应，不代表模型推理或 Bot 回调已验证。控制台的能力检查可进一步检查资源与 worker；最终仍需实际提交任务并确认收到媒体结果。

> [!WARNING]
> `/api` 和 `/v1` 业务接口及 AI → Bot 回调需要匹配的 Bearer Token；未配置时业务接口返回 503，回调不会匿名发送。不要将未受保护的服务端口直接暴露到公网。`/v1` 是推荐接口，`/api` 保留兼容；接口与任务状态详情见 [运行时架构](docs/architecture/runtime.md)。

## 📖 文档与相关项目

- [文档索引](docs/README.md) · [部署指南](docs/Deployment.md) · [运行时架构](docs/architecture/runtime.md)
- [LLM 对话、媒体与 AI Runtime](https://PallasBot.github.io/Pallas-Bot-Docs/guide/ai-runtime-choice) · [唱歌插件](https://PallasBot.github.io/Pallas-Bot-Docs/plugins/sing) · [TTS 插件](https://PallasBot.github.io/Pallas-Bot-Docs/plugins/tts)

| 仓库 | 说明 |
| --- | --- |
| [Pallas-Bot](https://github.com/PallasBot/Pallas-Bot) | Bot 本体与普通 LLM 聊天 |
| [Plugin-Ai-Media](https://github.com/PallasBot/Plugin-Ai-Media) | 唱歌、点歌与语音扩展 |
| [Pallas-Bot-WebUI](https://github.com/PallasBot/Pallas-Bot-WebUI) | 控制台前端 |
| [Pallas-Bot-Docs](https://github.com/PallasBot/Pallas-Bot-Docs) | 文档站源码 |
| [TogetsuDo on Hugging Face](https://huggingface.co/TogetsuDo) | 社区 RVC / DDSP-SVC 音色模型 |

## 💻 开发与贡献

欢迎参与代码、文档和问题反馈。开发环境、验证命令与分支约定见 [AGENTS.md](AGENTS.md)；媒体服务的接口与回调边界见 [运行时架构](docs/architecture/runtime.md)。

[开发与部署交流群](https://qm.qq.com/q/yIiAajYwms) · [Bot 贡献指南](https://github.com/PallasBot/Pallas-Bot/blob/main/CONTRIBUTING.md)

## 📄 许可证

本项目采用 [AGPL-3.0](LICENSE)（GNU Affero General Public License v3.0）许可证。模型、音色和第三方资源请另行遵循各自的使用条件。
