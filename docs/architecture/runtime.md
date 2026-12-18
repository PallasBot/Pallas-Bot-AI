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

### 共享预约与提交返回契约

提交先在 Redis 原子登记 task_id 与 request_id 索引，再由明确创建预约的唯一 API 请求派发。Redis 探测失败、事务异常、事务冲突耗尽或回复丢失均不允许使用本地预约放行；不盲目删除可能已提交的记录。内存降级仅为查询快照，不能授权派发或核对终态。共享预约不是与 Celery 派发同一个事务；进程可能在两者之间崩溃。已预约但派发未确认，返回受控未知码并保留绑定，禁止自动重派。同 ID 不同参数/能力返回统一接口 `request_id_conflict` 或直连接口 HTTP 409；同 ID 相同参数且已确认派发则返回已有任务标识。已有 failed/cancelled/timeout 返回终态错误，不把旧 ID 当成新任务接受。

四条直连 POST（sing、tts、play、request）的不明结果保持 HTTP 503，`detail` 为 `{code, message}`：`reservation_unavailable`、`dispatch_unknown`、`task_terminal`，均不能单凭本次响应删除 Bot 原绑定。旧版 503 字符串、任意 5xx、读超时也不能证明任务未派发。统一 POST 的预约及派发不明保留同名业务码，`retryable=false`；不产生替代失败回调。只有确定预约与发布确认才返回接受。媒体提交关闭 Celery 客户端 publish retry（`retry=False`），避免发布确认丢失后的隐式重发；现有 broker `task_acks_late=True`、`task_reject_on_worker_lost=True` 策略未改变，因此已经入队的消息在 Worker 丢失后仍可能由 Celery 重投；API 一次派发并不等于外部模型只执行一次。Bot 一次性领取仍保护 QQ 投递，不承诺跨 Redis 数据丢失、保留期以外或 broker 重投时的 exactly-once 执行。

### 孤立任务与超时

详情响应可携带 `data_source`。仅共享 Redis 中匹配的结果可用于跨进程核对；查询不触发回调或重新派发。API 启动后按 30 秒周期作有界扫描；共享租约 25 秒、每轮最多 16 条，保留 SCAN 页尾未处理任务，18 秒预算耗尽后保留剩余候选。Redis 连接/读超时配置 2 秒；单项异常不阻止下一项。无 celery_task_id 也按真实执行阶段/截止判定。已确认 Worker 丢失记 failed/worker_lost；唱歌、播放、点歌的 SUCCESS 布尔返回为实际业务证据，TTS 的 SUCCESS/None 不代表成功（现有任务函数成功/失败均可能返回 None）。单次查询异常、PENDING 或未知结果不代表执行失败。观测前按共享事务重新读取状态、执行器 ID、最近进度及执行尝试标识；终态、有效新心跳或变更尝试优先，重复进度、重复 STARTED 核对不延长活动期。

| 观察截止 | 配置键 | 默认值与依据 |
|---|---|---|
| 派发未确认 | `MEDIA_TASK_RESERVATION_TIMEOUT_SEC` | 120 秒，自预约时间起 |
| 已入队、尚无执行证据 | `MEDIA_TASK_QUEUE_TIMEOUT_SEC` | 3600 秒，自确认入队（旧记录回退到提交）起；与 Bot 默认静默观察时间相符 |
| 执行中无新有效进度 | `MEDIA_TASK_EXECUTION_IDLE_TIMEOUT_SEC` | 未配置时取 Celery 硬期限 900、SVC/子进程 600、GPU 等待 60、GPU 锁最长持有 1800 秒的最大值，加 120 秒宽限，默认 1920 秒 |
| 执行总上限 | `MEDIA_TASK_EXECUTION_TIMEOUT_SEC` | 未配置时为上述计算的静默预算二倍且不小于 Celery 硬期限，默认 3840 秒 |
| 宽限 | `MEDIA_TASK_OBSERVATION_GRACE_SEC` | 120 秒，覆盖进程间观测/调度延迟；线程池不能保证 Celery 硬期限强杀 |

共享历史默认 604800 秒；如果管理员将历史保留缩短，无活动期限被限制在保留期减 120 秒（最少 60 秒），给有界扫描留出机会。有效 Worker 阶段可刷新实际活动期，但不能突破总上限。大量任务/Redis 持续中断时仍受扫描吞吐及 Redis 保留限制；Bot 原登记默认 86400 秒独立到期，不因 AI 的超时/重连延长。

截止后记录 `state=timeout`、`failure_class=timeout`，细分受控错误码 `dispatch_unconfirmed_timeout`、`queue_timeout`、`execution_timeout`，不是停止外部 Worker 的证明，也不授权重派。不伪造真实执行时长；观测截止/结果查询产生的结束时间不会作为 `task_runtime_ms`。实际 Worker 阶段/结果与 Bot 回调确认分开，允许已合法登记的真实晚到回调，但不复活 AI 超时状态。最终回调在共享账本可信时携带同一 AI 时钟计算的 `queue_wait_ms` / `task_runtime_ms` 与受控失败分类；旧 Bot 可忽略可选字段。Redis 降级时只发送真正的业务 callback 本身，不附虚构的共享 ID。仅可确认请求尚未发出的连接类错误才重试回调。

## 与 Bot 的边界

- Bot 配置 `AI_SERVER_HOST` / `AI_SERVER_PORT`（或 WebUI「媒体服务」）仅用于媒体与可选 RWKV。
- `@` 闲聊、接话辅助、工具调用由 Bot 内核 Provider 完成；`:9099` 不可达不影响默认聊天。
