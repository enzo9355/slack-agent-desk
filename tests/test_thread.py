"""Plain questions from the owner, bare names in a thread, and the thread text a job gets to see."""
import unittest
from unittest.mock import Mock

import service as s
import service_thread as tt
import service_workers as sw
from tests.flow import Base
from tests.helpers import CFG as OFF, OWNER, PILOT, SCOUT, config, event, from_pilot, from_scout

ON = dict(config(thread_context=True), ack_on_accept=False)
ROOT = "1797572104.820419"


def kind(payload, cfg=ON):
    c = s.accept(payload, cfg)
    return c and (c.kind, c.members)


class PlainQuestions(unittest.TestCase):
    def test_the_owner_may_just_ask(self):
        for text in ("codex antigravity claude 你們都同意嗎?", "全部人都同意嗎?", "其他人?", "codex 你覺得呢",
                     "claude的寫法有點長，其他人覺得要怎麼改?"):
            self.assertEqual(kind(event(text, thread_ts=ROOT)), ("intent", ()), text)
        self.assertEqual(kind(event("codex/antigravity、claude 請確認這份")), ("task", ("codex", "antigravity", "claude")))

    def test_bare_names_only_inside_a_thread(self):
        self.assertEqual(kind(event("codex antigravity claude", thread_ts=ROOT)), ("task", ("codex", "antigravity", "claude")))
        self.assertEqual(kind(event("Scout codex?", thread_ts=ROOT)), ("task", ("codex",)))
        self.assertIsNone(kind(event("codex claude")))
        self.assertIsNone(kind(event("codex claude", thread_ts=ROOT), OFF))
        self.assertIsNone(kind(event("codex claude 今天的進度", thread_ts=ROOT)))

    def test_other_assistants_get_no_wider_net(self):
        for text in ("其他人?", "codex claude", "codex claude 你們都同意嗎?"):
            self.assertIsNone(kind(from_scout("[Scout] " + text, thread_ts=ROOT)), text)
            self.assertIsNone(kind(from_pilot("[Pilot] " + text, thread_ts=ROOT)), text)

    def test_talk_about_assistants_is_left_alone(self):
        for text in ("Codex 今天額度用完了", "好的謝謝", "明天早上十點開會，記得帶充電器。", "!status 可以嗎"):
            self.assertNotIn(kind(event(text, thread_ts=ROOT)), [("intent", ()), ("task", ("codex",))], text)

    def test_interpreter_names_only_configured_assistants(self):
        text = s.intent.brief(("codex",))
        self.assertIn("codex 你覺得呢", text)
        self.assertNotIn('"mail"', text)
        self.assertIn("叫 Pilot、也叫 飛飛，", s.intent.brief(("codex",), [("mail", ("Pilot", "飛飛"))]))


