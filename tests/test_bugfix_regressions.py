"""回归测试：2026-12-31 bug 审计修掉的那批缺陷。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class MainHelpTests(unittest.TestCase):
    def test_help_prints_usage_and_exits_zero_without_running(self):
        env = dict(os.environ)
        env["DRY_RUN"] = "off"
        proc = subprocess.run(
            [sys.executable, str(ROOT / "main.py"), "--help"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("用法", proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)


class KnownIdsTests(unittest.TestCase):
    def test_tasks_entries_without_cookie_are_still_known(self):
        from core import maintenance
        tasks = [{"unique_id": "10050yi"}, {"unique_id": "76998876121"}, "bad", {}]
        import utils.config as cfg
        with mock.patch.object(cfg, "get_userData", return_value=[]), \
                mock.patch.dict(os.environ, {"TASKS": json.dumps(tasks)}):
            ids, err = maintenance.known_ids()
        self.assertEqual(err, "")
        self.assertEqual(ids, ["10050yi", "76998876121"])

    def test_broken_tasks_json_is_an_error_not_empty_roster(self):
        from core import maintenance
        import utils.config as cfg
        with mock.patch.object(cfg, "get_userData", return_value=[]), \
                mock.patch.dict(os.environ, {"TASKS": "{not json"}):
            ids, err = maintenance.known_ids()
        self.assertEqual(ids, [])
        self.assertIn("TASKS", err)


class TombstoneCrossDayTests(unittest.TestCase):
    def test_old_date_ok_snapshot_does_not_overwrite_todays_tombstone(self):
        from core import schedule
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            base_day = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            today = base_day + timedelta(hours=9)
            yesterday = today - timedelta(days=1)
            disk = {"accounts": {}}
            schedule.mark_sent(disk, "11223344556", when=today, status=schedule.STATUS_ERROR, note="login_lost")
            self.assertTrue(schedule.save_state(disk, path))
            panel = schedule.load_state(path)
            self.assertTrue(schedule.retract_mark(panel, "11223344556", when=today))
            self.assertTrue(schedule.save_state(panel, path))
            snapshot = {"accounts": {}}
            schedule.mark_sent(snapshot, "11223344556", when=yesterday, status=schedule.STATUS_OK,
                               run_id=yesterday.strftime("%Y%m%d-200000"))
            self.assertTrue(schedule.save_marks(snapshot, ["11223344556"], path))
            rec = schedule.load_state(path)["accounts"]["11223344556"]
            self.assertEqual(rec["source"], "relogin")
            self.assertEqual(rec["status"], schedule.STATUS_SKIPPED)
            picked = schedule.select(
                [{"unique_id": "11223344556", "username": "x", "time": "08:00"}],
                when=today + timedelta(minutes=30), state=schedule.load_state(path),
                fallback="20:30", jitter=0,
            )
            self.assertEqual([p[0]["unique_id"] for p in picked["due"]], ["11223344556"])


class RefreshEnvRaceTests(unittest.TestCase):
    def test_key_is_sampled_before_reload(self):
        from webui import store
        import utils.config as cfg
        keys = iter([(1, 10), (2, 20), (2, 20)])
        calls = []
        def fake_key():
            return next(keys)
        def fake_reload():
            calls.append(1)
            return True
        old = store._ENV_REFRESH_KEY
        try:
            store._ENV_REFRESH_KEY = None
            with mock.patch.object(store, "_env_refresh_key", side_effect=fake_key), \
                    mock.patch.object(cfg, "reload_env", side_effect=fake_reload):
                self.assertTrue(store.refresh_env())
                self.assertEqual(store._ENV_REFRESH_KEY, (1, 10))
                self.assertTrue(store.refresh_env())   # 文件变了 → 再读一次
                self.assertEqual(len(calls), 2)
                self.assertTrue(store.refresh_env())   # 没变 → 命中缓存
                self.assertEqual(len(calls), 2)
        finally:
            store._ENV_REFRESH_KEY = old


class ConfigToolLockTests(unittest.TestCase):
    def test_lock_file_name_matches_webui(self):
        from configTool import env_store
        with tempfile.TemporaryDirectory() as d:
            env_path = Path(d) / ".env"
            env_path.write_text("TZ=Asia/Shanghai\n", encoding="utf-8")
            with env_store._file_lock(env_path):
                pass
            if env_store.fcntl is None:
                self.skipTest("no fcntl on this platform")
            self.assertTrue((Path(d) / ".env.lock").exists())
            self.assertFalse((Path(d) / "..env.lock").exists())

    def test_stale_snapshot_does_not_clobber_panel_tasks(self):
        from configTool import env_store
        with tempfile.TemporaryDirectory() as d:
            env_path = Path(d) / ".env"
            panel_tasks = json.dumps([{"unique_id": "10050yi", "username": "wheat", "targets": ["a"]}], ensure_ascii=False)
            env_path.write_text(
                "TZ=Asia/Shanghai\nMESSAGE_TEMPLATE=hi\nTASKS=" + panel_tasks + "\n", encoding="utf-8")
            cfg, _notes = env_store.load_config(env_path)
            # 面板随后改了 TASKS
            newer_tasks = json.dumps([{"unique_id": "10050yi", "username": "wheat", "targets": ["a", "b"]}], ensure_ascii=False)
            text = env_path.read_text(encoding="utf-8").replace(panel_tasks, newer_tasks)
            env_path.write_text(text, encoding="utf-8")
            # configTool 改了别的设置并保存（它内存里还是旧 TASKS）
            cfg.message_template = "hello"
            notes, _orphans = env_store.save_config(cfg, env_path)
            raw = env_path.read_text(encoding="utf-8")
            self.assertIn(newer_tasks, raw)
            self.assertIn("MESSAGE_TEMPLATE=hello", raw)
            self.assertTrue(any("TASKS" in n for n in notes), notes)


if __name__ == "__main__":
    unittest.main()