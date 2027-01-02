"""Asking an assistant by mail that Slack cannot wake, and letting it answer last. No network, no mail."""
import io
import json
import shutil
import subprocess
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch

import mail_setup as setup
import service as s
import service_catchup as catchup
import service_intent as intent
import service_mail as mail
import service_workers as sw
from tests.flow import Base
from tests.helpers import CFG as OFF, CHANNEL, FakeWeb, OWNER, PILOT, RAW, config, event, from_pilot, from_scout

SITE = "https://example-team.slack.com"
HELPER = dict(delegate="Pilot", address="pilot@example.com", slack_site=SITE)
DELEGATES = [dict(d, aliases=["飛飛"]) if d["name"] == "Pilot" else d for d in RAW["delegates"]]
ON = dict(config(mail_assistant=HELPER, thread_context=True, delegates=DELEGATES), ack_on_accept=False)
ROOT = "1797572104.820419"


def relay(text, **kw):
    return event(text, app_id="A0RELAY", **kw)


def kind(payload, cfg=ON):
    c = s.accept(payload, cfg)
    return c and (c.kind, c.members, c.mail)


class Asking(unittest.TestCase):
    def test_owner_reaches_it_alone_or_with_others(self):
        for text in ("叫 Pilot 看這版可不可以", "飛飛 幫我看一下", "!task pilot 看一下", "!task [PROJ-04] Pilot 看一下"):
            self.assertEqual(kind(event(text)), ("mail", (), False), text)
        self.assertEqual(kind(event("Pilot codex 請確認這份")), ("task", ("codex",), True))
        self.assertEqual(kind(event("pilot scout codex claude 請回覆收到")), ("task", ("codex", "claude"), True))
        self.assertEqual(kind(event("Pilot", thread_ts=ROOT)), ("mail", (), False))
        for text in ("pilot codex claude 你們都同意嗎?", "Pilot 你覺得呢?"):
            self.assertEqual(kind(event(text)), ("intent", (), False), text)
        for text in ("Pilot 今天好慢", "Pilot 不用再看了", "pilots 請確認"):
            self.assertIsNone(kind(event(text)), text)

    def test_others_may_ask_but_it_never_asks_itself(self):
        c = s.accept(from_scout("[Scout] 請 Pilot 確認這份摘要"), ON)
        self.assertEqual((c.kind, c.by), ("mail", "Scout"))
        self.assertEqual(s.accept(relay("[Relay] !task pilot 看一下"), ON).by, "Relay")
        for text in ("[Pilot] 請 Pilot 確認這份", "請飛飛確認這份", "[Pilot] !task pilot 確認"):
            self.assertNotEqual((kind(from_pilot(text)) or ("",))[0], "mail", text)
        both = s.accept(from_pilot("[Pilot] 請 Pilot 和 Codex 確認這份"), ON)
        self.assertEqual((both.members, both.mail), (("codex",), False))
        self.assertIsNone(kind(event("叫 Pilot 看這版", user="UOTHER")))

    def test_off_means_the_old_behaviour(self):
        for text in ("叫 Pilot 看這版可不可以", "Pilot 你覺得呢?", "Pilot"):
            self.assertIsNone(kind(event(text, thread_ts=ROOT), OFF), text)
        self.assertEqual(kind(event("!task pilot 看一下"), OFF)[0], "help")
        self.assertEqual(kind(event("Pilot codex 請確認這份"), OFF), ("task", ("codex",), False))
        self.assertNotEqual((kind(from_pilot("[Pilot] MAIL-0001｜可以"), OFF) or ("",))[0], "mail_answer")

    def test_config(self):
        self.addCleanup(config)         # checking a configuration also sets the memory scopes the other tests use
        for bad in (dict(HELPER, delegate="Nobody"), dict(HELPER, address="x"), dict(HELPER, slack_site="https://evil.example"),
                    dict(HELPER, extra=1), "Pilot", dict(HELPER, address="a@b.example,c@d.example")):
            with self.assertRaises(ValueError, msg=bad):
                config(mail_assistant=bad)
        with self.assertRaises(ValueError):
            config(mail_assistant=HELPER, delegates=[dict(PILOT, enabled=False)])


