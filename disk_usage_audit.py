#!/usr/bin/env python3
"""扫描本机可清理空间，并在用户明确选择后执行受控清理。

扫描阶段只读；清理阶段只接受扫描报告中的稳定 ID。默认把目标移入废纸篓，
永久删除还需要额外的显式开关。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


REPORT_VERSION = 1
RISK_ORDER = {"safe": 0, "low": 1, "medium": 2, "high": 3}
RISK_LABELS = {
    "safe": "无内容风险",
    "low": "低风险",
    "medium": "中风险",
    "high": "高风险",
}
CATEGORY_LABELS = {
    "cache": "缓存",
    "code-build-cache": "代码构建缓存",
    "source-code": "开源代码仓库",
    "unused-app": "长期未用软件",
    "uninstall-leftover": "卸载遗留",
    "trash": "废纸篓",
    "large-old-file": "大体积旧文件",
}

BUILD_ARTIFACT_NAMES = {
    ".dart_tool",
    ".gradle",
    ".next",
    ".nuxt",
    ".pytest_cache",
    ".tox",
    ".turbo",
    ".venv",
    "__pycache__",
    "bower_components",
    "build",
    "coverage",
    "DerivedData",
    "dist",
    "node_modules",
    "out",
    "Pods",
    "target",
    "venv",
}

KNOWN_SAFE_CACHE_PARTS = {
    "_cacache",
    "cargo",
    "electron",
    "go-build",
    "gradle",
    "homebrew",
    "ms-playwright",
    "pip",
    "playwright",
    "pnpm-store",
    "uv",
}

KNOWN_SAFE_CACHE_NAMES = {
    "cargo",
    "electron",
    "go-build",
    "gradle",
    "homebrew",
    "ms-playwright",
    "pip",
    "playwright",
    "pnpm",
    "uv",
    "yarn",
}

PROTECTED_CACHE_PARTS = {
    "browser_profile",
    "cloudkit",
    "cookies",
    "keychains",
    "local storage",
    "saved application state",
}

DEFAULT_REPO_ROOTS = (
    "workspace",
    "Projects",
    "Developer",
    "code",
    "src",
    "repos",
    "github",
    "git",
)

REPO_DISCOVERY_SKIP = {
    ".Trash",
    ".cache",
    ".git",
    ".local",
    ".npm",
    ".pnpm-store",
    ".venv",
    "Applications",
    "Library",
    "Movies",
    "Music",
    "Pictures",
    "node_modules",
    "output",
}

PROTECTED_PATH_PARTS = {
    ".ssh",
    ".gnupg",
    "Keychains",
    "Mobile Documents",
}

NON_APP_LEFTOVER_NAMES = {
    "cache",
    "caches",
    "crashreporter",
    "diagnostics",
    "logs",
}


@dataclass
class UsageStats:
    allocated_bytes: int = 0
    logical_bytes: int = 0
    file_count: int = 0
    latest_mtime: float = 0.0
    errors: int = 0

    def add(self, other: "UsageStats") -> None:
        self.allocated_bytes += other.allocated_bytes
        self.logical_bytes += other.logical_bytes
        self.file_count += other.file_count
        self.latest_mtime = max(self.latest_mtime, other.latest_mtime)
        self.errors += other.errors


@dataclass
class Item:
    id: str
    category: str
    path: str
    size_bytes: int
    logical_bytes: int
    risk: str
    reason: str
    suggestion: str
    modified_at: str | None
    age_days: int | None
    kind: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["risk_label"] = RISK_LABELS[self.risk]
        data["category_label"] = CATEGORY_LABELS[self.category]
        return data


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_from_timestamp(timestamp: float | None) -> str | None:
    if not timestamp:
        return None
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def file_age_days(timestamp: float, now: datetime) -> int | None:
    if timestamp <= 0:
        return None
    return max(0, int((now.timestamp() - timestamp) // 86400))


def format_bytes(value: int) -> str:
    size = float(max(0, value))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def allocated_size(st: os.stat_result) -> int:
    blocks = getattr(st, "st_blocks", 0)
    return max(0, int(blocks) * 512) if blocks else max(0, int(st.st_size))


def usage_stats(path: Path) -> UsageStats:
    """统计一个路径，绝不跟随符号链接。"""
    result = UsageStats()
    try:
        st = path.lstat()
    except OSError:
        result.errors += 1
        return result

    if stat.S_ISLNK(st.st_mode) or stat.S_ISREG(st.st_mode):
        result.allocated_bytes = allocated_size(st)
        result.logical_bytes = max(0, int(st.st_size))
        result.file_count = 1
        result.latest_mtime = st.st_mtime
        return result

    if not stat.S_ISDIR(st.st_mode):
        return result

    result.latest_mtime = st.st_mtime
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
        for name in files:
            child = Path(root) / name
            try:
                child_st = child.lstat()
            except OSError:
                result.errors += 1
                continue
            result.allocated_bytes += allocated_size(child_st)
            result.logical_bytes += max(0, int(child_st.st_size))
            result.file_count += 1
            result.latest_mtime = max(result.latest_mtime, child_st.st_mtime)
    return result


def item_id(category: str, path: Path) -> str:
    raw = f"{category}\0{path}".encode("utf-8", errors="surrogateescape")
    return hashlib.sha256(raw).hexdigest()[:12]


def make_item(
    *,
    category: str,
    path: Path,
    stats: UsageStats,
    risk: str,
    reason: str,
    suggestion: str,
    now: datetime,
    evidence: dict[str, Any] | None = None,
) -> Item:
    age = file_age_days(stats.latest_mtime, now)
    return Item(
        id=item_id(category, path),
        category=category,
        path=str(path),
        size_bytes=stats.allocated_bytes,
        logical_bytes=stats.logical_bytes,
        risk=risk,
        reason=reason,
        suggestion=suggestion,
        modified_at=iso_from_timestamp(stats.latest_mtime),
        age_days=age,
        kind="symlink" if path.is_symlink() else ("file" if path.is_file() else "directory"),
        evidence=evidence or {},
    )


def add_item(items: dict[str, Item], item: Item) -> None:
    existing = items.get(item.id)
    if existing is None or RISK_ORDER[item.risk] < RISK_ORDER[existing.risk]:
        items[item.id] = item


def child_paths(parent: Path) -> list[Path]:
    try:
        with os.scandir(parent) as entries:
            return sorted(
                (Path(entry.path) for entry in entries if not entry.is_symlink()),
                key=lambda path: path.name.lower(),
            )
    except OSError:
        return []


def contains_protected_cache_name(path: Path) -> bool:
    lowered = str(path).lower()
    return any(part in lowered for part in PROTECTED_CACHE_PARTS)


def is_known_safe_cache(path: Path) -> bool:
    lowered_parts = {part.lower() for part in path.parts}
    return (
        path.name.lower() in KNOWN_SAFE_CACHE_NAMES
        or bool(lowered_parts & KNOWN_SAFE_CACHE_PARTS)
    )


def collect_caches(
    home: Path,
    now: datetime,
    min_size: int,
    stale_days: int,
) -> list[Item]:
    items: dict[str, Item] = {}
    cache_roots = (home / "Library" / "Caches", home / ".cache")

    for root in cache_roots:
        for child in child_paths(root):
            if contains_protected_cache_name(child):
                continue
            stats = usage_stats(child)
            if stats.allocated_bytes < min_size:
                continue
            age = file_age_days(stats.latest_mtime, now) or 0
            safe = is_known_safe_cache(child)
            stale = age >= stale_days
            if safe:
                risk = "safe"
                reason = "包管理器或构建工具缓存；可重新下载或重建"
                suggestion = "推荐删除，需要时工具会自动重建"
            elif stale:
                risk = "low"
                reason = f"应用缓存超过 {stale_days} 天未更新；数据可由应用重建"
                suggestion = "关闭对应应用后删除"
            else:
                risk = "medium"
                reason = "仍可能活跃的应用缓存；删除后可能触发重新下载或重新登录"
                suggestion = "确认对应应用已关闭，并接受下次启动变慢"
            add_item(
                items,
                make_item(
                    category="cache",
                    path=child,
                    stats=stats,
                    risk=risk,
                    reason=reason,
                    suggestion=suggestion,
                    now=now,
                    evidence={"cache_root": str(root), "stale_days": stale_days},
                ),
            )

    explicit_caches = (
        home / ".npm" / "_cacache",
        home / ".gradle" / "caches",
        home / ".cargo" / "registry" / "cache",
        home / ".pnpm-store",
        home / "Library" / "Caches" / "Homebrew" / "downloads",
        home / "Library" / "Developer" / "Xcode" / "DerivedData",
    )
    for path in explicit_caches:
        if not path.exists() or path.is_symlink() or contains_protected_cache_name(path):
            continue
        stats = usage_stats(path)
        if stats.allocated_bytes < min_size:
            continue
        add_item(
            items,
            make_item(
                category="cache",
                path=path,
                stats=stats,
                risk="safe",
                reason="已知可重建的开发工具缓存",
                suggestion="推荐删除，需要时工具会自动重建",
                now=now,
                evidence={"known_cache": True},
            ),
        )

    generic_app_cache = home / "Library" / "Application Support" / "Caches"
    if generic_app_cache.exists() and not generic_app_cache.is_symlink():
        stats = usage_stats(generic_app_cache)
        if stats.allocated_bytes >= min_size:
            age = file_age_days(stats.latest_mtime, now) or 0
            add_item(
                items,
                make_item(
                    category="cache",
                    path=generic_app_cache,
                    stats=stats,
                    risk="low" if age >= stale_days else "medium",
                    reason=f"应用共享缓存，约 {age} 天未更新",
                    suggestion="关闭相关应用后确认删除，应用会按需重建",
                    now=now,
                    evidence={"cache_root": str(generic_app_cache.parent)},
                ),
            )
    return prune_nested_cache_items(list(items.values()))


def prune_nested_cache_items(items: list[Item]) -> list[Item]:
    """父缓存已整目录列出时，去掉会被重复计算的子目录。"""
    kept: list[Item] = []
    for item in sorted(items, key=lambda candidate: (len(Path(candidate.path).parts), candidate.path)):
        path = Path(item.path)
        if any(is_relative_to(path, Path(parent.path)) for parent in kept):
            continue
        kept.append(item)
    return kept


def normalize_name(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value.lower())


def installed_apps(home: Path) -> tuple[set[str], set[str]]:
    names: set[str] = set()
    paths: set[str] = set()
    app_roots = (Path("/Applications"), Path("/System/Applications"), home / "Applications")
    for root in app_roots:
        for app in child_paths(root):
            if app.suffix.lower() != ".app":
                continue
            name = normalize_name(app.stem)
            if name:
                names.add(name)
                paths.add(str(app))
    return names, paths


def running_process_text() -> str:
    try:
        proc = subprocess.run(
            ["ps", "-axo", "command="],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout


def mac_last_used(path: Path) -> datetime | None:
    try:
        proc = subprocess.run(
            ["mdls", "-raw", "-name", "kMDItemLastUsedDate", str(path)],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    raw = proc.stdout.strip()
    match = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \+0000", raw)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None


def collect_unused_apps(
    home: Path,
    now: datetime,
    min_size: int,
    unused_days: int,
) -> list[Item]:
    items: list[Item] = []
    processes = running_process_text()
    for root in (Path("/Applications"), home / "Applications"):
        for app in child_paths(root):
            if app.suffix.lower() != ".app":
                continue
            if str(app) in processes:
                continue
            stats = usage_stats(app)
            if stats.allocated_bytes < min_size:
                continue
            last_used = mac_last_used(app)
            activity_timestamp = last_used.timestamp() if last_used else stats.latest_mtime
            age = file_age_days(activity_timestamp, now)
            if age is None or age < unused_days:
                continue
            evidence: dict[str, Any] = {
                "last_used": last_used.isoformat() if last_used else None,
                "activity_source": "Spotlight LastUsedDate" if last_used else "bundle mtime",
            }
            items.append(
                make_item(
                    category="unused-app",
                    path=app,
                    stats=stats,
                    risk="medium",
                    reason=f"约 {age} 天未使用；删除会移除应用及其自动更新配置",
                    suggestion="确认不再需要后移到废纸篓；可从安装包或官网重装",
                    now=now,
                    evidence=evidence,
                )
            )
    return items


def app_name_matches(data_name: str, app_names: set[str]) -> bool:
    normalized = normalize_name(data_name)
    if not normalized:
        return False
    for app_name in app_names:
        if len(app_name) >= 4 and (app_name in normalized or normalized in app_name):
            return True
    return False


def collect_leftovers(
    home: Path,
    app_names: set[str],
    now: datetime,
    min_size: int,
    stale_days: int,
) -> list[Item]:
    items: list[Item] = []
    roots = (
        home / "Library" / "Application Support",
        home / "Library" / "Containers",
    )
    for root in roots:
        for child in child_paths(root):
            if (
                child.name.startswith(".")
                or child.name.lower() in NON_APP_LEFTOVER_NAMES
                or app_name_matches(child.name, app_names)
            ):
                continue
            stats = usage_stats(child)
            if stats.allocated_bytes < min_size:
                continue
            age = file_age_days(stats.latest_mtime, now)
            if age is None or age < stale_days:
                continue
            items.append(
                make_item(
                    category="uninstall-leftover",
                    path=child,
                    stats=stats,
                    risk="high",
                    reason=(
                        f"未找到同名已安装 App，且约 {age} 天未更新；"
                        "数据也可能属于 CLI、插件或后台服务"
                    ),
                    suggestion="先核对目录内容和 Bundle ID，再决定移入废纸篓",
                    now=now,
                    evidence={"parent": str(root), "matched_installed_app": False},
                )
            )
    return items


def collect_trash(home: Path, now: datetime, min_size: int) -> list[Item]:
    items: list[Item] = []
    for child in child_paths(home / ".Trash"):
        stats = usage_stats(child)
        if stats.allocated_bytes < min_size:
            continue
        items.append(
            make_item(
                category="trash",
                path=child,
                stats=stats,
                risk="low",
                reason="已在废纸篓中，但仍可恢复",
                suggestion="确认无需恢复后清空；执行删除即永久释放空间",
                now=now,
            )
        )
    return items


def discover_git_repos(roots: Iterable[Path], max_depth: int) -> list[Path]:
    repos: set[Path] = set()
    for root in roots:
        root = root.expanduser().resolve()
        if not root.exists() or root.is_symlink():
            continue
        if (root / ".git").exists():
            repos.add(root)
            continue
        for current, dirs, files in os.walk(root, followlinks=False):
            current_path = Path(current)
            try:
                depth = len(current_path.relative_to(root).parts)
            except ValueError:
                dirs[:] = []
                continue
            if ".git" in dirs or ".git" in files:
                repos.add(current_path.resolve())
                dirs[:] = []
                continue
            dirs[:] = [
                name
                for name in dirs
                if not name.startswith(".")
                and name not in REPO_DISCOVERY_SKIP
                and not (current_path / name).is_symlink()
            ]
            if depth >= max_depth:
                dirs[:] = []
                continue
    return sorted(repos)


def git(repo: Path, *args: str, timeout: int = 20) -> str | None:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def repo_git_state(repo: Path) -> dict[str, Any]:
    status = git(repo, "status", "--porcelain=v1", "--untracked-files=normal")
    branch = git(repo, "branch", "--show-current")
    remotes = git(repo, "remote")
    upstream = git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    last_commit_raw = git(repo, "log", "-1", "--format=%ct")
    stash = git(repo, "stash", "list")
    ahead = 0
    behind = 0
    if upstream:
        counts = git(repo, "rev-list", "--left-right", "--count", "@{u}...HEAD")
        if counts:
            parts = counts.split()
            if len(parts) == 2:
                behind, ahead = int(parts[0]), int(parts[1])

    dirty = status is None or bool(status)
    has_remote = bool(remotes)
    stashes = len(stash.splitlines()) if stash else 0
    last_commit = int(last_commit_raw) if last_commit_raw and last_commit_raw.isdigit() else 0
    reasons: list[str] = []
    if status is None:
        reasons.append("无法读取 git status")
    elif status:
        reasons.append(f"存在 {len(status.splitlines())} 个未提交/未跟踪改动")
    if not has_remote:
        reasons.append("没有远端仓库")
    if not upstream:
        reasons.append("当前分支没有 upstream")
    if ahead:
        reasons.append(f"有 {ahead} 个提交未推送")
    if stashes:
        reasons.append(f"有 {stashes} 个 stash")

    if dirty or not has_remote or not upstream or ahead or stashes:
        risk = "high"
    else:
        risk = "medium"
        reasons.append("工作区干净且可同步远端，但仍可能含本地分支或历史")
    return {
        "branch": branch or None,
        "remotes": remotes.splitlines() if remotes else [],
        "upstream": upstream or None,
        "dirty": dirty,
        "ahead": ahead,
        "behind": behind,
        "stashes": stashes,
        "last_commit": last_commit,
        "risk": risk,
        "risk_reasons": reasons,
    }


def repo_inventory(repo: Path) -> tuple[UsageStats, float, dict[Path, UsageStats]]:
    total = UsageStats()
    source_latest = 0.0
    artifacts: dict[Path, UsageStats] = {}
    git_path = repo / ".git"
    if git_path.exists() or git_path.is_symlink():
        total.add(usage_stats(git_path))

    for current, dirs, files in os.walk(repo, followlinks=False):
        current_path = Path(current)
        filtered_dirs: list[str] = []
        for name in dirs:
            child = current_path / name
            if child.is_symlink() or name == ".git":
                continue
            if name in BUILD_ARTIFACT_NAMES:
                artifact_stats = usage_stats(child)
                if artifact_stats.file_count:
                    artifacts[child] = artifact_stats
                    total.add(artifact_stats)
                continue
            filtered_dirs.append(name)
        dirs[:] = filtered_dirs

        for name in files:
            child = current_path / name
            try:
                child_st = child.lstat()
            except OSError:
                total.errors += 1
                continue
            total.allocated_bytes += allocated_size(child_st)
            total.logical_bytes += max(0, int(child_st.st_size))
            total.file_count += 1
            source_latest = max(source_latest, child_st.st_mtime)
    total.latest_mtime = max(total.latest_mtime, source_latest)
    return total, source_latest, artifacts


def collect_repos(
    repo_roots: Iterable[Path],
    now: datetime,
    min_repo_size: int,
    min_artifact_size: int,
    stale_days: int,
    max_depth: int,
) -> tuple[list[Item], list[Path]]:
    repos = discover_git_repos(repo_roots, max_depth=max_depth)
    items: list[Item] = []
    scanned: list[Path] = []
    total_repos = len(repos)
    for index, repo in enumerate(repos, 1):
        if sys.stderr.isatty():
            print(
                f"  [{index}/{total_repos}] {repo}",
                file=sys.stderr,
                flush=True,
            )
        stats, source_latest, artifacts = repo_inventory(repo)
        if stats.allocated_bytes < min_repo_size and not any(
            artifact.allocated_bytes >= min_artifact_size for artifact in artifacts.values()
        ):
            continue
        scanned.append(repo)
        state = repo_git_state(repo)
        activity = max(source_latest, float(state["last_commit"]))
        age = file_age_days(activity, now)
        if stats.allocated_bytes >= min_repo_size:
            evidence = {
                **state,
                "file_count": stats.file_count,
                "source_latest_mtime": iso_from_timestamp(source_latest),
            }
            stale_text = (
                f"，约 {age} 天无代码更新"
                if age is not None and age >= stale_days
                else ""
            )
            items.append(
                make_item(
                    category="source-code",
                    path=repo,
                    stats=stats,
                    risk=state["risk"],
                    reason="；".join(state["risk_reasons"]) + stale_text,
                    suggestion=(
                        "高风险仓库先备份 git bundle 或处理本地改动；"
                        "干净且有远端的旧仓库可确认后删除，需要时重新 clone"
                    ),
                    now=now,
                    evidence=evidence,
                )
            )

        for artifact, artifact_stats in sorted(
            artifacts.items(), key=lambda pair: pair[1].allocated_bytes, reverse=True
        ):
            if artifact_stats.allocated_bytes < min_artifact_size:
                continue
            artifact_name = artifact.name
            safe = artifact_name in {
                ".gradle",
                ".pytest_cache",
                ".tox",
                ".venv",
                "__pycache__",
                "DerivedData",
            }
            risk = "safe" if safe else "low"
            items.append(
                make_item(
                    category="code-build-cache",
                    path=artifact,
                    stats=artifact_stats,
                    risk=risk,
                    reason=f"仓库 {repo} 的可重建构建/依赖目录",
                    suggestion=(
                        "推荐删除；下次构建会重新生成"
                        if safe
                        else "确认当前无需离线构建后删除；下次安装依赖会重新下载"
                    ),
                    now=now,
                    evidence={"repository": str(repo), "artifact_name": artifact_name},
                )
            )
    return items, scanned


def collect_large_old_files(
    home: Path,
    now: datetime,
    min_size: int,
    stale_days: int,
) -> list[Item]:
    items: list[Item] = []
    for root in (home / "Downloads", home / "Desktop"):
        for base, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [
                name
                for name in dirs
                if not name.startswith(".")
                and not (Path(base) / name).is_symlink()
                and name not in BUILD_ARTIFACT_NAMES
            ]
            for name in files:
                path = Path(base) / name
                try:
                    st = path.lstat()
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    continue
                size = allocated_size(st)
                if size < min_size:
                    continue
                age = file_age_days(st.st_mtime, now)
                if age is None or age < stale_days:
                    continue
                stats = UsageStats(
                    allocated_bytes=size,
                    logical_bytes=max(0, int(st.st_size)),
                    file_count=1,
                    latest_mtime=st.st_mtime,
                )
                items.append(
                    make_item(
                        category="large-old-file",
                        path=path,
                        stats=stats,
                        risk="high",
                        reason=f"下载/桌面中的大文件，约 {age} 天未修改",
                        suggestion="人工打开确认内容后再决定是否删除",
                        now=now,
                    )
                )
    return items


def local_snapshots() -> list[str]:
    try:
        proc = subprocess.run(
            ["tmutil", "listlocalsnapshots", "/"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [
        line.strip()
        for line in proc.stdout.splitlines()
        if "com.apple.TimeMachine" in line
    ]


def summarize(items: list[Item], scanned_repos: list[Path]) -> dict[str, Any]:
    by_category: dict[str, dict[str, Any]] = {}
    by_risk: dict[str, dict[str, Any]] = {}
    for item in items:
        category_bucket = by_category.setdefault(
            item.category, {"count": 0, "bytes": 0}
        )
        category_bucket["count"] += 1
        category_bucket["bytes"] += item.size_bytes
        risk_bucket = by_risk.setdefault(item.risk, {"count": 0, "bytes": 0})
        risk_bucket["count"] += 1
        risk_bucket["bytes"] += item.size_bytes
    return {
        "item_count": len(items),
        "safe_reclaimable_bytes": sum(
            item.size_bytes for item in items if item.risk == "safe"
        ),
        "low_risk_reclaimable_bytes": sum(
            item.size_bytes for item in items if item.risk == "low"
        ),
        "by_category": by_category,
        "by_risk": by_risk,
        "scanned_repository_count": len(scanned_repos),
    }


def build_scan_report(args: argparse.Namespace) -> dict[str, Any]:
    home = Path.home()
    now = now_utc()
    items: dict[str, Item] = {}
    warnings: list[str] = []

    print("扫描缓存目录…", file=sys.stderr)
    for item in collect_caches(
        home,
        now,
        min_size=args.min_cache_size * 1024 * 1024,
        stale_days=args.stale_days,
    ):
        add_item(items, item)

    print("扫描应用与卸载遗留…", file=sys.stderr)
    app_names, _ = installed_apps(home)
    for item in collect_unused_apps(
        home,
        now,
        min_size=args.min_app_size * 1024 * 1024,
        unused_days=args.unused_app_days,
    ):
        add_item(items, item)
    for item in collect_leftovers(
        home,
        app_names,
        now,
        min_size=args.min_leftover_size * 1024 * 1024,
        stale_days=args.unused_app_days,
    ):
        add_item(items, item)

    print("扫描废纸篓…", file=sys.stderr)
    for item in collect_trash(
        home, now, min_size=args.min_cache_size * 1024 * 1024
    ):
        add_item(items, item)

    repo_roots = [Path(path).expanduser() for path in args.repo_root]
    print(f"扫描代码仓库（{len(repo_roots)} 个根目录）…", file=sys.stderr)
    repo_items, scanned_repos = collect_repos(
        repo_roots,
        now,
        min_repo_size=args.min_repo_size * 1024 * 1024,
        min_artifact_size=args.min_artifact_size * 1024 * 1024,
        stale_days=args.stale_days,
        max_depth=args.repo_depth,
    )
    for item in repo_items:
        add_item(items, item)

    if args.include_old_files:
        print("扫描下载与桌面中的大体积旧文件…", file=sys.stderr)
        for item in collect_large_old_files(
            home,
            now,
            min_size=args.min_old_file_size * 1024 * 1024,
            stale_days=args.unused_app_days,
        ):
            add_item(items, item)

    sorted_items = sorted(
        items.values(),
        key=lambda item: (RISK_ORDER[item.risk], -item.size_bytes, item.path),
    )
    volume = shutil.disk_usage(home)
    snapshots = local_snapshots()
    if snapshots:
        warnings.append(
            f"检测到 {len(snapshots)} 个本地 Time Machine 快照；"
            "可用 tmutil 删除旧快照释放空间。"
        )
    warnings.append(
        "布局容量与应用“推荐删除”的空间可能因 APFS 共享块、硬链接或重叠目录而"
        "不完全等于最终释放量。"
    )

    return {
        "version": REPORT_VERSION,
        "generated_at": now.isoformat(timespec="seconds"),
        "hostname": socket.gethostname(),
        "home": str(home),
        "volume": {
            "total_bytes": volume.total,
            "used_bytes": volume.used,
            "free_bytes": volume.free,
        },
        "summary": summarize(sorted_items, scanned_repos),
        "items": [item.to_dict() for item in sorted_items],
        "scanned_repositories": [str(path) for path in scanned_repos],
        "local_snapshots": snapshots,
        "warnings": warnings,
    }


def markdown_escape(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_markdown(report: dict[str, Any], limit_per_section: int = 30) -> str:
    volume = report["volume"]
    summary = report["summary"]
    lines = [
        "# 磁盘清理分析",
        "",
        f"- 生成时间：`{report['generated_at']}`",
        f"- 主机：`{report['hostname']}`",
        f"- 磁盘：已用 {format_bytes(volume['used_bytes'])} / "
        f"{format_bytes(volume['total_bytes'])}，可用 {format_bytes(volume['free_bytes'])}",
        f"- 无内容风险候选项：{format_bytes(summary['safe_reclaimable_bytes'])}",
        f"- 低风险候选项：{format_bytes(summary['low_risk_reclaimable_bytes'])}",
        f"- 扫描代码仓库：{summary['scanned_repository_count']} 个",
        "- 注意：不同条目可能重叠，候选项之和不等同于最终一定可释放的净空间。",
        "",
    ]
    if report.get("warnings"):
        lines.append("## 提示")
        lines.append("")
        lines.extend(f"- {warning}" for warning in report["warnings"])
        lines.append("")

    section_titles = {
        "safe": "P0：无内容风险，推荐删除",
        "low": "P1：低风险，确认后清理",
        "medium": "P2：中风险，逐项确认",
        "high": "P3：高风险，先备份或人工核对",
    }
    for risk in ("safe", "low", "medium", "high"):
        selected = [item for item in report["items"] if item["risk"] == risk]
        lines.extend([f"## {section_titles[risk]}", ""])
        if not selected:
            lines.extend(["未发现符合条件的条目。", ""])
            continue
        lines.append("| ID | 可释放 | 类别 | 路径 | 判断依据 |")
        lines.append("|---|---:|---|---|---|")
        for item in selected[:limit_per_section]:
            lines.append(
                f"| `{item['id']}` | {format_bytes(item['size_bytes'])} | "
                f"{markdown_escape(item['category_label'])} | "
                f"`{markdown_escape(item['path'])}` | "
                f"{markdown_escape(item['reason'])} |"
            )
        hidden = len(selected) - limit_per_section
        if hidden > 0:
            lines.append(f"| … | … | … | 另有 {hidden} 项，见 JSON | … |")
        lines.append("")

    code = [item for item in report["items"] if item["category"] == "source-code"]
    lines.extend(["## 代码仓库明细", ""])
    if code:
        lines.append("| ID | 大小 | 风险 | 仓库 | 分支 / 远端 | 未提交 / 未推送 |")
        lines.append("|---|---:|---|---|---|---|")
        for item in code[:limit_per_section]:
            evidence = item["evidence"]
            remote = evidence.get("remotes") or ["无远端"]
            lines.append(
                f"| `{item['id']}` | {format_bytes(item['size_bytes'])} | "
                f"{RISK_LABELS[item['risk']]} | `{markdown_escape(item['path'])}` | "
                f"{markdown_escape(evidence.get('branch') or 'detached')} / "
                f"{markdown_escape(remote[0])} | "
                f"{'脏' if evidence.get('dirty') else '干净'} / "
                f"{evidence.get('ahead', 0)} |"
            )
    else:
        lines.append("未发现达到阈值的 Git 仓库。")
    lines.append("")

    lines.extend(
        [
            "## 清理方式",
            "",
            "先只选择已经确认的 ID。默认动作是移入 `~/.Trash/disk-cleanup-*`：",
            "",
            "```bash",
            "python disk_usage_audit.py cleanup "
            "--report .scratch/disk-audit/latest.json --select <ID> [--select <ID>…] "
            "--execute",
            "```",
            "",
            "需要立即释放空间而不是先移入废纸篓时，再增加 "
            "`--action delete --allow-permanent-delete`。",
            "",
        ]
    )
    return "\n".join(lines)


def print_scan_summary(report: dict[str, Any], limit: int = 20) -> None:
    volume = report["volume"]
    print(
        f"磁盘：已用 {format_bytes(volume['used_bytes'])} / "
        f"{format_bytes(volume['total_bytes'])}，"
        f"可用 {format_bytes(volume['free_bytes'])}"
    )
    print(
        f"发现 {report['summary']['item_count']} 项；"
        f"无内容风险 {format_bytes(report['summary']['safe_reclaimable_bytes'])}，"
        f"低风险 {format_bytes(report['summary']['low_risk_reclaimable_bytes'])}"
    )
    if report["local_snapshots"]:
        print(f"本地 Time Machine 快照：{len(report['local_snapshots'])} 个")
    print("")
    for item in report["items"][:limit]:
        print(
            f"[{RISK_LABELS[item['risk']]}] {format_bytes(item['size_bytes']):>9} "
            f"{item['id']} {item['category_label']}  {item['path']}"
        )
        print(f"  {item['reason']}")
    if len(report["items"]) > limit:
        print(f"\n另有 {len(report['items']) - limit} 项，详见 Markdown / JSON 报告。")


def write_report_files(
    report: dict[str, Any],
    json_output: Path,
    markdown_output: Path,
) -> None:
    json_output.parent.mkdir(parents=True, exist_ok=True)
    markdown_output.parent.mkdir(parents=True, exist_ok=True)
    json_output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    markdown_output.write_text(render_markdown(report), encoding="utf-8")


def default_repo_roots() -> list[str]:
    home = Path.home()
    roots = [str(home / name) for name in DEFAULT_REPO_ROOTS if (home / name).exists()]
    cwd = Path.cwd().resolve()
    if cwd not in {Path(root).resolve() for root in roots}:
        roots.append(str(cwd))
    return roots or [str(cwd)]


def resolved_target(raw: str) -> Path:
    path = Path(raw).expanduser()
    # 只规范化路径文本，不解析最后一级符号链接；清理目标是链接本身时不能误删其指向。
    absolute = Path(os.path.abspath(path))
    return absolute.parent.resolve(strict=False) / absolute.name


def is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def protected_target_reason(
    target: Path,
    allowed_roots: list[Path],
) -> str | None:
    home = Path.home().resolve()
    cwd = Path.cwd().resolve()
    if target == home or is_relative_to(home, target):
        return "拒绝删除用户主目录或其祖先目录"
    if target == cwd or is_relative_to(cwd, target):
        return "拒绝删除当前工作仓库或其祖先目录"
    if not any(target == root or is_relative_to(target, root) for root in allowed_roots):
        return "目标不在允许清理的根目录内"
    protected_parts = {part.lower() for part in PROTECTED_PATH_PARTS}
    if any(part.lower() in protected_parts for part in target.parts):
        return "目标是敏感或系统保护目录"
    if len(target.parts) <= 2:
        return "目标层级过浅，拒绝删除"
    return None


def move_to_trash(path: Path, item_id_value: str, batch_dir: Path) -> Path:
    batch_dir.mkdir(parents=True, exist_ok=True)
    destination = batch_dir / path.name
    if destination.exists() or destination.is_symlink():
        destination = batch_dir / f"{path.name}-{item_id_value}"
    shutil.move(str(path), str(destination))
    return destination


def remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def run_cleanup(args: argparse.Namespace) -> int:
    report_path = Path(args.report).expanduser()
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"无法读取扫描报告：{exc}", file=sys.stderr)
        return 2
    if report.get("version") != REPORT_VERSION:
        print("扫描报告版本不兼容，请重新扫描。", file=sys.stderr)
        return 2

    selected_ids = list(dict.fromkeys(args.select))
    by_id = {item["id"]: item for item in report.get("items", [])}
    missing = [selected for selected in selected_ids if selected not in by_id]
    if missing:
        print(f"报告中找不到这些 ID：{', '.join(missing)}", file=sys.stderr)
        return 2
    selected = [by_id[selected] for selected in selected_ids]
    if not selected:
        print("没有选择任何条目；请用 --select <ID> 指定。", file=sys.stderr)
        return 2

    if args.action == "delete" and not args.allow_permanent_delete:
        print("永久删除必须同时传 --allow-permanent-delete。", file=sys.stderr)
        return 2

    allowed_roots = [
        Path(root).expanduser().resolve()
        for root in (args.allowed_root or [str(Path.home()), "/Applications"])
    ]
    batch_dir = Path.home() / ".Trash" / f"disk-cleanup-{now_utc():%Y%m%d-%H%M%S}"
    outcomes: list[dict[str, Any]] = []
    failed = False

    for item in selected:
        target = resolved_target(item["path"])
        reason = protected_target_reason(target, allowed_roots)
        if reason:
            outcomes.append({**item, "outcome": "refused", "detail": reason})
            failed = True
            continue
        if item["category"] == "source-code" and not args.allow_code_repo:
            outcomes.append(
                {
                    **item,
                    "outcome": "refused",
                    "detail": "清理代码仓库必须显式传 --allow-code-repo",
                }
            )
            failed = True
            continue
        if item["risk"] == "high" and not args.allow_high_risk:
            outcomes.append(
                {
                    **item,
                    "outcome": "refused",
                    "detail": "清理高风险条目必须显式传 --allow-high-risk",
                }
            )
            failed = True
            continue
        if not target.exists() and not target.is_symlink():
            outcomes.append({**item, "outcome": "missing", "detail": "路径已不存在"})
            continue

        if not args.execute:
            outcomes.append(
                {
                    **item,
                    "outcome": "dry-run",
                    "detail": f"将执行 {args.action}",
                }
            )
            continue

        try:
            if args.action == "trash":
                destination = move_to_trash(target, item["id"], batch_dir)
                detail = f"已移到 {destination}"
            else:
                remove_path(target)
                detail = "已永久删除"
            outcomes.append({**item, "outcome": "done", "detail": detail})
        except OSError as exc:
            outcomes.append({**item, "outcome": "error", "detail": str(exc)})
            failed = True

    cleanup_log = {
        "generated_at": now_utc().isoformat(timespec="seconds"),
        "report": str(report_path.resolve()),
        "execute": args.execute,
        "action": args.action,
        "outcomes": outcomes,
    }
    log_path = Path(".scratch") / "disk-audit" / f"cleanup-{now_utc():%Y%m%d-%H%M%S}.json"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        json.dumps(cleanup_log, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    for outcome in outcomes:
        size = format_bytes(outcome["size_bytes"])
        print(
            f"{outcome['outcome']:>8} {size:>9} {outcome['id']} "
            f"{outcome['path']} — {outcome['detail']}"
        )
    print(f"清理日志：{log_path}")
    if not args.execute:
        print("当前为 dry-run；确认清单无误后加 --execute。")
    elif args.action == "trash":
        print(
            f"目标已移到 {batch_dir}；清空废纸篓后才会真正释放空间。"
        )
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="分析 macOS 磁盘可清理空间；扫描只读，清理仅接受报告中的稳定 ID。"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    scan = subparsers.add_parser("scan", help="只读扫描并生成 Markdown/JSON 报告")
    scan.add_argument(
        "--repo-root",
        action="append",
        help=(
            "代码仓库搜索根目录，可重复。默认搜索 ~/workspace、~/Projects、"
            "~/Developer 等常见目录和当前目录"
        ),
    )
    scan.add_argument("--repo-depth", type=int, default=6, help="Git 仓库最大搜索深度")
    scan.add_argument("--stale-days", type=int, default=90, help="缓存/代码“陈旧”阈值")
    scan.add_argument(
        "--unused-app-days", type=int, default=180, help="软件未使用阈值"
    )
    scan.add_argument("--min-cache-size", type=int, default=50, help="缓存条目最小 MB")
    scan.add_argument("--min-app-size", type=int, default=200, help="应用条目最小 MB")
    scan.add_argument(
        "--min-leftover-size", type=int, default=50, help="卸载遗留条目最小 MB"
    )
    scan.add_argument("--min-repo-size", type=int, default=50, help="代码仓库最小 MB")
    scan.add_argument(
        "--min-artifact-size", type=int, default=50, help="仓库内构建缓存最小 MB"
    )
    scan.add_argument(
        "--min-old-file-size", type=int, default=1024, help="旧大文件最小 MB"
    )
    scan.add_argument(
        "--include-old-files",
        action="store_true",
        help="额外列出下载/桌面中长时间未修改的大文件（默认关闭）",
    )
    scan.add_argument(
        "--json-output",
        default=".scratch/disk-audit/latest.json",
        help="JSON 报告路径",
    )
    scan.add_argument(
        "--markdown-output",
        default=".scratch/disk-audit/latest.md",
        help="Markdown 报告路径",
    )
    scan.add_argument("--limit", type=int, default=20, help="终端最多显示多少项")

    cleanup = subparsers.add_parser(
        "cleanup", help="清理报告中的指定 ID；默认只 dry-run"
    )
    cleanup.add_argument("--report", required=True, help="scan 生成的 JSON 报告")
    cleanup.add_argument(
        "--select", action="append", required=True, help="要清理的条目 ID，可重复"
    )
    cleanup.add_argument(
        "--action", choices=("trash", "delete"), default="trash", help="默认移入废纸篓"
    )
    cleanup.add_argument("--execute", action="store_true", help="真正执行；否则 dry-run")
    cleanup.add_argument(
        "--allow-permanent-delete",
        action="store_true",
        help="允许 --action delete 直接永久删除",
    )
    cleanup.add_argument(
        "--allow-code-repo",
        action="store_true",
        help="允许删除整个 source-code 仓库条目",
    )
    cleanup.add_argument(
        "--allow-high-risk", action="store_true", help="允许清理 high 风险条目"
    )
    cleanup.add_argument(
        "--allowed-root",
        action="append",
        help="允许清理的根目录，可重复；默认用户主目录和 /Applications",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "scan":
        if not args.repo_root:
            args.repo_root = default_repo_roots()
        report = build_scan_report(args)
        json_output = Path(args.json_output)
        markdown_output = Path(args.markdown_output)
        write_report_files(report, json_output, markdown_output)
        print_scan_summary(report, limit=args.limit)
        print("")
        print(f"JSON 报告：{json_output.resolve()}")
        print(f"Markdown 报告：{markdown_output.resolve()}")
        return 0
    return run_cleanup(args)


if __name__ == "__main__":
    raise SystemExit(main())
