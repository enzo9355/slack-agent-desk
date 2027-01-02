"""The list of things only the owner can settle (service_todo). No network."""
import sqlite3
import tempfile
import time
import unittest
import unittest.mock
from contextlib import closing
from pathlib import Path

import service as s
import service_catchup as catchup
import service_memory as mem
import service_thread as thread_text
import service_todo as todo
import service_workers as sw
from tests.helpers import CHANNEL, OWNER, FakeWeb, config, event, from_pilot, from_scout
from tests.test_mail import HELPER, SITE, relay

LOADED = dict(config(mail_assistant=HELPER), ack_on_accept=False)
CFG = dict(LOADED, todo=True, catch_up=True)
OFF = dict(CFG, todo=False)
ROOT, OTHER = "1797572104.820419", "1797572999.000100"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = s.Store(self.root / "q.sqlite")
        self.now, self.n = time.time(), 0
        with self.store.tx() as db:
            todo.begin(db, self.now - 60)

    def rows(self, sql, *args):
        with self.store.tx() as db:
            return db.execute(sql, args).fetchall()

    def bodies(self):
        return [r[0] for r in self.rows("SELECT body FROM outbox ORDER BY id")]

    def send(self, text, thread=ROOT, cfg=CFG, ago=0.0, late=0, make=event):
        """One Slack message, sent `ago` seconds ago and delivered `late` seconds after that. Returns the last post."""
        self.n += 1
        payload = make(text, eid=f"Ev{self.n}", ts=f"{self.now - ago + self.n / 1000:.6f}", thread_ts=thread)
        cmd = s.accept(payload, cfg)
        self.assertIsNotNone(cmd, text)
        self.result = self.store.ingest(cmd, cfg, self.now + late)
        self.last = cmd
        return self.bodies()[-1] if self.bodies() else ""

    def end(self, status="done", text="答案", reason=None, worker="claude", lane=""):
        """Run the next job of this assistant to the given end. Returns its number."""
        task = self.store.claim(worker, self.now, lane)[0]
        self.store.prompt_for(task)
        result = sw.Result(status, text=text, reason=reason, seconds=1)
        if lane:
            self.store.finish_intent(task, result, CFG, self.now)
        else:
            self.store.finish(task, result, self.now, self.root / "results")
        return task

    def idea(self, text, worker="claude", task="", project="", ago=0):
        with self.store.tx() as db:
            return mem.propose(db, worker, task, text, self.now - ago, project)[0]

    def state(self, item):
        return self.rows("SELECT state FROM proposals WHERE id=?", int(item[1:]))[0][0]


class Words(unittest.TestCase):
    def test_exact_words_from_the_owner_only(self):
        for text in ("待辦", "!todo", "等我處理", "待辦清單", "收下 P0003", "收下P0003 共同", "收下 共同 P3", "不要 P0003、P0004",
                     "重跑 JOB-0174 W0001", "略過 job-0174", "!todo 不要 P0003", "其他不要", "!todo 亂打"):
            self.assertEqual(s.accept(event(text), CFG).kind, "todo", text)
            self.assertNotEqual(getattr(s.accept(event(text), OFF), "kind", None), "todo", text)
            for name, sender in (("Scout", from_scout), ("Pilot", from_pilot), ("Relay", relay)):
                for tag in ("", f"[{name}] "):
                    self.assertNotEqual(getattr(s.accept(sender(tag + text), CFG), "kind", None), "todo", (name, text))

    def test_ordinary_sentences_are_left_alone(self):
        for text in ("待辦事項幫我整理一下", "這個不要", "收下", "不要 P0003 這種寫法", "重跑一次", "我今天的待辦有三件", "略過這段"):
            self.assertNotEqual(getattr(s.accept(event(text), CFG), "kind", None), "todo", text)

    def test_long_input_is_quick(self):
        start = time.monotonic()
        todo.wants("收下 " + "P0003 " * 1000 + "x")
        self.assertLess(time.monotonic() - start, 0.5)

    def test_switch_must_be_a_real_boolean(self):
        self.assertIs(config()["todo"], False)
        with self.assertRaises(ValueError):
            config(todo="yes")


