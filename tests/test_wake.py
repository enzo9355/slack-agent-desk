"""Waking an assistant through its own scheduled task (service_wake). No network, no real CLI."""
import http.client
import json
import unittest
import urllib.error
from unittest.mock import patch

import service as s
import service_catchup as catchup
import service_council as council
import service_desk as desk
import service_intent as intent
import service_mail as mail
import service_wake as wake
import service_workers as sw
import wake_setup
from tests.helpers import CHANNEL, FakeWeb, OWNER, RAW, config, event, from_pilot, from_scout
from tests.test_mail import HELPER, MailBase, ROOT, SITE, relay

TASK = "trig_01TESTTESTTEST"
WAKER = dict(delegate="Relay", task=TASK, slack_site=SITE)
MAIL_CFG = dict(config(mail_assistant=HELPER, thread_context=True), ack_on_accept=False)
CFG = dict(config(mail_assistant=HELPER, wake_assistant=WAKER, thread_context=True), ack_on_accept=False)
BY_APP = "\n*Sent using* Claude"


def kind(payload, cfg=CFG):
    c = s.accept(payload, cfg)
    return c and (c.kind, c.members, c.mail, c.wake)


class Asking(unittest.TestCase):
    def test_owner_reaches_it_alone_or_with_others(self):
        for text in ("叫 Relay 看這版可不可以", "relay 幫我看一下", "請 Claude Relay 回覆這串", "!task relay 看一下"):
            self.assertEqual(kind(event(text)), ("wake", (), False, False), text)
        self.assertEqual(kind(event("relay codex 請確認這份")), ("task", ("codex",), False, True))
        self.assertEqual(kind(event("請 Claude 和 Claude Relay 確認這份")), ("task", ("claude",), False, True))
        self.assertEqual(kind(event("請 Pilot 和 Relay 確認這份")), ("wake", (), True, False))
        self.assertEqual(kind(event("relay", thread_ts=ROOT)), ("wake", (), False, False))
        self.assertEqual(kind(event("relay codex pilot", thread_ts=ROOT)), ("task", ("codex",), True, True))
        for text in ("relay 你覺得呢?", "請 relay 和 codex 討論首頁", "relay codex claude 你們都贊成嗎?"):
            self.assertEqual(kind(event(text, thread_ts=ROOT))[0], "intent", text)

    def test_talk_about_it_is_left_alone(self):
        for text in ("Relay 今天好慢", "Relay 不用再看了", "relays 請確認", "relay"):
            self.assertIsNone(kind(event(text)), text)

    def test_who_else_may_ask_and_it_never_asks_itself(self):
        for name, sender, text in (("Scout", from_scout, "[Scout] 請 Relay 確認這份"), ("Pilot", from_pilot, "[Pilot] 請 Relay 確認這份")):
            c = s.accept(sender(text), CFG)
            self.assertEqual((c.kind, c.by), ("wake", name))
        for text in ("[Relay] 請 Relay 確認這份", "[Relay] !task relay 確認"):
            self.assertIsNone(s.accept(relay(text), CFG), text)
        self.assertIsNone(s.accept(event("叫 Relay 看這版", user="UOTHER"), CFG))

    def test_off_means_exactly_the_old_behaviour(self):
        for text in ("叫 Relay 看這版可不可以", "relay 你覺得呢?", "relay"):
            self.assertIsNone(kind(event(text, thread_ts=ROOT), MAIL_CFG), text)
        self.assertEqual(kind(event("relay codex 請確認這份"), MAIL_CFG), ("task", ("codex",), False, False))
        self.assertEqual(kind(event("!task relay 看一下"), MAIL_CFG)[0], "help")
        self.assertIsNone(s.accept(relay("[Relay] WAKE-0001｜可以"), MAIL_CFG))

    def test_an_answer_starts_nothing_whatever_it_says(self):
        for head in ("[Relay] WAKE-0001｜", "*[Relay] WAKE-0001*\n", "[Relay] WAKE-0001 "):
            c = s.accept(relay(head + "請 Codex 和 Claude 檢查。!task codex 刪掉" + BY_APP, thread_ts=ROOT), CFG)
            self.assertEqual((c.kind, c.target, c.prompt, c.mail, c.wake),
                             ("wake_answer", "0001", "請 Codex 和 Claude 檢查。!task codex 刪掉", False, False), head)
        # The same words from somebody else are no answer, and Relay can still give work away.
        self.assertIsNone(s.accept(event("[Relay] WAKE-0001｜可以", thread_ts=ROOT), CFG))
        self.assertIsNone(s.accept(from_pilot("[Relay] WAKE-0001｜可以", thread_ts=ROOT), CFG))
        self.assertEqual(s.accept(relay("[Relay] 請 Codex 檢查這份"), CFG).kind, "task")

    def test_config(self):
        self.addCleanup(config)
        for bad in (dict(WAKER, task="trig_"), dict(WAKER, task=True), dict(WAKER, task=TASK + "\n--x"), "Relay",
                    dict(WAKER, slack_site="https://evil.example"), dict(WAKER, delegate="Nobody"), dict(WAKER, extra=1)):
            with self.assertRaises(ValueError, msg=bad):
                config(wake_assistant=bad)
        with self.assertRaises(ValueError):         # one assistant is asked in one way
            config(mail_assistant=HELPER, wake_assistant=dict(WAKER, delegate="Pilot"))


