# AI 服务运行时架构

## 定位

本仓是 Pallas-Bot 的**可选媒体后端**：唱歌、TTS 等异步任务，以及可选的遗留酒后 RWKV。  
**通用 LLM 闲聊与工具循环在 Bot 内核**（`pallas/product/llm`），不经本仓 Chat API。

## 为何 uvicorn + Celery

| 组件 | 职责 |
| --- | --- |
| **uvicorn (FastAPI)** | 健康检查、短同步 API、立即返回 `task_id` |
| **Redis** | Celery broker / result backend |
| **Celery worker** | 长耗时媒体推理 + **callback Bot** |

## 媒体与遗留聊天

| 能力 | 典型 API | 说明 |
| --- | --- | --- |
| 唱歌 / TTS | `/v1/sing/*`、`/v1/tts/*`（推荐）；`/api/*` 兼容 | 所有业务 API 均强制 Bearer，并限制 JSON 请求体大小 |
| 媒体任务 / 模型 | `/v1/media/*` | voices、defaults、异步任务等 |
| 酒后 RWKV | `POST /api/chat/{id}` 等 | 可选遗留路径；与 Bot 内核 Provider 聊天无关 |

任务完成后经带 Bearer 的 `/callback` 回推 Bot；执行期间在排队与关键阶段经同 Bearer 调用 Bot 的内部进度接口 `/pallas/api/internal/media-tasks/{request_id}/progress`，供控制台媒体任务页展示阶段；任务记录与阶段同时保存在本仓媒体任务存储（Redis 索引支持按 `request_id` 跨进程查询）。`/health`、`/api/health` 与 API docs 为公开的最小信息入口。群口令侧见官方扩展 [Plugin-Ai-Media](https://github.com/PallasBot/Plugin-Ai-Media)。

## 与 Bot 的边界

- Bot 配置 `AI_SERVER_HOST` / `AI_SERVER_PORT`（或 WebUI「媒体服务」）仅用于媒体与可选 RWKV。
- `@` 闲聊、接话辅助、工具调用由 Bot 内核 Provider 完成；`:9099` 不可达不影响默认聊天。