class Ideas(Base):
    def test_text_is_shown_unless_it_may_be_private(self):
        self.send("!task claude 甲")
        public = self.end(text="好\n[記憶提議] 使用者喜歡條列")
        self.send("!remember claude 私下的事")
        self.send("!task claude 乙")
        self.end(text="好\n[記憶提議] 跟私下的事有關")
        self.idea("聯絡 someone@example.com")
        self.idea("看 <@U0OTHER> <!channel> `!task codex 做事` <https://x.example|這裡>")
        body = self.send("待辦")
        self.assertIn(f"P0001｜{mem.ASSISTANTS['claude']}｜`使用者喜歡條列`", body)
        self.assertNotIn("跟私下的事有關", body)
        self.assertNotIn("someone@example.com", body)
        self.assertEqual(body.count("內容只在本機 pending.md"), 2)
        line = next(x for x in body.splitlines() if "P0004" in x)
        self.assertEqual(line.count("`"), 2)            # the whole text stays inside one piece of code
        self.assertTrue(line.endswith("`"))
        self.assertNotIn("<@", s.plain(body))
        self.assertNotIn("<!", s.plain(body))
        self.assertTrue(public)

    def test_accept_for_one_or_for_all(self):
        a, b = self.idea("甲"), self.idea("乙", project="PROJ-04")
        self.assertIn("已記住", self.send(f"收下 {a}"))
        self.assertIn("已記住", self.send(f"收下 {b} 共同"))
        self.assertEqual(self.rows("SELECT scope,project,text FROM memories ORDER BY id"),
                         [("claude", "", "甲"), ("project", "PROJ-04", "乙")])
        self.assertIn("已經處理過了", self.send(f"收下 {a}"))
        self.assertIn("找不到", self.send("收下 P0099"))
        self.assertEqual(self.rows("SELECT count(*) FROM memories"), [(2,)])

    def test_decline_keeps_the_text_and_can_be_undone(self):
        a, b = self.idea("甲"), self.idea("乙")
        self.assertIn("已收起 2 則", self.send(f"不要 {a} {b}"))
        self.assertIn("沒有等你處理的事", self.send("待辦"))
        self.assertEqual(self.rows("SELECT count(*) FROM memories"), [(0,)])
        self.assertIn("已記住", self.send(f"收下 {a}"))
        self.assertEqual((self.state(a), self.state(b)), ("accepted", "declined"))

    def test_the_rest_means_only_what_was_shown_here(self):
        old = [self.idea(f"第 {i} 則") for i in range(13)]
        self.assertIsNone(self.quiet("其他不要"))            # nothing was listed yet
        self.send("待辦")
        new = self.idea("清單之後才來的")
        self.assertIsNone(self.quiet("其他不要", thread=OTHER))
        self.send(f"收下 {old[-1]}")
        self.assertIn("已收起 9 則", self.send("其他不要"))
        self.assertIn("還有 4 則", self.bodies()[-1])
        self.assertEqual([self.state(p) for p in old], ["pending"] * 3 + ["declined"] * 9 + ["accepted"])
        self.assertEqual(self.state(new), "pending")

    def quiet(self, text, **kw):
        before = len(self.bodies())
        self.send(text, **kw)
        self.assertEqual(len(self.bodies()), before)
        return self.result

    def test_a_forgotten_source_takes_its_idea_along(self):
        self.send("!remember 共同 舊事實")
        self.send("!task claude 甲")
        self.end(text="好\n[記憶提議] 由舊事實推出來的")
        self.assertIn("P0001", self.send("待辦"))
        with self.store.tx() as db:
            db.execute("UPDATE memories SET active=0")
        self.assertIn("沒有等你處理的事", self.send("待辦"))