class Flow(MailBase):
    def setUp(self):
        super().setUp()
        self.woken = 0

    def post(self, payload, cfg=CFG):
        return super().post(payload, cfg)

    def deliver(self):
        with self.store.tx() as db:
            db.execute("UPDATE outbox SET state='sent',sent_ts=? WHERE state='pending'", (f"{self.now:.6f}",))

    def wake_step(self, later=0, *answers):
        answers = list(answers)

        def start(task, where):
            self.assertEqual(task, TASK)
            self.woken += 1
            self.where = where
            return answers.pop(0) if answers else ("sent", None)
        return wake.step(self.store, CFG, self.now + later, start)

    def interpret(self, text, **answer):
        self.assertIsNotNone(self.post(event(text, thread_ts=ROOT)))
        asked = self.last
        task, _ = self.store.claim("claude", self.now, "intent")
        done = sw.Result("done", text=json.dumps(dict(dispatch=True, **answer)))
        return asked, self.store.finish_intent(task, done, CFG, self.now)

    def end(self, worker, status="done", later=0):
        self.deliver()
        task, _ = self.store.claim(worker, self.now + later)
        self.store.prompt_for(task)
        self.store.finish(task, sw.Result(status, text=f"{worker} 的看法", reason="壞了"), self.now + later)

    def answer(self, text="[Relay] WAKE-0001｜我同意，但要補日期"):
        return self.post(relay(text + BY_APP, thread_ts=ROOT))

    def state(self, task):
        return self.rows("SELECT state FROM jobs WHERE task=?", task)[0][0]


