"""Offline tests for !council. No Slack, no tokens, no vendor CLI."""
import tempfile
import time
import unittest
from pathlib import Path

import service as s
import service_workers as sw
from tests.helpers import CFG, FakeWeb, event


class Parse(unittest.TestCase):
    def test_members_chair_and_text(self):
        c = s.accept(event("!council 該用 SQLite 還是 Postgres？"), CFG)
        self.assertEqual((c.kind, c.members, c.worker, c.prompt),
                         ("council", ("claude", "codex"), "claude", "該用 SQLite 還是 Postgres？"))
        c = s.accept(event("!council codex agy 比較兩種寫法"), CFG)
        self.assertEqual((c.members, c.worker, c.prompt), (("codex", "antigravity"), "codex", "比較兩種寫法"))
        c = s.accept(event("!council [PROJ-04] claude codex antigravity --fresh 題目"), CFG)
        self.assertEqual((c.members, c.project, c.fresh, c.prompt),
                         (("claude", "codex", "antigravity"), "PROJ-04", True, "題目"))
        c = s.accept(event("!council claude codex [PROJ-04] 題目"), CFG)
        self.assertEqual((c.project, c.prompt), ("PROJ-04", "題目"))
        cfg = dict(CFG, council_members=["claude", "antigravity"], council_chair="antigravity")
        c = s.accept(event("!council 題目"), cfg)
        self.assertEqual((c.members, c.worker), (("claude", "antigravity"), "antigravity"))

    def test_malformed_gets_help(self):
        for text in ("!council", "!council claude 只有一位", "!council claude codex",
                     "!council [PROJ-04] claude codex [PROJ-05] 題目", "!council claude codex --fresh"):
            self.assertEqual(s.accept(event(text), CFG).kind, "help", text)
        self.assertIsNone(s.accept(event("!council 題目", user="UOTHER"), CFG))
        self.assertIsNone(s.accept(event("!council 題目", bot_id="B1"), CFG))