class MailBase(Base):
    cfg = ON

    def setUp(self):
        super().setUp()
        self.mail = []

    def post(self, payload, cfg=ON):
        self.n += 1
        payload["event_id"] = f"Ev{self.n}"
        payload["event"]["ts"] = self.last = f"{self.now - 60 + self.n:.6f}"
        cmd = s.accept(payload, cfg)
        return cmd and self.store.ingest(cmd, cfg, self.now)

    def step(self, later=0, *answers):
        answers = list(answers)

        def send(n, where):
            self.mail.append((n, where))
            return answers.pop(0) if answers else ("sent", None)
        return mail.step(self.store, ON, self.now + later, send)

    def deliver(self):
        """Every waiting Slack post arrives, each with its own timestamp."""
        with self.store.tx() as db:
            db.execute("UPDATE outbox SET state='sent',sent_ts=printf('%d.000100',1997000000+id) WHERE state='pending'")


class Sending(MailBase):
    def test_one_message_one_mail_with_only_a_link(self):
        self.assertEqual(self.post(event("叫 Pilot 看這版：內容 abc", thread_ts=ROOT)), "MAIL-0001")
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])
        self.assertTrue(self.step())
        ts = self.last.replace(".", "")
        self.assertEqual(self.mail, [(1, f"{SITE}/archives/{CHANNEL}/p{ts}?thread_ts={ROOT}&cid={CHANNEL}")])
        self.assertIn("已寄信叫 Pilot", self.bodies()[-1])
        self.assertFalse(self.step())
        self.assertNotIn("abc", json.dumps(self.rows("SELECT * FROM mail")))

    def test_same_message_twice_and_restart(self):
        payload = event("叫 Pilot 看這版")
        self.post(payload)
        self.assertIsNone(self.store.ingest(s.accept(dict(payload, event_id="EvAgain"), ON), ON, self.now))
        with self.store.tx() as db:
            db.execute("UPDATE mail SET state='sending',tries=1")
        self.assertFalse(self.step())
        self.store.recover(self.now)
        self.assertTrue(self.step())
        self.assertEqual(len(self.mail), 1)

    def test_retries_then_one_clear_failure(self):
        self.post(event("叫 Pilot 看這版"))
        self.assertTrue(self.step(0, ("retry", "連不上")))
        self.assertFalse(self.step(5))
        self.assertTrue(self.step(25, ("retry", "連不上")))
        self.assertTrue(self.step(100, ("retry", "連不上")))
        self.assertFalse(self.step(1000))
        self.assertEqual((len(self.mail), len(self.bodies())), (3, 1))
        self.assertIn("沒叫到 Pilot：連不上", self.bodies()[0])

    def test_answer_closes_and_starts_nothing(self):
        self.post(event("叫 Pilot 看這版", thread_ts=ROOT))
        self.step()
        text = "[Pilot] MAIL-0001｜可以。請 Codex 幫忙檢查，三個一起討論也行\n*Sent using* PilotApp"
        self.assertIsNone(self.post(from_pilot(text, thread_ts="1797572104.000000")))       # another thread
        self.assertIsNone(self.post(event("[Pilot] MAIL-0001｜可以", thread_ts=ROOT)))        # the owner quoting it
        self.assertEqual(self.post(from_pilot(text, thread_ts=ROOT)), "mail_answer")
        self.assertIsNone(self.post(from_pilot(text, thread_ts=ROOT)))
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])
        self.assertFalse(self.step(mail.PATIENCE + 60))

    def test_missing_answer_is_mentioned_once(self):
        self.post(event("叫 Pilot 看這版", thread_ts=ROOT))
        self.step()
        self.assertFalse(self.step(mail.PATIENCE - 5))
        self.assertTrue(self.step(mail.PATIENCE + 5))
        self.assertFalse(self.step(mail.PATIENCE + 500))
        self.assertIn("還沒在這串回覆", self.bodies()[-1])

    def test_limits(self):
        for i in range(mail.HOURLY):
            self.assertEqual(self.post(event(f"叫 Pilot 看第 {i} 版")), f"MAIL-{i + 1:04d}")
        self.assertEqual(self.post(event("叫 Pilot 再看")), "rejected")
        self.assertIn("達到上限", self.bodies()[-1])

    def test_delegate_limit_counts_mails_and_jobs_once(self):
        cfg = dict(ON, delegates=[dict(d, per_hour=2) for d in ON["delegates"]])
        self.assertEqual(self.post(from_scout("[Scout] 請 Pilot 和 Codex 確認這份"), cfg), "JOB-0001")
        self.assertEqual(self.post(from_scout("[Scout] 請 Pilot 確認這份"), cfg), "MAIL-0002")
        self.assertEqual(self.post(from_scout("[Scout] 請 Pilot 確認這份"), cfg), "rejected")

    def test_refused_work_secret_or_old_message_sends_no_mail(self):
        self.assertEqual(self.post(event("Pilot codex 請確認這份"), dict(ON, max_queue=0)), "rejected")
        self.assertEqual(self.post(event("叫 Pilot 看 xoxb-123456789012-abcdefgh")), "rejected")
        self.assertEqual(self.store.ingest(s.accept(event("叫 Pilot 看這版", eid="EvOld"), ON), ON, self.now + 4000), "stale")
        self.assertEqual(self.rows("SELECT count(*) FROM mail"), [(0,)])


