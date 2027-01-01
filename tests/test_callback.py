"""Originating-secretary callback loop: the delegate that dispatched the job gets notified to report back."""
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

import service as s
import service_mail as mail
import service_workers as sw
from tests.flow import Base
from tests.helpers import PILOT, RAW, config, event, from_pilot, from_scout

SITE = "https://example-team.slack.com"
HELPER = dict(delegate="Pilot", address="pilot@example.com", slack_site=SITE)
RELAY_FOOTER = "\n*已透過以下方式傳送* Relay"


def cb_config(**extra):
    base = dict(mail_assistant=HELPER, callback_origin=True, acceptance_check=True,
                delegates=RAW["delegates"])
    base.update(extra)
    return dict(config(**base), ack_on_accept=False)


def from_relay(text, **kw):
    return event(text, app_id="A0RELAY", **kw)


class CallbackBase(Base):
    cfg = cb_config()

    def setUp(self):
        super().setUp()
        self.sent = []

    def send_as(self, payload, cfg=None):
        cfg = cfg or self.cfg
        self.n += 1
        payload["event_id"] = f"EvCb{self.n}"
        payload["event"]["ts"] = self.last = f"{self.now - 60 + self.n:.6f}"
        cmd = s.accept(payload, cfg)
        return cmd and self.store.ingest(cmd, cfg, self.now)

    def deliver(self):
        with self.store.tx() as db:
            db.execute("UPDATE outbox SET state='sent',sent_ts=printf('%d.000100',1998000000+id) WHERE state='pending'")

    def run_job(self, worker, answer, status="done", reason="", cfg=None):
        task, _ = self.store.claim(worker, self.now)
        self.assertIsNotNone(task)
        self.store.prompt_for(task)
        self.store.finish(task, sw.Result(status, text=answer, reason=reason, seconds=1),
                          self.now, cfg=cfg or self.cfg)
        return task

    def mail_step(self, later=0, cfg=None, answer=("sent", None)):
        def send(n, link):
            self.sent.append((n, link))
            return answer
        return mail.step(self.store, cfg or self.cfg, self.now + later, send)


