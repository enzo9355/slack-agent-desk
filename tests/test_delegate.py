"""Offline tests for delegated dispatch. Off unless service.json lists and enables a delegate."""
import json
import tempfile
import time
import unittest
from pathlib import Path

import service as s
import service_memory as mem
import service_workers as sw
from tests.helpers import BRIDGE, CFG, PILOT, RAW, RELAY, SCOUT, event, from_pilot, from_scout

RELAY_FOOTER = "\n*已透過以下方式傳送* <@U0RELAYAPP|Relay>"


def cfg_with(**change):
    d = dict(SCOUT, per_hour=2, **change) if "per_hour" not in change else dict(SCOUT, **change)
    return dict(CFG, delegates=[s.check_delegate(d, CFG), s.check_delegate(PILOT, CFG)])


class Accept(unittest.TestCase):
    def test_off_by_default(self):
        raw = dict(RAW)
        raw.pop("delegates")
        self.addCleanup(s.check_config, RAW)            # restore the memory scopes of the other tests
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "service.json"
            plain.write_text(json.dumps(raw), encoding="utf-8")
            off = s.load_config(plain)
        self.assertEqual(off["delegates"], [])
        self.assertIsNone(s.accept(from_scout("!task claude 摘要"), off))
        self.assertIsNone(s.accept(from_pilot("[Pilot] !task claude 摘要"), off))
        self.assertIsNone(s.accept(from_scout("!task claude 摘要"), cfg_with(enabled=False)))
        self.assertIsNone(s.accept(from_scout("!task claude 摘要"), cfg_with(enabled="yes")))

    def test_enabled_delegate_may_only_start_work(self):
        cfg = cfg_with()
        c = s.accept(from_scout("!task claude 摘要"), cfg)
        self.assertEqual((c.kind, c.worker, c.by), ("task", "claude", "Scout"))
        self.assertEqual(s.accept(from_scout("!council 題目"), cfg).by, "Scout")
        for text in ("!remember 共同 x", "!forget M0001", "!memory", "!cancel JOB-0001",
                     "!status", "!project PROJ-04", "!task", "隨便說說"):
            self.assertIsNone(s.accept(from_scout(text), cfg), text)
        only_task = cfg_with(commands=["task"])
        self.assertIsNone(s.accept(from_scout("!council 題目"), only_task))

    def test_other_bots_and_shapes_are_still_refused(self):
        cfg = cfg_with()
        refused = [
            from_scout("!task claude x", app_id="AOTHER"),
            from_scout("!task claude x", user="UOTHER"),
            from_scout("!task claude x", bot_profile={"app_id": "AOTHER"}),
            from_scout("!task claude x", bot_profile="x"),
            from_scout("!task claude x", subtype="bot_message"),
            from_scout("!task claude x", edited={"ts": "1"}),
            from_scout("!task claude x", channel="COTHER"),
            event("!task claude x", user=CFG["bot_user"], bot_id="B0R", app_id=CFG["app"]),
        ]
        for payload in refused:
            self.assertIsNone(s.accept(payload, cfg), payload["event"])
        # The owner's own messages are unchanged.
        self.assertEqual(s.accept(event("!remember claude 偏好"), cfg).kind, "remember")

    def test_pilot_posts_through_the_owners_account_with_its_own_app(self):
        cfg = cfg_with()
        c = s.accept(from_pilot("[Pilot] !task claude 摘要今天的公告"), cfg)
        self.assertEqual((c.kind, c.worker, c.prompt, c.by), ("task", "claude", "摘要今天的公告", "Pilot"))
        self.assertEqual(s.accept(from_pilot("!council claude agy 題目"), cfg).by, "Pilot")
        self.assertIsNone(s.accept(from_pilot("[Pilot] !remember 共同 x"), cfg))
        self.assertIsNone(s.accept(from_pilot("[Pilot] Scout，請幫我驗證"), cfg))
        # Other apps that post as the owner stay refused.
        self.assertIsNone(s.accept(from_pilot("!task claude x", app_id="A0BRIDGE"), cfg))
        self.assertIsNone(s.accept(from_pilot("!task claude x", app_id="A0RELAY"), cfg))
        # Slack's "Sent using" footer is not part of the request.
        for footer in (" *已透過以下方式傳送* PilotApp", "\n\n*已透過以下方式傳送* PilotApp", "\n*Sent using* PilotApp "):
            c = s.accept(from_pilot("[Pilot] !task claude 用一句話介紹台北" + footer), cfg)
            self.assertEqual((c.worker, c.prompt), ("claude", "用一句話介紹台北"), footer)
        c = s.accept(from_pilot("[Pilot] !task claude 解釋 *Sent using* 這個標記的意思\n再舉個例子"), cfg)
        self.assertIn("*Sent using*", c.prompt)                     # only a trailing footer goes
        # The owner typing is unchanged: no label, no tag stripping, full commands.
        own = s.accept(event("!task claude x"), cfg)
        self.assertEqual((own.by, own.prompt), ("", "x"))
        self.assertIsNone(s.accept(event("[Pilot] !task claude x"), cfg))

    def test_only_its_own_tag_is_stripped(self):
        cfg = cfg_with()
        for text in ("[Pilot] !task claude x", "[整理] !task claude x", "[Scout進度] !task claude x"):
            self.assertIsNone(s.accept(from_scout(text), cfg), text)
        self.assertEqual(s.accept(from_scout("[Scout 派工] !task claude x"), cfg).prompt, "x")
        self.assertEqual(s.accept(from_scout("[scout dispatch] !task claude x"), cfg).prompt, "x")
        named = cfg_with(tags=["Scout", "偵察"])
        self.assertEqual(s.accept(from_scout("[偵察] !task claude x"), named).prompt, "x")

    def test_delegate_posting_as_owner_is_refused_with_bot_fields(self):
        cfg = cfg_with()
        self.assertIsNone(s.accept(from_pilot("!task claude x", bot_id="B0X"), cfg))
        self.assertIsNone(s.accept(from_pilot("!task claude x", bot_profile={"app_id": PILOT["app"]}), cfg))

    def test_config_is_checked(self):
        bad = [dict(SCOUT, user=CFG["bot_user"]), dict(SCOUT, app=CFG["app"]),
               dict(SCOUT, commands=["remember"]), dict(SCOUT, per_hour=100), dict(SCOUT, name=""),
               dict(SCOUT, app="bad"), dict(SCOUT, tags="Scout"), dict(SCOUT, tags=["a]b"]), dict(SCOUT, aliases=[""]),
               dict(SCOUT, name="Codex"), dict(SCOUT, aliases=["Claude Code"]), dict(SCOUT, aliases=["反重力"]),
               dict(SCOUT, direct_requests=True),                         # only for apps that post as the owner
               dict(PILOT, natural_only=True), dict(PILOT, direct_requests="yes"),
               dict(RELAY, direct_requests=True), dict(RELAY, memory_proposals=True, memory_scope="relay"),
               dict(name="X", user="U0X", app="A0X", memory_proposals=True)]
        for d in bad:
            with self.assertRaises(ValueError, msg=d):
                s.check_delegate(d, CFG)
        self.addCleanup(s.check_config, RAW)
        for scope in ("codex", "agy", "global", "shared", "Bad", "../x", "pilot"):
            with self.assertRaises(ValueError, msg=scope):
                s.check_config(dict(RAW, delegates=[dict(SCOUT, memory_scope=scope), PILOT]))
        for twice in ([SCOUT, SCOUT], [SCOUT, dict(SCOUT, name="Other", memory_scope="")], [SCOUT, dict(PILOT, name="Scout")]):
            with self.assertRaises(ValueError):
                s.check_config(dict(RAW, delegates=twice))

    def test_memory_scopes_follow_the_configuration(self):
        self.addCleanup(s.check_config, RAW)
        s.check_config(dict(RAW, delegates=[PILOT]))
        self.assertEqual(set(mem.ASSISTANTS), {"claude", "codex", "antigravity", "pilot"})
        self.assertIsNone(mem.scope_of("scout"))