class Last(MailBase):
    """It comes after everybody else and sums up."""
    def council(self, text="Pilot codex antigravity claude 你們都同意嗎?"):
        self.assertIsNotNone(self.post(event(text, thread_ts=ROOT)))
        self.asked = self.last
        task, _ = self.store.claim("claude", self.now, "intent")
        answer = dict(dispatch=True, mode="council", assistants=["codex", "antigravity", "claude"], mail=True)
        return self.store.finish_intent(task, sw.Result("done", text=json.dumps(answer)), ON, self.now)

    def end(self, *workers, status="done"):
        for worker in workers:
            self.deliver()
            task, _ = self.store.claim(worker, self.now)
            self.store.prompt_for(task)
            self.store.finish(task, sw.Result(status, text="同意", reason="" if status == "done" else "壞了"), self.now)

    def test_waits_for_everyone_then_points_at_the_handover(self):
        chair = self.council()
        self.assertIn("各自回答，最後由 Pilot 統整", self.bodies()[-1])
        self.assertFalse(self.step())
        self.end("codex", "antigravity")
        self.deliver()
        self.assertFalse(self.step())                       # Claude Code has not ended
        self.end("claude")
        self.assertFalse(self.step())                       # its answer is not in Slack yet
        self.deliver()
        self.assertTrue(self.step())
        self.assertEqual(self.mail, [])                     # first the post, then the mail
        self.assertIn("Codex、Antigravity、Claude Code 回答完了。換 Pilot：", self.bodies()[-1])
        self.assertIn("p" + self.asked.replace(".", ""), self.bodies()[-1])
        self.assertEqual(self.state(chair), "held")
        self.deliver()
        self.assertTrue(self.step())
        posted = self.rows("SELECT sent_ts FROM outbox ORDER BY id DESC LIMIT 1")[0][0]
        self.assertIn("/p" + posted.replace(".", "") + "?", self.mail[0][1])
        self.assertEqual(self.state(chair), "cancelled")
        self.assertFalse(self.step())

    def test_failed_assistants_are_named(self):
        self.council()
        self.end("codex", status="failed")
        self.end("antigravity", "claude")
        self.deliver(), self.step()
        self.assertIn("Antigravity、Claude Code 回答完了，Codex 沒有回答。", self.bodies()[-1])

    def test_no_mail_means_the_local_chair_sums_up(self):
        chair = self.council()
        self.end("codex", "antigravity", "claude")
        self.deliver(), self.step(), self.deliver()
        self.step(0, ("failed", "還沒設定寄信"))
        self.assertIn("改由本機助手統整", self.bodies()[-1])
        self.assertEqual(self.state(chair), "queued")

    def test_cancelled_discussion_is_never_mailed(self):
        chair = self.council()
        self.end("codex", "antigravity", "claude")
        self.deliver(), self.step(), self.deliver()
        self.post(event("!cancel " + chair, thread_ts=ROOT))
        self.deliver()
        self.assertTrue(self.step())
        self.assertFalse(self.step())
        self.assertEqual((self.mail, self.rows("SELECT state FROM mail")), ([], [("cancelled",)]))

    def test_waits_for_named_assistants_that_read_slack(self):
        svc = s.Service(ON, self.store, None, FakeWeb(), self.root / "stop", clock=lambda: self.now)
        self.council("Pilot Scout Relay codex antigravity claude 你們都同意嗎?")
        self.end("codex", "antigravity", "claude")
        self.deliver()
        now = f"{self.now:.6f}"
        self.assertFalse(self.step())
        svc.on_event(from_scout("別串", thread_ts="1797572104.000000", ts=now))
        svc.on_event(relay("沒有標籤", thread_ts=ROOT, ts=now))
        self.assertFalse(self.step())
        svc.on_event(from_scout("我同意", thread_ts=ROOT, ts=now))
        self.assertFalse(self.step())
        svc.on_event(relay("[Relay] 我也同意", thread_ts=ROOT, ts=now))
        self.assertTrue(self.step())
        self.assertIn("Claude Code、Scout、Relay 回答完了", self.bodies()[-1])

    def test_a_silent_assistant_never_blocks_for_long(self):
        self.post(event("叫 Pilot 和 Scout 看這版", thread_ts=ROOT))
        self.assertFalse(self.step())
        self.assertTrue(self.step(mail.COMPANY + 5))
        self.assertIn("Scout 沒有回答", self.bodies()[-1])

    def test_a_waiting_group_does_not_hold_up_a_later_request(self):
        self.council()
        self.assertEqual(self.post(event("叫 Pilot 看另一件", thread_ts="1797572999.000000")), "MAIL-0002")
        self.assertTrue(self.step())
        self.assertEqual([m[0] for m in self.mail], [2])

    def test_switched_off_while_waiting(self):
        chair = self.council()
        self.end("codex", "antigravity", "claude")
        mail.drop_all(self.store, self.now)
        self.assertEqual(self.state(chair), "queued")

    def test_a_name_that_is_not_there_sends_nothing(self):
        self.council("大家都同意嗎?")
        self.assertEqual(self.rows("SELECT count(*) FROM mail"), [(0,)])

    def test_reply_shape(self):
        parse = lambda **d: intent.parse_reply(json.dumps(dict(d, dispatch=True)))
        self.assertEqual(parse(mode="task", assistants=[], mail=True), ("task", (), ("mail",)))
        self.assertEqual(parse(mode="council", assistants=["codex"], mail=True), ("task", ("codex",), ("mail",)))
        for bad in (dict(mode="task", assistants=[]), dict(mode="task", assistants=[], mail="yes"),
                    dict(mode="council", assistants=["codex"], mail=False)):
            with self.assertRaises(ValueError, msg=bad):
                parse(**bad)

    def test_catch_up_finds_requests_and_answers(self):
        self.post(event("叫 Pilot 看這版", thread_ts=ROOT))
        self.step()
        with self.store.tx() as db:
            self.assertEqual(catchup.recent_threads(db, CHANNEL, self.now, self.now - 600), [ROOT])
        web = FakeWeb()
        web.conversations_history = lambda **kw: dict(ok=True, messages=[
            dict(type="message", user=OWNER, client_msg_id="a", ts=f"{self.now - 20:.6f}", text="叫 Pilot 看另一版")])
        web.conversations_replies = lambda **kw: dict(ok=True, messages=[
            dict(type="message", user=OWNER, app_id="A0PILOT", thread_ts=ROOT, ts=f"{self.now - 10:.6f}",
                 text="[Pilot] MAIL-0001｜可以")])
        svc = s.Service(ON, self.store, None, web, self.root / "stop", clock=lambda: self.now)
        svc.catch_up(self.now - 600, self.now, pause=0)
        self.assertEqual(self.rows("SELECT id,answer IS NOT NULL FROM mail ORDER BY id"), [(1, 1), (2, 0)])


