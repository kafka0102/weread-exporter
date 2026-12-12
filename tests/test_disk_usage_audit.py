"""磁盘清理扫描与安全边界单测。"""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import disk_usage_audit as audit


class UsageStatsTests(unittest.TestCase):
    def test_format_bytes(self):
        self.assertEqual(audit.format_bytes(0), "0 B")
        self.assertEqual(audit.format_bytes(1536), "1.5 KB")
        self.assertEqual(audit.format_bytes(2 * 1024**3), "2.0 GB")

    def test_symlink_is_not_followed(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            target = root / "target"
            target.mkdir()
            (target / "large.bin").write_bytes(b"x" * 4096)
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)

            stats = audit.usage_stats(link)

            self.assertEqual(stats.file_count, 1)
            self.assertLess(stats.logical_bytes, 4096)


class CacheScanTests(unittest.TestCase):
    def test_known_package_cache_is_safe(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            cache = home / ".cache" / "pip"
            cache.mkdir(parents=True)
            (cache / "wheel.bin").write_bytes(b"x" * 2048)

            items = audit.collect_caches(
                home,
                datetime.now(timezone.utc),
                min_size=1,
                stale_days=90,
            )

            pip_items = [item for item in items if item.path == str(cache)]
            self.assertEqual(len(pip_items), 1)
            self.assertEqual(pip_items[0].risk, "safe")

    def test_browser_profile_cache_is_ignored(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            cache = home / ".cache" / "browser_profile"
            cache.mkdir(parents=True)
            (cache / "Cookies").write_bytes(b"x" * 2048)

            items = audit.collect_caches(
                home,
                datetime.now(timezone.utc),
                min_size=1,
                stale_days=90,
            )

            self.assertFalse(any(item.path == str(cache) for item in items))


class GitRiskTests(unittest.TestCase):
    def _git(self, repo: Path, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def test_local_repo_without_remote_is_high_risk(self):
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            self._git(repo, "init")
            self._git(repo, "config", "user.email", "test@example.com")
            self._git(repo, "config", "user.name", "Test")
            (repo / "README.md").write_text("hello\n", encoding="utf-8")
            self._git(repo, "add", "README.md")
            self._git(repo, "commit", "-m", "init")

            state = audit.repo_git_state(repo)

            self.assertEqual(state["risk"], "high")
            self.assertIn("没有远端仓库", state["risk_reasons"])
            self.assertIn("当前分支没有 upstream", state["risk_reasons"])

    def test_discovery_stops_at_repository_root(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            repo = root / "repo"
            repo.mkdir()
            self._git(repo, "init")
            nested = repo / "nested"
            nested.mkdir()
            self._git(nested, "init")

            repos = audit.discover_git_repos([root], max_depth=5)

            self.assertEqual(repos, [repo.resolve()])


class CleanupSafetyTests(unittest.TestCase):
    def test_current_workspace_is_protected(self):
        current = Path.cwd().resolve()
        reason = audit.protected_target_reason(
            current,
            allowed_roots=[current.parent],
        )
        self.assertIsNotNone(reason)
        self.assertIn("工作仓库", reason)

    def test_target_outside_allowed_root_is_refused(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            allowed = root / "allowed"
            allowed.mkdir()
            outside = root / "outside" / "cache"
            outside.mkdir(parents=True)

            reason = audit.protected_target_reason(outside, [allowed])

            self.assertIsNotNone(reason)
            self.assertIn("允许清理", reason)

    def test_resolved_target_preserves_final_symlink(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            target = root / "target"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)

            resolved = audit.resolved_target(str(link))

            self.assertEqual(resolved, link.parent.resolve() / link.name)
            self.assertNotEqual(resolved, target.resolve())

    def test_cleanup_dry_run_does_not_delete(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            target = root / "cache" / "item.bin"
            target.parent.mkdir()
            target.write_bytes(b"x" * 128)
            report_path = root / "report.json"
            report = {
                "version": audit.REPORT_VERSION,
                "items": [
                    {
                        "id": "abc123",
                        "category": "cache",
                        "path": str(target),
                        "size_bytes": 128,
                        "risk": "safe",
                    }
                ],
            }
            report_path.write_text(json.dumps(report), encoding="utf-8")
            args = SimpleNamespace(
                report=str(report_path),
                select=["abc123"],
                action="trash",
                execute=False,
                allow_permanent_delete=False,
                allowed_root=[str(root)],
                allow_code_repo=False,
                allow_high_risk=False,
            )
            previous = Path.cwd()
            try:
                os.chdir(root)
                with contextlib.redirect_stdout(io.StringIO()):
                    exit_code = audit.run_cleanup(args)
            finally:
                os.chdir(previous)

            self.assertEqual(exit_code, 0)
            self.assertTrue(target.exists())


if __name__ == "__main__":
    unittest.main()