class Relay(unittest.TestCase):
    """Several surfaces share one Slack app, and Slack cannot tell them apart, so the tag is required."""

    def relay(self, text, **kw):
        return s.accept(event(text, app_id=kw.pop("app_id", RELAY["app"]), **kw), CFG)

    def test_tagged_requests_dispatch(self):
        c = self.relay("[Relay] !task codex 摘要這份筆記" + RELAY_FOOTER)
        self.assertEqual((c.kind, c.worker, c.prompt, c.by), ("task", "codex", "摘要這份筆記", "Relay"))
        self.assertEqual(self.relay("[Relay 派工] !council claude agy 題目").by, "Relay")
        c = self.relay("[Relay] 請 Codex 檢查這份摘要" + RELAY_FOOTER)
        self.assertEqual((c.kind, c.worker, c.by), ("task", "codex", "Relay"))
        self.assertNotIn("傳送", c.prompt)
        c = self.relay("[relay] [PROJ-04] 請 Codex 檢查這份摘要")
        self.assertEqual((c.project, c.by), ("PROJ-04", "Relay"))
        self.assertEqual(self.relay("[Relay] 請 Codex 和 Claude 一起討論首頁設計").kind, "intent")

    def test_other_claude_sessions_stay_refused(self):
        for text in ("!task codex x", "請 Codex 檢查這份摘要", "叫他們三個一起討論首頁設計",
                     "[Claude] !task codex x", "[Claude 進度] 請 Codex 檢查這份摘要", "[Pilot] !task codex x",
                     "[Scout 派工] 請 Codex 檢查這份摘要", "[Relay進度] 請 Codex 檢查這份摘要",
                     "進度：[Relay] !task codex x", "PROJ-04 Agent Desk｜登入已恢復，請 Codex 檢查",
                     "> [Relay] !task codex x"):
            self.assertIsNone(self.relay(text + RELAY_FOOTER), text)

    def test_tag_grants_nothing_else(self):
        for text in ("!remember [PROJ-04] shared 測試", "!remember 共同 x", "!forget M0001", "!memory", "!status",
                     "!cancel JOB-0001", "!project PROJ-04", "收到，Codex 已完成", "隨便說說"):
            self.assertIsNone(self.relay("[Relay] " + text), text)
        ask = "[Relay] !task codex x"
        for extra in (dict(user="UOTHER"), dict(bot_id="B0X"), dict(bot_profile={"app_id": RELAY["app"]}),
                      dict(edited={"ts": "1"}), dict(channel="COTHER"), dict(subtype="bot_message"),
                      dict(subtype="thread_broadcast", thread_ts="1700000050.000100"), dict(app_id="AOTHER")):
            self.assertIsNone(self.relay(ask, **extra), extra)
        # The tag typed by the owner or sent through another app is not Relay.
        self.assertIsNone(s.accept(event(ask), CFG))
        self.assertIsNone(self.relay(ask, app_id=BRIDGE["app"]))

    def test_owner_naming_a_delegate_does_not_reach_the_cli_of_a_similar_name(self):
        self.assertIsNone(s.accept(event("請 Claude Relay 幫我整理明天的行程"), CFG))
        self.assertEqual(s.accept(event("請 Claude 幫我整理明天的行程"), CFG).worker, "claude")
        c = s.accept(event("請 Claude Relay 和 Codex 各自回覆收到"), CFG)
        self.assertEqual((c.kind, c.members), ("task", ("codex",)))


