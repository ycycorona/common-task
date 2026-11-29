# agent-scratch-gc

按 Orca Dispatch 状态回收 `~/.cache/agent-scratch` 里**已结束** Dispatch 的 scratch 目录。
零依赖（Python 3.11+ 标准库），默认 dry-run，单实例锁，失败即停。

## 为什么按 Dispatch 而不是按 mtime

`~/.cache/agent-scratch` 的目录结构是 `<root>/<repo>/<scope>/ctx_<12hex>/`，第三层就是
Orca 的 dispatch id；`~/.config/orca/orchestration.db` 的 `worker_dispatches.state` 知道它是否
真的结束了。目录 mtime 不可信：协调者常在 worker 结束后往里拷证据，活跃 worker 也可能一整天
不写文件。所以判断依据是 DB 状态 + 落定时间，mtime 只用作“落定后还在写”的否决条件。

## 删除前提（全部满足）

1. 路径正好是 `<root>/<repo>/<scope>/ctx_<12hex>`（第 3 层的 Dispatch 目录）；
2. `worker_dispatches` 里该 id 的状态 ∈ `succeeded / failed / stopped / abandoned`；
3. 该行 `updated_at` 距今 ≥ `--age-days`（默认 4 天）；
4. 目录内最新 mtime 也早于同一时刻（防止落定后仍在写/拷证据）；
5. 没有进程的 cwd / fd / mmap 指向它；目录属主是当前用户；不是挂载点。

跳过一律写原因（`unknown-dispatch`、`dispatch-active:ready`、`too-young-dispatch:1.20d`、
`in-use:/…`、`recent-write-after-settle`、`protected:agent-runs` 等）。

## 固定不碰

- `<root>/agent-runs/`：`agent-runs` 的 dashboard 数据文件与 `spec-006/t7`（含 venv）被外部引用。
- 名字以 `t7` / `dashboard` 开头的一级、二级目录。
- 非 `ctx_` 命名的目录（如 `sub-pipe/711/review-baseline`、bot 私有笔记）——用途不明，人工处理。
- `ready / starting / stopping / start_unknown / stop_unknown` 的 Dispatch；DB 里没有的目录；
  `remote_dispatches` / `federated_dispatches` 里的（本机不判活）。
- 根目录本身受限：拒绝 `/`、`$HOME`、`/etc`、`/usr`、`/var`、`/opt`、`/proc`、`/sys`、`/dev`、
  `/boot`、`/srv`、`/mnt`、`/media`、`/tmp`、`/var/tmp` 及其内部；数据库若位于根目录内也拒绝。

## 用法

```bash
# 看会删什么（默认 dry-run，不删任何东西）
python3 agent-scratch-gc/agent_scratch_gc.py

# 真删，并落 JSON 报告
python3 agent-scratch-gc/agent_scratch_gc.py --apply --report ~/.cache/agent-scratch-gc.json

# 调参：根目录 / 数据库 / 保留天数 / 锁文件
python3 agent-scratch-gc/agent_scratch_gc.py --root /some/scratch --age-days 7 \
        --db ~/.config/orca/orchestration.db --lock /tmp/gc.lock --json
```

退出码：`0` 正常、`1` 运行错误（含删除中途失败）、`2` 参数或安全护栏拒绝、`3` 已有实例持锁。

报告字段：`counts`（scanned/candidates/skipped/deleted/failed/non_dispatch_entries）、
`candidates` 与 `skipped`（逐条带原因）、`deleted`、`reclaim`（`exclusive_bytes` 按块计的独占可回收、
`apparent_bytes` 表观、`shared_bytes` 硬链接共享故不计入）、`disk.before/after`（df 可用空间）。

## 由 Orca automation 调用

脚本不自建 automation。要每天自动跑，用 Orca 的定时 automation（示例，`--time` 按本机时区）：

```bash
orca automations create --bot "<bot 名>" --name "agent-scratch GC" \
  --trigger daily --time 04:30 --timezone Europe/Amsterdam \
  --prompt "运行 python3 ~/orca_pro/common-task/agent-scratch-gc/agent_scratch_gc.py --apply \
    --report ~/.cache/agent-scratch-gc-\$(date +%F).json，把一行摘要（候选/删除/可回收/df 变化）贴到 item；
    删除数为 0 或退出码非 0 时只报异常。"
```

建议先手动跑几轮 dry-run 看候选是否符合预期，再让 automation 带 `--apply`。
用 cron 也行，但 Orca automation 能把结果回报到 chat / item。

## 测试

```bash
python3 agent-scratch-gc/test_agent_scratch_gc.py
```

无框架的 assert 自检，全部在 `tempfile.mkdtemp()` 里造 fixture，绝不碰真实
`~/.cache/agent-scratch`。覆盖：dry-run 不删、apply 只删 settled 且够龄、ready/unknown/
agent-runs/cwd 引用跳过、重复运行幂等、锁冲突、硬链接共享不计入、落定后写入否决、
护栏（/tmp、DB 在根内、根不存在、DB 缺失）、删除中途失败即停。

## 已知限制

- 只处理第 3 层的 `ctx_` 目录。`sub-pipe/711/review-baseline` 这类不是 Dispatch 目录的兄弟目录
  不在范围内（该处 `.venv` 与 `~/.cache/uv` 硬链接共享约 6 GiB，需人工判断）。
- 落定后被改写过内容的目录会一直跳过，可能需要人工确认后处理。
- 硬链接只在“本批候选集合内”判断；另一条链接在候选外时按不可回收计（偏保守）。
- 进程引用是运行时快照，删除瞬间新起的进程理论上有窗口（极小）。
