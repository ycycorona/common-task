#!/usr/bin/env python3
"""Self-contained assert tests for disk_gc.py (no external test framework)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import disk_gc


def set_mtime(path: Path, age_days: float, now: float) -> None:
    ts = now - age_days * 86400.0
    os.utime(path, (ts, ts))


def test_tmp_cleanup_and_guards() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="test_disk_gc_tmp_"))
    try:
        now = time.time()
        old_file = tmp / "old_bundle.bundle"
        old_file.write_text("x" * 1024, encoding="utf-8")
        set_mtime(old_file, 10, now)

        old_dir = tmp / "old_dir"
        old_dir.mkdir()
        (old_dir / "a.txt").write_text("hello", encoding="utf-8")
        set_mtime(old_dir / "a.txt", 9, now)
        set_mtime(old_dir, 9, now)

        # Read-only directory owned by current user must still be removable
        ro_dir = tmp / "ro_review_dir"
        ro_dir.mkdir()
        ro_sub = ro_dir / "sub"
        ro_sub.mkdir()
        ro_file = ro_sub / "frozen.py"
        ro_file.write_text("print(1)\n", encoding="utf-8")
        set_mtime(ro_file, 10, now)
        set_mtime(ro_sub, 10, now)
        set_mtime(ro_dir, 10, now)
        os.chmod(ro_file, 0o444)
        os.chmod(ro_sub, 0o555)
        os.chmod(ro_dir, 0o555)

        # Directory with old top-level mtime but recent inner file must be skipped
        mixed_dir = tmp / "mixed_dir"
        mixed_dir.mkdir()
        inner = mixed_dir / "fresh.txt"
        inner.write_text("new", encoding="utf-8")
        set_mtime(inner, 1, now)
        set_mtime(mixed_dir, 12, now)

        # Protected prefixes must be skipped even when old
        prot_dir = tmp / "orca-keep"
        prot_dir.mkdir()
        set_mtime(prot_dir, 20, now)
        dot_file = tmp / ".X11-keep"
        dot_file.write_text("sock", encoding="utf-8")
        set_mtime(dot_file, 20, now)

        # Active entry must be skipped even when old
        active_dir = tmp / "in_use_dir"
        active_dir.mkdir()
        set_mtime(active_dir, 15, now)

        # Dry-run leaves everything intact
        dry = disk_gc.clean_tmp_dir(
            tmp,
            age_days=7,
            apply=False,
            now=now,
            active_finder=lambda _r: {"in_use_dir"},
        )
        assert dry.ok, dry.errors
        assert dry.candidates == 3, f"expected 3 candidates, got {dry.candidates}"
        assert dry.deleted == 0
        assert old_file.exists() and old_dir.exists() and ro_dir.exists()

        # Apply deletes only the 3 safe old entries (including read-only owned dir)
        applied = disk_gc.clean_tmp_dir(
            tmp,
            age_days=7,
            apply=True,
            now=now,
            active_finder=lambda _r: {"in_use_dir"},
        )
        assert applied.ok, applied.errors
        assert applied.deleted == 3, f"expected 3 deleted, got {applied.deleted}"
        assert not old_file.exists()
        assert not old_dir.exists()
        assert not ro_dir.exists()
        assert mixed_dir.exists()
        assert prot_dir.exists()
        assert dot_file.exists()
        assert active_dir.exists()

        # Unsafe root guardrail rejects /etc and /
        for bad in ("/", "/etc"):
            res = disk_gc.clean_tmp_dir(Path(bad), age_days=7, apply=False, now=now)
            assert not res.ok
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_vscode_retention() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="test_disk_gc_vscode_"))
    try:
        now = time.time()
        names = [
            "Stable-1111111",
            "Stable-2222222",
            "Stable-3333333",
            "Stable-4444444",
        ]
        for idx, name in enumerate(names):
            d = tmp / name
            d.mkdir()
            (d / "bin").write_text("x", encoding="utf-8")
            set_mtime(d, 10 - idx, now)
        # Put Stable-1111111 first in lru.json so it is kept despite oldest mtime
        (tmp / "lru.json").write_text(json.dumps(["Stable-1111111", "Stable-3333333"]), encoding="utf-8")

        res = disk_gc.clean_vscode_servers(
            tmp,
            keep=2,
            apply=True,
            active_finder=lambda _r: {"Stable-2222222"},
        )
        assert res.ok, res.errors
        assert res.deleted == 1, f"expected 1 deleted (4444444 only), got {res.deleted}"
        assert (tmp / "Stable-1111111").exists()
        assert (tmp / "Stable-3333333").exists()
        assert (tmp / "Stable-2222222").exists()
        assert not (tmp / "Stable-4444444").exists()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_playwright_retention() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="test_disk_gc_pw_"))
    try:
        for name in (
            "chromium-1148",
            "chromium-1248",
            "chromium-1260",
            "chromium_headless_shell-1148",
            "chromium_headless_shell-1260",
            "not-a-browser",
        ):
            (tmp / name).mkdir()

        res = disk_gc.clean_playwright_cache(tmp, keep=2, apply=True, active_finder=lambda _r: set())
        assert res.ok, res.errors
        assert res.deleted == 1, f"expected 1 deleted (chromium-1148), got {res.deleted}"
        assert not (tmp / "chromium-1148").exists()
        assert (tmp / "chromium-1248").exists()
        assert (tmp / "chromium-1260").exists()
        assert (tmp / "chromium_headless_shell-1148").exists()
        assert (tmp / "chromium_headless_shell-1260").exists()
        assert (tmp / "not-a-browser").exists()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_check_alert_logic() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="test_disk_gc_chk_"))
    try:
        now = time.time()
        report = tmp / "report.json"

        # Missing report triggers alert
        alert, summary = disk_gc.evaluate_alert(
            disk_path="/",
            threshold_pct=99.9,
            report_path=report,
            max_age_days=9,
            service="disk-gc.service",
            timer="disk-gc.timer",
            now=now,
            systemd_checker=lambda _s, _t: [],
        )
        assert alert and "report_missing" in summary, summary

        # Fresh ok report + healthy systemd -> no alert (skip)
        ts_ok = datetime.fromtimestamp(now - 3600, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        report.write_text(json.dumps({"ok": True, "timestamp": ts_ok}), encoding="utf-8")
        alert, summary = disk_gc.evaluate_alert(
            disk_path="/",
            threshold_pct=99.9,
            report_path=report,
            max_age_days=9,
            service="disk-gc.service",
            timer="disk-gc.timer",
            now=now,
            systemd_checker=lambda _s, _t: [],
        )
        assert not alert and summary.startswith("OK"), summary

        # Stale report triggers alert
        ts_old = datetime.fromtimestamp(now - 12 * 86400, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        report.write_text(json.dumps({"ok": True, "timestamp": ts_old}), encoding="utf-8")
        alert, summary = disk_gc.evaluate_alert(
            disk_path="/",
            threshold_pct=99.9,
            report_path=report,
            max_age_days=9,
            service="disk-gc.service",
            timer="disk-gc.timer",
            now=now,
            systemd_checker=lambda _s, _t: [],
        )
        assert alert and "report_stale" in summary, summary

        # Failed report triggers alert
        report.write_text(json.dumps({"ok": False, "timestamp": ts_ok}), encoding="utf-8")
        alert, summary = disk_gc.evaluate_alert(
            disk_path="/",
            threshold_pct=99.9,
            report_path=report,
            max_age_days=9,
            service="disk-gc.service",
            timer="disk-gc.timer",
            now=now,
            systemd_checker=lambda _s, _t: [],
        )
        assert alert and "report_ok=false" in summary, summary

        # Disk threshold breach triggers alert
        report.write_text(json.dumps({"ok": True, "timestamp": ts_ok}), encoding="utf-8")
        alert, summary = disk_gc.evaluate_alert(
            disk_path="/",
            threshold_pct=1.0,
            report_path=report,
            max_age_days=9,
            service="disk-gc.service",
            timer="disk-gc.timer",
            now=now,
            systemd_checker=lambda _s, _t: [],
        )
        assert alert and "disk_used=" in summary, summary

        # Unhealthy systemd triggers alert
        alert, summary = disk_gc.evaluate_alert(
            disk_path="/",
            threshold_pct=99.9,
            report_path=report,
            max_age_days=9,
            service="disk-gc.service",
            timer="disk-gc.timer",
            now=now,
            systemd_checker=lambda _s, _t: ["timer=disk-gc.timer:inactive"],
        )
        assert alert and "timer=disk-gc.timer:inactive" in summary, summary
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_lock_busy_exit_code() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="test_disk_gc_lock_"))
    try:
        lock_file = tmp / "gc.lock"
        fh = disk_gc.acquire_lock(lock_file)
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve().parent / "disk_gc.py"),
                    "gc",
                    "--lock",
                    str(lock_file),
                    "--skip-docker",
                    "--skip-npm",
                    "--skip-vscode",
                    "--skip-playwright",
                    "--skip-snap",
                    "--tmp-dir",
                    str(tmp),
                    "--no-lsof",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 3, f"expected exit 3 on lock busy, got {proc.returncode}: {proc.stderr}"
        finally:
            fh.close()  # type: ignore[attr-defined]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> None:
    test_tmp_cleanup_and_guards()
    test_vscode_retention()
    test_playwright_retention()
    test_check_alert_logic()
    test_lock_busy_exit_code()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
