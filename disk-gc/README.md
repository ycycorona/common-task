# disk-gc

Linux 宿主机（如 `free-arm`）每周安全磁盘清理与低噪音健康巡检脚本。零第三方依赖（Python 3.11+ 标准库），默认 `dry-run`，单实例锁。

## 清理范围（`gc` 子命令）

1. `/tmp` 与 `~/tmp`：清理超过 `--tmp-age-days`（默认 7 天）且整棵子树无新修改、属主为当前用户、未被进程打开（`/proc` + `lsof`）且不在保护前缀（`.`、`systemd-private-*`、`ssh-*`、`tmux-*`、`orca*`、`oacp-*`、`plain-copy-*`、`snap-private-tmp`）内的条目。
2. `Docker`：`container prune --filter until=168h`、`builder prune -af --filter until=168h`、`image prune -f`（默认只清 dangling 镜像；传 `--prune-unused-images` 可同时清无容器引用的旧镜像）。
3. `npm`：`~/.npm/_cacache` 超过 `--npm-min-mb`（默认 500 MiB）时执行 `npm cache clean --force`。
4. `vscode-server`：`~/.vscode-server/cli/servers` 下按 `lru.json` 与修改时间保留最新 `--keep-vscode`（默认 2）个 `Stable-*` 版本，跳过进程占用。
5. `ms-playwright`：`~/.cache/ms-playwright` 下按浏览器族保留最新 `--keep-playwright`（默认 2）个版本，跳过进程占用。
6. `snap`：移除 `snap list --all` 中状态为 `disabled` 的旧 revision。

> 说明：`~/.cache/agent-scratch` 由 `agent-scratch-gc/` 独立管理；`journald` 由 `/etc/systemd/journald.conf.d/size.conf`（`SystemMaxUse=200M`）系统层封顶。

## 用法

```bash
# 预览（默认 dry-run，不删任何文件）
python3 disk-gc/disk_gc.py

# 真正清理并写入 JSON 报告
python3 disk-gc/disk_gc.py gc --apply --report ~/.cache/disk-gc-latest.json

# 只读健康检查（Orca automation --precheck 用：异常退 0 触发告警，正常退 1 跳过）
python3 disk-gc/disk_gc.py check --threshold-pct 75 --report ~/.cache/disk-gc-latest.json --max-age-days 9
```

## 自检

```bash
python3 disk-gc/test_disk_gc.py
```

## 部署方式（systemd timer + Orca 低噪音告警）

1. 系统 `systemd`（`/etc/systemd/system/disk-gc.service` + `disk-gc.timer`）：以 `User=ubuntu` 每周日 `04:00` 本地时间执行 `disk_gc.py gc --apply --report /home/ubuntu/.cache/disk-gc-latest.json`，零 token 消耗、不依赖外部模型 API。
2. Orca automation：每天用 `--precheck "python3 /home/ubuntu/orca_pro/common-task/disk-gc/disk_gc.py check --threshold-pct 75 --report /home/ubuntu/.cache/disk-gc-latest.json --max-age-days 9"` 门控，健康时直接 `skipped_precheck`（零 token），仅在根分区 ≥75%、timer/service 异常或报告过期/失败时才唤醒通知。