class Transport(unittest.TestCase):
    CREDS = staticmethod(lambda: ("https://script.google.com/macros/s/" + "A" * 40 + "/exec", "k" * 43))

    def ask(self, body=None, error=None):
        opener = Mock()
        opener.open.side_effect = error
        opener.open.return_value = io.BytesIO(body or b"")
        return mail.send(7, "https://x", lambda d: mail.call(d, self.CREDS, opener)), opener

    def test_answers(self):
        result, opener = self.ask(b'{"ok":true}')
        self.assertEqual(result, ("sent", None))
        self.assertEqual(json.loads(opener.open.call_args.args[0].data), dict(id="MAIL-0007", link="https://x", key="k" * 43))
        for body, state in ((b'{"ok":false,"error":"denied"}', "failed"), (b'{"ok":false,"error":"limit"}', "failed"),
                            (b'{"ok":false,"error":"mail"}', "retry"), (b"<html>sign in</html>", "retry"), (b"[]", "retry"),
                            (b'{"ok":"yes"}', "retry"), (b"\xff", "retry")):
            self.assertEqual(self.ask(body)[0][0], state, body)
        for error in (TimeoutError(), urllib.error.URLError("x"), ConnectionResetError()):
            state, why = self.ask(error=error)[0]
            self.assertEqual(state, "retry")
            self.assertNotIn("k" * 43, why)

    def test_missing_or_odd_credentials(self):
        good = self.CREDS()
        for url, key in ((None, None), (good[0], None), ("https://evil.example/exec", good[1]), (good[0], "short")):
            with self.assertRaises(LookupError):
                mail.credentials({"MAIL_URL": url, "MAIL_KEY": key}.get)

    def test_redirects_stay_with_google(self):
        handler, req = mail._Stay(), urllib.request.Request("https://script.google.com/x", b"secret", method="POST")
        ok = handler.redirect_request(req, io.BytesIO(), 302, "", {}, "https://script.googleusercontent.com/macros/echo?x=1")
        self.assertEqual((ok.get_method(), ok.data), ("GET", None))       # the key is not sent on
        for url in ("https://accounts.google.com/x", "https://script.googleusercontent.com.evil.example/"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                handler.redirect_request(req, io.BytesIO(), 302, "", {}, url)
            caught.exception.close()


@unittest.skipUnless(shutil.which("node"), "node not installed")
class Script(unittest.TestCase):
    """The Google script itself, run in Node with stand-ins for Google's services."""
    HARNESS = """
const mails=[], props={}; let broken=false;
const ContentService={MimeType:{JSON:1},createTextOutput:t=>({setMimeType:()=>t})};
const LockService={getScriptLock:()=>({tryLock:()=>true,releaseLock:()=>{}})};
const PropertiesService={getScriptProperties:()=>({getProperties:()=>({...props}),getProperty:k=>k in props?props[k]:null,setProperty:(k,v)=>{props[k]=v},deleteProperty:k=>{delete props[k]}})};
let triggers=[{h:'other'},{h:'watch'}];
const ScriptApp={getProjectTriggers:()=>triggers.map(t=>({t,getHandlerFunction:()=>t.h})),deleteTrigger:x=>{triggers=triggers.filter(t=>t!==x.t)},
  newTrigger:h=>({timeBased:()=>({everyMinutes:m=>({create:()=>{triggers.push({h,m})}})})})};
const Session={getEffectiveUser:()=>({getEmail:()=>'owner@example.com'}),getScriptTimeZone:()=>'UTC'};
const Utilities={formatDate:d=>d.toISOString()};
const MailApp={sendEmail:(...a)=>{if(broken)throw 1;mails.push(a)},getRemainingDailyQuota:()=>99};
"""

    def run_script(self, body):
        out = subprocess.run(["node", "-"], input=body.encode("utf-8"), capture_output=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr.decode("utf-8", "replace"))
        return json.loads(out.stdout.decode("utf-8"))

    def test_outage_mail(self):
        link = mail.link(SITE, CHANNEL, ROOT, "1798556943.531689")
        got = self.run_script(self.HARNESS + setup.script(ON["mail_assistant"], "K" * 43) + "const LINK=" + json.dumps(link) + """;
const ask=o=>JSON.parse(doPost({postData:{contents:JSON.stringify(o)}})), key='K'.repeat(43), r={};
const quiet=m=>{props.beat=String(Date.now()-m*6e4)};
watch(); r.never=mails.length; r.off=ask({key,beat:true}); r.nokey=ask({key:'x',beat:true});
install(); r.triggers=triggers; r.hello=mails.length; r.on=ask({key,beat:true}); quiet(14); watch(); r.fine=mails.length;
quiet(16); broken=true; try{watch()}catch(x){} broken=false; r.unsent='alarm:sent' in props;
watch(); watch(); r.alarm=mails.length; r.mail=mails[1]; r.back=ask({key,beat:true}); ask({key,beat:true}); r.after=mails.length; r.last=mails[2];
quiet(16); watch(); r.second=mails.length;
r.ask=ask({key,id:'MAIL-0001',link:LINK}); r.kept='beat' in props && 'alarm:on' in props;
console.log(JSON.stringify(r));""")
        self.assertEqual((got["never"], got["off"], got["nokey"]["error"]), (0, {"ok": True, "watching": False}, "denied"))
        self.assertEqual(got["triggers"], [{"h": "other"}, {"h": "watch", "m": 5}])
        self.assertEqual((got["hello"], got["on"]["watching"], got["fine"], got["unsent"]), (1, True, 1, False))
        self.assertEqual((got["alarm"], got["after"], got["second"]), (2, 3, 4))       # once per silence, once when it is back
        self.assertEqual(got["mail"][:2], ["owner@example.com", "[Agent Desk 警報] 電腦上的 Agent Desk 停了"])
        self.assertIn("恢復", got["last"][1])
        self.assertEqual((got["ask"]["ok"], got["kept"]), (True, True))

    def test_script(self):
        link = mail.link(SITE, CHANNEL, ROOT, "1798556943.531689")
        body = self.HARNESS + setup.script(ON["mail_assistant"], "K" * 43) + "const LINK=" + json.dumps(link) + """;
const ask=o=>JSON.parse(doPost({postData:{contents:typeof o==='string'?o:JSON.stringify(o)}}));
const good={key:'K'.repeat(43),id:'MAIL-0001',link:LINK}, r={};
r.junk=ask('nope'); r.nokey=ask({...good,key:''}); r.ping=ask({key:good.key,ping:true});
r.bad=[{link:'https://evil.example/archives/C1/p1798556943531689'},{link:LINK+'\\nBcc: a@b.c'},{id:'MAIL-1\\nX'},{link:LINK+'&x=1'}].map(x=>ask({...good,...x}).error);
r.before=mails.length; broken=true; r.broken=ask(good).error; broken=false;
r.first=ask(good); r.again=ask({...good,id:'MAIL-0002'}); r.count=mails.length; r.mail=mails[0];
for(let i=0;i<29;i++) props[String(1797000000000000+i)]=String(Date.now());
r.limit=ask({...good,link:LINK.replace('531689','531690')}).error;
console.log(JSON.stringify(r));"""
        got = self.run_script(body)
        self.assertEqual((got["junk"]["error"], got["nokey"]["error"], got["ping"]["left"]), ("bad", "denied", 99))
        self.assertEqual((set(got["bad"]), got["before"], got["broken"]), ({"bad"}, 0, "mail"))
        self.assertEqual((got["first"]["ok"], got["again"]["repeated"], got["count"], got["limit"]), (True, True, 1, "limit"))
        to, subject, text = got["mail"]
        self.assertEqual((to, subject), ("pilot@example.com", "[Agent Desk] MAIL-0001｜請到 Slack 回覆"))
        self.assertIn(link, text)
        self.assertIn("[Pilot] MAIL-0001｜", text)


class Alarm(Base):
    """Signs of life to the script, which mails the owner when they stop."""
    def loop(self, *answers, state="connected"):
        """Run the loop once per answer. Returns the pauses between them."""
        waits, answers, asked = [], list(answers), []

        def call(data):
            asked.append(data)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        def wait(seconds):
            waits.append(seconds)
            if not answers or state != "connected":
                svc.halt.set()
        svc = s.Service(ON, self.store, None, Mock(), self.root / "stop", clock=lambda: self.now, alarm=call)
        svc.slack_state = state
        with patch.object(svc.halt, "wait", wait):
            svc.alarm_loop()
        self.assertTrue(all(a == {"beat": True} for a in asked))
        return waits, len(asked)

    def test_signs_of_life(self):
        # Never 15 minutes apart, also before it is set up, or setting it up would end in a false alarm.
        self.assertEqual(self.loop(dict(ok=True, watching=True), dict(ok=False, error="bad"), dict(ok=True, watching=False),
                                   TimeoutError(), ValueError(), LookupError()), ([300, 300, 300, 60, 60, 60], 6))
        self.assertEqual(self.rows("SELECT problem FROM alarm"), [("LookupError",)])
        self.loop(dict(ok=True, watching=True))
        self.assertEqual(self.rows("SELECT at,problem FROM alarm"), [(self.now, None)])

    def test_silent_while_slack_is_down(self):
        self.assertEqual(self.loop(dict(ok=True, watching=True), state="connecting"), ([10], 0))

    def test_only_when_switched_on(self):
        self.addCleanup(config)
        with self.assertRaises(ValueError):
            config(alarm=True)              # the script belongs to mail_assistant
        self.assertIs(config(mail_assistant=HELPER, alarm=True)["alarm"], True)
        for alarm, threads in ((None, 0), (mail.call, 1)):
            svc = s.Service(ON, self.store, None, Mock(), self.root / "stop", alarm=alarm)
            with patch.object(s.threading, "Thread") as thread:
                svc.start_threads()
            self.assertEqual(sum(c.kwargs.get("name") == "alarm" for c in thread.call_args_list), threads)


class Setup(unittest.TestCase):
    def test_key_is_stored_only_with_a_valid_address_and_never_printed(self):
        good = "https://script.google.com/macros/s/" + "A" * 40 + "/exec"
        for answers in (["nope"] * 5, ["nope", good]):
            stored, printed, clip = {}, [], []
            with patch.object(setup.vault, "write", stored.__setitem__), patch.object(setup, "clipboard", clip.append), \
                 patch.object(setup.sys, "stdin", Mock(isatty=lambda: True)), patch.object(setup.s, "load_config", lambda: ON), \
                 patch("builtins.input", Mock(side_effect=answers)), patch.object(setup, "check", lambda: 0), \
                 patch("builtins.print", lambda *a: printed.append(" ".join(map(str, a)))):
                if good in answers:
                    self.assertEqual(setup.setup(), 0)
                    self.assertEqual(stored["MAIL_URL"], good)
                    self.assertIn(stored["MAIL_KEY"], clip[0])
                    self.assertEqual(clip[-1], " ")
                    self.assertNotIn(stored["MAIL_KEY"], "\n".join(printed))
                else:
                    with self.assertRaises(SystemExit):
                        setup.setup()
                    self.assertEqual(stored, {})


if __name__ == "__main__":
    unittest.main()
