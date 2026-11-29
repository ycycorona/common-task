#!/usr/bin/env python3
"""agent_scratch_gc 测试：python3 agent-scratch-gc/test_agent_scratch_gc.py

无框架，assert 失败即非零退出。全部在临时目录里做 fixture，绝不碰真实 ~/.cache/agent-scratch。
"""

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "agent_scratch_gc.py")
DID1 = "ctx_aaaaaaaaaaaa"
DID2 = "ctx_bbbbbbbbbbbb"
DID3 = "ctx_cccccccccccc"
DID4 = "ctx_dddddddddddd"
DID5 = "ctx_eeeeeeeeeeee"
DID6 = "ctx_ffffffffffff"
DID7 = "ctx_111111111111"
DID8 = "ctx_222222222222"

FAILS = []


def check(name, cond, detail=""):
    print(("ok    " if cond else "FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def ts(days_ago, fmt="sql"):
    t = time.time() - days_ago * 86400
    if fmt == "iso":
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".000Z"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t))


def age_tree(path, days, keep=None):
    """把整棵树（含目录本身）的 mtime 设成 days 天前；keep 里的路径跳过。"""
    t = time.time() - days * 86400
    for dirpath, dirnames, filenames in os.walk(path):
        for name in [dirpath] + [os.path.join(dirpath, n) for n in dirnames + filenames]:
            if keep and name in keep:
                continue
            os.utime(name, (t, t))


class Fixture:
    def __init__(self, age_days=4.0):
        self.age_days = age_days
        self.tmp = tempfile.mkdtemp(prefix="asgc-")
        self.root = os.path.join(self.tmp, "scratch")
        os.makedirs(self.root)
        self.db = os.path.join(self.tmp, "orchestration.db")
        self.lock = os.path.join(self.tmp, "gc.lock")
        self.report = os.path.join(self.tmp, "report.json")
        con = sqlite3.connect(self.db)
        con.executescript(
            """
            CREATE TABLE worker_dispatches(
              dispatch_id TEXT PRIMARY KEY,
              state TEXT NOT NULL,
              created_at TEXT,
              updated_at TEXT NOT NULL);
            CREATE TABLE remote_dispatches(dispatch_id TEXT PRIMARY KEY, status TEXT);
            CREATE TABLE federated_dispatches(dispatch_id TEXT PRIMARY KEY);
            """
        )
        con.commit()
        con.close()

    # --- fixture helpers -------------------------------------------------
    def db_row(self, dispatch_id, state, age_days, fmt="sql"):
        con = sqlite3.connect(self.db)
        con.execute(
            "insert or replace into worker_dispatches values(?,?,?,?)",
            (dispatch_id, state, ts(age_days, fmt), ts(age_days, fmt)),
        )
        con.commit()
        con.close()

    def db_other(self, table, dispatch_id):
        con = sqlite3.connect(self.db)
        if table == "remote_dispatches":
            con.execute("insert into remote_dispatches values(?,?)", (dispatch_id, "pending"))
        else:
            con.execute("insert into federated_dispatches values(?)", (dispatch_id,))
        con.commit()
        con.close()

    def dispatch_dir(self, dispatch_id, repo="sub-pipe", scope="1", size=4096, age=10):
        path = os.path.join(self.root, repo, scope, dispatch_id)
        os.makedirs(path)
        with open(os.path.join(path, "blob.bin"), "wb") as fh:
            fh.write(b"x" * size)
        age_tree(path, age)
        return path

    def run(self, *args, expect=0):
        if os.path.exists(self.report):
            os.remove(self.report)
        cmd = [sys.executable, SCRIPT, "--root", self.root, "--db", self.db,
               "--lock", self.lock, "--report", self.report, *args]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != expect:
            print(proc.stdout)
            print(proc.stderr, file=sys.stderr)
        check(f"exit code {expect}", proc.returncode == expect, f"got {proc.returncode}")
        rep = {}
        if os.path.exists(self.report):
            with open(self.report, encoding="utf-8") as fh:
                rep = json.load(fh)
        return proc, rep

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


def test_dry_run_deletes_nothing():
    fx = Fixture()
    try:
        fx.db_row(DID1, "succeeded", 10)
        fx.db_row(DID2, "ready", 10)
        fx.dispatch_dir(DID1)
        fx.dispatch_dir(DID2)
        fx.dispatch_dir(DID3)  # 无 DB 记录
        _, rep = fx.run()
        check("dry-run 报告 mode", rep["mode"] == "dry-run")
        check("dry-run 不删除", rep["counts"]["deleted"] == 0 and rep["deleted"] == [])
        check("dry-run 候选只有 settled", rep["counts"]["candidates"] == 1)
        check("dry-run 目录都还在",
              all(os.path.isdir(os.path.join(fx.root, "sub-pipe", "1", d)) for d in (DID1, DID2, DID3)))
        reasons = {s["reason"].split(":")[0] for s in rep["skipped"]}
        check("ready 被跳过", "dispatch-active" in reasons)
        check("无归属被跳过", "unknown-dispatch" in reasons)
    finally:
        fx.cleanup()


