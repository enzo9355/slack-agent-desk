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

    def recent(self):
        return (self.folder / "recent-activity.txt").read_text(encoding="utf-8")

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
        self.assertEqual(self.flush(), 2)           # recent-activity.txt + JOB-xxxx.txt
        self.assertIn("完成後會補在這裡", self.job(task))
        self.assertIn(f"{task}｜排隊中", self.recent())
        self.store.claim("codex", self.now)
        self.store.prompt_for(task)
        self.flush()
        self.store.finish(task, sw.Result("done", text="答案 xoxb-123456789012-abcdefgh"), self.now)
        self.assertEqual(self.flush(), 2)
        text = self.job(task)
        for part in ("狀態：完成", "助手：Codex", "派工：擁有者", "解釋這段程式", "答案 [已遮蔽]"):
            self.assertIn(part, text)
        self.assertIn("答案 [已遮蔽]", self.recent())
        self.assertNotIn("xoxb-123456789012", self.recent())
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
        self.assertIn("只存在擁有者的電腦", self.recent())
        self.assertNotIn("私人偏好的答案", self.recent())

    def test_forgotten_memory_takes_the_answer_back(self):
        self.send("!remember global 規則甲")
        task = self.send("!task codex 題目")
        self.store.claim("codex", self.now)
        self.store.prompt_for(task)
        self.store.finish(task, sw.Result("done", text="照規則甲的答案"), self.now)
        self.flush()
        self.assertIn("照規則甲的答案", self.job(task))
        self.assertIn("照規則甲的答案", self.recent())
        self.send("!forget M0001")
        self.flush()
        self.assertNotIn("照規則甲的答案", self.job(task))
        self.assertNotIn("照規則甲的答案", self.recent())

    def test_recent_activity_order_cap_and_fields(self):
        self.assertIn("目前沒有工作紀錄", self.recent())
        for i in range(23):
            t = self.send(f"!task [PROJ-04] codex 第 {i + 1} 題")
            self.store.claim("codex", self.now)
            self.store.prompt_for(t)
            self.store.finish(t, sw.Result("done", text=f"第 {i + 1} 題成果"), self.now)
        self.flush()
        text = self.recent()
        entries = [line for line in text.splitlines() if line.startswith("- JOB-")]
        self.assertEqual(len(entries), share.RECENT_LIMIT)
        self.assertTrue(entries[0].startswith("- JOB-0023｜"))
        self.assertTrue(entries[-1].startswith("- JOB-0004｜"))
        self.assertIn("PROJ-04", entries[0])
        self.assertIn("派工：擁有者", entries[0])
        self.assertIn("檔案：jobs/", text)
        self.assertIn("JOB-0023.txt", text)
        self.assertNotIn("JOB-0001", text)

    def test_recent_activity_excludes_jobs_before_since(self):
        with self.store.tx() as db:
            db.execute("DELETE FROM shared")
        self.send("!task codex 以前的題目")
        self.flush(later=60)
        self.assertIn("（目前沒有進行中的工作）", self.recent())
        self.assertIn("目前沒有工作紀錄", self.recent())
        self.assertNotIn("以前的題目", self.recent())

    def test_recent_activity_tracks_active_jobs_and_unanswered_mail(self):
        task = self.send("!task [PROJ-04] codex 正在分析架構")
        with self.store.tx() as db:
            db.execute("INSERT INTO mail(channel,thread,origin_ts,by,state,created,last,kind) "
                       "VALUES('C0TEST','1700000000.000100','1700000000.000100','Pilot','pending',?,1,'callback')",
                       (self.now,))
        self.flush()
        active = self.recent()
        self.assertIn("【目前進行中】", active)
        self.assertIn(f"- {task}｜排隊中｜Codex｜派工：擁有者｜PROJ-04", active)
        self.assertIn("- MAIL-0001｜回呼｜來源：Pilot｜等待寄出", active)
        self.assertIn("【最近工作紀錄】", active)

        with self.store.tx() as db:
            db.execute("UPDATE mail SET state='sent',sent=? WHERE id=1", (self.now,))
        self.flush()
        self.assertIn("- MAIL-0001｜回呼｜來源：Pilot｜等待回覆", self.recent())

        self.store.claim("codex", self.now)
        self.store.prompt_for(task)
        self.store.finish(task, sw.Result("done", text="分析完成"), self.now)
        with self.store.tx() as db:
            db.execute("UPDATE mail SET answer='1700000001.000100' WHERE id=1")
        self.flush()
        done = self.recent()
        self.assertIn("（目前沒有進行中的工作）", done)
        self.assertNotIn("等待回覆", done)
        self.assertIn("分析完成", done)

    def test_recent_activity_tracks_active_wake_and_desk_cases(self):
        with self.store.tx() as db:
            db.execute("INSERT INTO wake(channel,thread,origin_ts,by,kind,state,created) "
                       "VALUES('C0TEST','1700000000.000200','1700000000.000200','Relay','ask','pending',?)",
                       (self.now,))
            db.execute("INSERT INTO desk_cases(channel,thread,origin_ts,actor,reporter,project,plan,topic,"
                       "created,deadline,state) VALUES('C0TEST','1700000000.000200','1700000000.000200','Scout',"
                       "'Scout','PROJ-04','codex','分析報表',?,?,?)", (self.now, self.now + 600, "consulting"))
            db.execute("INSERT INTO desk_cases(channel,thread,origin_ts,actor,reporter,project,plan,topic,"
                       "created,deadline,state) VALUES('C0TEST','1700000000.000300','1700000000.000300','Scout',"
                       "'Scout','PROJ-04','self','合成驗收 測試',?,?,?)", (self.now, self.now + 600, "reporting"))
        self.flush()
        active = self.recent()
        self.assertIn("- WAKE-0001｜叫醒｜來源：Relay｜等待叫醒", active)
        self.assertIn("- D0001｜等候討論｜回報：Scout｜PROJ-04", active)
        self.assertNotIn("D0002", active)

        with self.store.tx() as db:
            db.execute("UPDATE wake SET state='sent',sent=? WHERE id=1", (self.now,))
        self.flush()
        self.assertIn("- WAKE-0001｜叫醒｜來源：Relay｜等待回覆", self.recent())

        with self.store.tx() as db:
            db.execute("UPDATE wake SET answer='1700000001.000200' WHERE id=1")
            db.execute("UPDATE desk_cases SET state='reported' WHERE id=1")
        self.flush()
        done = self.recent()
        self.assertIn("（目前沒有進行中的工作）", done)
        self.assertNotIn("WAKE-0001", done)
        self.assertNotIn("D0001", done)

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
        self.assertEqual(self.flush(), 2)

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
