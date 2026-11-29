#!/usr/bin/env python3
"""agent-scratch-gc — 按 Orca Dispatch 状态回收 ~/.cache/agent-scratch 里已结束 Dispatch 的 scratch 目录。

默认 dry-run，只有 --apply 才删除；单实例锁；失败即退出且不再继续删。

回收条件（全部满足才删，任一不满足即跳过并写原因）：
  1. 目录形如 <root>/<repo>/<scope>/ctx_<12 hex>（只处理第 3 层的 Dispatch 目录）；
  2. 该 dispatch_id 在 Orca orchestration.db 的 worker_dispatches 里有记录且状态为 settled
     （succeeded / failed / stopped / abandoned）；ready、starting、stopping 等一律跳过；
  3. Dispatch 落定时间（updated_at）距今 ≥ --age-days；
  4. 目录内最新 mtime 也早于同一阈值（防止协调者落定后仍在往里拷证据）；
  5. 没有进程的 cwd / fd / mmap 引用；目录属主是当前用户；不是挂载点。
固定跳过：<root>/agent-runs（agent-runs 的 dashboard 与 t7 依赖）与名字以 t7/dashboard 开头的一级/二级目录。

用法:
  agent_scratch_gc.py [--root DIR] [--db PATH] [--age-days N] [--report PATH]
                      [--lock PATH] [--apply] [--json] [--top N]

  默认 dry-run。示例:
    python3 agent-scratch-gc/agent_scratch_gc.py                       # 只看会删什么
    python3 agent-scratch-gc/agent_scratch_gc.py --apply --report /tmp/gc.json
    python3 agent-scratch-gc/agent_scratch_gc.py --root /tmp/fx --age-days 0.5 --apply

退出码: 0 正常；1 运行错误（含删除中途失败）；2 参数/安全护栏拒绝；3 已有实例持锁。
只依赖标准库；Linux 上做进程引用检查（读 /proc），无 /proc 时拒绝 --apply。

安装/调用:
  仓库内脚本，零依赖，无需安装；本机文件在 ~/orca_pro/common-task/agent-scratch-gc/。
  由 Orca automation 每天跑一次（automation 由主人创建，脚本不自建）:
    orca automations create --bot "<bot 名>" --name "agent-scratch GC" \
      --trigger daily --time 04:30 --timezone Europe/Amsterdam \
      --prompt "运行 python3 ~/orca_pro/common-task/agent-scratch-gc/agent_scratch_gc.py \
        --apply --report ~/.cache/agent-scratch-gc-$(date +%F).json，把摘要贴到 item；\
        删除数为 0 或退出码非 0 时只报异常。"
  也可以先用 systemd timer / cron 手动验证 dry-run 几轮，再开 --apply。

已知限制（刻意保守）:
  - 只处理 <root>/<repo>/<scope>/ctx_<12hex> 这一层；`sub-pipe/711/review-baseline` 这类不是
    Dispatch 目录的兄弟目录不归它管（这正是 6 GiB 与 uv cache 共享的 venv 所在的位置）。
  - 落定后仍被改写过内容的目录一律跳过（recent-write-after-settle），可能永远等不到可删；
    要清这类目录得人工确认后处理。
  - 硬链接只在“候选集合内”判断：另一条链接在候选外（如 ~/.cache/uv）时按不可回收计。
  - 进程引用是运行时快照；删除与快照之间新起的进程不保证被发现（同一瞬间的窗口很小）。
"""

import argparse
import errno
import fcntl
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import time
from datetime import datetime, timezone

VERSION = 1
DEFAULT_ROOT = "~/.cache/agent-scratch"
DEFAULT_DB = "~/.config/orca/orchestration.db"
SETTLED = {"succeeded", "failed", "stopped", "abandoned"}
ACTIVE = {"starting", "ready", "start_unknown", "stopping", "stop_unknown"}
DISPATCH_RE = re.compile(r"^ctx_[0-9a-f]{12}$")
PROTECTED_TOPLEVEL = {"agent-runs"}
PROTECTED_NAME = re.compile(r"^(t7|dashboard)", re.I)
DENY_ROOTS = {
    "/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib64", "/media", "/mnt",
    "/opt", "/proc", "/root", "/run", "/sbin", "/srv", "/sys", "/usr", "/var", "/tmp",
    "/var/tmp", "/dev/shm", "/usr/local", "/var/lib",
}
DENY_INSIDE = ("/proc", "/sys", "/dev", "/boot", "/usr", "/etc", "/var/lib", "/srv", "/media", "/mnt")
GIB = 1024.0 ** 3


class Guard(Exception):
    """安全护栏：直接退出，不做任何删除。"""


class LockBusy(Exception):
    pass


