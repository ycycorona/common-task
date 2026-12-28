#!/usr/bin/env python3
"""Safe weekly host disk cleanup and health check utility (zero third-party deps).

Subcommands:
  gc (default)  Clean expired temp entries, Docker build cache / dangling images /
                old exited containers, npm cache, old VS Code Server & Playwright
                browser versions, and disabled snap revisions. Dry-run by default;
                pass --apply to delete.
  check         Read-only health check intended for Orca automation --precheck.
                Exits 0 when an alert should fire (disk >= threshold, timer/service
                unhealthy, or latest GC report missing/stale/failed), and exits 1
                when everything is healthy.

Exit codes (gc):
  0  Completed cleanly
  1  Runtime / subprocess / deletion error
  2  Invalid arguments or safety guardrail rejection
  3  Another instance holds the lock
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

VERSION = 1
GIB = 1024.0**3
MIB = 1024.0**2

DEFAULT_REPORT = "~/.cache/disk-gc-latest.json"
DEFAULT_LOCK = "~/.cache/disk-gc.lock"
DEFAULT_VSCODE_SERVERS = "~/.vscode-server/cli/servers"
DEFAULT_PLAYWRIGHT_CACHE = "~/.cache/ms-playwright"
DEFAULT_NPM_CACHE = "~/.npm/_cacache"

PROTECTED_TMP_PREFIXES: tuple[str, ...] = (
    ".",
    "systemd-private-",
    "ssh-",
    "tmux-",
    "orca",
    "oacp-",
    "plain-copy-",
    "snap-private-tmp",
)

DENY_TMP_ROOTS: frozenset[str] = frozenset(
    {
        "/",
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/home",
        "/lib",
        "/lib64",
        "/media",
        "/mnt",
        "/opt",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/srv",
        "/sys",
        "/usr",
        "/var",
        "/var/lib",
    }
)

PLAYWRIGHT_REV_RE = re.compile(r"^([a-z0-9_]+)-(\d+)$")
VSCODE_STABLE_RE = re.compile(r"^Stable-[0-9a-f]{7,}$")


class GuardError(Exception):
    """Safety guardrail rejection."""


class LockBusyError(Exception):
    """Another disk-gc instance holds the lock."""


@dataclass
class DiskSnapshot:
    path: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    used_pct: float


@dataclass
class StepResult:
    name: str
    ok: bool = True
    skipped: bool = False
    reason: str = ""
    candidates: int = 0
    deleted: int = 0
    reclaimed_bytes_est: int = 0
    details: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def disk_snapshot(path: str = "/") -> DiskSnapshot:
    usage = shutil.disk_usage(path)
    used_pct = round((usage.used / usage.total) * 100.0, 2) if usage.total else 0.0
    return DiskSnapshot(
        path=path,
        total_bytes=usage.total,
        used_bytes=usage.used,
        free_bytes=usage.free,
        used_pct=used_pct,
    )


def validate_tmp_root(root: Path) -> Path:
    resolved = root.expanduser().resolve()
    home = Path.home().resolve()
    if str(resolved) in DENY_TMP_ROOTS or resolved == home:
        raise GuardError(f"Refusing unsafe tmp root: {resolved}")
    if not resolved.exists() or not resolved.is_dir():
        raise GuardError(f"Tmp root does not exist or is not a directory: {resolved}")
    return resolved


def dir_blocks_bytes(path: Path) -> int:
    total = 0
    seen: set[tuple[int, int]] = set()
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    seen.add((st.st_dev, st.st_ino))
    total += st.st_blocks * 512
    if stat.S_ISDIR(st.st_mode):
        for dp, dns, fns in os.walk(path, followlinks=False):
            for name in dns + fns:
                fp = os.path.join(dp, name)
                try:
                    fst = os.lstat(fp)
                except OSError:
                    continue
                key = (fst.st_dev, fst.st_ino)
                if key not in seen:
                    seen.add(key)
                    total += fst.st_blocks * 512
    return total


def newest_mtime(path: Path, fallback_now: float) -> float:
    try:
        st = os.lstat(path)
    except OSError:
        return fallback_now
    mx = st.st_mtime
    if stat.S_ISDIR(st.st_mode):
        for dp, _dns, fns in os.walk(path, followlinks=False):
            try:
                m = os.lstat(dp).st_mtime
                if m > mx:
                    mx = m
            except OSError:
                pass
            for fn in fns:
                fp = os.path.join(dp, fn)
                try:
                    m = os.lstat(fp).st_mtime
                    if m > mx:
                        mx = m
                except OSError:
                    pass
    return mx


def collect_proc_active_entries(root: Path) -> set[str]:
    """Collect top-level entry names under root referenced by /proc cwd, fd, or maps."""
    active: set[str] = set()
    prefix = str(root).rstrip("/") + "/"
    proc = Path("/proc")
    if not proc.is_dir():
        return active
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        # cwd
        try:
            cwd = os.readlink(entry / "cwd")
            if cwd.startswith(prefix):
                active.add(cwd[len(prefix) :].split("/", 1)[0])
        except OSError:
            pass
        # open fds
        fd_dir = entry / "fd"
        try:
            for fd in fd_dir.iterdir():
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if target.startswith(prefix):
                    active.add(target[len(prefix) :].split("/", 1)[0])
        except OSError:
            pass
        # mmap files
        maps = entry / "maps"
        try:
            with maps.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    idx = line.find(prefix)
                    if idx != -1:
                        rest = line[idx + len(prefix) :].strip()
                        if rest:
                            active.add(rest.split("/", 1)[0])
        except OSError:
            pass
    return active


def collect_lsof_active_entries(root: Path, use_sudo: bool = True) -> set[str]:
    """Collect top-level entry names under root with open files via lsof."""
    lsof_bin = shutil.which("lsof")
    if not lsof_bin:
        raise RuntimeError("lsof binary not found")
    cmd = ["sudo", "-n", lsof_bin, "+D", str(root)] if use_sudo else [lsof_bin, "+D", str(root)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"lsof failed (rc={proc.returncode}): {proc.stderr.strip()}")
    if use_sudo and "sudo:" in proc.stderr and proc.returncode != 0:
        raise RuntimeError(f"sudo lsof failed: {proc.stderr.strip()}")
    active: set[str] = set()
    prefix = str(root).rstrip("/") + "/"
    for line in proc.stdout.splitlines()[1:]:
        parts = line.split(None, 8)
        if len(parts) >= 9 and parts[8].startswith(prefix):
            active.add(parts[8][len(prefix) :].split("/", 1)[0])
    return active


def rmtree_owned(root: Path, owner_uid: int) -> None:
    """Remove a directory tree, adding owner write bits on read-only owned dirs."""
    root_resolved = root.resolve()

    def _handle_exc(func: Callable[[Any], Any], path_str: str, exc: BaseException) -> None:
        if not isinstance(exc, PermissionError):
            raise exc
        target = Path(path_str)
        # Restore write permission on parent dir (within root) and target itself if owned by owner_uid
        for candidate in (target.parent, target):
            try:
                cand_resolved = candidate.resolve()
                if cand_resolved != root_resolved and root_resolved not in cand_resolved.parents:
                    continue
                st = os.lstat(candidate)
                if st.st_uid == owner_uid and not stat.S_ISLNK(st.st_mode):
                    extra = 0o700 if stat.S_ISDIR(st.st_mode) else 0o600
                    os.chmod(candidate, stat.S_IMODE(st.st_mode) | extra)
            except OSError:
                pass
        func(path_str)

    shutil.rmtree(root, onexc=_handle_exc)


def clean_tmp_dir(
    root: Path,
    *,
    age_days: float,
    apply: bool,
    owner_uid: int | None = None,
    use_lsof: bool = True,
    use_sudo_lsof: bool = True,
    now: float | None = None,
    active_finder: Callable[[Path], set[str]] | None = None,
) -> StepResult:
    step = StepResult(name=f"tmp:{root}")
    try:
        resolved = validate_tmp_root(root)
    except GuardError as exc:
        step.ok = False
        step.errors.append(str(exc))
        return step

    ts_now = time.time() if now is None else now
    cutoff = ts_now - age_days * 86400.0
    target_uid = os.getuid() if owner_uid is None else owner_uid

    try:
        if active_finder is not None:
            active = active_finder(resolved)
        else:
            active = collect_proc_active_entries(resolved)
            if use_lsof:
                active |= collect_lsof_active_entries(resolved, use_sudo=use_sudo_lsof)
    except Exception as exc:
        step.ok = False
        step.errors.append(f"active-process inspection failed for {resolved}: {exc}")
        return step

    skipped_active = 0
    skipped_prot = 0
    skipped_uid = 0
    skipped_young = 0

    for name in sorted(os.listdir(resolved)):
        if any(name.startswith(pf) for pf in PROTECTED_TMP_PREFIXES):
            skipped_prot += 1
            continue
        if name in active:
            skipped_active += 1
            continue
        full = resolved / name
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if st.st_uid != target_uid:
            skipped_uid += 1
            continue
        if newest_mtime(full, ts_now) >= cutoff:
            skipped_young += 1
            continue

        est = dir_blocks_bytes(full)
        step.candidates += 1
        step.reclaimed_bytes_est += est
        if apply:
            try:
                if stat.S_ISDIR(st.st_mode):
                    rmtree_owned(full, target_uid)
                else:
                    full.unlink()
                step.deleted += 1
            except OSError as exc:
                step.errors.append(f"failed to remove {full}: {exc}")

    if step.errors:
        step.ok = False
    step.details.append(
        f"skipped(active={skipped_active}, prot={skipped_prot}, uid={skipped_uid}, young={skipped_young})"
    )
    return step


def clean_vscode_servers(
    servers_dir: Path,
    *,
    keep: int,
    apply: bool,
    active_finder: Callable[[Path], set[str]] | None = None,
) -> StepResult:
    step = StepResult(name="vscode-server")
    resolved = servers_dir.expanduser()
    if not resolved.exists():
        step.skipped = True
        step.reason = "directory not present"
        return step
    resolved = resolved.resolve()

    entries = [p for p in resolved.iterdir() if p.is_dir() and VSCODE_STABLE_RE.match(p.name)]
    if len(entries) <= keep:
        step.details.append(f"found {len(entries)} <= keep {keep}")
        return step

    lru_order: list[str] = []
    lru_file = resolved / "lru.json"
    if lru_file.is_file():
        try:
            raw = json.loads(lru_file.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                lru_order = [str(item) for item in raw]
        except (OSError, json.JSONDecodeError):
            pass

    lru_rank = {name: idx for idx, name in enumerate(lru_order)}

    def sort_key(path: Path) -> tuple[int, int, float]:
        if path.name in lru_rank:
            return (0, lru_rank[path.name], -path.stat().st_mtime)
        return (1, 0, -path.stat().st_mtime)

    ordered = sorted(entries, key=sort_key)
    keep_names = {p.name for p in ordered[:keep]}
    active = (
        active_finder(resolved)
        if active_finder is not None
        else collect_proc_active_entries(resolved)
    )

    for candidate in ordered[keep:]:
        if candidate.name in keep_names or candidate.name in active:
            continue
        est = dir_blocks_bytes(candidate)
        step.candidates += 1
        step.reclaimed_bytes_est += est
        step.details.append(f"{'remove' if apply else 'would-remove'} {candidate.name} ({est / MIB:.1f} MiB)")
        if apply:
            try:
                shutil.rmtree(candidate)
                step.deleted += 1
            except OSError as exc:
                step.errors.append(f"failed to remove {candidate}: {exc}")

    if step.errors:
        step.ok = False
    return step


def clean_playwright_cache(
    cache_dir: Path,
    *,
    keep: int,
    apply: bool,
    active_finder: Callable[[Path], set[str]] | None = None,
) -> StepResult:
    step = StepResult(name="ms-playwright")
    resolved = cache_dir.expanduser()
    if not resolved.exists():
        step.skipped = True
        step.reason = "directory not present"
        return step
    resolved = resolved.resolve()

    groups: dict[str, list[tuple[int, Path]]] = {}
    for entry in resolved.iterdir():
        if not entry.is_dir():
            continue
        match = PLAYWRIGHT_REV_RE.match(entry.name)
        if not match:
            continue
        family, rev_str = match.group(1), match.group(2)
        groups.setdefault(family, []).append((int(rev_str), entry))

    active = (
        active_finder(resolved)
        if active_finder is not None
        else collect_proc_active_entries(resolved)
    )

    for family, items in sorted(groups.items()):
        items.sort(key=lambda pair: pair[0], reverse=True)
        for _rev, candidate in items[keep:]:
            if candidate.name in active:
                continue
            est = dir_blocks_bytes(candidate)
            step.candidates += 1
            step.reclaimed_bytes_est += est
            step.details.append(
                f"{'remove' if apply else 'would-remove'} {candidate.name} ({est / MIB:.1f} MiB)"
            )
            if apply:
                try:
                    shutil.rmtree(candidate)
                    step.deleted += 1
                except OSError as exc:
                    step.errors.append(f"failed to remove {candidate}: {exc}")

    if step.errors:
        step.ok = False
    return step


def clean_npm_cache(cache_dir: Path, *, min_mb: int, apply: bool) -> StepResult:
    step = StepResult(name="npm-cache")
    resolved = cache_dir.expanduser()
    if not resolved.exists():
        step.skipped = True
        step.reason = "cache directory not present"
        return step
    npm_bin = shutil.which("npm")
    if not npm_bin:
        step.skipped = True
        step.reason = "npm not installed"
        return step

    size_bytes = dir_blocks_bytes(resolved)
    if size_bytes < min_mb * MIB:
        step.skipped = True
        step.reason = f"size {size_bytes / MIB:.1f} MiB < threshold {min_mb} MiB"
        return step

    step.candidates = 1
    step.reclaimed_bytes_est = size_bytes
    if not apply:
        step.details.append(f"would run npm cache clean --force ({size_bytes / MIB:.1f} MiB)")
        return step

    proc = subprocess.run(
        [npm_bin, "cache", "clean", "--force"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        step.ok = False
        step.errors.append(f"npm cache clean failed (rc={proc.returncode}): {proc.stderr.strip()}")
    else:
        step.deleted = 1
        step.details.append(f"cleaned npm cache (~{size_bytes / MIB:.1f} MiB)")
    return step


def clean_docker(*, until_hours: int, prune_unused_images: bool, apply: bool) -> StepResult:
    step = StepResult(name="docker")
    docker_bin = shutil.which("docker")
    if not docker_bin:
        step.skipped = True
        step.reason = "docker not installed"
        return step

    if not apply:
        proc = subprocess.run(
            [docker_bin, "system", "df"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            step.ok = False
            step.errors.append(f"docker system df failed: {proc.stderr.strip()}")
        else:
            step.details.extend(line for line in proc.stdout.splitlines() if line.strip())
        return step

    commands = [
        [docker_bin, "container", "prune", "-f", "--filter", f"until={until_hours}h"],
        [docker_bin, "builder", "prune", "-af", "--filter", f"until={until_hours}h"],
        (
            [docker_bin, "image", "prune", "-af", "--filter", f"until={until_hours}h"]
            if prune_unused_images
            else [docker_bin, "image", "prune", "-f"]
        ),
    ]
    for cmd in commands:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
        if proc.returncode != 0:
            step.ok = False
            step.errors.append(f"{' '.join(cmd)} failed: {proc.stderr.strip()}")
            continue
        step.deleted += 1
        tail = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()][-1:]
        if tail:
            step.details.append(f"{cmd[1]} {cmd[2]}: {tail[0]}")
    return step


def clean_disabled_snaps(*, apply: bool) -> StepResult:
    step = StepResult(name="snap-disabled")
    snap_bin = shutil.which("snap")
    if not snap_bin:
        step.skipped = True
        step.reason = "snap not installed"
        return step

    proc = subprocess.run(
        [snap_bin, "list", "--all"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        step.ok = False
        step.errors.append(f"snap list --all failed: {proc.stderr.strip()}")
        return step

    disabled: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 6 and "disabled" in parts[-1].split(","):
            disabled.append((parts[0], parts[2]))

    step.candidates = len(disabled)
    if not disabled:
        step.details.append("no disabled snap revisions")
        return step

    for name, rev in disabled:
        if not apply:
            step.details.append(f"would-remove {name} rev={rev}")
            continue
        rm_proc = subprocess.run(
            ["sudo", "-n", snap_bin, "remove", name, f"--revision={rev}"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if rm_proc.returncode != 0:
            step.ok = False
            step.errors.append(f"snap remove {name} rev={rev} failed: {rm_proc.stderr.strip()}")
        else:
            step.deleted += 1
            step.details.append(f"removed {name} rev={rev}")
    return step


def acquire_lock(lock_path: Path) -> object:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("w", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        fh.close()
        raise LockBusyError(f"Lock held by another process: {lock_path}") from exc
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    return fh


def write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def check_systemd_unit(service: str, timer: str) -> list[str]:
    issues: list[str] = []
    if not shutil.which("systemctl"):
        return issues
    t_proc = subprocess.run(
        ["systemctl", "is-active", timer],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if t_proc.stdout.strip() != "active":
        issues.append(f"timer={timer}:{t_proc.stdout.strip() or f'rc={t_proc.returncode}'}")

    s_proc = subprocess.run(
        ["systemctl", "show", "-p", "Result", "-p", "ExecMainStartTimestamp", "--value", service],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if s_proc.returncode == 0:
        lines = s_proc.stdout.splitlines()
        result = lines[0].strip() if len(lines) > 0 else ""
        started = lines[1].strip() if len(lines) > 1 else ""
        if started and result not in ("success", ""):
            issues.append(f"service={service}:result={result}")
    else:
        issues.append(f"service={service}:unreadable")
    return issues


def evaluate_alert(
    *,
    disk_path: str,
    threshold_pct: float,
    report_path: Path,
    max_age_days: float,
    service: str | None,
    timer: str | None,
    now: float | None = None,
    systemd_checker: Callable[[str, str], list[str]] | None = None,
) -> tuple[bool, str]:
    """Return (should_alert, one_line_summary)."""
    ts_now = time.time() if now is None else now
    snap = disk_snapshot(disk_path)
    issues: list[str] = []

    if snap.used_pct >= threshold_pct:
        issues.append(f"disk_used={snap.used_pct:.1f}%>={threshold_pct:.0f}%")

    if not report_path.is_file():
        issues.append(f"report_missing:{report_path}")
    else:
        try:
            data = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            issues.append(f"report_unreadable:{exc}")
        else:
            if not isinstance(data, dict):
                issues.append("report_invalid_format")
            else:
                if data.get("ok") is not True:
                    issues.append("report_ok=false")
                ts_str = data.get("timestamp")
                age_days: float | None = None
                if isinstance(ts_str, str):
                    try:
                        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        age_days = (ts_now - dt.timestamp()) / 86400.0
                    except ValueError:
                        issues.append("report_bad_timestamp")
                else:
                    age_days = (ts_now - report_path.stat().st_mtime) / 86400.0
                if age_days is not None and age_days > max_age_days:
                    issues.append(f"report_stale={age_days:.1f}d>{max_age_days:.1f}d")

    if service and timer:
        checker = check_systemd_unit if systemd_checker is None else systemd_checker
        issues.extend(checker(service, timer))

    free_gib = snap.free_bytes / GIB
    if issues:
        summary = f"ALERT used={snap.used_pct:.1f}% free={free_gib:.1f}GiB issues={';'.join(issues)}"
        return True, summary
    summary = f"OK used={snap.used_pct:.1f}% free={free_gib:.1f}GiB report={report_path}"
    return False, summary


def run_gc(args: argparse.Namespace) -> int:
    lock_path = Path(args.lock).expanduser()
    try:
        lock_fh = acquire_lock(lock_path)
    except LockBusyError as exc:
        print(f"锁被占用：{exc}", file=sys.stderr)
        return 3

    try:
        before = disk_snapshot("/")
        steps: list[StepResult] = []

        tmp_dirs = args.tmp_dir if args.tmp_dir else ["/tmp", str(Path.home() / "tmp")]
        for raw_dir in tmp_dirs:
            p = Path(raw_dir).expanduser()
            if not p.exists():
                steps.append(StepResult(name=f"tmp:{p}", skipped=True, reason="directory not present"))
                continue
            steps.append(
                clean_tmp_dir(
                    p,
                    age_days=args.tmp_age_days,
                    apply=args.apply,
                    use_lsof=not args.no_lsof,
                    use_sudo_lsof=not args.no_sudo_lsof,
                )
            )

        if not args.skip_docker:
            steps.append(
                clean_docker(
                    until_hours=args.docker_until_hours,
                    prune_unused_images=args.prune_unused_images,
                    apply=args.apply,
                )
            )

        if not args.skip_npm:
            steps.append(
                clean_npm_cache(
                    Path(args.npm_cache).expanduser(),
                    min_mb=args.npm_min_mb,
                    apply=args.apply,
                )
            )

        if not args.skip_vscode:
            steps.append(
                clean_vscode_servers(
                    Path(args.vscode_servers).expanduser(),
                    keep=args.keep_vscode,
                    apply=args.apply,
                )
            )

        if not args.skip_playwright:
            steps.append(
                clean_playwright_cache(
                    Path(args.playwright_cache).expanduser(),
                    keep=args.keep_playwright,
                    apply=args.apply,
                )
            )

        if not args.skip_snap:
            steps.append(clean_disabled_snaps(apply=args.apply))

        after = disk_snapshot("/")
        all_ok = all(s.ok for s in steps)
        reclaimed_actual = after.free_bytes - before.free_bytes

        report: dict[str, object] = {
            "version": VERSION,
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "mode": "apply" if args.apply else "dry-run",
            "ok": all_ok,
            "disk": {
                "before": asdict(before),
                "after": asdict(after),
                "free_delta_bytes": reclaimed_actual,
            },
            "steps": [asdict(s) for s in steps],
        }

        if args.report:
            write_json_atomic(Path(args.report).expanduser(), report)

        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            mode_label = "apply（已执行清理）" if args.apply else "dry-run（仅预览，未删除）"
            print(f"模式: {mode_label}")
            print(
                f"磁盘 /: {before.used_pct:.1f}% ({before.free_bytes / GIB:.2f} GiB 可用) -> "
                f"{after.used_pct:.1f}% ({after.free_bytes / GIB:.2f} GiB 可用, Δ {reclaimed_actual / GIB:+.2f} GiB)"
            )
            for s in steps:
                status = "SKIP" if s.skipped else ("OK" if s.ok else "FAIL")
                extra = s.reason if s.skipped else f"候选={s.candidates} 删除={s.deleted} 估算={s.reclaimed_bytes_est / MIB:.1f}MiB"
                print(f"  [{status}] {s.name}: {extra}")
                for err in s.errors:
                    print(f"         错误: {err}")
            if args.report:
                print(f"报告: {Path(args.report).expanduser()}")

        return 0 if all_ok else 1
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
        finally:
            lock_fh.close()  # type: ignore[attr-defined]


def run_check(args: argparse.Namespace) -> int:
    should_alert, summary = evaluate_alert(
        disk_path=args.disk_path,
        threshold_pct=args.threshold_pct,
        report_path=Path(args.report).expanduser(),
        max_age_days=args.max_age_days,
        service=args.service or None,
        timer=args.timer or None,
    )
    print(summary)
    return 0 if should_alert else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="本机安全磁盘清理与低噪音健康巡检（默认 dry-run）"
    )
    sub = parser.add_subparsers(dest="command")

    gc_p = sub.add_parser("gc", help="执行或预览每周安全磁盘清理（默认 dry-run）")
    gc_p.add_argument("--apply", action="store_true", help="真正执行清理；默认仅 dry-run")
    gc_p.add_argument("--tmp-dir", action="append", help="指定待清理临时目录（可重复；默认 /tmp 与 ~/tmp）")
    gc_p.add_argument("--tmp-age-days", type=float, default=7.0, help="临时目录保留天数（默认 7）")
    gc_p.add_argument("--docker-until-hours", type=int, default=168, help="Docker 缓存/退出容器保留小时数（默认 168）")
    gc_p.add_argument("--prune-unused-images", action="store_true", help="同时清理无容器引用的旧镜像（默认只清 dangling）")
    gc_p.add_argument("--npm-cache", default=DEFAULT_NPM_CACHE, help="npm _cacache 目录")
    gc_p.add_argument("--npm-min-mb", type=int, default=500, help="npm 缓存达到该 MiB 才清理（默认 500）")
    gc_p.add_argument("--vscode-servers", default=DEFAULT_VSCODE_SERVERS, help="vscode-server 目录")
    gc_p.add_argument("--keep-vscode", type=int, default=2, help="保留最新几个 vscode-server 版本（默认 2）")
    gc_p.add_argument("--playwright-cache", default=DEFAULT_PLAYWRIGHT_CACHE, help="ms-playwright 缓存目录")
    gc_p.add_argument("--keep-playwright", type=int, default=2, help="每类 Playwright 浏览器保留最新几个版本（默认 2）")
    gc_p.add_argument("--skip-docker", action="store_true", help="跳过 Docker 清理")
    gc_p.add_argument("--skip-npm", action="store_true", help="跳过 npm 缓存清理")
    gc_p.add_argument("--skip-vscode", action="store_true", help="跳过 vscode-server 旧版清理")
    gc_p.add_argument("--skip-playwright", action="store_true", help="跳过 Playwright 旧版清理")
    gc_p.add_argument("--skip-snap", action="store_true", help="跳过 disabled snap 清理")
    gc_p.add_argument("--no-lsof", action="store_true", help="仅用 /proc 检查活跃进程（不调用 lsof）")
    gc_p.add_argument("--no-sudo-lsof", action="store_true", help="不带 sudo 调用 lsof")
    gc_p.add_argument("--report", default="", help="输出 JSON 报告路径")
    gc_p.add_argument("--lock", default=DEFAULT_LOCK, help="单实例锁文件路径")
    gc_p.add_argument("--json", action="store_true", help="stdout 输出 JSON")

    chk_p = sub.add_parser("check", help="只读健康检查（异常退 0 触发 Orca 告警，正常退 1 跳过）")
    chk_p.add_argument("--disk-path", default="/", help="检查磁盘路径（默认 /）")
    chk_p.add_argument("--threshold-pct", type=float, default=75.0, help="磁盘使用率告警阈值百分比（默认 75）")
    chk_p.add_argument("--report", default=DEFAULT_REPORT, help="最新清理 JSON 报告路径")
    chk_p.add_argument("--max-age-days", type=float, default=9.0, help="报告允许最大间隔天数（默认 9）")
    chk_p.add_argument("--service", default="disk-gc.service", help="检查的 systemd service 名（空串跳过）")
    chk_p.add_argument("--timer", default="disk-gc.timer", help="检查的 systemd timer 名（空串跳过）")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if not raw_argv or raw_argv[0] not in ("gc", "check", "-h", "--help"):
        raw_argv = ["gc", *raw_argv]
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    try:
        if args.command == "check":
            return run_check(args)
        return run_gc(args)
    except GuardError as exc:
        print(f"安全护栏拒绝：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