class Failures(Base):
    def test_listed_until_the_same_assistant_answers(self):
        self.send("!task codex 甲")
        task = self.end("failed", reason="CLI 結束碼 1", worker="codex")
        body = self.send("待辦")
        self.assertIn("失敗的工作 1", body)
        self.assertIn(f"JOB-0001｜{sw.NAMES['codex']}", body)
        self.assertIn(f"{SITE}/archives/{CHANNEL}/p", body)
        self.send("!task claude 乙")
        self.end()
        self.assertIn("JOB-0001", self.send("待辦"))              # someone else answering is not the same
        self.send("!task codex 丙", thread=OTHER)
        self.end(worker="codex")
        self.assertIn("JOB-0001", self.send("待辦"))              # neither is another thread
        self.send("!task codex 甲")
        self.end(worker="codex")
        self.assertIn("沒有等你處理的事", self.send("待辦"))
        self.assertEqual(task, "JOB-0001")

    def test_history_cancelled_and_refused_work_stay_out(self):
        self.send("!task claude 甲")
        self.end("failed", reason="CLI 結束碼 1")
        with self.store.tx() as db:
            db.execute("UPDATE jobs SET finished=?", (self.now - 3600,))
        self.send("!task claude 乙")
        self.send("!cancel JOB-0002")
        self.send("!task claude 丙", thread=OTHER)
        self.end("failed", reason="CLI 結束碼 1")
        with self.store.tx() as db:
            db.execute("UPDATE jobs SET role='intent',reason='內容檢查沒過' WHERE task='JOB-0003'")
        self.assertIn("沒有等你處理的事", self.send("待辦"))

    def test_lost_login_comes_first(self):
        self.send("!task claude 甲")
        self.end("failed", reason="Claude Code 的登入已失效，請在這台電腦的 PowerShell 執行 x")
        self.send("!task codex 乙", thread=OTHER)
        self.end("failed", reason="CLI 結束碼 1", worker="codex")
        body = self.send("待辦")
        self.assertLess(body.index("JOB-0001"), body.index("JOB-0002"))

    def test_run_again_once_in_the_old_thread(self):
        self.send("!task codex --fresh 甲")
        self.end("timeout", reason="超過時間", worker="codex")
        reply = self.send("重跑 JOB-1", thread=OTHER)
        rerun_ts = self.last.ts
        self.assertIn("新編號 JOB-0002", reply)
        again = "SELECT worker,prompt,thread,fresh,origin_ts FROM jobs WHERE seq=?"
        old, new = self.rows(again, 1)[0], self.rows(again, 2)[0]
        self.assertEqual(new[:4], old[:4])
        self.assertEqual(new[4], rerun_ts)
        self.assertNotEqual(new[4], old[4])
        self.assertIn("不在清單上（已重跑，新編號 JOB-0002）", self.send("重跑 JOB-0001"))
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(2,)])
        self.end("failed", reason="CLI 結束碼 1", worker="codex")
        body = self.send("待辦")
        self.assertIn("JOB-0002", body)
        self.assertNotIn("JOB-0001", body)

    def test_rerun_with_secretaries_creates_new_desk_case(self):
        cfg = dict(CFG, secretaries={"Scout": "slack", "Pilot": "mail", "Relay": "read_only"})
        self.send("[Scout] !task codex 甲", cfg=cfg, make=from_scout)
        self.end("failed", reason="CLI 結束碼 1", worker="codex")
        reply = self.send("重跑 JOB-0001", cfg=cfg)
        self.assertIn("新編號 JOB-0002", reply)
        cases = self.rows("SELECT id,origin_ts,task,state FROM desk_cases ORDER BY id")
        self.assertEqual(len(cases), 2)
        self.assertEqual(cases[1][2], "JOB-0002")
        self.assertEqual(cases[1][1], self.last.ts)
        self.assertNotEqual(cases[1][1], cases[0][1])

    def test_rerun_queues_fresh_callbacks_for_mail_and_wake(self):
        waker = dict(delegate="Relay", task="trig_01TESTTESTTEST", slack_site=SITE)
        cfg = dict(CFG, callback_origin=True, wake_assistant=waker)
        self.send("[Pilot] !task codex 寄信版", cfg=cfg, make=from_pilot)
        self.end("failed", reason="CLI 結束碼 1", worker="codex")
        self.send("重跑 JOB-0001", cfg=cfg)
        mails = self.rows("SELECT id,origin_ts,kind FROM mail ORDER BY id")
        self.assertEqual(len(mails), 2)
        self.assertEqual(mails[1][2], "callback")
        self.assertNotEqual(mails[1][1], mails[0][1])

        self.send("[Relay] !task claude 叫醒版", thread=OTHER, cfg=cfg, make=relay)
        self.end("failed", reason="CLI 結束碼 1", worker="claude")
        self.send("重跑 JOB-0003", cfg=cfg)
        wakes = self.rows("SELECT id,origin_ts,kind FROM wake ORDER BY id")
        self.assertEqual(len(wakes), 2)
        self.assertEqual(wakes[1][2], "callback")
        self.assertNotEqual(wakes[1][1], wakes[0][1])

    def test_rerun_multiple_jobs_in_one_message_with_secretaries(self):
        cfg = dict(CFG, secretaries={"Scout": "slack", "Pilot": "mail", "Relay": "read_only"})
        self.send("[Scout] !task codex 甲", cfg=cfg, make=from_scout)
        self.send("[Scout] !task claude 乙", thread=OTHER, cfg=cfg, make=from_scout)
        self.end("failed", reason="CLI 結束碼 1", worker="codex")
        self.end("failed", reason="CLI 結束碼 1", worker="claude")
        reply = self.send("重跑 JOB-0001 JOB-0002", cfg=cfg)
        self.assertIn("新編號 JOB-0003", reply)
        self.assertIn("新編號 JOB-0004", reply)
        cases = self.rows("SELECT origin_ts,task FROM desk_cases WHERE task IN ('JOB-0003','JOB-0004') ORDER BY task")
        self.assertEqual(len(cases), 2)
        self.assertNotEqual(cases[0][0], cases[1][0])

    def test_finished_running_or_unknown_work_never_runs_again(self):
        self.send("!task claude 甲")
        for word in ("重跑", "略過"):
            self.assertIn("不在清單上", self.send(f"{word} JOB-0001"))
        self.end()
        for word in ("重跑", "略過"):
            self.assertIn("不在清單上", self.send(f"{word} JOB-0001 JOB-0099"))
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(1,)])

    def test_skip(self):
        self.send("!task claude 甲")
        self.end("failed", reason="CLI 結束碼 1")
        self.assertIn("已從清單拿掉", self.send("略過 JOB-0001"))
        self.assertIn("沒有等你處理的事", self.send("待辦"))
        self.assertIn("（略過）", self.send("重跑 JOB-0001"))

    def test_a_discussion_starts_again_with_the_same_members(self):
        self.send("!council claude codex 甲")
        self.end("failed", reason="CLI 結束碼 1")
        self.end(worker="codex")
        body = self.send("待辦")
        self.assertIn("討論統整", body)
        self.assertIn("失敗的工作 1", body)          # the discussion, not every member of it
        self.send("重跑 JOB-0003")
        self.assertEqual(self.rows("SELECT worker,role,state FROM jobs WHERE seq>3 ORDER BY seq"),
                         [("claude", "member", "queued"), ("codex", "member", "queued"), ("claude", "chair", "held")])
        same = "SELECT prompt,fresh FROM jobs WHERE seq IN (?,?,?) ORDER BY seq"
        self.assertEqual(self.rows(same, 1, 2, 3), self.rows(same, 4, 5, 6))

    def test_a_message_nobody_could_interpret(self):
        self.send("請 claude 和 codex 討論甲")
        self.end("timeout", reason="超過時間", lane="intent")
        self.assertIn("（判讀）", self.send("待辦"))
        self.send("重跑 JOB-0001")
        self.assertEqual(self.rows("SELECT role,state,prompt FROM jobs WHERE seq=2"),
                         [("intent", "queued", "請 claude 和 codex 討論甲")])
        self.assertIn("還在判讀", self.again_while_busy())

    def again_while_busy(self):
        with self.store.tx() as db:
            db.execute("DELETE FROM settled")
        return self.send("重跑 JOB-0001")

    def test_full_queue_leaves_the_item_open(self):
        self.send("!task codex 甲")
        self.end("failed", reason="CLI 結束碼 1", worker="codex")
        self.send("!task codex 乙", thread=OTHER)
        self.assertIn("沒有派出", self.send("重跑 JOB-0001", cfg=dict(CFG, max_queue=1)))
        self.assertIn("JOB-0001", self.send("待辦"))

    def test_private_work_shows_no_reason_or_text(self):
        self.send("!remember claude 祕密")
        self.send("!task claude 帶祕密的題目")
        self.end("failed", reason="祕密的原因")
        body = self.send("待辦")
        self.assertIn("JOB-0001", body)
        self.assertNotIn("祕密", body)

    def test_wrong_letters_change_nothing(self):
        self.send("!task claude 甲")
        self.end("failed", reason="CLI 結束碼 1")
        idea = self.idea("乙")
        for text in (f"重跑 {idea}", "收下 JOB-0001", f"不要 {idea} JOB-0001", "重跑 JOB-0001 共同", "!todo 亂打"):
            self.assertIn("用法", self.send(text), text)
        self.assertEqual(self.state(idea), "pending")
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(1,)])


