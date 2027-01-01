"""End-to-end offline integration tests for the 3-secretary + 3-local-CLI workflow.

Covers Dots, Muse, and Duet dispatching to Claude Code, Codex, and Antigravity with shared memory,
recent-activity.txt active tracking, multi-worker final-only callback, acceptance retry, memory
promotion, and fail-closed revocation cleanup.
"""
import json
import unittest
from pathlib import Path

import service as s
import service_mail as mail
import service_share as share
import service_workers as sw
from tests.flow import Base
from tests.helpers import OWNER, RAW, config, event

SITE = "https://portfolio-team.slack.com"
DOTS = dict(name="Dots", user="U0DOTS", app="A0DOTS", enabled=True, per_hour=12, memory_scope="dots",
            memory_proposals=True)
MUSE = dict(name="Muse", user=OWNER, app="A0MUSE", enabled=True, per_hour=12, direct_requests=True,
            memory_scope="muse", memory_proposals=True, footer="MuseApp")
DUET = dict(name="Duet", user=OWNER, app="A0DUET", enabled=True, per_hour=12, tag_required=True,
            aliases=["Claude Duet"])


def from_dots(text, **kw):
    extra = dict(bot_id="B0DOTS", app_id="A0DOTS", bot_profile={"id": "B0DOTS", "app_id": "A0DOTS"})
    extra.update(kw)
    return event(text, user=extra.pop("user", "U0DOTS"), **extra)


def from_muse(text, **kw):
    return event(text, app_id=kw.pop("app_id", "A0MUSE"), **kw)


def from_duet(text, **kw):
    return event(text, app_id=kw.pop("app_id", "A0DUET"), **kw)


class Checklist(unittest.TestCase):
    def test_documented_config_and_duet_dispatch(self):
        self.addCleanup(s.check_config, RAW)
        root = Path(__file__).resolve().parents[1]
        sample = (root / "docs/e2e-checklist.md").read_text(encoding="utf-8")
        settings = json.loads(sample.split("```json\n", 1)[1].split("```", 1)[0])
        base = json.loads((root / "service.example.json").read_text(encoding="utf-8-sig"))
        cfg = s.check_config({**base, **settings})
        duet = next(d for d in cfg["delegates"] if d["name"] == "Duet")
        for text, kind in (("[Duet] !task codex 複核", "task"), ("[Duet] !council 比較版本", "council"),
                           ("[Duet] 請 Codex 檢查摘要", "task"), ("請 Codex 檢查摘要", None)):
            payload = event(text, user=duet["user"], channel=cfg["channels"][0], app_id=duet["app"])
            payload.update(team_id=cfg["team"], api_app_id=cfg["app"])
            command = s.accept(payload, cfg)
            self.assertEqual(command and (command.kind, command.by), (kind, "Duet") if kind else None, text)


