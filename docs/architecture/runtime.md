# AI 服务运行时架构

## 定位

本仓是 Pallas-Bot 的**可选媒体后端**：唱歌、TTS 等异步任务，以及可选的遗留酒后 RWKV。  
**通用 LLM 闲聊与工具循环在 Bot 内核**（`pallas/product/llm`），不经本仓 Chat API。

正式镜像构建时，工作流将已验证的签名标签传给 `PALLAS_AI_VERSION`，Python 包和 HTTP API 使用去掉 `v` 的版本。源码安装时从 Git 元数据生成包版本，缺失 Git 与版本元数据时回退到 `0.0.0.dev0`。

## 本机安装与启停

从 AI 仓根目录执行 `python -m app.bootstrap`。安装入口依赖 Python 和 uv，Git 源码安装还需 Git 初始化模型子模块。依赖同步后自动切换到项目虚拟环境。`--check-only` 只做检查，`--no-start` 跳过服务启动。非受管安装可用 `PALLAS_SKIP_REDIS=1` 禁止自动启动 Docker Redis，`PALLAS_GPU=1` 选择 GPU 依赖。

Bot 可从 `app/bootstrap.py` 探测 `PALLAS_MANAGED_CONFIG_PREPARED_PROTOCOL = 1`，准备好 `.env` 后传入 `--managed-config-prepared --bot-host HOST --bot-port PORT`。此模式锁定依赖，不写配置、不启动 Redis。源码目录中存在 `.git` 时，两种安装模式都会递归初始化并更新子模块。缺少 Git 或更新失败时，受管安装终止，非受管安装会提示警告并继续。受管模式下，回调、Bearer、任务包或 Redis 配置不匹配、Redis 不可达、服务启动或健康检查失败时返回非零。

启动后的本地 `/health` 检查会在约 3 秒内重试，`--check-only` 只探测一次。

使用 AI 虚拟环境的 `python -m app.cli` 或 `pallas-ai` 执行 `start|stop|restart|restart-clean|status|purge-stale [all|api|media|fast]`。Bot 应保留默认的 `logs/{api,media,fast}.pid` 路径。服务按 api、media、fast 顺序启动，逆序停止。旧版 Bot 仍可调用两个 Shell 入口。

`purge-stale` 对整个 Redis 库中的 Celery 结果键和未确认记录生效，目标参数不隔离队列。包含 worker 的 `restart-clean` 也会执行清理。只应在确认没有在途任务的专用库上使用。连接依次取自环境变量 `PALLAS_REDIS_URL`、`REDIS_URL` 和 `.env` 中的 `REDIS_URL`。

## Release 部署归档

GitHub Release 同时上传 `pallas-bot-ai-vX.Y.Z.tar.gz`、`release-manifest.json` 和 `SHA256SUMS.txt`。归档只有一个顶层目录 `pallas-bot-ai-vX.Y.Z/`，包含该标签提交的源码、部署配置、静态资源清单和 Git 链接固定的全部递归子模块源码。构建时要求子模块已检出且提交匹配。归档排除 Git 内部元数据、本地配置、测试、缓存、运行数据和模型权重，拒绝符号链接及不适用于 Windows 的路径。

归档根目录的只读 `.pallas-ai-release.json` 使用 `schema_version: 1`，记录完整 `tag`、40 位小写十六进制 `commit` 以及从归档根目录相对 POSIX 路径到固定提交的 `submodules` 映射。Bot 可在没有 Git 的环境获取并校验这份源码。安装所需的 Python 依赖和模型资源由部署流程另行准备。

`SHA256SUMS.txt` 按文件名排序，每行依次为 64 位小写 SHA-256、两个空格、文件名和 LF。它覆盖归档及同一 Release 的 `release-manifest.json`，后者继续声明最低兼容的 Bot 提交。

## 探活与媒体任务查询

容器使用 `GET /live` 探测 HTTP 存活，不访问任务库。`/health` 和 `/api/health` 保留详细字段，媒体运行状态与任务 runtime 接口在进程内共用 3 秒 Redis 统计缓存，`sampled_at` 为 Unix 秒。

