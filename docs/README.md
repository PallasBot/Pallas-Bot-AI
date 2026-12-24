# 文档索引

面向 **部署用户 / 运维** 与 **扩展开发者**。

本仓为 **媒体后端**（唱歌 / TTS / 可选酒后 RWKV）；LLM 对话与 Provider 在 [Pallas-Bot](https://github.com/PallasBot/Pallas-Bot) 内核。

## 用户与运维

| 文档 | 说明 |
| --- | --- |
| [Deployment.md](Deployment.md) | 部署：Docker / 本机、环境变量、Bearer |

快速入口也见仓库根 [README.md](../README.md)。

## 开发者

| 文档 | 说明 |
| --- | --- |
| [architecture/runtime.md](architecture/runtime.md) | uvicorn + Celery 运行时与 API 边界 |
| [ci-performance.md](ci-performance.md) | CI 缓存策略、性能基线与镜像验收 |

架构目录总览：[architecture/README.md](architecture/README.md)。