class ThreadText(Base):
    cfg = ON

    def said(self, ts, text, who=None, **kw):
        base = dict(ts=ts, text=text, user=OWNER, client_msg_id="x")
        if who:
            base = dict(ts=ts, text=text, user=who["user"], app_id=who["app"])
        return dict(base, **kw)

    def service(self, messages=(), **web):
        self.web = Mock()
        self.web.conversations_replies.return_value = dict(ok=True, messages=list(messages))
        self.web.conversations_replies.configure_mock(**web)
        return s.Service(ON, self.store, None, self.web, self.root / "stop", clock=lambda: self.now)

    def prompt(self, messages, text="codex antigravity claude", worker="codex", **web):
        self.assertTrue(self.send(text, thread_ts=ROOT).startswith("JOB-"))
        svc = self.service(messages, **web)
        task, _ = self.store.claim(worker, self.now)
        return self.store.prompt_for(task, svc.around(task))

    def test_first_message_and_replies_reach_the_job(self):
        text = self.prompt([
            self.said(ROOT, "我決定用這個版本。\n您好 &amp; 謝謝"),
            self.said("1797572105.000000", "[Scout] 我同意", SCOUT),
            self.said("1797572106.000000", "[Pilot] 可以", PILOT),
            self.said("1797572107.000000", "Agent Desk 的回覆", user=ON["bot_user"], app_id=ON["app"]),
            self.said("1797572108.000000", "陌生人", user="UOTHER"),
            self.said("1797572109.000000", "陌生 app", app_id="AOTHER"),
            self.said("1797572110.000000", "!remember claude 只給 Claude 的偏好"),
            self.said("1797572111.000000", "[Pilot] !remember pilot 私人提議", PILOT),
            self.said("1797572112.000000", "鑰匙 xoxb-123456789012-abcdefgh"),
            self.said("9999999999.000000", "以後的訊息")])
        for part in ("【串首｜使用者】\n我決定用這個版本。\n您好 & 謝謝", "【Scout】\n[Scout] 我同意", "[Pilot] 可以", "已遮蔽"):
            self.assertIn(part, text)
        for part in ("Agent Desk 的回覆", "陌生", "只給 Claude", "私人提議", "xoxb-", "以後的訊息"):
            self.assertNotIn(part, text)
        self.assertLess(text.index("串首"), text.index("--- 這次的任務"))

    def test_messages_that_became_jobs_stay_with_history(self):
        self.send("!task claude 只有 Claude 能看的題目", thread_ts=ROOT)
        earlier = self.rows("SELECT origin_ts FROM jobs")[0][0]
        task, _ = self.store.claim("claude", self.now)
        self.store.finish(task, sw.Result("done", text="ok"), self.now)      # never marked shareable
        text = self.prompt([self.said(ROOT, "開頭"), self.said(earlier, "!task claude 只有 Claude 能看的題目")])
        self.assertIn("開頭", text)
        self.assertNotIn("只有 Claude 能看的題目", text)

    def test_not_read_when_unneeded(self):
        svc = self.service()
        self.send("!task codex 新題目")
        self.assertEqual(svc.around(self.store.claim("codex", self.now)[0]), "")
        self.send("!task claude --fresh 不帶前文", thread_ts=ROOT)
        self.assertEqual(svc.around(self.store.claim("claude", self.now)[0]), "")
        self.send("!council claude codex --fresh 不帶前文", thread_ts="1797572200.000000")
        self.assertEqual(svc.around(self.rows("SELECT task FROM jobs WHERE role='chair'")[0][0]), "")
        self.web.conversations_replies.assert_not_called()

    def test_unreadable_thread_still_runs(self):
        text = self.prompt([], side_effect=TimeoutError)
        self.assertIn("讀不到同一個討論串", text)
        self.assertIn("--- 這次的任務", text)

    def test_size_limits_keep_the_first_message(self):
        messages = [self.said(ROOT, "開頭" + '"\\"' * 9000)]
        messages += [self.said(f"17975722{i:02d}.000000", f"第{i}則" + "長" * 3000) for i in range(40)]
        for worker in tt.BUDGET:
            text = tt.render(messages, set(), worker, ON, s.slack_text)
            self.assertLessEqual(tt.mem._cost(text, worker), tt.BUDGET[worker] + 60, worker)
            self.assertIn("【串首｜使用者】\n開頭", text)
            self.assertIn("第39則", text)

    def test_longest_antigravity_command_still_fits_windows(self):
        around = tt.render([self.said(ROOT, '"' * 9000)], set(), "antigravity", ON, s.slack_text)
        prompt = around + "\n\n" + "字" * 6000 + "歷" * 6000 + "記" * 5700
        argv = sw.argv_for("antigravity", r"C:\x\agy.exe", {}, 600)
        full, _ = sw.with_prompt("antigravity", argv, sw.brief("antigravity", "JOB-0001") + "\n\n" + prompt)
        self.assertLess(sw.command_units(full), 32767)


if __name__ == "__main__":
    unittest.main()