任务写入同步维护提交时间、到期时间和筛选摘要（`media:inventory:v1:*`）。首次读取或就绪标记过期时分批扫描旧键补齐索引；到期项按原任务剩余 TTL 复核。普通列表按提交时间和任务 ID 倒序分页，筛选查询扫描摘要，仅加载当前页详情。索引不可用时回退原记录扫描，Redis 不可用时仍标记进程内部分历史。Bot 调用协议不变。

## 运行日志

Bot 通过受鉴权保护的 `GET /v1/ops/logs`（兼容 `/api/ops/logs`）按固定 `kind` 读取日志，不接受客户端指定文件路径。默认返回 200 行，最多 2000 行，并限制尾部读取为 256000 字节；每次读取一次安全打开的文件，不因写入增长突破字节上限。

| `kind` | 源码（默认 `logs/`） | 官方媒体全栈分目录共享卷（AI 侧） |
| --- | --- | --- |
| `uvicorn` | `uvicorn.log`、`api.log`、`app.log`（依次回退缺失文件） | `/server/logs/api/app.log`（同样按 API 文件名优先级） |
| `celery-media` | `celery-media.log` | `/server/logs/media/app.log` |
| `celery-fast` | `celery-fast.log` | `/server/logs/fast/app.log` |
| `celery`（旧来源） | `celery.log` | API 配置目录内的 `celery.log`，若不存在则缺失 |

官方模板 `LOG_PATH=/server/logs/api` 才允许读取同一共享卷的两个固定 Worker 子目录；普通名称为 `api` 的目录不会向上查找。旧单容器模板缺少独立 fast Worker 时，显示快速队列日志缺失；不会冒用媒体队列或 API 日志，也不回退至分目录模板中 API 目录的遗留 Worker 同名文件。源码 `ctl.sh` 输出文件为 `api.log`、`celery-media.log` 和 `celery-fast.log`；如果使用 `PALLAS_LOG_DIR` 自定义其输出目录，需同步设置 `LOG_PATH`，保证读写同一实际目录。

配置应指向实际目录；不允许通过符号链接、Windows reparse point、非普通文件或被替换的目录进入日志。错误返回仍为 HTTP 200 的 `kind/path/lines/error/source` 兼容格式，新增可选 `code`：`log_missing`、`path_denied`、`log_unreadable`；`error` 使用受控说明，`path` 保留尝试的固定路径，不泄露链接目标或系统异常。空日志返回 `lines=[]` 和 `error=null`。无效来源和行数返回 HTTP 422，Bearer 鉴权未配置/错误分别返回 503/401。日志可能包含业务信息，分享前应去除凭据与个人信息。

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

## 媒体资产安装与无业务自检