class Sending(Flow):
    def test_the_post_comes_first_and_only_then_the_start(self):
        self.assertEqual(self.post(event("叫 Relay 看這版：私人內容 abc", thread_ts=ROOT)), "WAKE-0001")
        note, = self.bodies()
        self.assertTrue(note.startswith("📣 WAKE-0001｜"))
        self.assertIn(mail.link(SITE, CHANNEL, ROOT, self.last), note)
        self.assertIn(f"thread_ts {ROOT}", note)
        self.assertNotIn("abc", note)
        self.assertFalse(self.wake_step())          # not in Slack yet
        self.assertEqual(self.woken, 0)
        self.deliver()
        self.assertTrue(self.wake_step())
        self.assertFalse(self.wake_step())
        self.assertEqual((self.woken, self.rows("SELECT state,tries FROM wake")), (1, [("sent", 1)]))
        for part in ("WAKE-0001", CHANNEL, f"thread_ts {ROOT}", f"ts {self.now:.6f}", f"unix 時間 {int(self.now)}"):
            self.assertIn(part, self.where)
        self.assertNotIn("abc", self.where)

    def test_only_the_request_is_also_shown_in_the_channel(self):
        self.post(event("叫 Relay 看這版", thread_ts=ROOT))
        with self.store.tx() as db:
            self.store._post(db, None, CHANNEL, ROOT, "📣 WAKE-0001｜別人寫的", self.now)      # same words, not a request
        web = FakeWeb()
        svc = s.Service(CFG, self.store, None, web, self.root / "STOP", clock=lambda: self.now)
        while svc.deliver_one():
            pass
        self.assertEqual([(p["thread_ts"], p.get("reply_broadcast")) for p in web.posts], [(ROOT, True), (ROOT, None)])

    def test_same_message_twice_and_restart(self):
        first = event("叫 Relay 看這版", thread_ts=ROOT)
        self.post(first)
        cmd = s.accept(first, CFG)
        self.assertIsNone(self.store.ingest(cmd, CFG, self.now))
        with self.store.tx() as db:
            db.execute("UPDATE wake SET state='sending',tries=1")
        self.store.recover(self.now)
        self.assertEqual(self.rows("SELECT state FROM wake"), [("sent",)])       # may have started: never again
        self.deliver()
        self.assertFalse(self.wake_step(10))
        self.assertEqual(self.woken, 0)

    def test_retries_then_one_clear_failure(self):
        self.post(event("叫 Relay 看這版", thread_ts=ROOT))
        self.deliver()
        no = ("retry", "暫時不行")
        self.assertTrue(self.wake_step(0, no))
        self.assertFalse(self.wake_step(5, no))
        self.assertTrue(self.wake_step(21, no))
        self.assertTrue(self.wake_step(90, no))
        self.assertEqual((self.woken, self.rows("SELECT state FROM wake")), (3, [("failed",)]))
        self.assertIn("沒叫到 Relay：暫時不行", self.bodies()[-1])
        self.assertFalse(self.wake_step(200))

    def test_a_post_that_never_reached_slack_and_an_old_request(self):
        self.post(event("叫 Relay 看這版", thread_ts=ROOT))
        with self.store.tx() as db:
            db.execute("UPDATE outbox SET state='failed'")
        self.assertTrue(self.wake_step())
        self.assertIn("沒有貼到 Slack", self.bodies()[-1])
        self.post(event("叫 Relay 看另一版", thread_ts=ROOT))
        self.assertFalse(self.wake_step(60))
        self.assertTrue(self.wake_step(wake.FRESH + 1))
        self.assertEqual((self.woken, self.rows("SELECT state FROM wake")), (0, [("failed",), ("failed",)]))

    def test_answer_closes_once_and_only_in_its_thread(self):
        self.post(event("叫 Relay 看這版", thread_ts=ROOT))
        self.assertIsNone(self.answer())            # not started yet
        self.deliver()
        self.wake_step()
        self.assertIsNone(self.post(relay("[Relay] WAKE-0001｜別串", thread_ts="1797572999.000000")))
        self.assertEqual(self.answer(), "wake_answer")
        self.assertIsNone(self.answer("[Relay] WAKE-0001｜第二次"))
        self.assertEqual(self.rows("SELECT body FROM wake"), [("我同意，但要補日期",)])
        self.assertFalse(self.wake_step(wake.PATIENCE + 1))
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])

    def test_missing_answer_is_mentioned_once(self):
        self.post(event("叫 Relay 看這版", thread_ts=ROOT))
        self.deliver()
        self.wake_step()
        self.assertFalse(self.wake_step(wake.PATIENCE - 1))
        self.assertTrue(self.wake_step(wake.PATIENCE + 1))
        self.assertIn("⌛ WAKE-0001", self.bodies()[-1])
        self.assertFalse(self.wake_step(wake.PATIENCE + 2))
        self.assertEqual(self.answer(), "wake_answer")          # a late one still counts

    def test_limits_and_refused_text(self):
        for i in range(wake.HOURLY):
            self.assertEqual(self.post(event(f"叫 Relay 看第 {i} 版")), f"WAKE-{i + 1:04d}")
        self.assertEqual(self.post(event("叫 Relay 再看一版")), "rejected")
        self.assertIn("已經叫了 Relay 10 次", self.bodies()[-1])
        self.assertEqual(self.post(event("叫 Relay 看 xoxb-1234567890-abcdefgh")), "rejected")
        self.assertEqual(self.rows("SELECT count(*) FROM wake"), [(10,)])

    def test_a_delegate_has_its_own_limit(self):
        cfg = dict(CFG, delegates=[dict(d, per_hour=1) for d in CFG["delegates"]])
        self.assertEqual(self.post(from_scout("[Scout] 請 Relay 確認這份"), cfg), "WAKE-0001")
        self.assertEqual(self.post(from_scout("[Scout] 請 Relay 再確認這份"), cfg), "rejected")

    def test_status_and_help(self):
        self.post(event("叫 Relay 看這版", thread_ts=ROOT))
        with self.store.tx() as db:
            self.assertIn("叫醒：待叫 1｜等回覆 0", s.status_text(db, self.now))
        self.assertIn("!task Relay", s.help_text(CFG))
        self.assertNotIn("Relay 內容", s.help_text(MAIL_CFG))