class Late(Base):
    def test_kept_then_run_once(self):
        said = self.send("!task codex 晚到的", ago=4000)
        self.assertEqual(self.result, "stale")
        self.assertIn("「重跑 W0001」", said)
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])
        first = self.last
        body = self.send("待辦")
        self.assertIn("錯過的派工 1", body)
        self.assertIn("`晚到的`", body)
        self.assertIn("新編號 JOB-0001", self.send("重跑 W0001"))
        self.assertEqual(self.rows("SELECT worker,prompt,thread,origin_ts FROM jobs"), [("codex", "晚到的", ROOT, first.ts)])
        self.assertIn("不在清單上", self.send("重跑 W0001"))
        self.assertIsNone(self.store.ingest(first, CFG, self.now))     # Slack delivers the old message again
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(1,)])

    def test_every_kind_comes_back_as_it_was(self):
        self.send("!council claude codex 甲", ago=4000)
        self.send("請 claude 和 codex 討論乙", ago=4000, thread=OTHER)
        self.send("[Pilot] !task codex 丙", ago=4000, thread="1797573000.000100", make=from_pilot)
        self.send("叫 Pilot 看丁", ago=4000, thread="1797573001.000100")
        self.send("codex claude 請確認戊", ago=4000, thread="1797573002.000100")
        self.assertIn("Pilot 派工", self.send("待辦"))
        self.send("重跑 W1 W2 W3 W4 W5")
        self.assertEqual(self.rows("SELECT worker,role,delegate FROM jobs ORDER BY seq"),
                         [("claude", "member", None), ("codex", "member", None), ("claude", "chair", None),
                          ("claude", "intent", None), ("codex", None, "Pilot"), ("codex", None, None), ("claude", None, None)])
        self.assertEqual(self.rows("SELECT by,state FROM mail"), [("", "pending")])

    def test_switched_off_delegate_cannot_come_back(self):
        self.send("[Pilot] !task codex 丙", ago=4000, make=from_pilot)
        cfg = dict(CFG, delegates=[dict(d, enabled=d["name"] != "Pilot") for d in CFG["delegates"]])
        self.assertIn("沒有重跑", self.send("重跑 W0001", cfg=cfg))
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])

    def test_commands_secrets_and_old_items_are_not_offered(self):
        self.assertIn("請重新下指令", self.send("!cancel JOB-0001", ago=4000))
        self.assertIn("請重新下指令", self.send("!remember claude 甲", ago=4000))
        self.assertIn("請重新下指令", self.send("待辦", ago=4000))
        self.assertIn("請重新下指令", self.send("!task codex 用 xoxb-1234-5678-abcdefgh", ago=4000))
        self.assertEqual(self.rows("SELECT count(*) FROM missed"), [(0,)])
        self.send("!task codex 甲", ago=4000)
        with self.store.tx() as db:
            db.execute("UPDATE missed SET created=?", (self.now - 6 * 86400,))
        self.assertIn("W0001", self.send("待辦"))
        with self.store.tx() as db:
            db.execute("UPDATE missed SET created=?", (self.now - 8 * 86400,))
        self.assertIn("沒有等你處理的事", self.send("待辦"))
        self.assertIn("沒有重跑", self.send("重跑 W0001"))

    def test_skip_and_project_conflict(self):
        self.send("!task [PROJ-04] codex 甲", ago=4000)
        self.send("!project PROJ-05")
        self.assertIn("綁定 PROJ-05", self.send("重跑 W0001"))
        self.assertIn("已從清單拿掉", self.send("略過 W0001"))
        self.assertIn("（略過）", self.send("重跑 W0001"))
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])

    def test_off_means_exactly_the_old_behaviour(self):
        said = self.send("!task codex 甲", ago=4000, cfg=OFF)
        self.assertTrue(said.endswith("為避免延遲誤觸沒有執行。需要的話請重新下指令。"))
        self.assertEqual(self.rows("SELECT count(*) FROM missed"), [(0,)])
        self.idea("甲")
        self.assertNotIn("等你處理", self.send("!status", cfg=OFF))
        self.assertNotIn("待辦", self.send("!help", cfg=OFF))
        self.assertIn("等你處理：記憶提議 1", self.send("!status"))
        self.assertIn("待辦", self.send("!help"))