def test_apply_only_settled_and_old():
    fx = Fixture()
    try:
        fx.db_row(DID1, "succeeded", 10)
        fx.db_row(DID2, "ready", 10)
        fx.db_row(DID3, "failed", 10, fmt="iso")   # 另一种时间戳写法
        fx.db_row(DID4, "succeeded", 1)            # 太新
        fx.db_row(DID5, "stopped", 1)
        fx.dispatch_dir(DID1)
        fx.dispatch_dir(DID2)
        fx.dispatch_dir(DID3)
        fx.dispatch_dir(DID4)
        # agent-runs 有 dashboard/t7 依赖，必须保留
        runs_dir = os.path.join(fx.root, "agent-runs", "spec-006")
        os.makedirs(os.path.join(runs_dir, DID5))
        with open(os.path.join(runs_dir, DID5, "t7.json"), "w") as fh:
            fh.write("{}")
        age_tree(os.path.join(fx.root, "agent-runs"), 30)

        _, rep = fx.run("--apply")
        check("apply 删掉 2 个 settled 且够龄的目录",
              rep["counts"]["deleted"] == 2 and
              not os.path.exists(os.path.join(fx.root, "sub-pipe", "1", DID1)) and
              not os.path.exists(os.path.join(fx.root, "sub-pipe", "1", DID3)))
        check("ready 目录保留", os.path.isdir(os.path.join(fx.root, "sub-pipe", "1", DID2)))
        check("太新的 settled 目录保留", os.path.isdir(os.path.join(fx.root, "sub-pipe", "1", DID4)))
        check("agent-runs 目录保留", os.path.isdir(os.path.join(runs_dir, DID5)))
        check("agent-runs 写明原因",
              any(s["reason"] == "protected:agent-runs" for s in rep["skipped"]))
        check("父目录不被删", os.path.isdir(os.path.join(fx.root, "sub-pipe", "1")))
        check("df 有前后两份", rep["disk"]["before"]["free"] > 0 and rep["disk"]["after"]["free"] > 0)
    finally:
        fx.cleanup()


def test_idempotent():
    fx = Fixture()
    try:
        fx.db_row(DID1, "succeeded", 10)
        fx.dispatch_dir(DID1)
        _, rep1 = fx.run("--apply")
        _, rep2 = fx.run("--apply")
        check("第一次删除 1 个", rep1["counts"]["deleted"] == 1)
        check("第二次 0 候选 0 删除", rep2["counts"]["candidates"] == 0 and rep2["counts"]["deleted"] == 0)
        check("第二次没有报错", rep2["errors"] == [])
    finally:
        fx.cleanup()


def test_lock_conflict():
    fx = Fixture()
    try:
        fx.db_row(DID1, "succeeded", 10)
        path = fx.dispatch_dir(DID1)
        holder = open(fx.lock, "a+")
        try:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proc, _ = fx.run("--apply", expect=3)
            check("锁冲突提示", "另一个实例" in proc.stderr)
            check("锁冲突不删除", os.path.isdir(path))
        finally:
            fcntl.flock(holder, fcntl.LOCK_UN)
            holder.close()
        _, rep = fx.run("--apply")
        check("锁释放后可运行并删除", rep["counts"]["deleted"] == 1)
    finally:
        fx.cleanup()


def test_hardlink_estimate():
    fx = Fixture()
    try:
        fx.db_row(DID1, "succeeded", 10)
        path = fx.dispatch_dir(DID1, size=0)
        internal = os.path.join(path, "inner.bin")
        with open(internal, "wb") as fh:
            fh.write(b"i" * 8192)
        os.link(internal, os.path.join(path, "inner-link.bin"))     # 两条链接都在候选内
        shared = os.path.join(fx.tmp, "shared.bin")
        with open(shared, "wb") as fh:
            fh.write(b"s" * 65536)
        os.link(shared, os.path.join(path, "shared-link.bin"))      # 另一条链接在候选外
        age_tree(path, 10)
        _, rep = fx.run()
        check("硬链接共享部分不计入可回收", rep["reclaim"]["shared_bytes"] >= 65536,
              f"shared={rep['reclaim']['shared_bytes']}")
        check("独占估算小于表观", rep["reclaim"]["exclusive_bytes"] < rep["candidates"][0]["apparent_bytes"]
              + 65536)
        check("候选内互链只算一份", rep["candidates"][0]["exclusive_bytes"] >= 8192)
    finally:
        fx.cleanup()