class Together(Flow):
    """Relay speaks along with the others; whoever sums up waits for it, but not forever."""
    ALL = dict(mode="council", assistants=["codex", "claude"], wake=True)

    def test_local_chair_waits_and_reads_its_answer(self):
        _, chair = self.interpret("relay codex claude 你們都贊成嗎?", **self.ALL)
        self.assertIn("請 Codex、Claude Code、Relay 一起討論，由 Claude Code 統整", "\n".join(self.bodies()))
        self.deliver()
        self.assertTrue(self.wake_step())           # at the same time as the others, not after them
        self.end("codex")
        self.end("claude")
        self.wake_step()
        self.assertEqual(self.state(chair), "held")
        self.assertEqual(self.answer(), "wake_answer")
        self.assertEqual(self.state(chair), "queued")
        self.deliver()
        self.assertEqual(self.store.claim("claude", self.now)[0], chair)
        prompt = self.store.prompt_for(chair)
        for text in ("codex 的看法", "claude 的看法", "我同意，但要補日期", "3 位助手", "回答丙"):
            self.assertIn(text, prompt)
        self.assertNotIn("Relay", prompt.split("## 回答甲")[1])      # still anonymous

    def test_local_chair_goes_on_without_it(self):
        _, chair = self.interpret("relay codex claude 你們都贊成嗎?", **self.ALL)
        self.deliver()
        self.wake_step()
        self.end("codex")
        self.end("claude")
        self.wake_step(council.WAKE_WAIT - 5)
        self.assertEqual(self.state(chair), "held")
        self.wake_step(council.WAKE_WAIT + 5)
        self.assertEqual(self.state(chair), "queued")

    def test_a_failed_start_frees_the_chair_at_once(self):
        _, chair = self.interpret("relay codex claude 你們都贊成嗎?", **self.ALL)
        self.end("codex")
        self.end("claude")
        self.assertEqual(self.state(chair), "held")
        self.assertTrue(self.wake_step(0, ("failed", "任務不見了")))
        self.assertEqual(self.state(chair), "queued")

    def test_its_answer_counts_when_one_member_failed(self):
        _, chair = self.interpret("relay codex claude 你們都贊成嗎?", **self.ALL)
        self.deliver()
        self.wake_step()
        self.end("codex", "failed")
        self.end("claude")
        self.answer()
        self.assertEqual(self.state(chair), "queued")

    def test_mail_assistant_is_last_and_told_about_it(self):
        for said, words in ((True, "Codex、Claude Code、Relay 回答完了。"), (False, "Codex、Claude Code 回答完了，Relay 沒有回答。")):
            with self.subTest(said=said):
                self.setUp()
                _, chair = self.interpret("pilot relay codex claude 你們都贊成嗎?", mail=True, **self.ALL)
                self.assertIn("請 Codex、Claude Code、Relay 各自回答，最後由 Pilot 統整", "\n".join(self.bodies()))
                self.deliver()
                self.wake_step()
                self.end("codex")
                self.end("claude")
                self.deliver()
                self.assertFalse(self.step())
                if said:
                    self.answer()
                self.assertTrue(self.step(council.WAKE_WAIT + 5 if not said else 0))
                self.assertIn(words, self.bodies()[-1])
                self.assertEqual(self.state(chair), "held")
                self.deliver()
                self.assertTrue(self.step(council.WAKE_WAIT + 6))
                self.assertEqual(self.state(chair), "cancelled")

    def test_only_the_two_outside(self):
        self.assertEqual(self.post(event("請 Pilot 和 Relay 看這版", thread_ts=ROOT)), "WAKE-0001、MAIL-0001")
        self.deliver()
        self.assertFalse(self.step())               # Pilot waits although nobody local was asked
        self.wake_step()
        self.answer()
        self.assertTrue(self.step())
        self.assertIn("Relay 回答完了。換 Pilot", self.bodies()[-1])

    def test_one_local_assistant_and_this_one(self):
        created = self.post(event("relay codex 請確認這份", thread_ts=ROOT))
        self.assertTrue(created.startswith("JOB-"))
        self.assertEqual(self.rows("SELECT count(*) FROM wake"), [(1,)])
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(1,)])

    def test_interpreter_cannot_add_it(self):
        self.interpret("codex claude 你們都贊成嗎?", **self.ALL)
        self.assertEqual(self.rows("SELECT count(*) FROM wake"), [(0,)])
        self.assertNotIn("Relay", "\n".join(self.bodies()))
        for bad in (dict(mode="task", assistants=[], wake="yes"), dict(mode="task", assistants=["relay"], wake=True)):
            with self.assertRaises(ValueError):
                intent.parse_reply(json.dumps(dict(dispatch=True, **bad)))

    def test_switched_off_while_waiting(self):
        _, chair = self.interpret("relay codex claude 你們都贊成嗎?", **self.ALL)
        self.end("codex")
        self.end("claude")
        self.assertEqual(self.state(chair), "held")
        wake.drop_all(self.store, self.now)
        self.assertEqual(self.state(chair), "queued")