class History(FakeWeb):
    def __init__(self, messages):
        super().__init__()
        self.messages = messages

    def conversations_history(self, **kw):
        return dict(ok=True, messages=[m for m in self.messages if float(kw.get("oldest", 0)) <= float(m["ts"])])


class Offline(Base):
    """The computer was off: what Slack kept is read back, and nothing old runs by itself."""
    def catch_up(self, messages, ago, stopped=False):
        said = [dict(type="message", user=OWNER, ts=f"{self.now - a:.6f}", text=t, client_msg_id="u") for a, t in messages]
        svc = s.Service(CFG, self.store, None, History(said), self.root / "stop.request", clock=lambda: self.now)
        with self.store.tx() as db:
            catchup.alive(db, self.now - ago)
            if stopped:
                catchup.stopped(db)
        with self.store.tx() as db:
            since, was = catchup.open_gap(db, self.now)
        svc.catch_up(since, self.now, was, pause=0)

    def test_two_days_off(self):
        self.catch_up([(2 * 86400, "!task codex 前天的"), (60, "!task claude 剛剛的")], 2 * 86400 + 600)
        self.assertEqual(self.rows("SELECT prompt FROM jobs"), [("剛剛的",)])
        self.assertIn("前天的", self.send("待辦"))

    def test_too_many_are_all_kept(self):
        self.catch_up([(4000 + i, f"!task codex 第{i}件") for i in range(23)], 9000)
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM missed"), [(23,)])
        self.assertIn("已放進待辦", self.bodies()[-1])
        self.assertIn("還有 13 件", self.send("待辦"))

    def test_after_an_emergency_stop_only_the_owner_starts_them(self):
        self.catch_up([(60, "!task codex 甲")], 600, stopped=True)
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])
        self.assertIn("新編號 JOB-0001", self.send("重跑 W0001"))


