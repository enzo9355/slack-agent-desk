"""Shared memory and job records written for assistants that cannot see this computer."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import service as s
import service_share as share
import service_workers as sw
from tests.flow import Base
from tests.helpers import FakeWeb, config


class Share(Base):
    def setUp(self):
        super().setUp()
        self.folder = self.root / "drive"
        self.folder.mkdir()
        self.flush()

    def flush(self, later=0):
        return share.flush(self.store, self.folder, self.now + later)

    def memory(self):
        return (self.folder / "shared-memory.txt").read_text(encoding="utf-8")

    def job(self, task):
        return next(self.folder.glob(f"jobs/*/{task}.txt")).read_text(encoding="utf-8")

    def test_only_memories_for_everyone_are_written(self):
        self.assertIn("目前沒有內容", self.memory())
        self.send("!remember global 回答用繁體中文")
        self.send("!remember [PROJ-04] 共同 交件日是星期五")
        self.send("!remember claude 只給 Claude 的偏好")
        self.send("!remember global 聯絡 someone@example.com")
        self.assertEqual(self.flush(), 1)
        text = self.memory()
        self.assertIn("[M0001] 回答用繁體中文", text)
        self.assertIn("[PROJ-04] 交件日是星期五", text)
        self.assertNotIn("只給 Claude", text)
        self.assertNotIn("example.com", text)
        self.assertEqual(self.flush(), 0)
        self.send("!forget M0001")
        self.assertEqual(self.flush(), 1)
        self.assertNotIn("回答用繁體中文", self.memory())

    def test_job_is_written_on_receipt_and_again_with_its_result(self):
        task = self.send("!task codex 解釋這段程式")
        self.assertEqual(self.flush(), 1)
        self.assertIn("完成後會補在這裡", self.job(task))
        self.store.claim("codex", self.now)
        self.store.prompt_for(task)
        self.flush()
        self.store.finish(task, sw.Result("done", text="答案 xoxb-123456789012-abcdefgh"), self.now)
        self.assertEqual(self.flush(), 1)
        text = self.job(task)
        for part in ("狀態：完成", "助手：Codex", "派工：擁有者", "解釋這段程式", "答案 [已遮蔽]"):
            self.assertIn(part, text)
        self.assertEqual(self.flush(), 0)
        self.assertEqual(list(self.folder.rglob("*.tmp")), [])

    def test_answer_that_used_a_private_memory_stays_here(self):
        self.send("!remember claude 私人偏好")
        task = self.send("!task claude 題目")
        self.store.claim("claude", self.now)
        self.store.prompt_for(task)
        self.store.finish(task, sw.Result("done", text="含有私人偏好的答案"), self.now)
        self.flush()
        self.assertIn("只存在擁有者的電腦", self.job(task))
        self.assertNotIn("私人偏好的答案", self.job(task))

    def test_forgotten_memory_takes_the_answer_back(self):
        self.send("!remember global 規則甲")
        task = self.send("!task codex 題目")
        self.store.claim("codex", self.now)
        self.store.prompt_for(task)
        self.store.finish(task, sw.Result("done", text="照規則甲的答案"), self.now)
        self.flush()
        self.assertIn("照規則甲的答案", self.job(task))
        self.send("!forget M0001")
        self.flush()
        self.assertNotIn("照規則甲的答案", self.job(task))

    def test_jobs_from_before_sharing_stay_private(self):
        with self.store.tx() as db:
            db.execute("DELETE FROM shared")
        self.send("!task codex 以前的題目")
        self.flush(later=60)
        self.assertEqual(list(self.folder.glob("jobs/*/*")), [])

    def test_missing_folder_builds_nothing_and_a_failed_write_is_tried_again(self):
        gone = self.root / "not-mounted"
        with self.assertRaises(FileNotFoundError):
            share.flush(self.store, gone, self.now)
        self.assertFalse(gone.exists())
        self.send("!task codex 題目")
        with patch.object(share.os, "replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.flush()
        self.assertEqual(self.flush(), 1)

    def test_loop_reports_a_problem_without_details(self):
        cfg = config(share_folder=str(self.root / "not-mounted"))
        svc = s.Service(cfg, self.store, None, FakeWeb(), self.root / "stop")
        svc.halt.wait = lambda *_: svc.halt.set()
        with self.assertLogs(s.log, "WARNING") as logs:
            svc.share_loop()
        self.assertIn("FileNotFoundError", logs.output[0])
        self.assertNotIn("not-mounted", logs.output[0])

    def test_config(self):
        self.assertIsNone(config()["share_folder"])
        for bad in ("relative", 5, ["C:\\x"]):
            with self.assertRaises(ValueError):
                config(share_folder=bad)


if __name__ == "__main__":
    unittest.main()