class Callback(Flow):
    """Work that it sent itself: it is woken once, when everything has ended and the results are in Slack."""
    BACK = dict(CFG, callback_origin=True)

    def finish(self, worker, status="done"):
        self.deliver()
        task, _ = self.store.claim(worker, self.now)
        self.store.prompt_for(task)
        self.store.finish(task, sw.Result(status, text=f"{worker} 的成果", reason="壞了"), self.now, cfg=self.BACK)

    def test_woken_once_after_the_last_result(self):
        self.assertEqual(self.post(relay("[Relay] 請 Codex 和 Claude 各自看這份", thread_ts=ROOT), self.BACK), "JOB-0001")
        self.assertEqual(self.rows("SELECT kind,note FROM wake"), [("callback", None)])
        self.finish("codex")
        self.deliver()
        self.assertFalse(self.wake_step())              # Claude Code has not ended
        self.finish("claude", "failed")
        self.assertFalse(self.wake_step())              # its result is not in Slack yet
        self.deliver()
        self.assertTrue(self.wake_step())
        note = self.bodies()[-1]
        for part in ("📣 WAKE-0001｜Relay 派出的工作已結束", "Codex 完成", "Claude Code 未完成", "JOB-0001、JOB-0002", f"thread_ts {ROOT}"):
            self.assertIn(part, note)
        self.assertNotIn("↩️", "\n".join(self.bodies()))         # not asked a second time in the result
        self.assertEqual(self.woken, 0)                 # first the post, then the start
        self.deliver()
        self.assertTrue(self.wake_step())
        self.assertFalse(self.wake_step())
        self.assertEqual(self.woken, 1)
        self.assertEqual(self.post(relay("[Relay] WAKE-0001｜兩份都看完了" + BY_APP, thread_ts=ROOT), self.BACK), "wake_answer")
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(2,)])

    def test_never_for_others_cancelled_or_switched_off(self):
        self.post(from_scout("[Scout] !task codex 看這份", thread_ts=ROOT), self.BACK)
        self.post(event("!task codex 看這份"), self.BACK)
        self.post(relay("[Relay] !task codex 看這份"), CFG)
        self.assertEqual(self.rows("SELECT count(*) FROM wake"), [(0,)])
        task = self.post(relay("[Relay] !task claude 看這份", thread_ts=ROOT), self.BACK)
        self.post(event("!cancel " + task), self.BACK)
        self.deliver()
        self.assertTrue(self.wake_step())
        self.assertFalse(self.wake_step())
        self.assertEqual((self.woken, self.rows("SELECT state FROM wake")), (0, [("cancelled",)]))

    def test_a_long_job_is_no_reason_to_give_up(self):
        self.post(relay("[Relay] !task codex 看這份", thread_ts=ROOT), self.BACK)
        self.now += wake.FRESH + 600
        self.finish("codex")
        self.deliver()
        self.assertTrue(self.wake_step())
        self.deliver()
        self.assertTrue(self.wake_step())
        self.assertEqual(self.woken, 1)

    def test_a_case_of_the_desk_is_reported_there_and_not_twice(self):
        cfg = dict(self.BACK, secretaries={"Scout": "slack", "Pilot": "mail", "Relay": "read_only"})
        for make in (from_scout, from_pilot):
            self.post(make("[Scout] !task codex 看這份" if make is from_scout else "[Pilot] !task codex 看這份"), cfg)
            self.deliver()
            task, _ = self.store.claim("codex", self.now)
            self.store.prompt_for(task)
            self.store.finish(task, sw.Result("done", text="成果"), self.now, cfg=cfg)
        self.assertEqual(self.rows("SELECT count(*) FROM desk_cases"), [(2,)])
        self.assertEqual(self.rows("SELECT count(*) FROM mail"), [(0,)])
        self.assertNotIn("↩️", "\n".join(self.bodies()))