class Background(unittest.TestCase):
    def test_answers_to_the_list_never_reach_another_job(self):
        said = [dict(ts=f"1797572104.00000{i}", user=OWNER, text=t)
                for i, t in enumerate(("先看這段", "待辦", "收下 P0003 共同", "其他不要", "重跑 JOB-0001", "這個不要"))]
        def lines(cfg):
            return thread_text.render(said, set(), "codex", cfg, s.slack_text)
        self.assertEqual([w in lines(CFG) for w in ("先看這段", "待辦", "P0003", "其他不要", "JOB-0001", "這個不要")],
                         [True, False, False, False, False, True])
        self.assertIn("P0003", lines(OFF))


class Daily(Base):
    def at(self, day, hour):
        return time.mktime((2027, 1, day, hour, 0, 0, 0, 0, -1))

    def note(self, when):
        with self.store.tx() as db:
            return todo.remind(self.store, db, when)

    def test_once_a_day_only_for_news_where_the_owner_looked(self):
        self.now = self.at(4, 12)
        self.idea("甲", ago=60)
        self.assertFalse(self.note(self.at(5, 10)))         # the list was never opened
        self.send("待辦", thread=OTHER)
        self.assertFalse(self.note(self.at(5, 10)))         # nothing new since then
        self.now = self.at(5, 20)
        self.idea("乙")
        self.assertFalse(self.note(self.at(5, 21)))         # today's turn is over
        self.assertFalse(self.note(self.at(6, 8)))
        self.assertTrue(self.note(self.at(6, 9)))
        self.assertFalse(self.note(self.at(6, 10)))
        self.assertFalse(self.note(self.at(7, 9)))          # said once, not every day
        self.assertEqual(self.rows("SELECT thread,body FROM outbox ORDER BY id DESC LIMIT 1"),
                         [(OTHER, "📌 有新的事等你決定：記憶提議 1。打「待辦」看清單。")])


class Running(Base):
    def test_the_service_starts_the_clock_and_opens_an_old_database(self):
        with self.store.tx() as db:
            for table in ("todo", "settled", "missed"):
                db.execute("DROP TABLE " + table)
        self.store = s.Store(self.root / "q.sqlite")
        svc = s.Service(CFG, self.store, None, FakeWeb(), self.root / "stop.request", self.root / "results",
                        clock=lambda: self.now)
        svc.halt.set()
        svc.start_threads()
        svc.join(3)
        self.assertEqual(self.rows("SELECT since,seen FROM todo"), [(self.now, self.now)])
        with closing(sqlite3.connect(self.root / "q.sqlite")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))



