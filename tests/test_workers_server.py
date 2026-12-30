import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from mcp import workers_server as server


class ProjectInfoTests(unittest.TestCase):
    def test_windows_paths_share_key_and_preserve_display_case(self):
        for path, name in [
            ("  D:\\Projects\\Foo\\  ", "Foo"),
            ("d:/projects/foo", "foo"),
            ("D:/Projects\\FOO///", "FOO"),
        ]:
            with self.subTest(path=path):
                self.assertEqual(server.derive_project_info(path), ("d:/projects/foo", name))

    def test_roots_and_unspecified_paths(self):
        for path, expected in [
            ("C:\\", ("c:/", "C:\\")),
            ("C:////", ("c:/", "C:/")),
            ("/", ("/", "/")),
            ("", ("__unknown__", "未指定项目")),
            (" \t ", ("__unknown__", "未指定项目")),
        ]:
            with self.subTest(path=path):
                self.assertEqual(server.derive_project_info(path), expected)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.state_dir = Path(temp_dir.name)
        self.now = datetime(2026, 5, 20, 12, tzinfo=timezone.utc)
        self.cutoff = self.now - timedelta(days=10)
        self.old = self.cutoff - timedelta(seconds=1)

    def write_worker(self, task_id, status, **fields):
        path = self.state_dir / f"{task_id}.json"
        data = {"taskId": task_id, "status": status, **fields}
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_recent_and_exactly_ten_days_are_visible(self):
        work_dir = " D:\\Projects\\Foo\\ "
        self.write_worker("recent", "completed", workDir=work_dir,
                          endedAt=self.now.isoformat(), updatedAt=self.old.isoformat(),
                          startedAt=self.old.isoformat())
        boundary = self.write_worker("boundary", "completed", endedAt=self.cutoff.isoformat())
        snapshot = server.load_visible_workers(self.state_dir, now=self.now)
        self.assertEqual(snapshot["summary"], {
            "total": 2, "running": 0, "completed": 2, "failed": 0, "interrupted": 0,
        })
        recent, other = snapshot["workers"]
        self.assertEqual(recent["workDir"], work_dir)
        self.assertEqual(recent["projectKey"], "d:/projects/foo")
        self.assertEqual(recent["projectName"], "Foo")
        self.assertEqual(other["projectKey"], "__unknown__")
        self.assertEqual(other["projectName"], "未指定项目")
        self.assertTrue(boundary.exists())

    def test_expiration_uses_first_valid_timestamp_then_mtime(self):
        old = self.old.isoformat()
        recent = self.now.isoformat()
        naive_old = self.old.astimezone().replace(tzinfo=None).isoformat()
        for task_id, fields in [
            ("ended", {"endedAt": old, "updatedAt": recent}),
            ("updated", {"updatedAt": naive_old, "startedAt": recent}),
            ("invalid_end", {"endedAt": "invalid", "updatedAt": old, "startedAt": recent}),
            ("started", {"updatedAt": None, "startedAt": old}),
            ("mtime", {"endedAt": None, "updatedAt": "bad", "startedAt": "bad"}),
        ]:
            with self.subTest(task_id=task_id):
                path = self.write_worker(task_id, "completed", **fields)
                mtime = self.old.timestamp() if task_id == "mtime" else self.now.timestamp()
                os.utime(path, (mtime, mtime))
                snapshot = server.load_visible_workers(self.state_dir, now=self.now)
                self.assertEqual(snapshot["workers"], [])
                self.assertEqual(snapshot["summary"]["completed"], 0)
                self.assertFalse(path.exists())

    def test_recent_mtime_and_naive_now(self):
        path = self.write_worker("recent", "completed")
        mtime = self.now.timestamp()
        os.utime(path, (mtime, mtime))
        naive_now = self.now.astimezone().replace(tzinfo=None)
        snapshot = server.load_visible_workers(self.state_dir, now=naive_now)
        self.assertEqual(snapshot["summary"]["completed"], 1)
        self.assertTrue(path.exists())

    def test_custom_retention_applies_to_recent_completion(self):
        ended = self.now - timedelta(days=2)
        path = self.write_worker("done", "completed", endedAt=ended.isoformat())
        snapshot = server.load_visible_workers(self.state_dir, now=self.now, retention_days=1)
        self.assertEqual(snapshot["workers"], [])
        self.assertFalse(path.exists())

    def test_deletion_failure_hides_expired_record_and_continues(self):
        expired = self.write_worker("locked", "completed", endedAt=self.old.isoformat())
        self.write_worker("recent", "completed", endedAt=self.now.isoformat())
        with patch.object(Path, "unlink", side_effect=PermissionError):
            snapshot = server.load_visible_workers(self.state_dir, now=self.now)
        self.assertTrue(expired.exists())
        self.assertEqual([w["taskId"] for w in snapshot["workers"]], ["recent"])
        server.load_visible_workers(self.state_dir, now=self.now)
        self.assertFalse(expired.exists())

    def test_only_completed_records_expire(self):
        files = [
            self.write_worker(status, status, endedAt=self.old.isoformat())
            for status in ("failed", "interrupted", "dismissed", "unknown")
        ]
        snapshot = server.load_visible_workers(self.state_dir, now=self.now)
        self.assertEqual(snapshot["summary"], {
            "total": 2, "running": 0, "completed": 0, "failed": 1, "interrupted": 1,
        })
        for path in files:
            self.assertTrue(path.exists())

    def test_running_first_then_newest_start_time(self):
        self.write_worker("first", "running", pid=123, startedAt=self.old.isoformat())
        self.write_worker("second", "completed", endedAt=self.now.isoformat(),
                          startedAt="2026-05-20T11:00:00Z")
        self.write_worker("third", "failed", startedAt="2026-05-20T12:00:00+02:00")
        with patch.object(server, "is_pid_alive", return_value=True):
            snapshot = server.load_visible_workers(self.state_dir, now=self.now)
        self.assertEqual([w["taskId"] for w in snapshot["workers"]], ["first", "second", "third"])

    def test_dismiss_finished_but_not_live_running_worker(self):
        for status in ("completed", "failed", "interrupted"):
            with self.subTest(status=status):
                path = self.write_worker(status, status)
                success, message = server.dismiss_worker(self.state_dir, status)
                self.assertTrue(success, message)
                self.assertFalse(path.exists())
        live = self.write_worker("live", "running", pid=123)
        with patch.object(server, "is_pid_alive", return_value=True):
            success, _ = server.dismiss_worker(self.state_dir, "live")
        self.assertFalse(success)
        self.assertTrue(live.exists())

    def test_bulk_clear_removes_only_failed_and_interrupted(self):
        for status in ("completed", "failed", "interrupted", "running"):
            self.write_worker(status, status, endedAt=self.old.isoformat())
        count, _ = server.clear_non_running_workers(self.state_dir)
        self.assertEqual(count, 2)
        self.assertEqual({p.stem for p in self.state_dir.glob("*.json")}, {"completed", "running"})

    def test_open_and_list_include_completed_summary_and_text(self):
        self.write_worker("done", "completed", endedAt=server.now_iso())
        self.write_worker("error", "failed")
        for name in ("open_workers", "app_list_workers"):
            with self.subTest(name=name):
                request = {"id": 1, "method": "tools/call", "params": {"name": name}}
                result = server.handle_request(request, self.state_dir)["result"]
                self.assertEqual(result["structuredContent"]["summary"]["completed"], 1)
                self.assertEqual(result["content"][0]["text"],
                                 "Codex workers: 0 running, 1 completed, 1 failed, 0 interrupted.")


if __name__ == "__main__":
    unittest.main()