def parse_ts(s):
    """Orca 的时间戳有两种写法：'2026-11-29T15:26:12.069Z' 与 '2026-11-29 15:26:12'（UTC）。"""
    if not s:
        return None
    s = s.strip()
    try:
        if s.endswith("Z"):
            return datetime.fromisoformat(s[:-1]).replace(tzinfo=timezone.utc).timestamp()
        if "T" in s:
            dt = datetime.fromisoformat(s)
            return dt.replace(tzinfo=dt.tzinfo or timezone.utc).timestamp()
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def check_root(root):
    """把 root 规整成 realpath，并拒绝会波及系统的根目录。"""
    root = os.path.expanduser(root)
    real = os.path.realpath(root)
    if os.path.islink(root):
        raise Guard(f"根目录是符号链接，拒绝: {root} -> {real}")
    if not os.path.isdir(real):
        raise Guard(f"根目录不存在或不是目录: {real}")
    home = os.path.realpath(os.path.expanduser("~"))
    if real in DENY_ROOTS or real == home:
        raise Guard(f"根目录不能是系统目录或家目录: {real}")
    if len(real.strip("/").split("/")) < 3:
        raise Guard(f"根目录层级太浅，拒绝: {real}")
    for bad in DENY_INSIDE:
        if real == bad or real.startswith(bad + os.sep):
            raise Guard(f"根目录位于系统目录 {bad} 内，拒绝: {real}")
    return real


