"""Offline regression tests for result persistence and Slack reconciliation."""
from unittest.mock import patch

import service as s
import service_workers as sw
from tests.flow import Base, ON
from tests.helpers import FakeWeb, PILOT, OWNER, event
from tests.test_catchup import History


class TwoPages(FakeWeb):
    def conversations_replies(self, **kw):
        if kw.get("cursor") == "next":
            return super().conversations_replies(**kw)
        return dict(ok=True, messages=[dict(user="UOTHER", text="x")] * 200,
                    has_more=True, response_metadata={"next_cursor": "next"})


class Delivery(Base):
    cfg = dict(ON, ack_on_accept=True)

    def setUp(self):
        super().setUp()
        self.thread = f"{self.now-10:.6f}"

    def service(self, web, delay=0):
        return s.Service(self.cfg, self.store, None, web, self.root / "stop.request",
                         clock=lambda: self.now + delay)

    def accepted(self):
        self.send("!task codex sample", thread_ts=self.thread)
        self.assertTrue(self.service(FakeWeb()).deliver_one())

    def test_failed_save_keeps_answer_and_unblocks_thread(self):
        self.accepted()
        self.accepted()
        task, _ = self.store.claim("codex", self.now)
        self.store.prompt_for(task)
        with patch("pathlib.Path.write_text", side_effect=PermissionError("simulated")):
            self.store.finish(task, sw.Result("done", text="ok", seconds=1),
                              self.now, self.root / "results")
        self.assertEqual(self.rows("SELECT state,answer FROM jobs WHERE task=?", task), [("done", "ok")])
        self.assertIn("結果檔寫入失敗", self.bodies()[-1])
        self.assertIsNotNone(self.store.claim("codex", self.now + 1))

    def test_private_failed_save_never_posts_answer(self):
        self.send("!remember codex example")
        self.service(FakeWeb()).deliver_one()
        self.accepted()
        task, _ = self.store.claim("codex", self.now)
        self.store.prompt_for(task)
        with patch("pathlib.Path.mkdir", side_effect=OSError("disk unavailable")):
            self.store.finish(task, sw.Result("done", text="private-example"),
                              self.now, self.root / "results")
        notice = self.bodies()[-1]
        self.assertIn("結果檔寫入失敗", notice)
        self.assertNotIn("private-example", notice)
        self.assertNotIn("results", notice)

    def uncertain(self, web):
        self.accepted()
        self.run_next("codex", "result")
        svc = self.service(web)
        mid, ch, th, body, *_ = self.store.next_message(self.now)
        self.assertTrue(self.store.sending(mid, self.now))
        svc.post(mid, ch, th, body)
        self.store.mark(mid, "uncertain", self.now)
        svc.deliver_one()
        self.assertEqual(len(web.posts), 1)
        return self.rows("SELECT state FROM outbox WHERE id=?", mid)[0][0]

    def test_second_page_result_is_not_posted_twice(self):
        self.assertEqual(self.uncertain(TwoPages()), "sent")

    def test_incomplete_read_does_not_resend(self):
        web = FakeWeb()
        web.conversations_replies = lambda **kw: dict(ok=True, messages=[], has_more=True)
        self.assertEqual(self.uncertain(web), "uncertain")

    def handoff(self):
        self.accepted()
        task, _ = self.run_next("codex", "ok")
        self.send(f"!handoff {task} {PILOT['name']} 1", thread_ts=self.thread)
        self.assertEqual(self.rows("SELECT handoff_id FROM outbox WHERE handoff_id IS NOT NULL"), [(1,)])

    def check_notice(self, delay, expected):
        web = FakeWeb()
        svc = self.service(web, delay)
        for _ in range(5):
            if not svc.deliver_one():
                break
        self.assertEqual(any("H0001 給 " in p["text"] for p in web.posts), expected)

    def test_active_notice(self):
        self.handoff()
        self.check_notice(10, True)

    def test_closed_notice(self):
        self.handoff()
        self.send("!handoff close H0001", thread_ts=self.thread)
        self.check_notice(10, False)

    def test_expired_notice_after_restart(self):
        self.handoff()
        self.store = s.Store(self.store.path)
        self.check_notice(70, False)

    def test_legacy_pending_notice(self):
        self.handoff()
        with self.store.tx() as db:
            db.execute("ALTER TABLE outbox DROP COLUMN handoff_id")
        self.store = s.Store(self.store.path)
        self.check_notice(70, False)

    def check_ack(self, posted, expected):
        self.handoff()
        self.check_notice(1, True)
        # No recent job to bring the thread back into scope after the deadline.
        with self.store.tx() as db:
            db.execute("UPDATE jobs SET created=0")
        ev = event(f"[{PILOT['name']}] !receipt H0001 ACK", user=PILOT["user"], app_id=PILOT["app"],
                   ts=f"{self.now + posted:.6f}", thread_ts=self.thread, eid="EvAck")
        web = History([], {self.thread: [ev["event"]]})
        self.service(web, 70).catch_up(self.now + 5, self.now + 70, False, 0)
        self.assertEqual(self.rows("SELECT ack FROM handoffs"), [(ev["event"]["ts"] if expected else None,)])

    def test_timely_ack_read_after_deadline(self):
        self.check_ack(30, True)

    def test_late_ack_ignored(self):
        self.check_ack(61, False)

    def test_expired_commands_do_not_crowd_out_recent_job(self):
        def message(ago):
            return dict(type="message", user=OWNER, ts=f"{self.now-ago:.6f}",
                        text="!task codex test", client_msg_id="sample")
        web = History([message(4000-i) for i in range(20)] + [message(10)])
        svc = self.service(web)
        self.assertEqual(svc.catch_up(self.now-7200, self.now, False, 0), 20)
        self.assertEqual(self.rows("SELECT origin_ts FROM jobs"), [(message(10)["ts"],)])
        self.assertEqual(svc.catch_up(self.now-7200, self.now, False, 0), 0)

    def test_similar_heading_is_not_proof_of_delivery_or_absence(self):
        web = FakeWeb()

        def page(**kwargs):
            heading = web.posts[0]["text"].split("\n", 1)[0]
            msg = dict(web.replies[0], text=heading + "\nother", metadata=None)
            return dict(ok=True, messages=[msg])

        web.conversations_replies = page
        self.assertEqual(self.uncertain(web), "uncertain")
