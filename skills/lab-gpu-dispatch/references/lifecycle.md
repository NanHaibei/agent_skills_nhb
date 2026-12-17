# 运行与存储

在 lab35 执行。脚本路径取自已安装 Skill。下文所有变量使用本次任务的真实值，路径使用绝对路径。

```bash
scripts="${CODEX_HOME:-$HOME/.codex}/skills/lab-gpu-dispatch/scripts"
py=/home/jyz/project/codex_project/infra/lab-platform/.venv/bin/python
```

## 选机与提交

- `peak` 以 GiB 估算新增峰值，计入镜像解包、未命中资产、代码、编译、所有同时保留的检查点、日志、临时空间及并发任务尚未落盘部分。另核对中心快照、Docker 根分区和接收盘空间。同盘并发任务累计预算，逐个复查。要求可用空间覆盖预计新增峰值。默认不额外预留，查询时可用 --reserve-gib 指定余量。高于 200 GiB 的候选优先。资源不足时在获准范围内换机或报告，勿自行删除旧任务。
- 使用 `pool_status.py --refresh --workload train --disk-gib "$peak"`，独立评估用 `eval`。仅对已核对镜像及资产的节点加 `--warm-host lab40` 等可重复选项。中心默认从本地平台的实时 SQLite 只读查询未结束任务。外部客户端和异常回退走 API。怀疑配置不一致用 `--api-only` 交叉验证。
- 任务文件写明实际主机、GPU、镜像 digest。用以下命令预检，确认投递时在同一命令追加 `--submit --record "$new_record"`。每次尝试使用独立文件。脚本会复查 Docker 实际 GPU 标签、资源、平台预留与冷资产冲突。相同节点的冷资产准备冲突应稍后重试。它只协调经此脚本发起的请求，平台仍负责最终准入。

```bash
"$py" "$scripts/guarded_submit.py" "$spec" --workload train --disk-gib "$peak" --min-free-mib "$vram"
```

若 journal 显示 SUBMISSION_UNCONFIRMED，按主机、时间、实验名及 GPU 查清是否受理，不能换文件盲重投。Docker 访问失败或状态与平台冲突时暂缓提交、清理和重跑，检查节点后再决定。

## 重复任务

在允许的源码根目录下选独立 store。仅对已审查、独立、无凭据的普通文件目录使用。先预览，授权登记时追加 `--register`。按内容、相对路径和权限计算摘要，锁内校验并原子发布。保留原路径有要求的项目继续使用平台原生代码快照。

```bash
"$py" "$scripts/reuse_asset.py" "$export" --store "$store" --kind code
"$py" "$scripts/reuse_asset.py" "$seed" --store "$store" --kind compiler --scope "$fingerprint"
```

- 将返回的 asset_id 添加到任务 assets。代码支持从只读目录运行时可用 `code: null`、`workdir: /outputs`，将入口改为 `/inputs/<asset-id>/train.py`，先短测导入、相对路径和补丁哈希。多次提交复用同一 ID。只读源不允许原地修改。
- 编译种子仅来自可信的同项目短测。fingerprint 明确记录 GPU 架构、驱动、镜像 digest、CUDA、编译器、框架版本、源码摘要和编译选项。仅当框架支持迁移时，将种子按原子目录结构复制到任务私有缓存，禁用多任务共享可写目录。预热后比较首步耗时和输出一致性，无收益则取消。不要复制整个 HOME。未命中时正常编译。
- 对冷数据归档，先核对目标盘归属和容量，复制后比对清单和哈希，登记原路径、归档路径与恢复方法。只有用户授权才能删除原件。不得自动淘汰快照、模型或登记资产。

## 增量回传和终态处理

当 lab35 为接收机且 `/outputs/` 相对路径与接收目录一致时使用下列控制器。其他接收机、路径变换、非默认平台或特殊输出沿用原项目同步器并按 task-spec.md 核实完整链路。不要同时运行两个写相同目录的控制器。接收目录只属于本次运行，ledger 放在目录外。检查输出清单，排除凭据，约定产物不可藏在缓存和符号链接中。

```bash
systemd-run --user --unit="lab-sync-$task_id" --collect \
  "$py" "$scripts/task_sync.py" "$task_id" --host "$host" --dest "$dest" \
  --ledger "$ledger" --interval 10 --max-hours "$hours" --cleanup
```

在提交前检查 user manager 可用性及会话退出后的存活条件。不可用时使用项目已有持久进程管理器。预算按作业预计时长及恢复窗口设置。确认 events.jsonl、实际目录和在线指标都在更新。控制器在连续三次失败或预算耗尽后停止，不取消计算。处理原因后用原任务 ID 和目录重启，禁止重复启动计算。

增量回传排除缓存、临时文件、凭据和链接。二进制模型跨轮稳定后暂存，源文件复核后原子发布。仍优先让训练端先写临时文件再改名。终态重新核验 Docker、任务锁、源清单，按校验和补传、逐文件复核并记录模型 SHA-256。成功写入 `$ledger/$task_id/verified.json` 后，`--cleanup` 仅对成功任务清理识别出的编译缓存。没有此参数时只回传。失败、取消、目录缺失、校验异常时保留现场。复核已知故障后可持回执手动清理。未生成回执的旧任务只能预览，先完成实际验收。回执仅证明输出传输，实验指标和在线记录仍需另行验收。