class Flow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = s.Store(self.root / "q.sqlite")
        self.now = time.time()
        self.n = 0

    def send(self, text, **kw):
        self.n += 1
        c = s.accept(event(text, eid=f"Ev{self.n}", ts=f"{self.now + self.n:.6f}", **kw), CFG)
        return self.store.ingest(c, CFG, self.now)

    def outbox(self):
        with self.store.tx() as db:
            return [r[0] for r in db.execute("SELECT body FROM outbox ORDER BY id")]

    def state(self, task):
        with self.store.tx() as db:
            return db.execute("SELECT state FROM jobs WHERE task=?", (task,)).fetchone()[0]

    def done(self, task, text):
        self.store.finish(task, sw.Result("done", text=text, seconds=2), self.now)

    def test_members_run_together_chair_waits_and_followup_waits_for_chair(self):
        chair = self.send("!council 題目一")
        self.assertEqual(chair, "JOB-0003")
        self.assertIn("多助手討論開始", self.outbox()[0])
        self.assertEqual(self.state(chair), "held")
        thread = f"{self.now + 1:.6f}"
        follow = self.send("!task claude 接著呢", thread_ts=thread)
        a = self.store.claim("claude", self.now)
        b = self.store.claim("codex", self.now)
        self.assertEqual((a[0], b[0]), ("JOB-0001", "JOB-0002"))     # in parallel
        self.assertIsNone(self.store.claim("claude", self.now))                 # nothing ready
        self.done(a[0], "甲方案：用 SQLite")
        # The second member never sees the first one's answer.
        self.assertNotIn("甲方案", self.store.prompt_for(b[0]))
        self.assertEqual(self.state(chair), "held")
        self.done(b[0], "乙方案：用 Postgres")
        self.assertEqual(self.state(chair), "queued")
        task, _ = self.store.claim("claude", self.now)
        self.assertEqual(task, chair)                                           # before the follow-up
        prompt = self.store.prompt_for(chair)
        self.assertIn("甲方案：用 SQLite", prompt)
        self.assertIn("乙方案：用 Postgres", prompt)
        self.assertIn("題目一", prompt)
        self.assertNotIn("Codex", prompt.split("--- 這次的任務")[1])             # anonymous
        self.assertIsNone(self.store.claim("claude", self.now))
        self.done(chair, "統整：先用 SQLite")
        self.assertEqual(self.store.claim("claude", self.now)[0], follow)
        later = self.store.prompt_for(follow)
        self.assertIn("統整：先用 SQLite", later)
        bodies = self.outbox()
        self.assertIn("｜Claude Code｜討論成員（JOB-0003）｜完成", bodies[1])
        self.assertIn("｜Claude Code｜討論統整｜完成", bodies[3])

    def test_private_memory_is_not_handed_to_another_vendor(self):
        self.send("!remember codex 只給 Codex 的偏好")
        chair = self.send("!council 題目")
        a = self.store.claim("claude", self.now)
        b = self.store.claim("codex", self.now)
        self.store.prompt_for(a[0])
        self.assertIn("只給 Codex 的偏好", self.store.prompt_for(b[0]))
        self.done(a[0], "Claude 的看法")
        self.done(b[0], "含私人偏好的看法")
        self.assertEqual(self.state(chair), "failed")
        self.assertIn("可統整的回答只有 1 份", self.outbox()[-1])
        self.assertIn("個別記憶", self.outbox()[-1])

    def test_cancel_whole_discussion_or_one_member(self):
        chair = self.send("!council 題目")
        running = self.store.claim("claude", self.now)[0]
        self.send(f"!cancel {chair}")
        self.assertEqual(self.state(chair), "cancelled")
        self.assertEqual(self.state("JOB-0002"), "cancelled")
        self.assertTrue(self.store.cancel_requested(running))
        self.assertIn("不會統整", self.outbox()[-1])
        self.store.finish(running, sw.Result("cancelled", reason="已取消"), self.now)
        self.assertEqual(self.state(chair), "cancelled")
        # One member cancelled while queued: the other answer alone is not synthesized.
        chair = self.send("!council 題目二")
        first = self.store.claim("claude", self.now)[0]
        self.send("!cancel JOB-0005")
        self.done(first, "唯一的回答")
        self.assertEqual(self.state(chair), "failed")
        self.assertIn("只有 1 份", self.outbox()[-1])

    def test_restart_does_not_rerun_and_closes_chair(self):
        chair = self.send("!council 題目")
        self.done(self.store.claim("claude", self.now)[0], "回答")
        self.store.claim("codex", self.now)
        self.store.recover(self.now)
        self.assertEqual(self.state("JOB-0002"), "interrupted")
        self.assertEqual(self.state(chair), "failed")

    def test_queue_limit_rejects_whole_discussion(self):
        cfg = dict(CFG, max_queue=1)
        self.send("!task codex 佔位")
        c = s.accept(event("!council 題目", eid="EvQ", ts=f"{self.now + 50:.6f}"), CFG)
        self.assertEqual(self.store.ingest(c, cfg, self.now), "rejected")
        with self.store.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)

    def test_status_shows_waiting_discussion(self):
        self.send("!council 題目")
        self.send("!status")
        self.assertIn("討論：1 場等待成員作答", self.outbox()[-1])


class Service(unittest.TestCase):
    def test_end_to_end(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        web, prompts = FakeWeb(), {}

        def runner(task, worker, prompt, should_stop, on_start=None):
            prompts[task] = prompt
            return sw.Result("done", text=f"{worker} 的意見", seconds=1)
        svc = s.Service(CFG, s.Store(root / "q.sqlite"), runner, web, root / "stop.request", root / "results")
        svc.start_threads()
        try:
            svc.on_event(event("!council claude agy 要不要換資料庫", eid="EvK"))
            end = time.monotonic() + 10
            while len(web.posts) < 4 and time.monotonic() < end:
                time.sleep(0.05)
        finally:
            svc.halt.set()
            svc.join(5)
        self.assertEqual(len(web.posts), 4, [p["text"][:40] for p in web.posts])
        texts = [p["text"] for p in web.posts]
        self.assertIn("多助手討論開始", texts[0])
        self.assertIn("討論統整", texts[3])
        chair = prompts["JOB-0003"]
        self.assertIn("claude 的意見", chair)
        self.assertIn("antigravity 的意見", chair)
        self.assertTrue((root / "results" / "JOB-0003.md").is_file())


if __name__ == "__main__":
    unittest.main()