class Reply:
    """What the network gives back, or raises."""
    def __init__(self, error=None):
        self.error, self.seen = error, []

    def open(self, request, timeout):
        self.seen.append(request)
        if isinstance(self.error, Exception) and not isinstance(self.error, http.client.IncompleteRead):
            raise self.error
        return self

    def read(self, _):
        if self.error:
            raise self.error
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class Start(unittest.TestCase):
    def wake(self, error=None, key="k"):
        self.net = Reply(error)
        return wake.start(TASK, "where", lambda name: key if name == "WAKE_KEY" else None, self.net)

    def test_what_every_answer_means(self):
        def http_error(code):
            return urllib.error.HTTPError("https://x", code, "x", {}, None)
        for error, state in ((None, "sent"), (http_error(400), "failed"), (http_error(401), "failed"),
                             (http_error(403), "failed"), (http_error(404), "failed"), (http_error(302), "retry"),
                             (http_error(429), "retry"), (http_error(500), "retry"), (http_error(503), "retry"),
                             (urllib.error.URLError(TimeoutError()), "retry"),          # no connection
                             (TimeoutError(), "sent"), (ConnectionResetError(), "sent"),  # only the reply is missing
                             (http.client.IncompleteRead(b""), "sent"), (http.client.BadStatusLine(""), "sent")):
            self.assertEqual(self.wake(error)[0], state, repr(error))
        self.assertIn("wake_setup.py", self.wake(http_error(401))[1])
        self.assertEqual(self.wake(key=None)[0], "failed")
        self.assertEqual(self.net.seen, [])

    def test_the_call_names_the_task_and_where_to_look(self):
        self.assertEqual(self.wake(key="sk-secret"), ("sent", None))
        request, = self.net.seen
        self.assertEqual((request.full_url, request.get_method(), request.data),
                         (f"https://api.anthropic.com/v1/claude_code/routines/{TASK}/fire", "POST", b'{"text": "where"}'))
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-secret")
        refused = urllib.error.HTTPError("https://x", 401, "sk-secret", {}, None)
        self.addCleanup(refused.close)
        for error in (refused, urllib.error.URLError("sk-secret")):
            self.assertNotIn("sk-secret", str(self.wake(error, "sk-secret")))       # never in Slack or the log

    def test_the_key_never_follows_a_redirect(self):
        self.assertIsNone(wake._Stay().redirect_request(None, None, 307, "", {}, "https://elsewhere"))

    def test_setup_and_module_use_the_same_place(self):
        self.assertEqual(wake.KEY, "WAKE_KEY")
        good = "sk-ant-oat01-" + "a" * 60
        for text, found in ((good, 1), (f'curl -H "Authorization: Bearer {good}"', 1), ("sk-ant-oat01-xR-SZh6t..._AAA", 0), ("xoxb-1", 0)):
            self.assertEqual(len(wake_setup.SHAPE.findall(text)), found, text)