class MailCallback(CallbackBase):
    def test_off_by_default_queues_no_callback(self):
        off = dict(config(mail_assistant=HELPER), ack_on_accept=False)
        self.assertFalse(config()["callback_origin"])
        self.assertEqual(self.send_as(from_pilot("[Pilot] !task codex 檢查程式"), off), "JOB-0001")
        self.assertEqual(self.rows("SELECT count(*) FROM mail"), [(0,)])

    def test_config_requires_bool(self):
        self.addCleanup(config)
        with self.assertRaises(ValueError):
            config(callback_origin="yes")

    def test_task_callback_notifies_pilot_and_closes_cleanly(self):
        self.assertEqual(self.send_as(from_pilot("[Pilot] !task codex 檢查程式")), "JOB-0001")
        self.assertEqual(self.rows("SELECT kind,last FROM mail"), [("callback", 1)])
        self.assertFalse(self.mail_step())          # waits until job finishes
        self.run_job("codex", "這段程式沒有問題")
        self.assertFalse(self.mail_step())          # waits until reply is delivered to Slack
        self.deliver()
        self.assertTrue(self.mail_step())
        self.assertEqual(self.sent, [])             # first posts the handover summary
        body = self.bodies()[-1]
        self.assertIn("📬 **MAIL-0001**｜Pilot 派出的工作已結束：Codex 完成（任務編號：JOB-0001）。", body)
        self.assertIn("換 Pilot：請讀完這個討論串的成果，整理後向擁有者回報", body)
        self.deliver()
        self.assertTrue(self.mail_step())
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], 1)
        reply = from_pilot("[Pilot] MAIL-0001｜已向擁有者回報：程式檢查通過。", thread_ts=self.last)
        self.assertEqual(self.send_as(reply), "mail_answer")
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(1,)])

    def test_council_waits_for_chair_and_callback_does_not_hold_chair(self):
        chair = self.send_as(from_pilot("[Pilot] !council claude codex 評估架構"))
        self.run_job("claude", "方案 A")
        self.run_job("codex", "方案 B")
        self.assertEqual(self.state(chair), "queued")   # callback row must NEVER hold local chair
        self.assertFalse(self.mail_step())
        self.run_job("claude", "1. 共識：兩方案皆可行。")
        self.deliver()
        self.assertTrue(self.mail_step())
        body = self.bodies()[-1]
        self.assertIn("Claude Code、Codex、Claude Code（統整） 完成（任務編號：JOB-0001、JOB-0002、JOB-0003）", body)
        self.deliver()
        self.assertTrue(self.mail_step())
        self.assertEqual(len(self.sent), 1)

    def test_natural_language_dispatch_queues_callback(self):
        self.send_as(from_pilot("請 Codex 和 Claude 一起討論首頁配色"))
        task, _ = self.store.claim("claude", self.now, "intent")
        self.assertEqual(self.rows("SELECT count(*) FROM mail"), [(0,)])
        reply = json.dumps(dict(dispatch=True, mode="council", assistants=["claude", "codex"]))
        chair = self.store.finish_intent(task, sw.Result("done", text=reply), self.cfg, self.now)
        self.assertTrue(chair.startswith("JOB-"))
        self.assertEqual(self.rows("SELECT kind FROM mail"), [("callback",)])

    def test_private_memory_callback_hides_content(self):
        self.send_as(event("!remember codex 秘密筆記 XYZ"))
        self.send_as(from_pilot("[Pilot] !task codex 幫我看一下"))
        self.run_job("codex", "用了秘密筆記 XYZ 的回答")
        self.deliver()
        self.assertTrue(self.mail_step())
        body = self.bodies()[-1]
        self.assertIn("部分成果涉及個別記憶，僅存本機", body)
        self.assertNotIn("秘密筆記 XYZ", body)
        self.assertNotIn("用了秘密筆記", body)

    def test_cancelled_does_not_mail_but_failed_does(self):
        t1 = self.send_as(from_pilot("[Pilot] !task codex 取消測試"))
        self.send_as(event("!cancel " + t1))
        self.deliver()
        self.assertTrue(self.mail_step())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.rows("SELECT state FROM mail"), [("cancelled",)])

        t2 = self.send_as(from_pilot("[Pilot] !task codex 失敗測試"))
        self.run_job("codex", "", status="failed", reason="CLI 結束碼 1")
        self.deliver()
        self.assertTrue(self.mail_step())
        self.assertIn("Codex 未完成", self.bodies()[-1])
        self.deliver()
        self.assertTrue(self.mail_step())
        self.assertEqual(len(self.sent), 1)

    def test_failed_callback_mail_never_touches_chair(self):
        self.send_as(from_pilot("[Pilot] !task codex 失敗通知"))
        self.run_job("codex", "完成")
        self.deliver()
        self.mail_step()
        self.deliver()
        self.mail_step(answer=("failed", "連不上"))
        self.assertIn("沒能寄信回報給 Pilot：連不上", self.bodies()[-1])

    def test_acceptance_check_waits_for_verdict(self):
        self.send_as(from_pilot("[Pilot] !task codex 寫 add。驗收：1. 有 add 函式"))
        self.run_job("codex", "def add(a, b): return a + b")
        self.deliver()
        self.assertFalse(self.mail_step())          # waiting for held/queued check job
        self.run_job("claude", "驗收結果：通過\n1. 符合｜有 add 函式｜def add(a, b):")
        self.deliver()
        self.assertTrue(self.mail_step())
        self.assertIn("驗收：通過", self.bodies()[-1])

    def test_pilot_still_cannot_dispatch_to_itself(self):
        self.assertIsNone(s.accept(from_pilot("[Pilot] !task pilot 幫我看"), self.cfg))


