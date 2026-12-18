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

## 媒体任务执行账本

真实唱歌、TTS、播放与点歌提交共用同一执行账本；旧的统一唱歌提交接口继续兼容。API 与 Celery worker 通过 Redis 的 `media:task:*` 记录及 request_id 映射共享进度；终态不会被晚到的队列或阶段更新覆盖。读取优先使用 Redis，共享库存通过 SCAN 分批读取，重启 API 后仍可查询在 Redis 保留期内的任务；Redis 失联时只返回当前进程的内存记录，并标记 `data_source=memory`，不能把此结果当作完整历史。默认保留 7 天（`MEDIA_TASK_TTL_SEC` 可设为 300 至 604800 秒），依赖部署方 Redis 持久化策略。

业务查询需配置与传递 AI Bearer token：

- `GET /v1/media/tasks`（兼容 `/api/media/tasks`）：按 `capability`、`state`、`request_id`、提交时间戳 `submitted_after` / `submitted_before` 筛选，`offset` / `limit` 分页（默认 50，最多 200），返回 `total`、`count`、`data_source` 与 `items`；按提交时间倒序排列，相同时间按任务 ID 倒序。
- `GET /v1/media/tasks/{task_id}`：可用任务 ID 或 request_id 查详情；`metadata` / `data` 只包含音色、歌曲、文本字数、音频大小等白名单信息，不记录 TTS 原文、完整 Prompt、鉴权信息、音频或异常堆栈。
- `GET /v1/media/tasks/runtime`：运行汇总使用同一共享库存，区别于单个 API 进程的缓存。

AI 的 `state=succeeded` 只表示媒体执行成功；`callback_state` 单独表示 Bot 回调是否获得响应（`acknowledged` / `rejected` / `unknown`），`callback_result_code` 仅记录 Bot 返回的受控结果。回调读超时代表结果不明，不等于音频生成失败，也不主动重复投递。群聊、私聊、多账号归属及是否真正送达以 Bot 自身的任务账本为准；此 AI 查询不代替 Bot 控制台的任务范围校验。

提交先登记再入队。在共享 Redis 可用时，用请求索引的事务保证同一请求 ID 不重复派发；同 ID 但参数不同会拒绝。参数指纹只在内部存储，不随查询返回。登记存在但无法确认入队时不再次派发。内存降级只具有单进程可见性，不提供跨进程幂等保证。

详情响应可携带 `data_source`。仅共享 Redis 中匹配的结果可用于跨进程核对；查询不会触发回调或重新派发。周期核对只检查有限批次中长时间未更新的有执行器 ID 的记录，未知结果不会改成失败。最终回调可携带同一 AI 时钟计算的 `queue_wait_ms` / `task_runtime_ms` 与受控失败分类；旧 Bot 可以忽略这些可选字段。只有能确认请求尚未发出的连接类错误会重试回调。

## 与 Bot 的边界

- Bot 配置 `AI_SERVER_HOST` / `AI_SERVER_PORT`（或 WebUI「媒体服务」）仅用于媒体与可选 RWKV。
- `@` 闲聊、接话辅助、工具调用由 Bot 内核 Provider 完成；`:9099` 不可达不影响默认聊天。
