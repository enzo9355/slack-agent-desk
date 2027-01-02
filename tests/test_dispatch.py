"""Resident ingress through SDK listeners and real SQLite. No network, model, or CLI."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import service as s
import service_workers as sw
from tests.helpers import BRIDGE, PILOT, LIVE as CFG, event

HAVE_SDK = importlib.util.find_spec("slack_sdk") is not None

BRIDGE, PILOT = BRIDGE["app"], PILOT["app"]
ROOT = "1700000050.000100"
ASK = "請 Codex 負責範例摘要"
BROADCAST = dict(thread_ts=ROOT, subtype="thread_broadcast")
NOW = 1700000101
DECISION = sw.Result("done", text='{"dispatch":true,"mode":"task","assistants":["codex"]}')


def cases():
    """Every accepted way to ask: the owner by hand, or a direct delegate, in the channel or a thread."""
    for source, app in (("manual", None), ("bridge", BRIDGE), ("pilot", PILOT)):
        for surface in ("main", "reply", "broadcast"):
            if not app and surface == "broadcast":
                continue
            fields = {} if surface == "main" else dict(thread_ts=ROOT)
            if surface == "broadcast":
                fields.update(BROADCAST)
            text = ASK
            if app:
                fields["app_id"] = app
                text += "\n*已透過以下方式傳送* " + ("PilotApp" if app == PILOT else "<@U0BRIDGEAPP>")
            yield source + "-" + surface, text, fields
    yield "bridge-tagged", "[Bridge 派工] " + ASK, dict(app_id=BRIDGE, **BROADCAST)
    yield "pilot-tagged", "[Pilot] " + ASK, dict(app_id=PILOT)


def samples():
    for i, (name, text, fields) in enumerate(cases()):
        payload = event(text, eid=f"EvReplay{i}", ts=f"1700000100.{i:06d}", **fields)
        payload["event_time"] = 1700000100
        yield name, payload


class Dispatch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.stop = self.root / "stop.request"
        self.store = s.Store(self.root / "queue.sqlite")
        self.web = Mock()
        self.web.chat_postMessage.return_value = {"ok": True, "ts": "1700000102.123456"}
        self.svc = self.service()
        self.payload = dict(samples())["bridge-reply"]

    def service(self):
        return s.Service(CFG, self.store, Mock(), self.web, self.stop, clock=lambda: NOW)

    def rows(self, query):
        with self.store.tx() as db:
            return [tuple(row) for row in db.execute(query)]

    @unittest.skipUnless(HAVE_SDK, "needs slack_sdk")
    def test_socket_replay_receipts(self):
        from slack_sdk.socket_mode import SocketModeClient
        accepted = list(samples())
        ids = []

        def connect(client):
            def feed(data):
                client.run_message_listeners(data, json.dumps(data))
            try:
                feed(dict(type="hello", connection_info=dict(app_id=CFG["app"]), num_connections=1))
                for name, p in accepted:
                    # Same envelope, retry, and a second event id for the same message.
                    for i, copy in enumerate((p, p, dict(p, event_id=p["event_id"] + "Repeat"))):
                        ids.append(name + str(i))
                        feed(dict(type="events_api", envelope_id=ids[-1], payload=copy,
                                  accepts_response_payload=False))
                    self.assertIsNone(self.store.claim("claude", NOW, "intent"))
                    self.assertIsNone(self.store.claim("codex", NOW))
                    created = self.rows("SELECT task FROM jobs ORDER BY seq DESC LIMIT 1")[0][0]
                    self.assertTrue(self.svc.deliver_one())
                    self.assertFalse(self.svc.deliver_one())
                    e = p["event"]
                    by = {BRIDGE: "Bridge", PILOT: "Pilot", None: None}[e.get("app_id")]
                    thread = e.get("thread_ts", e["ts"])
                    args = self.web.chat_postMessage.call_args.kwargs
                    self.assertEqual((args["channel"], args["thread_ts"]), (e["channel"], thread))
                    self.assertIn("收到", args["text"])
                    self.assertIn(created, args["text"])
                    self.assertEqual(args["metadata"]["event_type"], "agent_dispatch_reply")
                    self.assertEqual(self.rows("SELECT worker,thread,delegate,prompt,state FROM jobs "
                                               "ORDER BY seq DESC LIMIT 1"),
                                     [("codex", thread, by, ASK, "queued")])
                    # Stand in for completion before the next request in this thread.
                    job, _ = self.store.claim("codex", NOW)
                    self.assertEqual(job, created)
                    self.store.finish(job, sw.Result("done", text="fixture"), NOW)
                    self.assertTrue(self.svc.deliver_one())
            finally:
                self.svc.halt.set()

        with patch.object(SocketModeClient, "connect", connect), \
             patch.object(SocketModeClient, "send_message") as send, \
             patch("socket.socket.connect", side_effect=AssertionError("offline")), \
             self.assertLogs(s.log, "INFO") as logs:
            self.svc.socket_loop("xapp-fixture")
        self.assertEqual([json.loads(c.args[0])["envelope_id"] for c in send.call_args_list], ids)
        self.assertEqual(len(ids), 30)
        self.assertEqual(self.rows("SELECT count(*) FROM events"), [(10,)])
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(10,)])
        self.assertEqual(self.rows("SELECT count(*) FROM outbox WHERE state='sent'"), [(20,)])
        self.assertEqual(self.web.chat_postMessage.call_count, 20)
        self.assertEqual(sum("dispatch=duplicate " in line for line in logs.output), 20)

    def test_identity_shape_and_loops(self):
        for app in (BRIDGE, PILOT):
            for extra in (dict(user="UOTHER"), dict(user=CFG["bot_user"]), dict(bot_id="BOTHER"),
                          dict(bot_profile={"app_id": app}), dict(bot_profile={"app_id": "AOTHER"}),
                          dict(team="TOTHER"), dict(channel="COTHER"), dict(channel_type="im"),
                          dict(subtype="bot_message"), dict(subtype="message_changed"),
                          dict(edited={}), dict(previous_message={}), dict(message={}), dict(hidden=True),
                          dict(subtype="thread_broadcast"), dict(subtype="thread_broadcast", thread_ts="bogus"),
                          dict(subtype="thread_broadcast", thread_ts="1999999999.000000"),
                          dict(metadata={"event_type": "agent_dispatch_reply"})):
                self.assertIsNone(s.accept(event(ASK, app_id=app, **extra), CFG), extra)
            for text in ("[整理] " + ASK, "我理解成：" + ASK, "[Scout 提問] " + ASK,
                         "轉貼：" + ASK, "Codex 今天幫過我", "!cancel JOB-0001", "!memory", "!status"):
                self.assertIsNone(s.accept(event(text, app_id=app), CFG), text)
            for text in ("!task codex x", "!council x", "[Pilot] !remember [PROJ-04] pilot 這是建議"):
                self.assertIsNone(s.accept(event(text, app_id=app, **BROADCAST), CFG))
        for app in ("AOTHER", CFG["app"], None, ""):
            self.assertIsNone(s.accept(event("[Pilot] " + ASK, app_id=app), CFG))
        for extra in (dict(team_id="TOTHER"), dict(api_app_id="AOTHER"), dict(event_id="bogus")):
            self.assertIsNone(s.accept(dict(self.payload, **extra), CFG))
        self.assertIsNone(s.accept(event(ASK, **BROADCAST), CFG))
        self.assertIsNone(s.accept(event("!task codex x", app_id=BRIDGE), CFG))
        self.assertIsNone(s.accept(event("!remember [PROJ-04] shared 測試", app_id=BRIDGE), CFG))

    def test_disabling_a_delegate_also_stops_a_waiting_request(self):
        delegate = next(d for d in CFG["delegates"] if d["app"] == BRIDGE)
        off = dict(CFG, delegates=[dict(delegate, enabled=False)])
        self.assertIsNone(s.accept(self.payload, off))
        self.assertIsNone(s.accept(self.payload, dict(CFG, natural_language=False)))
        self.svc.on_event(event("請 Codex 和 Claude 討論方案", app_id=BRIDGE))
        task, _ = self.store.claim("claude", NOW, "intent")
        self.assertIsNone(self.store.finish_intent(task, DECISION, off, NOW))
        self.assertEqual(self.rows("SELECT count(*) FROM jobs WHERE role IS NULL"), [(0,)])

    def test_stop_is_sticky(self):
        self.stop.touch()
        self.assertIsNone(self.svc.on_event(self.payload))
        self.stop.unlink()
        self.assertIsNone(self.svc.on_event(self.payload))
        self.assertEqual(self.rows("SELECT count(*) FROM events"), [(0,)])

    def test_same_thread_busy_and_limit(self):
        self.svc.cfg = dict(CFG, delegates=[dict(d, per_hour=1) for d in CFG["delegates"]])
        self.svc.on_event(event("請 Codex 和 Claude 討論方案", app_id=BRIDGE, thread_ts=ROOT))
        second = dict(samples())["bridge-broadcast"]
        self.assertEqual(self.svc.on_event(second), "rejected")
        self.assertIn("判讀上一則", self.rows("SELECT body FROM outbox")[0][0])
        self.assertEqual(self.svc.on_event(dict(samples())["bridge-main"]), "rejected")
        self.assertIn("上限", self.rows("SELECT body FROM outbox ORDER BY id DESC")[0][0])
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(1,)])

    def test_progress_relay_is_not_a_new_discussion(self):
        text = "[Pilot 進度] 里程碑已更新。請三位回報接單狀態，Codex 請確認是否重複。"
        self.assertIsNone(self.svc.on_event(event(text, app_id=PILOT, thread_ts=ROOT)))
        self.assertEqual(self.rows("SELECT count(*) FROM events"), [(0,)])
        self.assertFalse(self.svc.deliver_one())

    def test_normalized_empty_fields_do_not_grant_owner_rights(self):
        fields = dict(app_id=BRIDGE, bot_id="", bot_profile=None, subtype=None)
        self.assertEqual(s.accept(event(ASK, **fields), CFG).by, "Bridge")
        self.assertIsNone(s.accept(event("!memory", **fields), CFG))
        self.assertIsNone(s.accept(event(ASK, app_id=None, bot_id=""), CFG))

    def test_stale_and_non_dispatch(self):
        self.assertEqual(self.svc.on_event(dict(self.payload, event_time=NOW-1900)), "stale")
        self.svc.on_event(event("請 Codex 和 Claude 討論方案", app_id=PILOT))
        task, _ = self.store.claim("claude", NOW, "intent")
        self.assertIsNone(self.store.finish_intent(task, sw.Result("done", text='{"dispatch":false}'), CFG, NOW))
        self.assertEqual(self.rows("SELECT count(*) FROM jobs WHERE role IS NULL"), [(0,)])

    def test_audit_is_bounded(self):
        with self.assertLogs(s.log, "INFO") as lines:
            self.svc.on_event(event("private-sentinel", app_id="AOTHER", ts="1700000100.000001"))
            self.svc.on_event(event("private-sentinel", app_id=BRIDGE, ts="1700000100.000002", subtype="bad\nprivate-sentinel"))
            self.svc.on_event(event("private-sentinel", app_id=PILOT, ts="1700000100.000003"))
        audit = "\n".join(lines.output)
        self.assertNotIn("private-sentinel", audit)
        self.assertNotIn(CFG["owner"], audit)
        for reason in ("unapproved_identity", "message_shape", "not_direct_or_not_request"):
            self.assertIn("dispatch=" + reason, audit)

    def test_direct_forms_and_project(self):
        for worker in ("Codex", "Antigravity", "Claude", "反重力"):
            for text in (f"請 {worker} 檢查範例", f"{worker}，請分析範例", f"叫{worker}做摘要"):
                self.assertEqual(s.accept(event(text, app_id=BRIDGE), CFG).by, "Bridge")
        self.assertEqual(s.accept(event("[PROJ-04] " + ASK, app_id=BRIDGE), CFG).project, "PROJ-04")
        self.assertIsNone(s.accept(event("[PROJ-??] " + ASK, app_id=PILOT), CFG))

    def test_named_list_has_only_local_receipts(self):
        self.svc.on_event(event("请 antigravity codex claude Pilot Scout 各自回复收到"))
        self.assertEqual(self.rows("SELECT worker, role FROM jobs ORDER BY seq"),
                         [("antigravity", None), ("codex", None), ("claude", None)])
        for _ in range(3):
            self.assertTrue(self.svc.deliver_one())
        self.assertFalse(self.svc.deliver_one())
        for call in self.web.chat_postMessage.call_args_list:
            self.assertIn("收到", call.kwargs["text"])
            self.assertNotRegex(call.kwargs["text"], "(?i)pilot|scout")
        self.assertIsNone(s.accept(event("收到，請 Antigravity 檢查的工作已完成"), CFG))

    def test_failed_ack_and_cancel_never_run(self):
        task = self.svc.on_event(self.payload)
        self.web.chat_postMessage.return_value = dict(ok=True, ts="bad")
        self.svc.deliver_one()
        self.assertIsNone(self.store.claim("codex", NOW))
        self.store.mark(1, "failed", NOW)
        self.assertEqual(self.rows("SELECT state FROM jobs"), [("failed",)])
        task = self.svc.on_event(event("!task codex test"))
        self.svc.on_event(event("!cancel " + task, eid="EvCancel"))
        self.svc.deliver_one()
        self.assertEqual(self.web.chat_postMessage.call_count, 1)
        self.assertIsNone(self.store.claim("codex", NOW))

    def test_recovered_receipt_requires_bot_in_thread(self):
        task = self.svc.on_event(self.payload)
        self.assertTrue(self.store.sending(1, NOW))
        self.store.recover(NOW)
        self.assertIsNone(self.store.claim("codex", NOW))
        self.web.conversations_replies.return_value = dict(ok=True, messages=[
            dict(user=CFG["bot_user"], thread_ts=ROOT, ts="1700000101.123456",
                 metadata=dict(event_type="agent_dispatch_reply", event_payload=dict(outbox_id=1)))])
        self.svc.deliver_one()
        self.web.chat_postMessage.assert_not_called()
        self.assertEqual(self.store.claim("codex", NOW)[0], task)

    def test_council_gate_after_interpretation(self):
        task = self.svc.on_event(event("请 Claude 和 Codex 讨论计划"))
        self.assertEqual(self.store.claim("claude", NOW, "intent")[0], task)
        result = sw.Result("done", text='{"dispatch":true,"mode":"council","assistants":["claude","codex"]}')
        self.store.finish_intent(task, result, CFG, NOW)
        for name in ("claude", "codex"):
            self.assertIsNone(self.store.claim(name, NOW))
        self.assertTrue(self.svc.deliver_one())
        self.assertIn("收到", self.web.chat_postMessage.call_args.kwargs["text"])
        self.assertFalse(self.svc.deliver_one())
        for name in ("claude", "codex"):
            self.assertTrue(self.store.claim(name, NOW))

    def test_named_forms_and_permissions(self):
        for separator in ("、", "/", "／"):
            self.assertEqual(s.recipients(f"請 Claude Code{separator}Antigravity 檢查版面"),
                             (("claude", "antigravity"), "", "檢查版面", True))
        for name, worker in (("克劳德", "claude"), ("Claude Code", "claude"), ("agy", "antigravity"),
                             ("反重力", "antigravity"), ("Codex", "codex")):
            for text in ("请%s检查文件", "%s，麻煩整理", "請%s比較這兩個版本"):
                cmd = s.accept(event(text % name, app_id=BRIDGE, **BROADCAST), CFG)
                self.assertEqual((cmd.kind, cmd.worker), ("task", worker))
        restricted = dict(CFG, delegates=[dict(d, commands=("council",)) for d in CFG["delegates"]])
        self.assertIsNone(s.accept(self.payload, restricted))
        self.assertEqual(s.accept(event("請 Claude 或 Codex 分析"), CFG).kind, "intent")