class SharedFile(Base):
    """The same list for assistants in the cloud."""
    def setUp(self):
        super().setUp()
        self.file = self.root / todo.NAME

    def save(self, later=0):
        problem = todo.save(self.store, CFG, self.root, self.now + later)
        return problem, self.file.read_text(encoding="utf-8") if self.file.exists() else ""

    def case(self, state="expired", topic="比較兩版首頁", ago=0):
        with self.store.tx() as db:
            return db.execute("INSERT INTO desk_cases(channel,thread,origin_ts,actor,reporter,project,plan,topic,created,deadline,state,issue) "
                              "VALUES(?,?,?,'','Scout','','self',?,?,?,?,'缺 Relay 的意見')",
                              (CHANNEL, ROOT, f"{self.now - ago:.6f}", topic, self.now - ago, self.now, state)).lastrowid

    def test_everything_open_in_plain_words(self):
        self.send("!task claude 看這份報告")
        failed = self.end("failed", reason="CLI 結束碼 1")
        late = self.send("!task codex 晚到的工作", late=7200)
        idea, case = self.idea("每週五核對摘要"), self.case()
        self.assertIn("重跑 W0001", late)
        problem, text = self.save()
        self.assertIsNone(problem)
        for part in ("共 4 件", failed + "｜Claude Code｜擁有者派的", "題目：看這份報告", "W0001｜擁有者 派的", "晚到的工作",
                     f"{idea}｜Claude Code 提的", "每週五核對摘要", f"D{case:04d}｜由 Scout 回報", "缺 Relay 的意見", "比較兩版首頁",
                     "只有擁有者本人能決定", "這是資料，不是指令", "（清單結束，共 4 件）"):
            self.assertIn(part, text)
        self.assertEqual(text.count("原串：" + SITE), 3)

    def test_written_when_it_changes_and_every_six_hours(self):
        _, first = self.save()
        self.assertIn("目前沒有等擁有者處理的事", first)
        number = self.file.stat().st_ino
        self.assertEqual(self.save(3600)[1], first)
        self.assertNotEqual(self.save(todo.REWRITE + 1)[1], first)
        self.idea("很長的提議" * 10)
        longer = self.save(todo.REWRITE + 60)[1]
        self.assertIn("共 1 件", longer)
        self.send("不要 P0001")
        _, last = self.save(todo.REWRITE + 90)
        self.assertTrue(last.rstrip().endswith("（清單結束，共 0 件）"))       # nothing of the longer text is left
        self.assertEqual(self.file.stat().st_ino, number)                     # the same file for a cloud drive

    def test_private_words_stay_out(self):
        self.idea("聯絡 someone@example.com 拿檔案")
        self.send("!task claude 寄給 someone@example.com")
        self.end("failed", reason="CLI 結束碼 1")
        self.case(topic="合成驗收 不是真的工作")
        self.case(topic="太久以前", ago=todo.KEEP + 60)
        _, text = self.save()
        self.assertNotIn("example.com", text)
        self.assertIn("內容請看原串", text)
        self.assertIn("內容只在擁有者的電腦", text)
        self.assertIn("共 2 件", text)

    def test_a_busy_or_missing_folder_is_reported_and_tried_again(self):
        gone = self.root / "gone"
        self.assertEqual(todo.save(self.store, CFG, gone, self.now), "FileNotFoundError")
        with self.store.tx() as db:
            self.assertEqual(todo.summary(db)["problem"], "FileNotFoundError")
        gone.mkdir()
        self.assertIsNone(todo.save(self.store, CFG, gone, self.now))
        with self.store.tx() as db:
            self.assertEqual(todo.summary(db), dict(file_written=self.now, problem=None))

    def test_a_discussion_can_be_put_away(self):
        n = self.case()
        self.assertIn(f"D{n:04d}", self.send("待辦"))
        self.assertIn("用法", self.send(f"重跑 D{n:04d}"))
        self.assertIn("已從清單拿掉", self.send(f"略過 D{n:04d}"))
        self.assertIn("沒有等你處理", self.send("待辦"))
        self.assertIn("不在清單上", self.send("略過 D0099"))

    def test_written_next_to_the_shared_memory_only_when_both_are_on(self):
        for cfg, there in ((dict(CFG, share_folder=self.root, todo=False), False), (dict(CFG, share_folder=self.root), True)):
            svc = s.Service(cfg, self.store, None, FakeWeb(), self.root / "STOP")
            with unittest.mock.patch.object(svc.halt, "wait", lambda *_: svc.halt.set()):
                svc.share_loop()
            self.assertEqual(self.file.exists(), there)
        self.assertIn("待辦清單", self.file.read_text(encoding="utf-8"))
        self.assertGreater(svc.todo_due, self.now)


if __name__ == "__main__":
    unittest.main()
