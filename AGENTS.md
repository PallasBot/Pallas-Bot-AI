# Pallas-Bot-AI 开发约定

## 分支与交付

- 默认中文沟通，代码标识符、命令和配置键保留原文。先检查 `git status`，保留他人的改动。
- `dev` 是唯一开发主线。从最新 `origin/dev` 建 `feat/`、`fix/` 或 `refactor/` 分支，一个 PR 解决一类问题，目标 `dev`，默认 squash 合入。并行任务分开使用 worktree。
- `main` 仅用于发布，只允许从 `dev` 快进更新。禁止直接向 `main` 提交或发起 PR，紧急修复也先合入 `dev`。
- 仅在明确要求时提交，先给出单行 `type(scope): 中文短句` 草案并等确认。不要加 trailer。推送、合并和打 tag 需单独授权，禁止对主线强推。
- CHANGELOG 保留历史。使用 Bot 仓 `tools/release.py --ai vX.Y.Z /path/ai.md` 预检，获得授权后加 `--publish <预检确认码>`，通过本地签名标签提供版本与公告。接口、任务状态或回调语义变化同步 `docs/architecture/`，说明对 Bot 调用端的影响。

## 开发与验证

- Python 3.12，使用 uv。首次开发执行 `git submodule update --init --recursive`。不随手修改模型子模块指针，不提交 `.env`、凭据、模型、日志及运行数据。
- 优先复用 `app/` 现有实现，只改任务相关文件。修复先在 `tests/` 复现，覆盖用户可见行为和边界；涉及队列、并发或持久化时检查重试、失败恢复和重复执行。
- 在独立 CPU 环境复现 CI（不要在运行中的 GPU 环境执行同步）：

  ```sh
  uv sync --locked --group dev --group sing --group tts --extra cpu
  uv run --no-sync ruff check app tests
  uv run --no-sync ruff format --check app tests
  uv run --no-sync pytest tests/ -q
  docker compose config -q
  ```

- 面向 `dev` 的 PR 跑以上检查、Hadolint 和 Trivy，不自动试构建镜像。需要验证镜像时，在 Actions 手动运行 CI，选择对应分支。
- 推送 `dev` 或 `main` 不发布镜像。开发镜像仅在 Actions 手动运行 `Docker Build and Push`，分支选 `dev`。稳定镜像仅由正式 Release 发布，预发布只推版本标签。
- 提交前检查 diff，报告实际验证结果、跳过项及原因。CPU 测试不能证明真实 GPU 推理正常；涉及推理链路时单独说明模型和设备验证情况。