class SlackCallback(CallbackBase):
    def test_failure_reports_once_with_and_without_a_held_check(self):
        for status in ("failed", "timeout", "interrupted", "cancelled"):
            for criteria in ("", "。驗收：1. 有函式"):
                with self.subTest(status=status, criteria=criteria):
                    start = len(self.bodies())
                    self.send_as(from_relay("[Relay] !task codex 寫函式" + criteria))
                    self.run_job("codex", "", status=status, reason="測試中止")
                    notices = [b for b in self.bodies()[start:] if "請原派工助手" in b]
                    self.assertEqual(len(notices), int(status != "cancelled"))
                    if notices:
                        self.assertIn("**Relay**", notices[0])
                    self.assertFalse(self.rows("SELECT 1 FROM jobs WHERE state='held'"))

    def test_private_check_waits_for_other_workers(self):
        self.send_as(event("!remember codex 個別偏好"))
        self.send_as(from_scout("[Scout] 請 Codex 和 Antigravity 檢查模組。驗收：1. 有說明"))
        self.run_job("codex", "個別答案")
        self.assertNotIn("請原派工助手", "".join(self.bodies()))
        self.run_job("antigravity", "有說明")
        self.run_job("codex", "驗收結果：通過\n1. 符合｜有說明｜有說明")
        text = "".join(self.bodies())
        self.assertEqual(text.count("請原派工助手"), 1)
        self.assertNotIn("個別答案", text)

    def test_prompt_failure_keeps_callback_without_running_the_cli(self):
        self.send_as(from_scout("[Scout] !task codex 檢查"))
        runner = Mock()
        svc = s.Service(self.cfg, self.store, runner, None, self.root / "stop")
        with patch.object(svc, "running", side_effect=[True, False]), \
                patch.object(self.store, "prompt_for", side_effect=OSError("LOCAL-ONLY")):
            svc.work_loop("codex")
        runner.assert_not_called()
        self.assertIn("請原派工助手 <@U0SCOUT>", self.bodies()[-1])
        self.assertNotIn("LOCAL-ONLY", self.bodies()[-1])

    def test_bot_delegate_gets_mention_only_at_final_step(self):
        cfg = cb_config(share_folder=str(self.root / "share"))
        chair = self.send_as(from_scout("[Scout] !council claude codex 評估方案"), cfg)
        self.run_job("claude", "A", cfg=cfg)
        self.assertNotIn("請原派工助手", self.bodies()[-1])
        self.run_job("codex", "B", cfg=cfg)
        self.assertNotIn("請原派工助手", self.bodies()[-1])
        self.run_job("claude", "統整結果", cfg=cfg)
        self.assertIn("↩️ 請原派工助手 <@U0SCOUT>（Scout）讀取本串成果並向擁有者回報。", self.bodies()[-1])
        self.assertFalse(cfg["share_folder"].exists())
        self.assertNotIn("已同步", self.bodies()[-1])
        self.assertEqual(self.state(chair), "done")

    def test_owner_account_delegate_avoids_self_ping(self):
        self.send_as(from_relay("[Relay] !task codex 檢查" + RELAY_FOOTER))
        self.run_job("codex", "沒問題")
        body = self.bodies()[-1]
        self.assertIn("↩️ 請原派工助手 **Relay** 讀取本串成果並向擁有者回報。", body)
        self.assertNotIn("<@U0OWNER>", body)

    def test_check_job_carries_callback_and_not_intermediate_task(self):
        self.send_as(from_scout("[Scout] !task codex 寫函式。驗收：1. 有函式"))
        self.run_job("codex", "def f(): pass")
        self.assertNotIn("請原派工助手", self.bodies()[-1])
        self.run_job("claude", "驗收結果：通過\n1. 符合｜有函式｜def f(): pass")
        self.assertIn("↩️ 請原派工助手 <@U0SCOUT>（Scout）", self.bodies()[-1])

    def test_private_failure_still_includes_callback_without_reason(self):
        self.send_as(event("!remember codex 秘密規則"))
        self.send_as(from_scout("[Scout] !task codex 題目"))
        self.run_job("codex", "", status="failed", reason="內部細節SECRET")
        body = self.bodies()[-1]
        self.assertIn("↩️ 請原派工助手 <@U0SCOUT>（Scout）", body)
        self.assertNotIn("內部細節SECRET", body)

    def test_multi_worker_slack_delegate_callbacks_only_once(self):
        self.send_as(from_scout("[Scout] 請 Codex 和 Antigravity 檢查這段設定"))
        self.run_job("codex", "Codex 完成")
        self.assertNotIn("請原派工助手", self.bodies()[-1])
        self.run_job("antigravity", "Antigravity 完成")
        callbacks = [b for b in self.bodies() if "請原派工助手" in b]
        self.assertEqual(len(callbacks), 1)
        self.assertIn("↩️ 請原派工助手 <@U0SCOUT>（Scout）讀取本串成果並向擁有者回報。", callbacks[0])

    def test_old_mail_schema_upgrades_cleanly(self):
        old_db = self.root / "legacy.sqlite"
        with closing(sqlite3.connect(old_db)) as db:
            db.execute("""CREATE TABLE mail(id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL,
                thread TEXT NOT NULL, origin_ts TEXT NOT NULL, by TEXT NOT NULL, state TEXT NOT NULL,
                created REAL NOT NULL, last INTEGER NOT NULL DEFAULT 0, awaited TEXT NOT NULL DEFAULT '',
                heard TEXT NOT NULL DEFAULT '', note INTEGER, tries INTEGER NOT NULL DEFAULT 0,
                retry REAL NOT NULL DEFAULT 0, sent REAL, answer TEXT, reminded REAL, error TEXT,
                UNIQUE(channel, origin_ts))""")
            db.execute("INSERT INTO mail(channel,thread,origin_ts,by,state,created) "
                       "VALUES('C1','1.0','1.0','Pilot','sent',1)")
            db.commit()
        s.Store(old_db)
        with closing(sqlite3.connect(old_db)) as db:
            cols = {r[1] for r in db.execute("PRAGMA table_info(mail)")}
            self.assertIn("kind", cols)
            self.assertEqual(db.execute("SELECT kind FROM mail").fetchone(), ("ask",))


if __name__ == "__main__":
    unittest.main()