class SixAgentWorkflow(Base):
    def setUp(self):
        self.addCleanup(s.check_config, RAW)
        super().setUp()
        self.shared = self.root / "shared"
        self.shared.mkdir()
        self.cfg = dict(
            config(
                delegates=[DOTS, MUSE, DUET],
                acceptance_check=True,
                callback_origin=True,
                natural_language=True,
                share_folder=str(self.shared),
                mail_assistant=dict(delegate="Muse", address="muse@example.com", slack_site=SITE),
            ),
            ack_on_accept=False,
        )
        self.mailed = []
        self.flush()

    def flush(self):
        return share.flush(self.store, self.shared, self.now)

    def send_msg(self, payload):
        self.n += 1
        payload["event_id"] = f"EvE2E{self.n}"
        payload["event"]["ts"] = self.last = f"{self.now - 60 + self.n:.6f}"
        cmd = s.accept(payload, self.cfg)
        return cmd and self.store.ingest(cmd, self.cfg, self.now)

    def deliver(self):
        with self.store.tx() as db:
            db.execute("UPDATE outbox SET state='sent',sent_ts=printf('%d.000100',1999000000+id) WHERE state='pending'")

    def run_worker(self, worker, answer, status="done", reason=""):
        task, _ = self.store.claim(worker, self.now)
        self.assertIsNotNone(task, f"expected queued job for {worker}")
        prompt = self.store.prompt_for(task)
        self.now += 1
        self.store.finish(task, sw.Result(status, text=answer, reason=reason, seconds=1), self.now, cfg=self.cfg)
        return task, prompt

    def mail_step(self):
        def fake_send(n, link):
            self.mailed.append((n, link))
            return "sent", None
        return mail.step(self.store, self.cfg, self.now, fake_send)

    def test_muse_council_share_callback_and_revocation(self):
        self.send_msg(event("!remember [PROJ-04] 共同 API 回傳一律使用公制單位"))
        self.flush()
        self.assertIn("M0001", (self.shared / "shared-memory.txt").read_text(encoding="utf-8"))

        chair = self.send_msg(from_muse("[Muse] !council [PROJ-04] claude codex antigravity 評估 API 規格"))
        origin_ts = self.last
        self.flush()
        active_text = (self.shared / "recent-activity.txt").read_text(encoding="utf-8")
        self.assertIn("【目前進行中】", active_text)
        self.assertIn("JOB-0001｜排隊中｜Claude Code｜派工：Muse｜PROJ-04", active_text)
        self.assertIn("MAIL-0001｜回呼｜來源：Muse｜等待寄出", active_text)

        _, p1 = self.run_worker("claude", "建議採用公制單位 ms 與 MB。")
        _, p2 = self.run_worker("codex", "同意公制單位，補上錯誤碼格式。")
        _, p3 = self.run_worker("antigravity", "建議同時列出欄位單位與範例 JSON。")
        for prompt in (p1, p2, p3):
            self.assertIn("API 回傳一律使用公制單位", prompt)

        self.assertEqual(self.state(chair), "queued")
        self.run_worker("claude", "1. 共識：公制單位與欄位範例。\n2. 建議：定版為 v1。")
        self.deliver()
        self.flush()

        self.assertTrue(self.mail_step())
        handover = self.bodies()[-1]
        self.assertIn("（任務編號：JOB-0001、JOB-0002、JOB-0003、JOB-0004）", handover)
        self.assertIn("Claude Code、Codex、Antigravity、Claude Code（統整） 完成", handover)
        self.deliver()
        self.assertTrue(self.mail_step())
        self.assertEqual(len(self.mailed), 1)

        self.flush()
        waiting_text = (self.shared / "recent-activity.txt").read_text(encoding="utf-8")
        self.assertIn("MAIL-0001｜回呼｜來源：Muse｜等待回覆", waiting_text)

        reply = from_muse("[Muse] MAIL-0001｜已讀完討論統整，向你回報結論：定版 v1 並採用公制單位。",
                          thread_ts=origin_ts)
        self.assertEqual(self.send_msg(reply), "mail_answer")
        self.assertEqual(self.rows("SELECT count(*) FROM jobs WHERE role IS NULL"), [(0,)])
        self.flush()
        done_text = (self.shared / "recent-activity.txt").read_text(encoding="utf-8")
        self.assertIn("（目前沒有進行中的工作）", done_text)
        self.assertIn("定版為 v1", done_text)

        self.send_msg(event("!forget [PROJ-04] M0001", thread_ts=origin_ts))
        self.flush()
        self.assertNotIn("M0001", (self.shared / "shared-memory.txt").read_text(encoding="utf-8"))
        self.assertNotIn("定版為 v1", (self.shared / "recent-activity.txt").read_text(encoding="utf-8"))
        self.assertNotIn("定版為 v1", next(self.shared.glob(f"jobs/*/{chair}.txt")).read_text(encoding="utf-8"))

        self.send_msg(event("!task [PROJ-04] codex 再問一次", thread_ts=origin_ts))
        _, next_prompt = self.run_worker("codex", "收到")
        self.assertNotIn("定版為 v1", next_prompt)
        self.assertNotIn("API 回傳一律使用公制單位", next_prompt)

    def test_dots_multi_worker_single_final_callback(self):
        first = self.send_msg(from_dots("[Dots] 請 Codex 和 Antigravity 檢查這段設定"))
        self.assertEqual(first, "JOB-0001")
        self.run_worker("codex", "Codex 檢查完成：設定合理")
        self.assertNotIn("請原派工助手", self.bodies()[-1])

        self.run_worker("antigravity", "Antigravity 檢查完成：建議補上限說明")
        callbacks = [b for b in self.bodies() if "請原派工助手" in b]
        self.assertEqual(len(callbacks), 1)
        self.assertIn("↩️ 請原派工助手 <@U0DOTS>（Dots）讀取本串成果並向擁有者回報。", callbacks[0])

    def test_duet_acceptance_retry_and_memory_promotion(self):
        self.send_msg(from_duet("[Duet] !task codex 寫 add 函式。驗收：1. 有 add 函式 2. 附一個測試"))
        origin_ts = self.last
        self.run_worker("codex", "def add(a, b):\n    return a + b\n已附測試")
        self.assertNotIn("請原派工助手", self.bodies()[-1])

        self.run_worker("claude", "驗收結果：通過\n1. 符合｜有 add 函式｜def add(a, b):\n2. 符合｜附一個測試｜完整測試")
        body = self.bodies()[-1]
        self.assertIn("無法判斷", body)
        self.assertIn("↩️ 請原派工助手 **Duet** 讀取本串成果並向擁有者回報。", body)
        self.assertNotIn("<@U0OWNER>", body)

        self.send_msg(from_duet("[Duet] !task codex 補上測試。驗收：同上", thread_ts=origin_ts))
        self.run_worker(
            "codex",
            "def add(a, b):\n    return a + b\n\ndef test_add():\n    assert add(2, 3) == 5\n"
            "[記憶提議] 函式修改一律附最小單元測試",
        )
        self.run_worker("claude", "驗收結果：通過\n1. 符合｜有 add 函式｜def add(a, b):\n2. 符合｜附一個測試｜assert add(2, 3) == 5")
        self.assertIn("🟢", self.bodies()[-1])

        self.send_msg(event("!remember P0001 共同", thread_ts=origin_ts))
        self.flush()
        self.assertIn("函式修改一律附最小單元測試", (self.shared / "shared-memory.txt").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