def test_process_reference_skipped():
    if not os.path.isdir("/proc/self"):
        print("skip  无 /proc，跳过进程引用测试")
        return
    fx = Fixture()
    child = None
    try:
        fx.db_row(DID1, "succeeded", 10)
        path = fx.dispatch_dir(DID1)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=path)
        time.sleep(0.3)
        _, rep = fx.run("--apply")
        check("被进程 cwd 引用的目录不删", os.path.isdir(path) and rep["counts"]["deleted"] == 0)
        check("写明被占用原因", any(s["reason"].startswith("in-use:") for s in rep["skipped"]))
    finally:
        if child:
            child.kill()
            child.wait()
        fx.cleanup()


def test_recent_write_after_settle_skipped():
    fx = Fixture()
    try:
        fx.db_row(DID1, "succeeded", 10)
        path = fx.dispatch_dir(DID1)
        fresh = os.path.join(path, "coordinator-copy.log")
        with open(fresh, "w") as fh:
            fh.write("evidence")
        os.utime(fresh, None)  # 现在
        _, rep = fx.run("--apply")
        check("落定后仍在写内容的目录不删", os.path.isdir(path) and rep["counts"]["deleted"] == 0)
        check("原因 recent-write-after-settle",
              any(s["reason"] == "recent-write-after-settle" for s in rep["skipped"]))
    finally:
        fx.cleanup()


def test_aborts_on_delete_error():
    if os.geteuid() == 0:
        print("skip  root 不受目录权限限制，跳过删除失败测试")
        return
    fx = Fixture()
    frozen_scope = os.path.join(fx.root, "sub-pipe", "2")
    try:
        fx.db_row(DID1, "succeeded", 10)
        fx.db_row(DID2, "succeeded", 10)
        fx.db_row(DID3, "succeeded", 10)
        fx.dispatch_dir(DID1, scope="1")
        fx.dispatch_dir(DID2, scope="2")
        fx.dispatch_dir(DID3, scope="3")
        os.chmod(frozen_scope, 0o555)  # 删 DID2 时 rmdir 会失败
        proc, rep = fx.run("--apply", expect=1)
        check("删除失败时退出码 1", proc.returncode == 1)
        check("报了错误", any(DID2 in e for e in rep["errors"]), str(rep["errors"]))
        check("失败前已删的算已删", any(DID1 in d["path"] for d in rep["deleted"]))
        check("失败后不再继续删后面的目录", os.path.isdir(os.path.join(fx.root, "sub-pipe", "3", DID3)))
        check("失败项没有算成已删", all(DID2 not in d["path"] for d in rep["deleted"]))
    finally:
        os.chmod(frozen_scope, 0o755)
        fx.cleanup()


def test_guards():
    fx = Fixture()
    try:
        fx.db_row(DID1, "succeeded", 10)
        fx.dispatch_dir(DID1)
        cmd = [sys.executable, SCRIPT, "--root", "/tmp", "--db", fx.db, "--lock", fx.lock]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        check("拒绝 /tmp 作根目录", proc.returncode == 2 and "拒绝运行" in proc.stderr)

        inside = os.path.join(fx.root, "sub-pipe", "1", "orchestration.db")
        shutil.copy(fx.db, inside)
        cmd = [sys.executable, SCRIPT, "--root", fx.root, "--db", inside, "--lock", fx.lock]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        check("拒绝数据库位于根目录内", proc.returncode == 2 and "数据库位于根目录内" in proc.stderr)
        os.remove(inside)

        cmd = [sys.executable, SCRIPT, "--root", os.path.join(fx.tmp, "nope"), "--db", fx.db]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        check("根目录不存在时报错退出", proc.returncode == 2)

        cmd = [sys.executable, SCRIPT, "--root", fx.root, "--db", os.path.join(fx.tmp, "missing.db")]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        check("数据库缺失时报错退出", proc.returncode == 1)
        check("数据库缺失时不删目录", os.path.isdir(os.path.join(fx.root, "sub-pipe", "1", DID1)))
    finally:
        fx.cleanup()


def main():
    for fn in (
        test_dry_run_deletes_nothing,
        test_apply_only_settled_and_old,
        test_idempotent,
        test_lock_conflict,
        test_hardlink_estimate,
        test_process_reference_skipped,
        test_recent_write_after_settle_skipped,
        test_aborts_on_delete_error,
        test_guards,
    ):
        print(f"-- {fn.__name__}")
        fn()
    print()
    if FAILS:
        print(f"{len(FAILS)} 项失败: " + ", ".join(FAILS))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