静态安装计划使用 AI checkout 的 `resource/media-assets-manifest.json`（`manifest_version=1`）；Docker 镜像使用同内容的 `app/media/assets_manifest.json`，防止资源卷遮盖清单。清单能力依赖去重，唱歌需要 sing_pallas + sing_pretrain，牛牛说仅 tts，随机播放/点歌不依赖这些压缩包。下载大小和 SHA-256 来自 [官方 Hugging Face LFS 元数据](https://huggingface.co/api/models/pallasbot/Pallas-Bot?blobs=true) 的固定修订 `82c349a5eda03b80fb0d6497331e080e7d02fc16`；下载 URL 同样固定修订。解压后大小、完整安装峰值及 Python 依赖大小尚无可靠元数据，保留 null；不得将已知压缩大小视为完整磁盘需求。下载及解压各自复查当前可用空间，保留至少 64 MiB 或估算量 5% 的余量。下载失败（包括磁盘满、源响应大小/摘要错误、非法压缩路径）不会替换旧内容。

- `GET /v1/media/assets/manifest?capabilities=sing,tts`：受鉴权，只读，返回静态清单、去重后的 required_assets、当前文件是否存在、磁盘及部署方式。asset_lock_version=1 声明事务协议；safe_write 仅在本机源码目录可写、所选缺失资源具备可信摘要、长度和修订时为真。旧版客户端仍可显式手动下载；Bot 自动准备必须携带 `automatic:true`，旧端、未知完整性、远端或 Docker 不自动写。
- 每个下载任务从发布状态到写入终态持有独立的 `job-{job_id}.lock`。查询与重复提交通过该锁判断任务是否存活，模型推理的共享资源锁只负责保护文件。升级前应等待旧版下载完成。
- `POST /v1/media/assets/download`：保留 assets/job_id/state 契约；同资产集合并发返回已有工作 ID，重叠但不同操作返回 HTTP 409 `asset_busy`。只补缺失，现有可用模型不强制覆写。CLI、Docker 启动、下载、删除、人工修复使用同一 asset ID OS 锁及事务目录。下载状态 JSON 可跨 API 进程查询；进程退出后查询标记 interrupted，明确重新检查后允许复用来源/固定修订/可信 SHA 一致且完整的压缩包；不续传不可验证的字节。未完成下载写 .part；解压至候选目录、验证实际内容后持锁切换，旧目录另存备份。目录切换涉及两次同卷重命名，若进程在两次重命名之间退出，下次持独占锁的下载/修复恢复旧目录；业务 Worker 不读取这类中间状态。跨卷不作不安全复制。
- 新 `.extracted` 为受控 JSON 资产安装验收凭据（asset_id、revision、sha256、download_bytes、verified），只有与清单相符的压缩包验证完成后才写。老空标记不是完整性证明；状态查询不补写标记、不写文件。已有权重按实际文件检查可继续使用，不代表模型已加载成功。
- `POST /v1/media/assets/delete`：可传 retain_capabilities 拒绝仍被其他所选能力依赖的资源；与实际模型使用互斥，成功变更返回 restart_required。Worker 对已用过的资产保留进程内代际记录，变更后拒绝使用缓存旧模型，须明确重启。旧 Worker 未升级前不具备此锁协作；不要混用新旧源码进程进行写操作。Windows 锁实现为 LockFileEx，尚需 Windows 实机验收。
- `GET /v1/media/assets/readiness?capabilities=sing,tts,play,request` 只读，不发任务、不回调、不跑模型。显式 `POST /v1/media/assets/readiness/probe` 携带 capabilities 和可选的 Bot 已登记一次性 32 位十六进制 callback_probe_id：向选定的 media/fast 队列发布短时无业务副作用的探测任务，区分实际消费者、已注册能力、Torch CPU/CUDA 实际检查、音频工具、当前资产与音色配置。每个队列等待最多 8 秒，任务 12 秒过期；回调只访问已配置 Bot 固定路径 `/pallas/api/internal/media-probe/{id}`，Bearer 鉴权、禁止重定向、超时 3 秒、不注册/领取媒体任务、不发送 QQ。未提供挑战则不发回调、结果 unknown。探测结果 checked_at/expires_at 有效期 60 秒；模型推理未运行始终明确 unknown；点歌固定来源的可达性不代表某首歌或登录权限。播放检查本地实际可用缓存。新旧路由均在 /api 和 /v1 下。
- 单次 API 预约/派发与 Worker 执行去重仍是不同保证。重复投递可能重复模型执行，Bot 一次性领取是 QQ 投递保护；不得用无副作用探测代替真实模型与 QQ 联调。

### Bot 受管配置交接

AI bootstrap 脚本声明 `PALLAS_MANAGED_CONFIG_PREPARED_PROTOCOL=1` 时，Bot 可在已确认配置事务内调用 `scripts/ai_bootstrap.sh --managed-config-prepared --no-start --bot-host HOST --bot-port PORT`。HOST/PORT 必须与已确认的有效回调配置相符（包括保留的自定义 host）。脚本不创建/修改 .env，不覆盖 CELERY_TASK_PACKAGES，不启动或接管任何 Redis；安装依赖使用锁定版本，核对实际 Pydantic 设置和已准备 dotenv 中的 Bearer、回调、任务包及显式 Redis 地址一致，再探测已有 Redis。任何不符、依赖安装失败或 Redis 不可达返回非零，诊断不含凭据。`--no-start` 不启动进程，Bot 按已确认的归属和回滚事务控制后续启停。旧脚本无此协议时不能假定不改配置；保留原手动安装行为。普通 `--check-only` 也不创建/改写 .env 或启动 Redis。该协议不是托管 Redis，不允许接管外部 Redis 或清库。