def acquire_lock(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            raise LockBusy(path) from None
        raise
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    return fd


def load_dispatches(db_path):
    if not os.path.isfile(db_path):
        raise FileNotFoundError(f"orchestration 数据库不存在: {db_path}")
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        local = {}
        for did, state, updated in con.execute(
            "select dispatch_id, state, updated_at from worker_dispatches"
        ):
            local[did] = {"state": state, "updated_at": updated}
        remote = {r[0] for r in con.execute("select dispatch_id from remote_dispatches")}
        federated = {r[0] for r in con.execute("select dispatch_id from federated_dispatches")}
        return local, remote, federated
    finally:
        con.close()


def _readlink(path):
    try:
        return os.readlink(path)
    except OSError:
        return None


def proc_paths():
    """所有进程的 cwd / exe / 打开的 fd / mmap 文件路径集合；无 /proc 时返回 None。"""
    if not os.path.isdir("/proc/self"):
        return None
    paths = set()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        for fname in ("cwd", "exe"):
            p = _readlink(f"/proc/{pid}/{fname}")
            if p:
                paths.add(p)
        fd_dir = f"/proc/{pid}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            fds = []
        for fd in fds:
            p = _readlink(f"{fd_dir}/{fd}")
            if p:
                paths.add(p)
        try:
            with open(f"/proc/{pid}/maps", errors="replace") as fh:
                for line in fh:
                    parts = line.split(None, 5)
                    if len(parts) == 6 and parts[5].startswith("/"):
                        paths.add(parts[5])
        except OSError:
            continue
    return {p[:-len(" (deleted)")] if p.endswith(" (deleted)") else p for p in paths}


def referenced_by(path, refs):
    if not refs:
        return None
    prefix = path + os.sep
    for ref in refs:
        if ref == path or ref.startswith(prefix):
            return ref
    return None


def measure(path, inodes):
    """遍历目录：返回 (最新 mtime, 表观字节, 本目录 inode 集合)，按 inode 记账以处理硬链接。"""
    newest = 0.0
    apparent = 0
    keys = set()
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            st = os.lstat(full)
            if st.st_mtime > newest:
                newest = st.st_mtime
            if stat.S_ISDIR(st.st_mode):
                continue
            apparent += st.st_size
            key = (st.st_dev, st.st_ino)
            keys.add(key)
            rec = inodes.get(key)
            if rec is None:
                # 记块数而非字节：稀疏文件与压缩文件系统上块数才接近实际占用
                inodes[key] = [st.st_nlink, st.st_blocks * 512, 1]
            else:
                rec[2] += 1
    return newest, apparent, keys


def scan(root, age_days, local, remote, federated, refs, now):
    """返回 (candidates, skipped, stats, inodes)。不修改文件系统。"""
    candidates, skipped = [], []
    inodes = {}
    scanned = non_dispatch = 0
    settled_cutoff = now - age_days * 86400

    def skip(path, reason, **extra):
        skipped.append({"path": path, "reason": reason, **extra})

    for repo in sorted(os.listdir(root)):
        repo_path = os.path.join(root, repo)
        if repo in PROTECTED_TOPLEVEL:
            skip(repo_path, "protected:agent-runs")
            continue
        if not os.path.isdir(repo_path) or os.path.islink(repo_path):
            continue
        if PROTECTED_NAME.match(repo):
            skip(repo_path, f"protected:name-{repo}")
            continue
        for scope in sorted(os.listdir(repo_path)):
            scope_path = os.path.join(repo_path, scope)
            if not os.path.isdir(scope_path) or os.path.islink(scope_path):
                continue
            if PROTECTED_NAME.match(scope):
                skip(scope_path, f"protected:name-{scope}")
                continue
            for name in sorted(os.listdir(scope_path)):
                if not DISPATCH_RE.match(name):
                    non_dispatch += 1
                    continue
                scanned += 1
                path = os.path.join(scope_path, name)
                try:
                    st = os.lstat(path)
                except OSError as exc:
                    skip(path, f"stat-error:{exc.strerror}")
                    continue
                if not stat.S_ISDIR(st.st_mode):
                    skip(path, "not-a-directory")
                    continue
                if st.st_uid != os.getuid():
                    skip(path, "foreign-owner")
                    continue
                if os.path.ismount(path):
                    skip(path, "mount-point")
                    continue
                row = local.get(name)
                if row is None:
                    if name in remote:
                        skip(path, "remote-dispatch:not-evaluated")
                    elif name in federated:
                        skip(path, "federated-dispatch:not-evaluated")
                    else:
                        skip(path, "unknown-dispatch")
                    continue
                state = row["state"]
                if state in ACTIVE:
                    skip(path, f"dispatch-active:{state}")
                    continue
                if state not in SETTLED:
                    skip(path, f"dispatch-state-unknown:{state}")
                    continue
                settled_at = parse_ts(row["updated_at"])
                if settled_at is None:
                    skip(path, "settled-at-unknown")
                    continue
                age = (now - settled_at) / 86400.0
                if settled_at > settled_cutoff:
                    skip(path, f"too-young-dispatch:{age:.2f}d")
                    continue
                ref = referenced_by(path, refs)
                if ref:
                    skip(path, f"in-use:{ref}")
                    continue
                try:
                    newest, apparent, keys = measure(path, inodes)
                except OSError as exc:
                    skip(path, f"read-error:{exc.strerror}")
                    continue
                if newest > settled_cutoff:
                    skip(path, "recent-write-after-settle")
                    continue
                candidates.append({
                    "path": path,
                    "dispatch_id": name,
                    "state": state,
                    "settled_at": datetime.fromtimestamp(settled_at, timezone.utc)
                    .strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "age_days": round(age, 2),
                    "apparent_bytes": apparent,
                    "_keys": keys,
                })
    return candidates, skipped, {"scanned": scanned, "non_dispatch_entries": non_dispatch}, inodes


def disk_free(path):
    du = shutil.disk_usage(path)
    return {"total": du.total, "used": du.used, "free": du.free}


def fmt_gib(n):
    return f"{n / GIB:.2f} GiB"


def human_summary(report, top):
    lines = []
    mode = "apply" if report["mode"] == "apply" else "dry-run（未删除任何目录）"
    lines.append(f"模式: {mode}")
    lines.append(f"根目录: {report['root']}")
    lines.append(f"数据库: {report['db']}")
    lines.append(f"年龄阈值: {report['age_days']} 天，现时 {report['generated_at']}")
    c = report["counts"]
    lines.append(
        f"Dispatch 目录扫描: {c['scanned']}  候选: {c['candidates']}  "
        f"跳过: {c['skipped']}  删除: {c['deleted']}  失败: {c['failed']}"
    )
    if report["skipped"]:
        reasons = {}
        for item in report["skipped"]:
            head = item["reason"].split(":")[0]
            reasons[head] = reasons.get(head, 0) + 1
        lines.append("跳过原因: " + ", ".join(f"{k}={v}" for k, v in sorted(reasons.items())))
    if c["non_dispatch_entries"]:
        lines.append(f"非 Dispatch 目录（不处理）: {c['non_dispatch_entries']}")
    s = report["reclaim"]
    lines.append(
        f"可回收(独占): {fmt_gib(s['exclusive_bytes'])}  表观合计: {fmt_gib(s['apparent_bytes'])}  "
        f"硬链接共享(不计入): {fmt_gib(s['shared_bytes'])}"
    )
    d0, d1 = report["disk"]["before"], report["disk"]["after"]
    lines.append(
        f"df 可用: {fmt_gib(d0['free'])} → {fmt_gib(d1['free'])} (Δ {fmt_gib(d1['free'] - d0['free'])})"
    )
    if report["deleted"]:
        lines.append("已删除:")
        for item in report["deleted"]:
            lines.append(f"  - {item['path']} ({fmt_gib(item['exclusive_bytes'])})")
    biggest = sorted(report["candidates"], key=lambda x: -x["exclusive_bytes"])[:top]
    if biggest:
        lines.append(f"最大的候选（前 {len(biggest)}）:")
        for item in biggest:
            lines.append(
                f"  - {item['path']}  state={item['state']}  {item['age_days']}d  "
                f"独占 {fmt_gib(item['exclusive_bytes'])}"
            )
    if report["errors"]:
        lines.append("错误:")
        for err in report["errors"]:
            lines.append(f"  - {err}")
    return "\n".join(lines)


def write_report(path, report):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(description="按 Orca Dispatch 状态回收 agent-scratch（默认 dry-run）")
    ap.add_argument("--root", default=DEFAULT_ROOT, help=f"scratch 根目录（默认 {DEFAULT_ROOT}）")
    ap.add_argument("--db", default=DEFAULT_DB, help=f"orchestration.db（默认 {DEFAULT_DB}）")
    ap.add_argument("--age-days", type=float, default=4.0, help="保留天数，Dispatch 落定且内容都不新于此才删（默认 4）")
    ap.add_argument("--report", help="把 JSON 报告写到该路径")
    ap.add_argument("--lock", help="锁文件路径（默认 <root>.gc.lock）")
    ap.add_argument("--apply", action="store_true", help="真正删除；默认 dry-run")
    ap.add_argument("--json", action="store_true", help="stdout 输出 JSON 报告而不是人类可读摘要")
    ap.add_argument("--top", type=int, default=10, help="摘要里列出多少个最大候选")
    args = ap.parse_args(argv)

    if args.age_days < 0:
        print("--age-days 不能为负", file=sys.stderr)
        return 2
    now = time.time()
    report = {
        "version": VERSION,
        "generated_at": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": "apply" if args.apply else "dry-run",
        "age_days": args.age_days,
        "root": None, "db": None, "counts": {}, "reclaim": {}, "disk": {},
        "candidates": [], "skipped": [], "deleted": [], "errors": [],
    }
    try:
        root = check_root(args.root)
    except Guard as exc:
        print(f"拒绝运行: {exc}", file=sys.stderr)
        return 2
    db_path = os.path.realpath(os.path.expanduser(args.db))
    if db_path == root or db_path.startswith(root + os.sep):
        print(f"拒绝运行: 数据库位于根目录内: {db_path}", file=sys.stderr)
        return 2

    lock_path = args.lock or (root.rstrip("/") + ".gc.lock")
    try:
        lock_fd = acquire_lock(lock_path)
    except LockBusy:
        print(f"已有另一个实例在运行（锁: {lock_path}）", file=sys.stderr)
        return 3

    try:
        try:
            local, remote, federated = load_dispatches(db_path)
        except (OSError, sqlite3.Error) as exc:
            print(f"读取 Dispatch 状态失败，未删除任何目录: {exc}", file=sys.stderr)
            return 1
        refs = proc_paths()
        if refs is None and args.apply:
            print("无 /proc，无法检查进程引用，拒绝 --apply", file=sys.stderr)
            return 2

        candidates, skipped, stats, inodes = scan(
            root, args.age_days, local, remote, federated, refs, now)

        exclusive = apparent = shared = 0
        for cand in candidates:
            cand_excl = 0
            for key in cand["_keys"]:
                nlink, alloc, seen = inodes[key]
                if seen >= nlink:
                    cand_excl += alloc
                    exclusive += alloc
                else:
                    shared += alloc
            cand["exclusive_bytes"] = cand_excl
            apparent += cand["apparent_bytes"]
            cand.pop("_keys", None)

        report["root"] = root
        report["db"] = db_path
        report["counts"] = {
            "scanned": stats["scanned"],
            "candidates": len(candidates),
            "skipped": len(skipped),
            "deleted": 0,
            "failed": 0,
            "non_dispatch_entries": stats["non_dispatch_entries"],
        }
        report["reclaim"] = {
            "exclusive_bytes": exclusive,
            "apparent_bytes": apparent,
            "shared_bytes": shared,
        }
        report["candidates"] = candidates
        report["skipped"] = skipped
        report["disk"]["before"] = disk_free(root)
        report["disk"]["after"] = report["disk"]["before"]

        if args.apply and candidates:
            for cand in candidates:
                path = cand["path"]
                rel = os.path.relpath(os.path.realpath(path), root)
                parts = rel.split(os.sep)
                if os.path.islink(path) or len(parts) != 3 or not DISPATCH_RE.match(parts[2]):
                    report["errors"].append(f"{path}: 删除前校验失败（{rel}），已中止")
                    report["counts"]["failed"] += 1
                    break
                try:
                    shutil.rmtree(path)
                except OSError as exc:
                    report["errors"].append(f"{path}: {exc}")
                    report["counts"]["failed"] += 1
                    break
                report["deleted"].append({"path": path, "exclusive_bytes": cand["exclusive_bytes"]})
                report["counts"]["deleted"] += 1
            report["disk"]["after"] = disk_free(root)

        if args.report:
            write_report(args.report, report)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(human_summary(report, args.top))
        return 1 if report["counts"]["failed"] else 0
    finally:
        os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
