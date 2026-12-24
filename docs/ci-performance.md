# CI 性能基线与验收

数据来自 2026-12-18 至 2026-12-21 的 dev 运行。成功的 CI 共 12 次，工作流耗时 P50 172.5 秒、P95 235 秒（最近秩法，`updated_at - created_at`）。冷/热缓存需分开比较：

| 样本 | 观察 |
| --- | --- |
| [冷 CPU 缓存](https://github.com/PallasBot/Pallas-Bot-AI/actions/runs/50321743926) | uv sync 131 秒；lint Job 184 秒 |
| [热 CPU 缓存](https://github.com/PallasBot/Pallas-Bot-AI/actions/runs/50751191656) | uv sync 6 秒；lint Job 51 秒 |
| [CUDA 开发镜像](https://github.com/PallasBot/Pallas-Bot-AI/actions/runs/50201078165) | 工作流 1,620 秒；BuildKit 导出缓存 1,086.9 秒 |

## 缓存策略

- CPU CI 仍按 `uv.lock` 安装 dev/sing/tts + CPU extra。沿用 setup-uv 的锁文件、平台、Python 版本精确缓存键及其裁剪逻辑；成功同步后，在 dev/main 分支保存（PR 只恢复），避免测试失败、后续推送取消旧运行导致耗时编译缓存未落盘。不缓存整个虚拟环境，也不为下载预编译 wheel 扩大缓存。
- 镜像发布仍只由原有手动开发构建或正式 Release 触发，版本、兼容性检查、CUDA 参数、镜像 tag 与 CPU/GPU 依赖不变。开发和正式镜像使用 inline 缓存，将最终镜像的缓存元数据随原有镜像发布；恢复对应 CUDA 通道已有镜像及旧 GHA 缓存，但不再单独上传所有中间层。首次切换或依赖变化可能需要重新构建中间层，不能假定每次均为热构建。
- 普通 CI 不构建 CUDA 镜像。原有 CI 手动运行增加 `docker_cache_mode`（默认 `none`，也可选 `gha-min` 或 `gha-max`），用于无镜像推送的构建验收；两种实验缓存使用独立 scope，默认不导出，仍可恢复旧缓存。实验导出会占用缓存配额，避免频繁执行 max。

## 性能验证

1. 以相同平台、锁文件和 CUDA 参数比较同一提交的实际运行；CPU 区分缓存命中、冷启动，记录 Job 与 uv sync 时间。摘要将超出初始建议预算（热 30 秒、冷 150 秒）的同步标为警告，不替代任何必需检查。
2. 手动 CI 的 `test-build` 比较不导出与 min/max 各自的冷/热缓存成本，观察 BuildKit 日志中的缓存恢复、构建、导出时间及命中。各策略至少记录首轮及再跑一轮，默认不推送生产 tag；这一实验不测镜像上传。
3. 在下一次经维护者批准的正常镜像发布中，记录实际 inline 构建和上传时间，与上述历史基线比较。如果热缓存导入/重建成本使总耗时回升，再评估是否恢复 GHA 缓存策略；不能把非发布构建的耗时当成实际发布耗时。
4. 保留全部 lint/format/pytest、Compose 配置、Hadolint、Trivy 和镜像构建验收；不因优化跳过检查。记录缓存与测试通过结果，不能将未执行的 GPU 推理或未完成的远程实验写成已验证。