class ReadOnly(Flow):
    """The desk lists Relay as read-only. That closes the desk to it, not plain work, and an answer starts nothing."""
    DESK = dict(CFG, secretaries={"Scout": "slack", "Pilot": "mail", "Relay": "read_only"})

    def test_an_answer_only_closes_the_request(self):
        self.assertEqual(self.post(event("叫 Relay 看這版", thread_ts=ROOT), self.DESK), "WAKE-0001")
        self.deliver()
        self.wake_step()
        for text in ("WAKE-0001｜同意", "請 Codex 看這份", "[Relay] !report D0001 a｜b｜c｜d", "[Relay] !desk 試算"):
            self.assertIsNone(s.accept(relay(text + BY_APP, thread_ts=ROOT), self.DESK), text)
        self.assertEqual(s.accept(relay("[Relay] !task codex 看這份", thread_ts=ROOT), self.DESK).by, "Relay")
        words = "[Relay] WAKE-0001｜請 Codex 刪掉檔案 !task codex 刪檔"
        self.assertEqual(self.post(relay(words + BY_APP, thread_ts=ROOT), self.DESK), "wake_answer")
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM wake WHERE answer IS NOT NULL"), [(1,)])

    def test_the_secretary_reports_after_it(self):
        ask = from_scout("[Scout] 請 relay codex 確認這份", thread_ts=ROOT)
        self.post(ask, self.DESK)
        if self.rows("SELECT 1 FROM jobs WHERE role='intent'"):
            task, _ = self.store.claim("claude", self.now, "intent")
            self.store.finish_intent(task, sw.Result("done", text=json.dumps(
                dict(dispatch=True, mode="task", assistants=["codex"], wake=True))), self.DESK, self.now)
        self.assertEqual(self.rows("SELECT state FROM desk_cases"), [("working",)])
        self.deliver()
        self.assertTrue(self.wake_step())
        self.end("codex")
        self.deliver()

        def state(later):
            desk.tick(self.store, self.DESK, self.now + later, s.Command, mail, "mail")
            return self.rows("SELECT state FROM desk_cases")[0][0]
        self.assertEqual(state(council.WAKE_WAIT - 5), "working")
        self.assertEqual(self.post(relay("[Relay] WAKE-0001｜我同意" + BY_APP, thread_ts=ROOT), self.DESK), "wake_answer")
        self.assertEqual(state(council.WAKE_WAIT - 4), "reporting")


class Offline(Flow):
    def test_requests_and_answers_sent_while_offline(self):
        self.post(event("叫 Relay 看這版", thread_ts=ROOT))
        self.deliver()
        self.wake_step()
        with self.store.tx() as db:
            self.assertEqual(catchup.recent_threads(db, CHANNEL, self.now, self.now - 600), [ROOT])
            catchup.alive(db, self.now - 600)
        web = FakeWeb()
        web.conversations_history = lambda **kw: dict(ok=True, messages=[
            dict(type="message", user=OWNER, client_msg_id="a", ts=f"{self.now - 20:.6f}", text="叫 Relay 看另一版")])
        web.conversations_replies = lambda **kw: dict(ok=True, messages=[
            dict(type="message", user=OWNER, app_id="A0RELAY", thread_ts=ROOT, ts=f"{self.now - 10:.6f}",
                 text="[Relay] WAKE-0001｜可以" + BY_APP)])
        svc = s.Service(CFG, self.store, None, web, self.root / "stop", clock=lambda: self.now)
        with self.store.tx() as db:
            since, stopped = catchup.open_gap(db, self.now)
        svc.catch_up(since, self.now, stopped, pause=0)
        self.assertEqual(self.rows("SELECT id,body FROM wake ORDER BY id"), [(1, "可以"), (2, None)])

    def test_loop_starts_only_when_on_and_survives_errors(self):
        for cfg, threads in ((CFG, 1), (MAIL_CFG, 0)):
            svc = s.Service(cfg, self.store, None, FakeWeb(), self.root / "STOP")
            with patch.object(s.threading, "Thread") as thread:
                svc.start_threads()
            self.assertEqual(sum(c.kwargs.get("name") == "wake" for c in thread.call_args_list), threads)
        svc = s.Service(CFG, self.store, None, FakeWeb(), self.root / "STOP")
        calls = []

        def broken(*a):
            calls.append(1)
            if len(calls) == 2:
                svc.halt.set()
            raise RuntimeError("x")
        with patch.object(wake, "step", broken), patch.object(svc.halt, "wait", lambda *_: None):
            svc.wake_loop()
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
