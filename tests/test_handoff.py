"""Handoff cards and numbered receipts. A posted message alone never counts as a handoff."""
import unittest

import service as s
import service_card as card
import service_workers as sw
from tests.flow import FAILED, ON, PASSED, Base
from tests.helpers import CHANNEL, PILOT, event


class Card(Base):
    def test_receipt_is_not_evidence_of_delivery(self):
        self.send("!task codex 寫函式", dict(ON, ack_on_accept=True))
        ack = self.rows("SELECT ack_id FROM jobs")[0][0]
        self.store.mark(ack, "sent", self.now, sent_ts="1700000000.000042")
        self.run_next("codex", "def f(): ...")
        self.assertNotIn("1700000000.000042", self.show("JOB-0001"))

    def test_card_separates_done_from_accepted(self):
        self.send("!task [PROJ-04] codex 寫函式\n驗收：有型別")
        self.assertIn("等這件執行完", self.show("JOB-0001"))
        self.run_next("codex", "全文不該出現在卡上")
        self.assertIn("還沒有結果（JOB-0002 排隊中）", self.show("JOB-0001"))
        self.run_next("claude", FAILED.rsplit("\n", 1)[0])
        text = self.show("JOB-0002")                             # asking about the check shows the work
        for part in ("交接卡 JOB-0001", "目標：寫函式", "PROJ-04／擁有者", "執行狀態：完成", "驗收狀態：不通過", "驗收標準：有型別",
                     "依驗收意見修正", "不是新的授權", CHANNEL):
            self.assertIn(part, text)
        self.assertNotIn("全文不該出現在卡上", text)

    def show(self, target, **kw):
        self.assertEqual(self.send("!card " + target, **kw), "card")
        return self.bodies()[-1]

    def test_thread_default_failure_and_unknown(self):
        self.send("!task claude 摘要")
        thread = self.rows("SELECT thread FROM jobs")[0][0]
        self.run_next("claude", "", "failed")
        text = self.show("", thread_ts=thread)
        self.assertIn("卡點：壞了", text)
        self.assertIn("派工時沒有寫", text)
        self.assertIn("找不到", self.show("JOB-0999"))
        self.assertIn("用法", self.show("abc"))

    def test_owner_only_and_same_channel(self):
        self.assertIsNone(s.accept(event("[Pilot] !card JOB-0001", app_id=PILOT["app"]), ON))
        self.assertIsNone(s.accept(event("!card JOB-0001", user="UOTHER"), ON))
        self.send("!task claude 摘要")
        with self.store.tx() as db:
            self.assertIn("找不到", card.build(db, "JOB-0001", "COTHER", "1", self.now))

    def test_replaced_memory_retires_verdict_and_card(self):
        self.send("!remember global 舊的共同事項")
        self.send("!task codex 寫函式。驗收：有型別註記")
        self.run_next("codex", "def f(x: int): ...")
        self.run_next("claude", PASSED)
        self.assertIn("驗收狀態：通過", self.show("JOB-0001"))
        self.send("!remember global 取代 M0001 更新的共同事項")
        for target in ("JOB-0001", "JOB-0002"):
            text = self.show(target)
            self.assertIn("已失效", text)
            self.assertNotIn("寫函式", text)

    def test_private_result_and_reason_stay_local(self):
        self.send("!remember codex SECRET-NOTE")
        self.send("!task codex PRIVATE-ASK")
        self.assertIn("PRIVATE-ASK", self.show("JOB-0001"))        # not started: only what Slack already shows
        n = self.rows("SELECT max(id) FROM outbox")[0][0]
        self.run_next("codex", "SECRET-NOTE")
        self.assertFalse(self.store.sending(n, self.now))          # the waiting card is withheld
        self.assertNotIn("SECRET-NOTE", str(self.bodies()))
        self.assertNotIn("PRIVATE-ASK", self.show("JOB-0001"))

    def test_expired_sign_in_is_named_without_the_private_part(self):
        self.send("!remember claude SECRET-NOTE")
        self.send("!task claude PRIVATE-ASK")
        task, _ = self.store.claim("claude", self.now)
        self.store.prompt_for(task)
        self.store.finish(task, sw.Result("failed", reason="Claude Code 的登入已失效 SECRET-NOTE"), self.now)
        self.assertIn("重新登入", self.bodies()[-1])
        self.assertNotIn("SECRET-NOTE", self.bodies()[-1])


class Receipts(Base):
    def setUp(self):
        super().setUp()
        self.thread = f"{self.now - 10:.6f}"

    def say(self, text, name=None, thread=None, cfg=None):
        who = {}
        if name:
            d = next(d for d in ON["delegates"] if d["name"] == name)
            who = {"user": d["user"], "app_id": d["app"]}
        return self.send(text, cfg, thread_ts=thread or self.thread, **who)

    def open(self):
        self.say("!task codex 範例")
        self.run_next("codex", "可交接")
        self.say("!handoff JOB-0001 pilot 1")
        self.assertIn("H0001 給 Pilot", self.bodies()[-1])

    def test_receipts_have_no_dispatch_or_closure_authority(self):
        self.open()
        ack = "[Pilot] !receipt H0001 ACK"
        self.assertIsNone(self.say(ack, "Relay"))                                # another app
        self.assertIsNone(self.say(ack, "Pilot", f"{self.now - 15:.6f}"))        # another thread
        self.assertIsNone(self.say("[Relay] !receipt H0001 ACK", "Relay"))       # not the recipient
        self.assertIsNone(self.say("!handoff close H0001", "Pilot"))
        self.assertIsNone(self.say(f"[Pilot] !receipt H0001 DONE {self.now + .006:.6f}", "Pilot"))   # no ACK yet
        self.assertEqual(self.say(ack, "Pilot"), "receipt")
        self.assertIsNone(self.say(ack, "Pilot"))
        self.say("!handoff JOB-0001 Pilot")
        self.assertIn("未重複", self.bodies()[-1])
        self.assertEqual(self.say(f"[Pilot] !receipt H0001 DONE {self.now + .0095:.6f}", "Pilot"), "receipt")
        self.say("!handoff")
        self.assertIn("待查驗", self.bodies()[-1])
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(1,)])
        self.say("!handoff close H0001")
        self.assertIn("已停止", self.bodies()[-1])

    def test_timeout_persists_across_restart(self):
        self.open()
        self.store = s.Store(self.store.path)
        self.now += 61
        self.assertIsNone(self.say("[Pilot] !receipt H0001 ACK", "Pilot"))
        self.say("!handoff")
        self.assertIn("待回執（逾時）", self.bodies()[-1])

    def test_only_public_finished_work_and_known_recipients(self):
        self.say("!remember codex 私人")
        self.say("!task codex 範例")
        self.say("!handoff JOB-0001 Pilot")                 # not finished
        self.run_next("codex", "不能公開")
        self.say("!handoff JOB-0001 Pilot")                 # used a private note
        self.say("!handoff JOB-0001 Nobody")
        self.assertIn("不在 delegates 設定中", self.bodies()[-1])
        self.assertEqual(self.rows("SELECT count(*) FROM handoffs"), [(0,)])


if __name__ == "__main__":
    unittest.main()