class Ingest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = s.Store(Path(tmp.name) / "q.sqlite")
        self.now = time.time()
        self.cfg = cfg_with()
        self.n = 0

    def send(self, payload_fn, text, **kw):
        self.n += 1
        c = s.accept(payload_fn(text, eid=f"Ev{self.n}", ts=f"{self.now + self.n:.6f}", **kw), self.cfg)
        return self.store.ingest(c, self.cfg, self.now)

    def outbox(self):
        with self.store.tx() as db:
            return [r[0] for r in db.execute("SELECT body FROM outbox ORDER BY id")]

    def test_hourly_limit_and_label(self):
        task = self.send(from_scout, "!task claude 第一件")
        self.assertEqual(task, "JOB-0001")
        self.assertEqual(self.send(from_scout, "!council 第二件"), "JOB-0004")     # one discussion = one
        self.assertEqual(self.send(from_scout, "!task claude 第三件"), "rejected")
        self.assertIn("達到上限 2 件", self.outbox()[-1])
        self.assertEqual(self.send(event, "!task claude 擁有者不受限"), "JOB-0005")
        with self.store.tx() as db:
            rows = db.execute("SELECT task,delegate FROM jobs ORDER BY seq").fetchall()
        self.assertEqual([r[1] for r in rows], ["Scout"] * 4 + [None])
        t, _ = self.store.claim("claude", self.now)
        self.store.finish(t, sw.Result("done", text="摘要好了", seconds=1), self.now)
        self.assertIn("｜Claude Code｜Scout 派工｜完成", self.outbox()[-1])


if __name__ == "__main__":
    unittest.main()
