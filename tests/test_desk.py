"""End-to-end store checks with real parsing and a temporary DB. No external calls."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import service as s
import service_desk as desk
import service_progress as progress
import service_workers as sw
from tests.helpers import event, from_scout, from_pilot, config, CHANNEL
from tests.test_mail import ON, relay, HELPER
import service_mail as mailer

MODES = {"Scout": "slack", "Pilot": "mail", "Relay": "read_only"}
SEND = {"Scout": from_scout, "Pilot": from_pilot, "Relay": relay}
TABLE = "mail"
MAILCFG = ON
PROJECT = "PROJ-04"
OTHER = "PROJ-05"
ROOT = "1788888000.000001"
SECOND = "1788888001.000002"
FINAL = "總額36｜12×3｜無｜交付"
WHO = "Scout"


class Desk(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = s.Store(Path(tmp.name) / "q.sqlite")
        self.cfg = dict(ON, secretaries=MODES, ack_on_accept=False)
        self.now = 1788888020
        self.i = 0

    def at(self):
        self.i += 1
        return f"{self.now - 1 + self.i/1000:.6f}"

    def packet(self, text, who="", thread=ROOT, **kw):
        ts = kw.pop("ts", None) or self.at()
        return SEND.get(who, event)(text, ts=ts, eid=f"Ev{self.i}", thread_ts=thread, **kw)

    def send(self, text, who="", thread=ROOT, **kw):
        payload = self.packet(text, who, thread, **kw)
        cmd = s.accept(payload, self.cfg)
        return self.store.ingest(cmd, self.cfg, self.now) if cmd else None

    def rows(self, sql, *args):
        with self.store.tx() as db:
            return list(db.execute(sql, args))

    def first(self, sql, *args):
        return self.rows(sql, *args)[0][0]

    def tick(self):
        desk.tick(self.store, self.cfg, self.now, s.Command, mailer, TABLE)

    def drain(self):
        posts = []
        while message := self.store.next_message(self.now):
            mid, _, _, text = message[:4]
            if self.store.sending(mid, self.now):
                self.store.mark(mid, "sent", self.now, sent_ts=self.at())
                posts.append(text)
        return posts

    def run_work(self, worker, answer="本機交件", status="done"):
        task, _ = self.store.claim(worker, self.now)
        prompt = self.store.prompt_for(task)
        self.store.finish(task, sw.Result(status, text=answer, seconds=2), self.now)
        return prompt

    def report(self, number="D0001", thread=ROOT):
        return self.send(f"[{WHO}] !report {number} {FINAL}", WHO, thread)

    def start(self, topic="複核公式", who=WHO, thread=ROOT):
        n = self.send(f"!desk [{PROJECT}] {who} {topic}", thread=thread)
        self.assertRegex(n, r"^D[0-9]+$")
        return n

    def notify(self):
        self.tick()
        self.tick()
        messages = self.drain()
        self.tick()
        return messages

    def mail(self):
        send = Mock(return_value=("sent", ""))
        self.assertTrue(mailer.step(self.store, MAILCFG, self.now, send=send))
        self.assertEqual(send.call_count, 1)

    def test_configuration(self):
        self.assertEqual(config(mail_assistant=HELPER, secretaries=MODES)["secretaries"], MODES)
        for bad in ([], {"Bridge":"slack"}, {"Scout":"mail"}, {"Unknown":"slack"}, {"Relay":"slack"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                config(secretaries=bad)

    def use_wake(self):
        from tests.test_wake import WAKER
        self.cfg.update(secretaries=dict(MODES, Relay="wake"), wake_assistant=WAKER, callback_origin=True)
        desk.validate(self.cfg, "Pilot")

    def wake_once(self):
        from service_wake import step
        start = Mock(return_value=("sent", None))
        self.assertTrue(step(self.store, self.cfg, self.now, start))
        start.assert_called_once()

    def test_automatic_discussion_preserves_each_origin(self):
        self.use_wake()
        for i, (origin, worker) in enumerate(zip(MODES, ("codex", "claude", "antigravity")), 1):
            case = progress.code(i)
            self.assertEqual(self.send(f"[{origin}] !desk [{PROJECT}] --discuss --to {worker} 核對運費", origin), case)
            self.notify()
            for who in MODES:
                if who != origin:
                    self.assertEqual(self.first("SELECT count(*) FROM jobs"), i - 1)
                    self.answer_case(who, i, "opinion", f"{who}建議｜只收一次")
                    self.tick()
            prompt = self.run_work(worker)
            for who in MODES:
                if who != origin:
                    self.assertIn(f"{who}建議", prompt)
            self.drain()
            self.notify()
            self.assertEqual(self.rows("SELECT who FROM desk_requests WHERE case_id=? AND kind='report'", i), [(origin,)])
            self.answer_case(origin, i, "report", FINAL)
            self.tick()
            self.assertEqual(self.rows("SELECT reporter,state FROM desk_cases WHERE id=?", i), [(origin, "reported")])
            self.assertEqual(self.first("SELECT count(*) FROM jobs"), i)
            self.assertEqual(self.first("SELECT count(*) FROM wake"), i)
            self.assertEqual(self.first(f"SELECT count(*) FROM {TABLE}"), i)
        self.assertEqual(self.first("SELECT count(*) FROM desk_requests WHERE evidence IS NOT NULL AND relayed=0"), 9)

    def answer_case(self, who, i, kind, body):
        text = f"!{kind} {progress.code(i)} {body}"
        if who == "Pilot":
            self.mail()
            text = f"{mailer.number(i)}｜{text}"
        if who == "Relay":
            self.wake_once()
            text = f"WAKE-{i:04d}｜{text}"
        self.send(f"[{who}] {text}", who)
        self.send(f"[{who}] {text}", who)

    def test_wake_requires_a_live_matching_number_and_version(self):
        from unittest.mock import patch
        self.use_wake()
        with patch.object(desk, "version", return_value="cafecafe"):
            self.start("--to self 試算", "Relay")
            self.notify()
            words = "[Relay] WAKE-0001｜D0001 vcafecafe " + FINAL
            self.send(words, "Relay")
            self.wake_once()
            self.send(words, "Relay", SECOND)
            self.send(words.replace("D0001", "D0002"), "Relay")
            self.send(words.replace("cafecafe", "deadbeef"), "Relay")
            self.send("[Relay] !report D0001 vcafecafe " + FINAL, "Relay")
            self.send("[Relay] WAKE-0001｜請 Codex 再檢查", "Relay")
            self.send("!confirm D0001 Relay vcafecafe " + FINAL)
            self.assertEqual(self.first("SELECT state FROM desk_cases"), "reporting")
            self.assertIsNone(self.first("SELECT answer FROM wake"))
            self.send(words, "Relay")
            self.assertEqual(self.first("SELECT state FROM desk_cases"), "reported")
            self.assertFalse(self.rows("SELECT task FROM jobs"))

    def test_wake_does_not_fire_after_cancel(self):
        from service_wake import step
        self.use_wake()
        self.start("--discuss 核對公式")
        self.notify()
        self.send("!cancel D0001")
        start = Mock()
        self.assertTrue(step(self.store, self.cfg, self.now, start))
        start.assert_not_called()

    def test_wake_mode_keeps_tagged_dispatch_and_only_one_callback(self):
        self.use_wake()
        self.assertIsNone(self.send("請 Codex 核對運費", "Relay"))
        self.assertEqual(self.send("[Relay] !task codex 核對運費", "Relay"), "JOB-0001")
        self.assertFalse(self.rows("SELECT id FROM wake"))
        self.run_work("codex")
        self.drain()
        self.notify()
        self.assertEqual(self.rows("SELECT kind FROM wake"), [("ask",)])
        self.answer_case("Relay", 1, "report", FINAL)
        self.assertEqual(self.first("SELECT state FROM desk_cases"), "reported")
        self.assertTrue(self.send("[Relay] 請 Codex 核對公式", "Relay"))
        self.assertTrue(self.send("[Relay] !council 比較兩版", "Relay"))
        self.assertEqual(self.first("SELECT count(*) FROM desk_cases WHERE reporter='Relay'"), 3)

    def test_wake_mode_requires_the_matching_task(self):
        with self.assertRaises(ValueError):
            config(mail_assistant=HELPER, secretaries=dict(MODES, Relay="wake"))

    def test_three_simple_no_cli(self):
        for index, name in enumerate(MODES, 1):
            self.assertEqual(self.start("單價12，三件多少錢", name), progress.code(index))
            self.notify()
        self.assertFalse(self.rows("SELECT * FROM jobs"))
        self.assertFalse(self.rows("SELECT * FROM memories"))
        self.assertEqual(self.report(), "report")
        self.assertIsNone(self.send("[Relay] !report D0003 " + FINAL, "Relay"))
        self.assertEqual(self.send("!confirm D0003 Relay " + FINAL), "report")
        self.mail()
        self.assertTrue(self.send(f"[Pilot] {mailer.number(1)}｜!report D0002 {FINAL}", "Pilot"))
        self.assertEqual(self.rows("SELECT state FROM desk_cases ORDER BY id"),
                         [("reported",), ("reported",), ("confirmed",)])
        self.assertEqual(self.first("SELECT count(*) FROM desk_requests"), 3)

    def test_routing_all_workers_and_no_early_notification(self):
        for topic, name, worker in (("複核試算公式", WHO, "codex"), ("分析兩個假設", "Pilot", "claude"),
                                    ("比較手機版面", "Relay", "antigravity")):
            number = self.start(topic, name)
            self.assertEqual(self.first("SELECT worker FROM jobs ORDER BY seq DESC"), worker)
            self.tick()
            self.run_work(worker)
            self.tick()
            self.assertFalse(self.rows("SELECT * FROM desk_requests WHERE case_id=?", int(number[1:])))
            self.drain()
            self.assertTrue(self.notify())
        self.assertEqual(self.first("SELECT count(*) FROM jobs"), 3)
        self.assertEqual(self.first("SELECT count(*) FROM desk_requests"), 3)

    def test_explicit_task_inherits_secretary_and_not_owner(self):
        self.send("!task codex ordinary")
        self.assertFalse(self.rows("SELECT * FROM desk_cases"))
        self.send("[Scout] !task codex second", WHO)
        self.assertEqual(self.rows("SELECT actor,reporter FROM desk_cases"), [(WHO, WHO)])
        self.cfg["secretaries"] = {}
        self.assertIsNone(self.send("!desk Scout 題目"))
        self.send("[Scout] !task claude third", WHO)
        self.assertEqual(self.first("SELECT count(*) FROM desk_cases"), 1)

    def test_original_reporter_unchanged_after_escalation(self):
        self.start("先確認")
        self.notify()
        self.assertEqual(self.send("[Pilot] !escalate D0001 claude 分析", "Pilot"), "rejected")
        self.assertEqual(self.send("[Scout] !escalate D0001 codex 複核", WHO), "D0002")
        self.assertIsNone(self.report())
        self.run_work("codex")
        self.drain()
        self.notify()
        self.assertEqual(self.report("D0002"), "report")
        self.assertEqual(self.rows("SELECT reporter,state FROM desk_cases ORDER BY id"),
                         [(WHO, "forwarded"), (WHO, "reported")])

    def test_signatures_order_replay_and_scope(self):
        payload = self.packet("[Scout] !desk 請回答", WHO)
        cmd = s.accept(payload, self.cfg)
        self.assertEqual(self.store.ingest(cmd, self.cfg, self.now), "D0001")
        self.assertIsNone(self.store.ingest(cmd, self.cfg, self.now))
        self.tick()
        self.assertIsNone(self.report())
        self.drain()
        for text, name in (("!report D0001 " + FINAL, ""), ("[Pilot] !report D0001 " + FINAL, "Pilot"),
                           ("[Scout] !report D0001 " + FINAL, "Pilot"), ("[Scout] !report D0001 收到", WHO),
                           ("[Scout] !report D0001 結論｜依據｜未解｜下一步", WHO),
                           ("[Scout] !desk Pilot 改派", WHO), ("[Scout] !confirm D0001 Scout " + FINAL, WHO)):
            with self.subTest(text=text):
                self.assertIsNone(self.send(text, name))
        self.assertIsNone(self.report(thread=SECOND))
        self.assertIsNone(self.report("D0002"))
        self.assertEqual(self.report(), "report")
        self.assertIsNone(self.report())
        self.assertFalse(self.rows("SELECT * FROM jobs"))

    def test_owner_confirmation_cannot_close_slack(self):
        self.start("直接回答")
        self.notify()
        self.assertIsNone(self.send("!confirm D0001 Scout " + FINAL))
        self.assertEqual(self.first("SELECT state FROM desk_cases"), "reporting")

    def test_report_labels_are_not_content_and_do_not_repeat(self):
        self.start("簡答")
        self.notify()
        message = f"[{WHO}] !report D0001 結論：36｜依據：12×3｜未解：無｜下一步："
        self.assertIsNone(self.send(message, WHO))
        self.assertEqual(self.send(message + "核對運費", WHO), "report")
        self.send("!progress D0001")
        summary = self.drain()[0]
        self.assertIn("下一步 核對運費", summary)
        self.assertNotIn("結論 結論", summary)

    def test_mail_cannot_close_in_gap_between_slack_and_email(self):
        self.start("簡答", "Pilot")
        self.tick()
        self.drain()
        self.assertIsNone(self.send("[Pilot] !report D0001 " + FINAL, "Pilot"))
        self.tick()
        self.assertEqual(self.first("SELECT state FROM desk_cases"), "reporting")
        self.assertEqual(self.first(f"SELECT count(*) FROM {TABLE}"), 1)

    def test_read_only_mode_closes_the_desk(self):
        for request in ("!desk 試算", "!progress", "!report D0001 " + FINAL, "!remember 共同 範例"):
            self.assertIsNone(self.send("[Relay] " + request, "Relay"), request)
        self.assertFalse(self.rows("SELECT * FROM jobs"))
        self.assertFalse(self.drain())

    def test_read_only_mode_still_sends_plain_work(self):
        """Read-only closes the desk to it. Its own plain work runs, and nobody has to confirm a report for it."""
        self.assertEqual(self.send("[Relay] !task codex 檢查公式", "Relay"), "JOB-0001")
        self.assertFalse(self.rows("SELECT * FROM desk_cases"))

    def test_all_completed_jobs_in_one_notice_and_progress(self):
        self.send(f"[{PROJECT}] 請 Claude Code、Antigravity 各自檢查版面 【唯讀窗口 Relay】")
        tasks = self.rows("SELECT task FROM jobs ORDER BY seq")
        self.assertEqual(len(tasks), 2)
        self.run_work("claude")
        self.drain()
        self.assertFalse(self.notify())
        self.run_work("antigravity")
        self.drain()
        notices = self.notify()
        self.assertEqual(len(notices), 1)
        self.send("!progress D0001")
        report = self.drain()[0]
        for (task,) in tasks:
            self.assertIn(task, notices[0])
            self.assertIn(task, report)

    def test_synthetic_thread_is_not_a_project_default(self):
        self.start("試算範例")
        self.run_work("codex")
        self.drain()
        self.notify()
        self.report()
        self.start("合成驗收 第二題")
        self.start("比較版面", WHO, SECOND)
        self.assertNotIn("總額36", self.run_work("antigravity"))

    def test_discussion_can_be_read_before_summary(self):
        self.start("--discuss --to self 一句話")
        self.notify()
        self.mail()
        self.send(f"[Pilot] {mailer.number(1)}｜!opinion D0001 基準版｜含稅", "Pilot")
        self.send("!confirm D0001 Relay 不同意｜未含稅")
        self.notify()
        self.assertFalse(self.rows("SELECT * FROM jobs"))
        self.send("!progress D0001")
        summary = self.drain()[0]
        self.assertIn("基準版", summary)
        self.assertIn("未含稅", summary)
        self.assertIn("轉述", summary)

    def test_delayed_edited_bot_only_a_receipt(self):
        self.start("簡答")
        self.notify()
        packet = self.packet("[Scout] !report D0001 " + FINAL, WHO)
        message = packet["event"]
        previous = dict(message, text="收到")
        message["edited"] = {"ts": self.at(), "user": message["user"]}
        packet["event"] = dict(type="message", subtype="message_changed", message=message,
                               previous_message=previous, channel=CHANNEL)
        cmd = s.accept(packet, self.cfg)
        self.assertEqual(self.store.ingest(cmd, self.cfg, self.now), "report")
        message["text"] = "[Scout] !task codex 啟動"
        self.assertIsNone(s.accept(packet, self.cfg))
        message["text"] = "[Scout] !report D0001 " + FINAL
        previous["user"] = "UOTHER"
        self.assertIsNone(s.accept(packet, self.cfg))
        self.assertFalse(self.rows("SELECT * FROM jobs"))

    def test_discussion_requires_both_replies_before_work(self):
        self.start("--discuss 核對公式")
        self.notify()
        self.assertFalse(self.rows("SELECT * FROM jobs"))
        self.assertIsNone(self.send("[Scout] !opinion D0001 同意｜理由足夠", WHO))
        self.mail()
        self.send(f"[Pilot] {mailer.number(1)}｜!opinion D0001 基準版｜含稅", "Pilot")
        self.tick()
        self.assertFalse(self.rows("SELECT * FROM jobs"))
        self.assertEqual(self.send("!confirm D0001 Relay 不同意｜未含稅"), "opinion")
        self.tick()
        self.tick()
        prompt = self.run_work("codex")
        self.assertIn("不同意", prompt)
        self.assertIn("基準版", prompt)
        self.drain()
        self.notify()
        self.assertEqual(self.report(), "report")
        self.assertEqual(self.first("SELECT count(*) FROM desk_requests WHERE evidence IS NOT NULL"), 3)
        self.assertEqual(self.first(f"SELECT count(*) FROM {TABLE}"), 1)

    def test_timeout_no_send_no_replay(self):
        self.start("簡答", "Pilot")
        self.notify()
        self.now += desk.WAIT + 1
        self.tick()
        self.tick()
        send = Mock()
        mailer.step(self.store, MAILCFG, self.now, send=send)
        send.assert_not_called()
        self.assertEqual(self.first("SELECT state FROM desk_cases"), "expired")
        self.assertEqual(len(self.drain()), 1)
        self.assertEqual(self.first(f"SELECT state FROM {TABLE}"), "cancelled")

    def discuss(self, topic="比較兩版首頁", *answers):
        """A discussion where only these secretaries answer in time."""
        n = self.send(f"!desk [{PROJECT}] {WHO} --discuss --to codex {topic}")
        self.notify()
        if "Pilot" in answers:
            self.mail()
            self.assertEqual(self.send(f"[Pilot] {mailer.number(1)}｜!opinion {n} 基準版｜含稅", "Pilot"), "mail_answer")
        if "Relay" in answers:
            self.assertEqual(self.send(f"!confirm {n} Relay 不同意｜未含稅"), "opinion")
        self.tick()
        return n

    def late(self):
        self.now += desk.WAIT + 1
        self.tick()

    def state(self):
        return self.first("SELECT state FROM desk_cases")

    def test_late_discussion_ends_with_the_opinions_there_are(self):
        self.discuss("比較兩版首頁", "Pilot")
        self.assertEqual(self.state(), "consulting")
        self.late()
        self.assertEqual(self.state(), "closing")
        prompt = self.run_work("claude", "不完整的結論（缺 Relay）")
        for part in ("比較兩版首頁", "Pilot｜基準版｜含稅", "沒有交意見的：Relay", "不要替沒交意見的人發言", "等擁有者決定"):
            self.assertIn(part, prompt)
        self.assertEqual(self.state(), "closing")       # the conclusion is not in Slack yet
        self.drain()
        self.tick()
        self.assertEqual(self.state(), "partial")
        said = "\n".join(self.drain())
        self.assertIn("缺 Relay 的意見，先以上面 JOB-0001 的結論為準", said)
        self.assertEqual(self.first("SELECT count(*) FROM jobs"), 1)
        self.assertIsNone(self.send("!confirm D0001 Relay 不同意｜未含稅"))       # too late, nothing reopens
        self.late()
        self.assertFalse(self.drain())
        self.send("!progress D0001")
        self.assertIn("不完整", self.drain()[0])

    def test_no_opinion_at_all_is_no_conclusion(self):
        self.discuss()
        self.late()
        self.assertEqual(self.state(), "expired")
        self.assertIn("沒有人在時間內交意見，沒有結論", "\n".join(self.drain()))
        self.assertFalse(self.rows("SELECT * FROM jobs"))

    def test_complete_discussion_is_unchanged(self):
        self.discuss("比較兩版首頁", "Pilot", "Relay")
        self.assertEqual(self.state(), "working")
        self.assertEqual(self.first("SELECT worker FROM jobs"), "codex")

    def test_a_summary_that_fails_says_so(self):
        self.discuss("比較兩版首頁", "Pilot")
        self.late()
        self.run_work("claude", status="failed")
        self.drain()
        self.tick()
        self.assertEqual(self.state(), "expired")
        self.assertIn("缺 Relay 的意見，統整也沒有完成", "\n".join(self.drain()))

    def test_a_topic_too_long_to_sum_up(self):
        self.discuss("長" * (self.cfg["max_prompt_chars"] - 40), "Pilot")
        self.late()
        self.assertEqual(self.state(), "expired")
        said = "\n".join(self.drain())
        self.assertIn("統整也沒能派出", said)
        self.assertNotIn("任務內容超過", said)         # one message is enough
        self.assertFalse(self.rows("SELECT * FROM jobs"))

    def test_finished_work_without_a_report_still_counts(self):
        self.start()
        self.run_work("codex")
        self.drain()
        self.notify()
        self.assertEqual(self.state(), "reporting")
        self.late()
        self.assertEqual(self.state(), "partial")
        self.assertIn(f"缺 {WHO} 的回報，先以上面 JOB-0001 的成果為準", "\n".join(self.drain()))

    def test_work_that_never_ends(self):
        self.start()
        self.now += 3601
        self.tick()
        self.assertEqual(self.state(), "expired")
        self.assertIn("60 分鐘內沒有全部完成", "\n".join(self.drain()))

    def test_cancel_and_restart(self):
        self.start("簡答")
        self.tick()
        self.store = s.Store(self.store.path)
        self.store.recover(self.now)
        self.tick()
        self.assertEqual(self.first("SELECT count(*) FROM desk_requests"), 1)
        self.send("!cancel D0001")
        self.assertEqual(len(self.drain()), 1)
        self.assertIsNone(self.report())
        self.assertEqual(self.first("SELECT state FROM desk_cases"), "cancelled")

    def test_blocked_failure(self):
        self.start()
        self.run_work("codex", status="failed")
        self.drain()
        self.tick()
        self.assertEqual(self.first("SELECT state FROM desk_cases"), "blocked")
        self.assertFalse(self.rows("SELECT * FROM desk_requests"))

    def test_discussion_one_return_for_council(self):
        self.start("交叉驗證兩種算法")
        self.drain()
        workers = self.rows("SELECT worker FROM jobs ORDER BY seq")
        self.assertGreaterEqual(len(workers), 3)
        for (worker,) in workers:
            self.run_work(worker)
            self.drain()
            self.tick()
        self.notify()
        self.assertEqual(self.first("SELECT count(*) FROM desk_cases"), 1)
        self.assertEqual(self.first("SELECT count(*) FROM desk_requests"), 1)

    def test_cross_thread_scope_revocation_and_fresh(self):
        self.send(f"!remember [{PROJECT}] 共同 估算未稅")
        self.drain()
        self.start()
        self.run_work("codex")
        self.drain()
        self.notify()
        self.report()
        self.assertEqual(self.send(f"!progress [{PROJECT}] D0001", thread=SECOND), "progress")
        self.assertIn("總額36", self.drain()[0])
        self.send(f"!progress [{OTHER}] D0001", thread=SECOND)
        self.assertNotIn("總額36", self.drain()[0])
        self.send(f"[Scout] !task [{PROJECT}] claude --fresh 單獨回答", WHO, SECOND)
        self.assertNotIn("總額36", self.run_work("claude"))
        self.drain()
        self.start("比較版面", WHO, SECOND)
        self.assertIn("總額36", self.run_work("antigravity"))
        self.drain()
        self.send(f"!progress [{PROJECT}] D0001", thread=SECOND)
        self.send(f"!forget [{PROJECT}] M0001")
        self.assertFalse(any("總額36" in x for x in self.drain()))
        with self.store.tx() as db:
            self.assertFalse(progress.available(db, 1))
            self.assertFalse(progress.available(db, 3))
            self.assertNotIn("總額36", progress.export(db, 1))
        self.assertEqual(self.first("SELECT count(*) FROM memories"), 1)

    def test_private_result_stays_local(self):
        self.send("!remember codex 內部用")
        self.drain()
        self.start()
        self.run_work("codex", "不可轉交的字串")
        self.tick()
        self.send("!progress D0001")
        self.assertFalse(any("不可轉交的字串" in x for x in self.drain()))
        self.assertFalse(self.rows("SELECT * FROM desk_requests"))


    def test_reader_relay_is_not_an_automatic_signature(self):
        task = self.send(f"[{PROJECT}] 請 Antigravity 看版面 【唯讀窗口 Relay】")
        self.assertTrue(s.TASK_ID.fullmatch(task))
        self.assertEqual(self.rows("SELECT actor,reporter FROM desk_cases"), [("", "Relay")])
        self.assertNotIn("唯讀窗口", self.run_work("antigravity"))
        self.drain()
        self.notify()
        for thread, name in ((SECOND, "Relay"), (ROOT, WHO)):
            self.assertIsNone(desk.observe(self.store, self.cfg, s.Command, "D0001", thread, name, FINAL, self.now))
        self.assertEqual(desk.observe(self.store, self.cfg, s.Command, "D0001", ROOT, "Relay", FINAL, self.now),
                         "report")
        self.assertEqual(self.first("SELECT state FROM desk_cases"), "observed")
        self.assertEqual(self.first("SELECT relayed FROM desk_requests"), 2)
        self.assertIsNone(desk.observe(self.store, self.cfg, s.Command, "D0001", ROOT, "Relay", FINAL, self.now))

    def test_wrong_or_absent_memory_version_never_closes(self):
        from unittest.mock import patch
        self.start("簡答")
        with patch.object(desk, "version", return_value="cafecafe"):
            notice = self.notify()
            self.assertIn("SHA256", notice[-1])
            for stamp in ("", "v124abc67 "):
                self.assertEqual(self.send(f"[Scout] !report D0001 {stamp}{FINAL}", WHO), "unsynced")
                self.assertEqual(self.first("SELECT state FROM desk_cases"), "reporting")
            self.send("!progress D0001")
            self.assertIn("未同步", self.drain()[-1])
            self.assertEqual(self.send(f"[Scout] !report D0001 vcafecafe {FINAL}", WHO), "report")
            self.assertEqual(self.first("SELECT stamp FROM desk_requests"), "cafecafe")

    def test_unknown_delivery_is_not_a_receipt(self):
        self.start("簡答")
        self.tick()
        mid = self.store.next_message(self.now)[0]
        self.store.sending(mid, self.now)
        self.store.recover(self.now)
        self.tick()
        self.assertEqual(self.first("SELECT state FROM outbox"), "uncertain")
        self.assertIsNone(self.report())
        self.assertEqual(self.first("SELECT count(*) FROM outbox"), 1)
        self.store.mark(mid, "sent", self.now, sent_ts=self.at())
        self.assertEqual(self.report(), "report")

    def test_project_conflict_and_no_lateral_delegation(self):
        self.start("簡答")
        self.assertEqual(self.send(f"!desk [{OTHER}] Scout 看版面"), "rejected")
        self.assertIsNone(self.send("[Pilot] !desk Scout 分析", "Pilot"))
        self.assertIsNone(self.send("!desk Scout --to absent 請說明"))
        self.assertEqual(self.first("SELECT count(*) FROM desk_cases"), 1)

    def test_no_secret_or_contact_in_evidence(self):
        self.start("簡答")
        self.notify()
        for value in ("user@example.com", "password=example", "xoxb-" + "X"*30):
            self.assertIsNone(self.send("[Scout] !report D0001 " + value + FINAL, WHO))
        self.assertEqual(self.first("SELECT count(*) FROM desk_requests WHERE body IS NOT NULL"), 0)

    def test_no_session_can_rename_its_own_reporter(self):
        self.send("[Scout] 請 Codex 核對公式 【唯讀窗口 Relay】", WHO)
        self.assertEqual(self.first("SELECT reporter FROM desk_cases"), WHO)

    def test_actual_index_stamp_changes_and_old_stamp_is_rejected(self):
        import service_share as share
        self.cfg["share_folder"] = self.store.path.parent
        with self.store.tx() as db:
            old = desk.version(db, self.cfg)
        self.send("!remember 共同 採用未稅單價")
        with self.store.tx() as db:
            fresh = desk.version(db, self.cfg)
            self.assertTrue(share.memory_text(db).splitlines()[-1].startswith("SHA256 " + fresh))
        self.assertNotEqual(old, fresh)
        self.start("簡答")
        self.notify()
        self.assertEqual(self.send(f"[Scout] !report D0001 v{old} {FINAL}", WHO), "unsynced")
        self.assertEqual(self.send(f"[Scout] !report D0001 v{fresh} {FINAL}", WHO), "report")

    def test_side_effects_limited_on_config_change(self):
        self.start("簡答")
        self.tick()
        desk.revalidate(self.store, dict(self.cfg, secretaries={}))
        self.assertFalse(self.drain())
        self.assertEqual(self.first("SELECT state FROM desk_cases"), "blocked")

    def test_only_one_mail_when_answered_and_credited(self):
        self.start("簡答", "Pilot")
        self.notify()
        self.mail()
        self.send(f"[Pilot] {mailer.number(1)}｜已收到", "Pilot")
        self.assertEqual(self.first("SELECT state FROM desk_cases"), "reporting")
        self.send(f"[Pilot] {mailer.number(1)}｜!report D0001 {FINAL}", "Pilot")
        self.assertEqual(self.first("SELECT state FROM desk_cases"), "reported")
        self.tick()
        self.assertEqual(self.first(f"SELECT count(*) FROM {TABLE}"), 1)

    def test_assistant_limit_also_counts_simple_questions(self):
        self.cfg["delegates"] = [dict(d, per_hour=1) for d in self.cfg["delegates"]]
        self.assertEqual(self.send("[Scout] !desk 簡答", WHO), "D0001")
        self.assertEqual(self.send("[Scout] !desk 試算", WHO), "rejected")
        self.assertFalse(self.rows("SELECT * FROM jobs"))
