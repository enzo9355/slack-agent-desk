"""Requests sent while Agent Desk was offline: run the recent ones once, report the rest."""
import unittest

import service as s
import service_catchup as catchup
from tests.flow import OFF, ON, Base
from tests.helpers import CHANNEL, FakeWeb, OWNER, PILOT, RELAY, event


class History(FakeWeb):
    def __init__(self, messages, threads=None):
        super().__init__()
        self.messages, self.threads, self.errors, self.calls = messages, threads or {}, 0, []

    def conversations_history(self, **kw):
        self.calls.append(kw)
        if self.errors:
            self.errors -= 1
            raise TimeoutError
        return dict(ok=True, messages=list(self.messages))

    def conversations_replies(self, **kw):
        return dict(ok=True, messages=list(self.threads.get(kw["ts"], ())))


class CatchUp(Base):
    def service(self, messages, threads=None, cfg=ON):
        self.web = History(messages, threads)
        return s.Service(cfg, self.store, None, self.web, self.root / "stop.request", clock=lambda: self.now)

    def said(self, ago, text, **kw):
        base = dict(type="message", user=OWNER, ts=f"{self.now - ago:.6f}", text=text, client_msg_id="u")
        base.update(kw)
        return {k: v for k, v in base.items() if v is not None}

    def gap(self, ago, stopped=False):
        with self.store.tx() as db:
            catchup.alive(db, self.now - ago)
            if stopped:
                catchup.stopped(db)

    def go(self, svc):
        with self.store.tx() as db:
            since, stopped = catchup.open_gap(db, self.now)
        return svc.catch_up(since, self.now, stopped, pause=0)

    def test_recent_request_runs_and_old_one_is_reported(self):
        self.gap(7200)
        svc = self.service([self.said(60, "!task codex 新的"), self.said(3600, "!task claude 舊的"), self.said(90, "聊天")])
        self.assertEqual(self.go(svc), 2)
        self.assertEqual(self.rows("SELECT worker,prompt FROM jobs"), [("codex", "新的")])
        self.assertIn("沒有執行", self.bodies()[0])
        self.assertEqual(self.rows("SELECT since,stopped FROM catchup"), [(None, 0)])

    def test_same_message_never_runs_twice(self):
        self.gap(600)
        m = self.said(60, "!task codex 一次")
        svc = self.service([m])
        live = event(m["text"], eid="EvLive", ts=m["ts"])
        self.assertTrue(svc.on_event(live))
        self.go(svc)
        self.assertIsNone(svc.on_event(dict(live, event_id="EvAgain")))
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(1,)])

    def test_identity_rules_match_live_messages(self):
        self.gap(600)
        app = dict(client_msg_id=None)
        svc = self.service([
            self.said(50, "!task codex 冒名", client_msg_id=None),                       # cannot tell who posted it
            self.said(49, "!remember global 偷寫", app_id=PILOT["app"], **app),
            self.said(48, "!remember global 本人"),                                     # memory is never replayed
            self.said(47, "!cancel JOB-0001"),
            self.said(46, "!task codex 別人", user="UOTHER"),
            self.said(45, "!task codex 未核准", app_id="A0UNKNOWN", **app),
            self.said(44, "!task codex 沒標籤", app_id=RELAY["app"], **app),
            self.said(43, "!task codex 改過", edited={"ts": "1"}),
            self.said(42, "[Pilot] !task codex 可以", app_id=PILOT["app"], **app)])
        self.go(svc)
        self.assertEqual(self.rows("SELECT prompt,delegate FROM jobs"), [("可以", "Pilot")])
        self.assertEqual(self.rows("SELECT count(*) FROM memories"), [(0,)])

    def test_thread_replies_are_found(self):
        self.gap(600)
        root = self.said(500, "主題", reply_count=1)
        reply = self.said(60, "!task codex 串內", thread_ts=root["ts"])
        old = f"{self.now - 90000:.6f}"
        self.send("!task claude 之前", ts=f"{self.now - 1:.6f}", thread_ts=old)
        other = self.said(55, "!task codex 舊串", thread_ts=old)
        parent = dict(self.said(90000, "!task codex 早就過去"), ts=old)
        svc = self.service([root], {root["ts"]: [root, reply], old: [parent, other]})
        self.assertEqual(self.go(svc), 2)
        self.assertEqual([r[0] for r in self.rows("SELECT prompt FROM jobs WHERE seq>1")], ["串內", "舊串"])

    def test_after_emergency_stop_nothing_runs(self):
        self.gap(600, stopped=True)
        svc = self.service([self.said(60, "!task codex 停機時")])
        self.go(svc)
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])
        self.assertIn("沒有執行", self.bodies()[0])

    def test_failed_read_keeps_the_gap_open(self):
        self.gap(600)
        svc = self.service([self.said(60, "!task codex 晚點")])
        self.web.errors = 3
        self.assertIsNone(self.go(svc))
        with self.store.tx() as db:
            catchup.alive(db, self.now)                       # the heartbeat moves on
        self.assertEqual(self.go(svc), 1)

    def test_flood_is_capped_and_said_out_loud(self):
        self.gap(9000)
        svc = self.service([self.said(3000 + i, f"!task codex {i}") for i in range(23)])
        self.assertEqual(self.go(svc), catchup.MAX_FOUND)
        self.assertIn("還有 3 則沒有處理", self.bodies()[-1])

    def test_first_run_off_switch_and_window(self):
        svc = self.service([])
        self.assertIsNone(svc.begin_catch_up())               # nothing recorded yet
        self.gap(5 * 86400)
        self.assertIsNone(self.service([], cfg=OFF).begin_catch_up())
        svc = self.service([])
        svc.begin_catch_up().join(5)
        self.assertGreaterEqual(float(self.web.calls[0]["oldest"]), self.now - catchup.MAX_GAP - 1)

    def test_memory_suggestions_are_never_replayed(self):
        said = self.said(40, "[Pilot] !remember 共同 離線時的提議", client_msg_id=None, app_id=PILOT["app"])
        live = s.accept(catchup.payload(said, CHANNEL, ON), ON)
        self.assertEqual(live.kind, "propose")      # valid live, so only the replay rule stops it
        self.gap(600)
        self.assertEqual(self.go(self.service([said])), 0)
        self.assertEqual(self.rows("SELECT count(*) FROM proposals"), [(0,)])

    def test_refused_message_cannot_run_on_second_delivery(self):
        self.gap(600)
        messages = [self.said(150 - i, f"!task codex 測試{i}") for i in range(21)]
        svc = self.service(messages, cfg=dict(ON, max_queue=30))
        self.assertEqual(self.go(svc), 20)
        self.assertEqual(self.go(svc), 0)
        self.assertIsNone(self.send("!task codex 測試20", ts=messages[-1]["ts"]))
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(20,)])
        self.assertEqual(self.rows("SELECT count(*) FROM events"), [(21,)])


if __name__ == "__main__":
    unittest.main()
