"""Offline tests for the resident service. No Slack, no tokens, no vendor CLI."""
import json
import os
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import service as s
import service_intent as intent
import service_memory as mem
import service_workers as sw
import vault
from tests.helpers import CFG, CHANNEL, FakeWeb, LIVE, RAW, config, event

ROOT = Path(__file__).resolve().parent.parent
# Made-up credentials, joined here so that no complete token ever stands in the source.
FAKE_BOT, FAKE_KEY, FAKE_GIT = "xox" + "b-1234-5678-abcdefgh", "sk-" + "ant-abcdefghijklmnopqrstu", "gh" + "p_" + "a" * 30


class Parsing(unittest.TestCase):
    def test_owner_task_routes_and_replies_in_thread(self):
        c = s.accept(event("!task claude 幫我整理會議重點"), CFG)
        self.assertEqual((c.kind, c.worker, c.prompt), ("task", "claude", "幫我整理會議重點"))
        self.assertEqual(c.thread, c.ts)
        r = s.accept(event("!task 寫一個 python 腳本", thread_ts="1700000100.000100"), CFG)
        self.assertEqual((r.worker, r.thread), ("auto", "1700000100.000100"))
        self.assertEqual(s.accept(event("!task agy 摘要"), CFG).worker, "antigravity")
        multi = s.accept(event("!task codex\n第一行\n第二行"), CFG)
        self.assertEqual(multi.prompt, "第一行\n第二行")

    def test_slack_escapes_are_undone(self):
        c = s.accept(event("!task claude a &lt; b &amp;&amp; <https://x.example/p|x.example> ok"), CFG)
        self.assertEqual(c.prompt, "a < b && https://x.example/p ok")

    def test_only_plain_owner_messages_dispatch(self):
        rejected = [
            event("!task claude hi", user="UOTHER"),
            event("!task claude hi", user=CFG["bot_user"]),
            event("!task claude hi", bot_id="B1"),
            event("!task claude hi", app_id="A1"),
            event("!task claude hi", bot_profile={}),
            event("!task claude hi", subtype="message_changed"),
            event("!task claude hi", subtype="thread_broadcast"),
            event("!task claude hi", edited={"ts": "1"}),
            event("!task claude hi", channel="COTHER"),
            event("!task claude hi", team="TOTHER"),
            event("!task claude hi", channel_type="im"),
            event("!dispatch JOB-0001 claude hi"),
            event("hello !task claude hi"),
            event("!task claude " + "x" * 7000),
            event("!task claude hi", eid="bad"),
        ]
        for payload in rejected:
            self.assertIsNone(s.accept(payload, CFG), payload["event"])
        other_app = event("!task claude hi")
        other_app["api_app_id"] = "AOTHER"
        self.assertIsNone(s.accept(other_app, CFG))

    def test_control_commands(self):
        self.assertEqual(s.accept(event("!status"), CFG).kind, "status")
        self.assertEqual(s.accept(event("!help"), CFG).kind, "help")
        self.assertEqual(s.accept(event("!task"), CFG).kind, "help")
        self.assertEqual(s.accept(event("!cancel job-0003"), CFG).target, "JOB-0003")


class Routing(unittest.TestCase):
    def test_auto_route_uses_only_configured_clis(self):
        for text in ("幫我寫 PowerShell 腳本", "把這篇文章濃縮成三點"):
            for only in s.WORKERS:
                self.assertEqual(sw.route(text, (only,)), only)
        self.assertEqual(sw.route("幫我寫 PowerShell 腳本", ("claude", "antigravity")), "claude")
        self.assertEqual(sw.route("把這篇文章濃縮成三點", ("codex", "antigravity")), "codex")

    def test_launcher_must_be_an_existing_absolute_exe(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe, script = Path(tmp) / "tool.exe", Path(tmp) / "tool.cmd"
            exe.touch()
            script.touch()
            self.assertEqual(sw.resolve({"launcher": str(exe)}, "codex"), exe.resolve())
            for bad in ({"launcher": str(script)}, {"launcher": "tool.exe"}, {"launcher": str(exe) + "x"},
                        {"launcher": tmp}, {}, None):
                with self.assertRaises((ValueError, KeyError, OSError), msg=bad):
                    sw.resolve(bad, "codex")

    def test_auto_route(self):
        self.assertEqual(sw.route("幫我寫 PowerShell 腳本"), "codex")
        self.assertEqual(sw.route("這段 Python 為什麼報錯"), "codex")
        self.assertEqual(sw.route("把這篇文章濃縮成三點"), "claude")

    def test_argv_is_sandboxed(self):
        exe = Path(r"C:\x\tool.exe")
        claude = sw.argv_for("claude", exe, {}, 600)
        self.assertIn("--restricted", claude)
        self.assertEqual(claude[claude.index("--tools") + 1], "")
        self.assertEqual(claude[claude.index("--setting-sources") + 1], "")
        codex = sw.argv_for("codex", exe, {}, 900)
        self.assertEqual(codex[codex.index("--sandbox") + 1], "read-only")
        self.assertEqual(codex[-1], "-")
        agy = sw.argv_for("antigravity", exe, {"model": "gemini-4-neon-medium"}, 600)
        for name in ("apps","shell_tool","memories"):
            self.assertEqual(codex[codex.index(name)-1],"--disable")
        settings=json.loads(agy[agy.index("--settings")+1])
        self.assertEqual(settings["permissions"]["allow"],[])
        self.assertEqual(set(settings["permissions"]["deny"]),{
            "read_file(*)","write_file(*)","command(*)","read_url(*)","execute_url(*)","mcp(*)"})
        self.assertFalse(settings["useG1Credits"])
        self.assertEqual(settings["toolPermission"],"strict")
        self.assertEqual(agy[agy.index("--print-timeout") + 1], "580s")
        for argv in (claude, codex, agy):
            self.assertFalse(any(f in a.lower() for a in argv for f in sw.FORBIDDEN))
        task = "請解釋 --dangerously-skip-permissions 是什麼\n第二行 \"引號\""
        full, stdin = sw.with_prompt("antigravity", agy, task)
        self.assertEqual((full[-1], stdin), ("--print=" + task, b"1"))
        full, stdin = sw.with_prompt("claude", claude, task)
        self.assertEqual((full, stdin), (claude, b"1" + task.encode("utf-8")))
        for worker in s.WORKERS:
            self.assertNotIn("--model", sw.argv_for(worker, exe, {}, 600))
            with self.assertRaises(ValueError):
                sw.argv_for(worker, exe, {"model": "x --dangerously-skip-permissions"}, 600)

    def test_child_env_has_no_secrets(self):
        with patch.dict(os.environ, {"SLACK_BOT_TOKEN": "x", "ANTHROPIC_API_KEY": "k", "OPENAI_API_KEY": "k",
                                     "GEMINI_API_KEY": "k", "SystemRoot": r"C:\Windows"}):
            env = sw.child_env(r"C:\tools\claude.exe", "claude")
        self.assertFalse({"SLACK_BOT_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"} & set(env))
        self.assertEqual(env["PATH"].split(os.pathsep)[0], r"C:\tools")

    def test_parse_outputs(self):
        ok = json.dumps(dict(type="result", subtype="success", is_error=False, result=" 答案 ", num_turns=1))
        self.assertEqual(sw.parse("claude", ok.encode())[0], "答案")
        with self.assertRaises(ValueError):
            sw.parse("claude", json.dumps(dict(type="result", subtype="error", is_error=True)).encode())
        self.assertEqual(sw.parse("codex", "結果\n".encode())[0], "結果")
        with self.assertRaises(ValueError):
            sw.parse("codex", b"  ")
        self.assertEqual(sw.parse("antigravity", b'{"status":"SUCCESS","response":"ok"}')[0], "ok")
        with self.assertRaises(ValueError):
            sw.parse("antigravity", b'{"status":"ERROR"}')

    def test_scrub(self):
        text = f"token {FAKE_BOT} and {FAKE_KEY} and {FAKE_GIT}"
        out = sw.scrub(text)
        for secret in (FAKE_BOT, FAKE_KEY, FAKE_GIT):
            self.assertNotIn(secret, out)
        self.assertEqual(out.count("[已遮蔽]"), 3)

    def test_split_keeps_fences(self):
        body = "intro\n```python\n" + "print(1)\n" * 3000 + "```\nend\n"
        parts = s.split(body, 2000)
        self.assertTrue(all(len(p) <= 2000 for p in parts))
        for p in parts:
            self.assertEqual(p.count("```") % 2, 0, p[:40])
        self.assertEqual("".join(parts).count("print(1)"), 3000)


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = s.Store(self.root / "q.sqlite")
        self.now = time.time()

    def cmd(self, text, eid="Ev1", **kw):
        return s.accept(event(text, eid=eid, ts=kw.pop("ts", f"{self.now:.6f}"), **kw), CFG)

    def outbox(self):
        with self.store.tx() as db:
            return [r[0] for r in db.execute("SELECT body FROM outbox ORDER BY id")]

    def test_once_per_event_and_message(self):
        c = self.cmd("!task claude 你好")
        self.assertEqual(self.store.ingest(c, CFG, self.now), "JOB-0001")
        self.assertIsNone(self.store.ingest(c, CFG, self.now))
        again = self.cmd("!task claude 你好", eid="Ev2")       # same message, new envelope
        self.assertIsNone(self.store.ingest(again, CFG, self.now))
        other = self.cmd("!task 修這個 bug", eid="Ev3", ts=f"{self.now + 1:.6f}")
        self.assertEqual(self.store.ingest(other, CFG, self.now), "JOB-0002")
        with self.store.tx() as db:
            self.assertEqual(db.execute("SELECT worker,requested FROM jobs WHERE seq=2").fetchone(), ("codex", "auto"))

    def test_stale_and_limits(self):
        old = self.cmd("!task claude 你好", ts=f"{self.now - 4000:.6f}")
        self.assertEqual(self.store.ingest(old, CFG, self.now), "stale")
        self.assertIn("沒有執行", self.outbox()[-1])
        cfg = dict(CFG, max_queue=1)
        self.assertTrue(self.store.ingest(self.cmd("!task claude a", eid="Ev5", ts=f"{self.now+1:.6f}"), cfg, self.now))
        self.assertEqual(self.store.ingest(self.cmd("!task claude b", eid="Ev6", ts=f"{self.now+2:.6f}"), cfg, self.now),
                         "rejected")

    def test_claim_finish_and_render(self):
        self.store.ingest(self.cmd("!task claude 你好"), CFG, self.now)
        self.assertIsNone(self.store.claim("codex", self.now))
        task, prompt = self.store.claim("claude", self.now)
        self.assertEqual((task, prompt), ("JOB-0001", "你好"))
        self.assertIsNone(self.store.claim("claude", self.now))
        self.store.prompt_for(task)     # decides whether the result may be shown, as in the live worker
        self.store.finish(task, sw.Result("done", text="結果 " + FAKE_BOT, seconds=3.2), self.now,
                          self.root / "results")
        body = self.outbox()[-1]
        self.assertTrue(body.startswith("✅ **JOB-0001**｜Claude Code｜完成"))
        self.assertNotIn(FAKE_BOT, body)
        self.assertTrue((self.root / "results" / "JOB-0001.md").is_file())
        self.store.finish(task, sw.Result("failed"), self.now)          # second finish is ignored
        self.assertEqual(len(self.outbox()), 1)

    def test_recover_never_reruns(self):
        self.store.ingest(self.cmd("!task claude 你好"), CFG, self.now)
        self.store.claim("claude", self.now)
        with self.store.tx() as db:
            db.execute("INSERT INTO outbox(task,channel,thread,body,state,created) VALUES('x','C','1','b','sending',0)")
        self.store.recover(self.now)
        with self.store.tx() as db:
            self.assertEqual(db.execute("SELECT state FROM jobs").fetchone()[0], "interrupted")
            states = [r[0] for r in db.execute("SELECT state FROM outbox ORDER BY id")]
        self.assertEqual(states, ["uncertain", "pending"])
        self.assertIsNone(self.store.claim("claude", self.now))

    def test_cancel(self):
        self.store.ingest(self.cmd("!task claude a"), CFG, self.now)
        self.store.ingest(self.cmd("!task claude b", eid="Ev2", ts=f"{self.now+1:.6f}"), CFG, self.now)
        self.store.claim("claude", self.now)
        self.store.ingest(self.cmd("!cancel JOB-0002", eid="Ev3", ts=f"{self.now+2:.6f}"), CFG, self.now)
        self.store.ingest(self.cmd("!cancel JOB-0001", eid="Ev4", ts=f"{self.now+3:.6f}"), CFG, self.now)
        self.assertTrue(self.store.cancel_requested("JOB-0001"))
        self.assertIsNone(self.store.claim("claude", self.now))
        replies = self.outbox()
        self.assertIn("已取消", replies[0])
        self.assertIn("正在終止", replies[1])

    def test_status_reply(self):
        self.store.beat(self.now - 3600, "connected", 1, self.now)
        self.store.ingest(self.cmd("!status"), CFG, self.now)
        self.assertIn("Slack：已連線", self.outbox()[-1])


class Memory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = s.Store(self.root / "q.sqlite", self.root / "memory")
        self.now = time.time()
        self.n = 0

    def send(self, text, thread=None):
        self.n += 1
        ts = f"{self.now + self.n:.6f}"
        extra = {"thread_ts": thread} if thread else {}
        return self.store.ingest(s.accept(event(text, eid=f"Ev{self.n}", ts=ts, **extra), CFG), CFG, self.now + self.n), ts

    def last_reply(self):
        with self.store.tx() as db:
            return db.execute("SELECT body FROM outbox ORDER BY id DESC LIMIT 1").fetchone()[0]

    def run_job(self, worker, answer):
        task, _ = self.store.claim(worker, self.now)
        prompt = self.store.prompt_for(task)
        self.store.finish(task, sw.Result("done", text=answer, seconds=1), self.now)
        return task, prompt

    def test_parse_memory_commands(self):
        c = s.accept(event("!remember 報告一律用繁體中文"), CFG)
        self.assertEqual((c.kind, c.worker, c.prompt), ("remember", "", "報告一律用繁體中文"))
        self.assertEqual(s.accept(event("!remember global 報告一律用繁體中文"), CFG).worker, "global")
        c = s.accept(event("!remember claude 寫作要短"), CFG)
        self.assertEqual((c.worker, c.prompt), ("claude", "寫作要短"))
        self.assertEqual(s.accept(event("!remember agy 用 Gemini"), CFG).worker, "antigravity")
        self.assertEqual(s.accept(event("!remember p0003"), CFG).target, "P0003")
        self.assertEqual(s.accept(event("!remember P0003 共同"), CFG).worker, "shared")
        self.assertEqual(s.accept(event("!remember P0003 亂寫"), CFG).kind, "help")
        self.assertEqual(s.accept(event("!remember claude"), CFG).kind, "help")
        self.assertEqual(s.accept(event("!forget m0001"), CFG).target, "M0001")
        self.assertEqual(s.accept(event("!memory"), CFG).worker, "")
        self.assertEqual(s.accept(event("!memory codex"), CFG).worker, "codex")
        self.assertIsNone(s.accept(event("!remember 記住我", user="UOTHER"), CFG))   # still owner only

    def test_remember_list_forget_and_mirror(self):
        self.assertEqual(self.send("!remember global 報告一律用繁體中文")[0], "remember")
        self.assertIn("M0001", self.last_reply())
        self.send("!remember codex 我的專案用 Python 3.14")
        self.send("!memory")
        listing = self.last_reply()
        self.assertIn("M0001", listing)
        self.assertIn("M0002", listing)
        self.assertNotIn("報告一律用繁體中文", listing)
        self.assertNotIn("Python 3.14", listing)
        self.assertIn("Python 3.14", (self.root / "memory" / "codex.md").read_text(encoding="utf-8"))
        self.assertIn("報告一律用繁體中文", (self.root / "memory" / "global.md").read_text(encoding="utf-8"))
        self.send("!forget M0001")
        self.assertIn("已忘記", self.last_reply())
        self.assertNotIn("繁體中文", (self.root / "memory" / "global.md").read_text(encoding="utf-8"))
        self.send("!forget M0001")
        self.assertIn("找不到", self.last_reply())

    def test_secrets_and_oversize_are_refused(self):
        self.send("!remember global 我的 bot token 是 " + FAKE_BOT)
        self.assertIn("沒有記住", self.last_reply())
        self.send("!remember global " + "長" * (mem.MAX_ENTRY + 1))
        self.assertIn("最多", self.last_reply())
        with self.store.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 0)

    def test_prompt_carries_global_and_own_memory_only(self):
        self.send("!remember global 回答用繁體中文")
        self.send("!remember codex 只用標準函式庫")
        self.send("!remember claude 寫作要短")
        self.send("!task claude 介紹一下自己")
        _, prompt = self.run_job("claude", "好")
        self.assertIn("回答用繁體中文", prompt)
        self.assertIn("寫作要短", prompt)
        self.assertNotIn("只用標準函式庫", prompt)
        self.assertTrue(prompt.endswith("介紹一下自己"))

    def test_thread_followup_sees_earlier_answers_across_assistants(self):
        task1, ts = self.send("!task claude 幫我想三個產品名")
        self.send("!task claude 另一串的事")                     # different thread
        self.run_job("claude", "1. 星橋 2. 雲梯 3. 光帆")
        self.run_job("claude", "另一串的回答")
        self.send("!task codex 把第二個名字做成 python 常數", thread=ts)
        task3, prompt = self.run_job("codex", "BRAND = '雲梯'")
        self.assertIn("幫我想三個產品名", prompt)
        self.assertIn("星橋 2. 雲梯", prompt)
        self.assertNotIn("另一串", prompt)
        self.assertTrue(prompt.endswith("把第二個名字做成 python 常數"))

    def test_followup_waits_for_the_answer_it_follows(self):
        _, ts = self.send("!task claude 第一步")
        self.send("!task codex 第二步", thread=ts)
        self.assertIsNone(self.store.claim("codex", self.now))      # claude's answer not in yet
        self.run_job("claude", "第一步的結果")
        task, prompt = self.run_job("codex", "ok")
        self.assertIn("第一步的結果", prompt)

    def test_auto_followup_stays_with_thread_assistant(self):
        _, ts = self.send("!task antigravity 寫一首短詩")
        self.run_job("antigravity", "詩")
        self.send("!task 改成五個字", thread=ts)
        self.assertIsNotNone(self.store.claim("antigravity", self.now))
        self.send("!task 寫一個 python 函式")                      # new thread: normal routing
        self.assertIsNotNone(self.store.claim("codex", self.now))

    def test_proposal_needs_the_owner(self):
        self.send("!task claude 幫我排週報格式")
        task, _ = self.run_job("claude", "格式如下……\n\n[記憶提議] 週報固定分成進度、風險、下週三段")
        reply = self.last_reply()
        self.assertNotIn("[記憶提議]", reply.split("💡")[0])
        self.assertIn("!remember P0001", reply)
        with self.store.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 0)
            answer = db.execute("SELECT answer FROM jobs WHERE task=?", (task,)).fetchone()[0]
        self.assertNotIn("記憶提議", answer)
        self.send("!remember P0001")
        self.assertIn("M0001", self.last_reply())
        self.send("!remember P0001")
        self.assertIn("已經處理過", self.last_reply())
        self.send("!task codex 再來一個")
        self.run_job("codex", "好\n[記憶提議] 報表一律用公制單位")
        self.send("!remember P0002 共同")
        self.assertIn("全域共同", self.last_reply())
        self.send("!task claude 下週的週報")
        _, prompt = self.run_job("claude", "好")
        self.assertIn("進度、風險、下週三段", prompt)

    def test_old_database_is_upgraded(self):
        import sqlite3
        from contextlib import closing
        path = self.root / "old.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.execute(s.SCHEMA[1].replace("IF NOT EXISTS ", ""))
            db.execute("INSERT INTO jobs(task,state) VALUES('JOB-0001','done')")
            db.commit()
        s.Store(path)
        with closing(sqlite3.connect(path)) as db:
            self.assertIn("answer", [r[1] for r in db.execute("PRAGMA table_info(jobs)")])
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)

    def test_context_is_bounded(self):
        _, ts = self.send("!task claude 開頭")
        self.run_job("claude", "長" * 20000)
        for i in range(12):
            self.send(f"!task claude 第 {i} 次追問", thread=ts)
            self.run_job("claude", "答" * 3000)
        self.send("!task antigravity 總結", thread=ts)
        _, prompt = self.run_job("antigravity", "ok")
        self.assertLess(len(prompt), 6000 + 2000)
        self.assertIn("第 11 次追問", prompt)                    # newest turns are the ones kept


class ServiceFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = s.Store(self.root / "q.sqlite")
        self.web = FakeWeb()
        self.stop = self.root / "stop.request"
        self.calls = []

        def runner(task, worker, prompt, should_stop, on_start=None):
            self.calls.append((task, worker, prompt))
            self.prompts = getattr(self, "prompts", []) + [prompt]
            prompt = prompt.rsplit("\n", 1)[-1]           # the task itself; memory comes before it
            if prompt == "slow":
                while not (reason := should_stop()):
                    time.sleep(0.05)
                return sw.Result(reason, reason="已取消，程序已終止")
            return sw.Result("done", text=f"{worker} 收到：{prompt}", seconds=1)
        self.svc = s.Service(CFG, self.store, runner, self.web, self.stop, self.root / "results")

    def wait(self, check, seconds=5):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.05)
        return False

    def test_end_to_end_then_stop(self):
        self.svc.start_threads()
        try:
            self.svc.on_event(event("!task claude 你好", eid="EvA"))
            self.svc.on_event(event("!task claude 你好", eid="EvA"))       # Slack retry
            self.svc.on_event(event("!task 寫 regex", eid="EvB", ts=f"{time.time()+1:.6f}"))
            self.svc.on_event(event("!task claude 你好", eid="EvC", user="UOTHER"))
            self.assertTrue(self.wait(lambda: len(self.web.posts) == 2))
            self.assertEqual(sorted(c[1] for c in self.calls), ["claude", "codex"])
            for post in self.web.posts:
                self.assertEqual(post["channel"], CHANNEL)
                self.assertEqual(post["blocks"][0]["type"], "markdown")
                self.assertEqual(post["metadata"]["event_type"], "agent_dispatch_reply")
            self.stop.touch()
            self.assertTrue(self.wait(lambda: not self.svc.running()))
        finally:
            self.svc.halt.set()
            self.svc.join(5)
        self.assertEqual(len(self.calls), 2)

    def test_cancel_running(self):
        self.svc.start_threads()
        try:
            self.svc.on_event(event("!task claude slow", eid="EvA"))
            self.assertTrue(self.wait(lambda: self.calls))
            self.svc.on_event(event("!cancel JOB-0001", eid="EvB", ts=f"{time.time()+1:.6f}"))
            self.assertTrue(self.wait(lambda: any("🚫 **JOB-0001**" in p["text"] or "🚫 *JOB-0001*" in p["text"]
                                                  for p in self.web.posts)))
        finally:
            self.svc.halt.set()
            self.svc.join(5)

    def test_ambiguous_send_is_reconciled_not_duplicated(self):
        self.store.ingest(s.accept(event("!help"), CFG), CFG, time.time())
        self.web.fail = [ConnectionResetError("lost")]
        self.assertTrue(self.svc.deliver_one())           # network error -> uncertain
        self.assertEqual(self.web.posts, [])
        with self.store.tx() as db:
            db.execute("UPDATE outbox SET not_before=0")
        self.assertTrue(self.svc.deliver_one())           # not found in thread -> resend once
        self.assertEqual(len(self.web.posts), 1)
        with self.store.tx() as db:
            db.execute("INSERT INTO outbox(task,channel,thread,body,state,created,attempts,last_try) "
                       "VALUES(NULL,?,?,?,'uncertain',0,1,?)", (CHANNEL, "1700001000.000001", "x", time.time()))
            new_id = db.execute("SELECT max(id) FROM outbox").fetchone()[0]
        # Pretend Slack actually got it before the connection dropped.
        self.web.replies.append(dict(ts="1997999999.000001", user=CFG["bot_user"],
                                     metadata={"event_type": "agent_dispatch_reply", "event_payload": {"outbox_id": new_id}}))
        self.assertTrue(self.svc.deliver_one())
        self.assertEqual(len(self.web.posts), 1)
        with self.store.tx() as db:
            self.assertEqual(db.execute("SELECT state,sent_ts FROM outbox WHERE id=?", (new_id,)).fetchone(),
                             ("sent", "1997999999.000001"))


@unittest.skipUnless(os.name == "nt", "Windows Job Object")
class JobObjectRunner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runner = sw.Runner({}, self.root, {}, poll=0.05)

    def script(self, body):
        path = self.root / "child.py"
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return [sys.executable, "-I", "-S", str(path)]

    def test_prompt_arrives_on_stdin(self):
        argv = self.script("""
            import sys
            data = sys.stdin.buffer.read().decode('utf-8')
            sys.stdout.buffer.write(('got:' + data).encode('utf-8'))
        """)
        (self.root / "a").mkdir()
        outcome, code = self.runner._spawn(argv, self.root / "a", dict(os.environ), b"1" + "任務內容".encode(),
                                           20, lambda: None, None)
        self.assertEqual((outcome, code), ("exited", 0))
        self.assertEqual((self.root / "a" / "stdout.txt").read_bytes().decode("utf-8"), "got:任務內容")

    def test_timeout_and_cancel_end_the_whole_tree(self):
        marker = self.root / "grandchild.pid"
        argv = self.script(f"""
            import subprocess, sys, time
            g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            open(r"{marker}", "w").write(str(g.pid))
            time.sleep(60)
        """)
        for name, stop, seconds, expected in (("t", lambda: None, 3, "timeout"),
                                              ("c", None, 30, "cancelled")):
            if marker.exists():
                marker.unlink()
            folder = self.root / name
            folder.mkdir()
            began = time.monotonic()
            if stop is None:
                stop = lambda: "cancelled" if marker.exists() and time.monotonic() - began > 1 else None
            outcome, _ = self.runner._spawn(argv, folder, dict(os.environ), b"1", seconds, stop, None)
            self.assertEqual(outcome, expected)
            self.assertTrue(marker.exists())
            pid = int(marker.read_text())
            self.assertTrue(_gone(pid), f"grandchild {pid} survived")


def _gone(pid, seconds=5):
    import ctypes
    kernel = ctypes.WinDLL("kernel32")
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return True
        result = kernel.WaitForSingleObject(handle, 100)
        kernel.CloseHandle(handle)
        if result == 0:
            return True
    return False


try:
    import slack_sdk  # noqa: F401
    HAVE_SDK = True
except ImportError:
    HAVE_SDK = False


@unittest.skipUnless(HAVE_SDK, "needs slack_sdk 3.39.0")
class SocketLoop(unittest.TestCase):
    """SDK 3.39.0's own message parsing and listeners; every network call is patched out."""

    def test_events_are_stored_acked_and_loop_stops(self):
        from slack_sdk.socket_mode import SocketModeClient
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = s.Store(root / "q.sqlite")
        stop = root / "stop.request"
        svc = s.Service(CFG, store, Mock(), FakeWeb(), stop)
        payload = event("!task claude 你好", eid="EvSock")

        def connect(client):
            def feed(msg):
                client.run_message_listeners(msg, json.dumps(msg))
            feed(dict(type="hello", connection_info=dict(app_id=CFG["app"]), num_connections=1))
            for _ in range(2):
                feed(dict(type="events_api", envelope_id="env-1", payload=payload, accepts_response_payload=False))
            threading.Timer(0.5, stop.touch).start()
        with patch.object(SocketModeClient, "connect", connect), \
             patch.object(SocketModeClient, "is_connected", return_value=True), \
             patch.object(SocketModeClient, "send_message") as send, \
             patch("socket.socket.connect", side_effect=AssertionError("offline")):
            done = threading.Thread(target=svc.socket_loop, args=("xapp-fixture",), daemon=True)
            done.start()
            done.join(10)
        self.assertFalse(done.is_alive())
        self.assertEqual(svc.slack_state, "stopped")
        self.assertEqual(send.call_count, 2)                       # both envelopes ACKed
        self.assertIn("env-1", send.call_args[0][0])
        with store.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)

    def test_reconnects_after_drop(self):
        from slack_sdk.socket_mode import SocketModeClient
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        stop = Path(tmp.name) / "stop.request"
        svc = s.Service(CFG, s.Store(Path(tmp.name) / "q.sqlite"), Mock(), FakeWeb(), stop)
        attempts = []

        def connect(client):
            attempts.append(1)
            if len(attempts) == 1:
                raise ConnectionResetError("drop")
            client.run_message_listeners(dict(type="hello", num_connections=2), "{}")
            stop.touch()
        with patch.object(SocketModeClient, "connect", connect), \
             patch.object(SocketModeClient, "is_connected", return_value=True), \
             patch("socket.socket.connect", side_effect=AssertionError("offline")):
            svc.socket_loop("xapp-fixture", sleep=lambda _: None)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(svc.connections, 2)


@unittest.skipUnless(HAVE_SDK, "needs slack_sdk for SlackApiError")
class SlackRejections(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = s.Store(Path(tmp.name) / "q.sqlite")
        self.web = FakeWeb()
        self.svc = s.Service(CFG, self.store, Mock(), self.web, Path(tmp.name) / "stop")
        self.store.ingest(s.accept(event("!help"), CFG), CFG, time.time())

    def error(self, code):
        from slack_sdk.errors import SlackApiError
        return SlackApiError(code, {"ok": False, "error": code})

    def state(self):
        with self.store.tx() as db:
            return db.execute("SELECT state,error FROM outbox").fetchone()

    def test_falls_back_to_plain_text_without_metadata(self):
        self.web.fail = [self.error("invalid_blocks"), self.error("invalid_metadata_format")]
        self.svc.deliver_one()
        post = self.web.posts[0]
        self.assertNotIn("blocks", post)
        self.assertNotIn("metadata", post)
        self.assertIn("*Agent Desk 用法*", post["text"])
        self.assertEqual(self.state()[0], "sent")
        # Reconciliation still finds a metadata-less reply by its complete fallback text.
        self.assertEqual(self.svc.find_posted(1, CHANNEL, "1", time.time()), None)
        self.web.replies[-1]["text"] = post["text"]
        self.assertEqual(self.svc.find_posted(1, CHANNEL, "1", time.time()), self.web.replies[-1]["ts"])

    def test_definitive_errors_retry_later_then_fail(self):
        self.web.fail = [self.error("ratelimited")]
        self.svc.deliver_one()
        self.assertEqual(self.state(), ("pending", "ratelimited"))
        for _ in range(5):
            with self.store.tx() as db:
                db.execute("UPDATE outbox SET not_before=0")
            self.web.fail = [self.error("channel_not_found")]
            self.svc.deliver_one()
        self.assertEqual(self.state(), ("failed", "channel_not_found"))
        self.assertEqual(self.web.posts, [])


class TokenShape(unittest.TestCase):
    APP = "xap" + "p-1-A0ROUTER-1234567890123-" + "0123456789abcdef" * 4
    BOT = "xox" + "b-1234567890-1234567890123-" + "AbCdEfGhIjKlMnOpQrStUvWx"

    def test_doubled_paste_is_collapsed(self):
        import vault
        self.assertEqual(vault.normalize("SLACK_APP_TOKEN", self.APP + self.APP), (self.APP, True))
        self.assertEqual(vault.normalize("SLACK_BOT_TOKEN", " " + self.BOT * 2 + "\r\n"), (self.BOT, True))
        self.assertEqual(vault.normalize("SLACK_APP_TOKEN", self.APP), (self.APP, False))

    def test_malformed_is_not_accepted(self):
        import vault
        for name, value in (("SLACK_APP_TOKEN", self.APP[:40]), ("SLACK_APP_TOKEN", self.APP + "x"),
                            ("SLACK_APP_TOKEN", self.BOT), ("SLACK_BOT_TOKEN", self.APP),
                            ("SLACK_APP_TOKEN", self.APP + self.APP[:-1])):
            fixed, _ = vault.normalize(name, value)
            self.assertFalse(vault.well_formed(name, fixed), (name, len(value)))


@unittest.skipUnless(os.name == "nt" and os.environ.get("ROUTER_VAULT_TEST") == "1", "opt-in: writes a test credential")
class VaultRoundTrip(unittest.TestCase):
    def test_round_trip(self):
        import vault
        prefix = "slack-agent-desk-selftest:"
        vault.write("X", "test-value", prefix)
        try:
            self.assertEqual(vault.read("X", prefix), "test-value")
        finally:
            vault.delete("X", prefix)
        self.assertIsNone(vault.read("X", prefix))


class Configuration(unittest.TestCase):
    def test_example_file_is_valid_and_only_dispatches_for_the_owner(self):
        self.addCleanup(s.check_config, RAW)
        cfg = s.load_config(ROOT / "service.example.json")
        self.assertFalse(any(d["enabled"] for d in cfg["delegates"]))
        for key in ("team", "app", "owner", "bot_user"):
            self.assertIn("EXAMPLE", cfg[key])

    def test_each_cli_is_optional(self):
        for only in s.WORKERS:
            cfg = config(profiles={only: RAW["profiles"][only]})
            self.assertEqual((cfg["workers"], cfg["interpreter"]), ((only,), only))
        for bad in ({}, {"gemini": {}}, None, []):
            with self.assertRaises(ValueError):
                config(profiles=bad)
        one = {"codex": RAW["profiles"]["codex"]}
        for change in (dict(default_worker="claude"), dict(interpreter="claude"), dict(council_members=["claude", "codex"])):
            with self.assertRaises(ValueError, msg=change):
                config(profiles=one, **change)

    def test_ids_are_checked(self):
        for change in (dict(team="x"), dict(owner="W1"), dict(channels=[]), dict(channels=["general"]), dict(app="")):
            with self.assertRaises(ValueError, msg=change):
                config(**change)

    def test_missing_or_broken_config_is_explained(self):
        with tempfile.TemporaryDirectory() as tmp, patch("builtins.print") as said:
            for name, body in (("none.json", None), ("bad.json", "{"), ("ids.json", "{}")):
                path = Path(tmp) / name
                if body is not None:
                    path.write_text(body, encoding="utf-8")
                with patch.object(s, "load_config", lambda path=path: s.check_config(json.loads(path.read_text("utf-8")))):
                    self.assertEqual(s.main(["doctor"]), 1)
                self.assertIn("service.json", said.call_args[0][0])

    def test_common_editing_mistakes(self):
        good = json.dumps(dict(RAW, delegates=[]), ensure_ascii=False)
        self.addCleanup(s.check_config, RAW)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "service.json"
            path.write_text(good, encoding="utf-8-sig")               # saved by Windows PowerShell 5.1
            self.assertEqual(s.load_config(path)["owner"], RAW["owner"])
            for body, encoding, hint in (
                    ('{\n"launcher": "C:\\Users"}', "utf-8", "第 2 行"),
                    (good, "utf-16", "UTF-8"),
                    (json.dumps(dict(RAW, team="https://x.slack.com")), "utf-8", "T 開頭"),
                    (json.dumps(dict(RAW, bot_user="Agent Desk")), "utf-8", "bot_user"),
                    (json.dumps(dict(RAW, channels=["#general"])), "utf-8", "C 開頭")):
                path.write_text(body, encoding=encoding)
                with self.assertRaises(ValueError, msg=hint) as caught:
                    s.load_config(path)
                self.assertIn(hint, s.explain(caught.exception))

    def test_doctor_refuses_ids_left_from_the_example(self):
        import sys
        from types import SimpleNamespace
        self.addCleanup(s.check_config, RAW)
        cfg = s.load_config(ROOT / "service.example.json")
        fake_sdk = {"slack_sdk": SimpleNamespace(version=SimpleNamespace(__version__="3.39.0"))} if not HAVE_SDK else {}
        with patch.dict(sys.modules, fake_sdk), patch.object(s.sw, "resolve", return_value="cli.exe"), \
                patch("builtins.print") as said:
            self.assertEqual(s.cmd_doctor(cfg), 1)
            self.assertIn("team、app、owner、bot_user、channels", said.call_args_list[0][0][0])
            self.assertEqual(s.cmd_doctor(config()), 0)

    @unittest.skipUnless(HAVE_SDK, "needs slack_sdk")
    def test_app_token_must_belong_to_the_configured_app(self):
        app = "xapp-1-{}-1-" + "0" * 40
        web = Mock()
        web.auth_test.return_value = dict(team_id=RAW["team"], user_id=RAW["bot_user"], team="t", user="b")
        for owner_app, code in ((RAW["app"], 0), ("A0OTHER", 1)):
            tokens = dict(SLACK_APP_TOKEN=app.format(owner_app), SLACK_BOT_TOKEN="x")
            web.apps_connections_open.reset_mock()
            with patch.object(vault, "tokens", return_value=tokens), patch("slack_sdk.WebClient", return_value=web), \
                    patch("builtins.print") as said:
                self.assertEqual(s.cmd_check_slack(config()), code)
            self.assertEqual(web.apps_connections_open.call_count, 1 - code)
            self.assertNotIn("0" * 40, str(said.call_args_list))


class OneCli(unittest.TestCase):
    """A computer with a single CLI installed."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = s.Store(Path(tmp.name) / "q.sqlite")
        self.now, self.n = time.time(), 0
        self.cfg = config(profiles={"codex": RAW["profiles"]["codex"]}, ack_on_accept=False)

    def send(self, text, cfg=None):
        self.n += 1
        cmd = s.accept(event(text, eid=f"Ev{self.n}", ts=f"{self.now + self.n:.6f}"), self.cfg)
        return self.store.ingest(cmd, cfg or self.cfg, self.now)

    def last(self):
        with self.store.tx() as db:
            return db.execute("SELECT body FROM outbox ORDER BY id DESC LIMIT 1").fetchone()[0]

    def test_everything_goes_to_the_one_cli(self):
        self.assertEqual(self.send("!task 把這篇文章濃縮成三點"), "JOB-0001")
        self.assertEqual(self.store.claim("codex", self.now)[0], "JOB-0001")
        self.assertEqual(self.send("請 Codex 檢查範例"), "JOB-0002")

    def test_missing_cli_is_refused_with_the_available_ones(self):
        for text in ("!task claude 你好", "請 Claude 檢查範例", "請 Codex 和 Claude 檢查範例", "!council claude codex 題目"):
            self.assertEqual(self.send(text), "rejected", text)
            self.assertIn("沒有設定 Claude Code", self.last())
            self.assertIn("可用的助手：Codex", self.last())
        with self.store.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_help_and_status_name_only_what_exists(self):
        self.assertEqual(self.send("!council 題目"), "help")
        self.assertIn("需要至少兩個 CLI", self.last())
        self.assertNotIn("claude", self.last().lower())
        self.send("!status")
        self.assertNotIn("Claude", self.last())

    def test_interpreter_runs_on_the_configured_cli(self):
        self.assertEqual(self.send("能不能叫 Codex 幫我看這段程式"), "JOB-0001")
        self.assertEqual(self.store.claim("codex", self.now, "intent")[0], "JOB-0001")
        self.assertNotIn("claude", intent.brief(self.cfg["workers"]))
        reply = sw.Result("done", text='{"dispatch":true,"mode":"task","assistants":["claude"]}')
        self.assertIsNone(self.store.finish_intent("JOB-0001", reply, self.cfg, self.now))
        self.assertIn("沒看懂", self.last())

    def test_jobs_of_a_removed_cli_are_closed_at_start(self):
        self.send("!council claude codex 題目", cfg=CFG)
        self.send("!task codex 留著")
        self.store.recover(self.now, self.cfg["workers"])
        with self.store.tx() as db:
            states = db.execute("SELECT worker,role,state FROM jobs ORDER BY seq").fetchall()
        self.assertEqual(states, [("claude", "member", "failed"), ("codex", "member", "queued"),
                                  ("claude", "chair", "failed"), ("codex", None, "queued")])

    def test_only_configured_workers_get_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = s.Service(self.cfg, self.store, Mock(), FakeWeb(), Path(tmp) / "stop")
            svc.start_threads()
            svc.halt.set()
            svc.join(5)
        self.assertEqual([t.name for t in svc.threads], ["w-codex", "i-codex", "outbox", "beat"])


class LongAnswers(unittest.TestCase):
    def test_split_never_exceeds_the_limit(self):
        for text in ("前言\n" * 2000 + "x" * 30000 + "\n結尾", "```\n" + "y" * 25000 + "\n```\n",
                     "a" * 10995 + "\n" + "b" * 10990 + "\n", "```py\n" + "z = 1\n" * 5000 + "```\n完"):
            parts = s.split(text)
            self.assertLessEqual(max(map(len, parts)), s.MSG_LIMIT)
            self.assertTrue(all(p.count("```") % 2 == 0 for p in parts))
            for letter in "xabz完結":
                self.assertEqual("".join(parts).count(letter), text.count(letter))


class SignedOut(unittest.TestCase):
    def reason(self, worker="claude", **data):
        return sw.failure(worker, 1, json.dumps(dict(dict(type="result", subtype="success", is_error=True), **data)).encode())

    def test_an_expired_login_is_named(self):
        for said in ("Failed to authenticate: OAuth session expired and could not be refreshed",
                     "Not logged in \u00b7 Please run /login"):
            self.assertIn("claude auth login", self.reason(result=said))

    def test_anything_else_keeps_the_exit_code_and_quotes_nothing(self):
        self.assertEqual(self.reason(result="How OAuth session tokens work"), "CLI 結束碼 1")
        self.assertEqual(self.reason(result="Not logged in", is_error=False), "CLI 結束碼 1")
        self.assertEqual(self.reason("codex", result="Not logged in"), "CLI 結束碼 1")
        for raw in (b"", b"[]", b"\xff not json", b"null"):
            self.assertEqual(sw.failure("claude", 1, raw), "CLI 結束碼 1")


class OwnClaudeLogin(unittest.TestCase):
    """The service may keep its Claude sign-in in a folder of its own, away from the desktop app's."""
    OWN = str(Path.home() / ".claude-dispatch")

    def launch(self, worker="claude", **profile):
        """(environment the CLI would get, result) for a CLI that says it is signed out."""
        seen = {}
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "cli.exe"
            exe.write_bytes(b"")
            runner = sw.Runner({worker: dict(launcher=str(exe), **profile)}, Path(tmp) / "work", {})

            def spawn(argv, folder, env, *rest):
                seen.update(env)
                (folder / "stdout.txt").write_text(json.dumps(dict(is_error=True, result="Not logged in")), "utf-8")
                return "exited", 1
            with patch.object(runner, "_spawn", spawn), patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": r"C:\other"}):
                result = runner("JOB-0001", worker, "hi", lambda: None)
        return seen, result

    def test_the_folder_reaches_claude_and_the_advice(self):
        env, result = self.launch(config_dir=self.OWN)
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], self.OWN)
        self.assertIn('$env:CLAUDE_CONFIG_DIR="$HOME\\.claude-dispatch"; claude auth login', result.reason)

    def test_without_it_nothing_changes(self):
        env, result = self.launch()
        self.assertNotIn("CLAUDE_CONFIG_DIR", env)
        self.assertTrue(result.reason.endswith("執行 claude auth login"), result.reason)

    def test_other_workers_never_get_it(self):
        env, _ = self.launch("codex", config_dir=self.OWN)
        self.assertTrue(env)
        self.assertNotIn("CLAUDE_CONFIG_DIR", env)

    def test_a_bad_folder_starts_nothing(self):
        for bad in ("", ".claude-dispatch", 5, ["C:\\x"]):
            env, result = self.launch(config_dir=bad)
            self.assertEqual((env, result.status), ({}, "failed"), bad)

    def test_a_folder_outside_home_is_shown_in_full(self):
        self.assertIn('="D:\\keys\\claude";', sw.login_command("D:\\keys\\claude"))


class ModelName(unittest.TestCase):
    """The title of an answer names the model from the run's own record."""
    HEADER = "WARNING: approvals\nOpenAI Codex v0.177.4\n--------\nworkdir: C:\\x\nmodel: %s\nprovider: openai\n--------\nuser\n"

    def title(self, worker, stdout, stderr="", **profile):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "cli.exe"
            exe.write_bytes(b"")
            runner = sw.Runner({worker: dict(launcher=str(exe), **profile)}, Path(tmp) / "work", {})

            def spawn(argv, folder, *rest):
                (folder / "stdout.txt").write_text(stdout, "utf-8")
                (folder / "stderr.txt").write_text(stderr, "utf-8")
                return "exited", 0
            with patch.object(runner, "_spawn", spawn):
                result = runner("JOB-0001", worker, "hi", lambda: None)
        self.assertEqual(result.status, "done", result.reason)
        return s.render("JOB-0001", worker, result)[0].split("\n")[0]

    def claude(self, usage):
        return json.dumps(dict(type="result", subtype="success", is_error=False, result="好", modelUsage=usage))

    def test_claude_uses_the_model_that_wrote_most(self):
        usage = {"claude-haiku-5-5": dict(outputTokens=5), "claude-opus-5-6": dict(outputTokens=900)}
        self.assertIn("｜Claude Code（claude-opus-5-6）｜", self.title("claude", self.claude(usage)))

    def test_codex_reads_only_its_own_header(self):
        self.assertIn("｜Codex（gpt-6.3-astra）｜", self.title("codex", "好", self.HEADER % "gpt-6.3-astra" + "model: fake-from-task"))
        for log in ("", "user\nmodel: fake-from-task", self.HEADER.replace("model: %s\n", "") + "model: fake-from-task",
                    self.HEADER % "**x** <!channel>"):
            self.assertIn("｜Codex｜", self.title("codex", "好", log), log)

    def test_antigravity_says_it_is_only_the_requested_model(self):
        answer = json.dumps(dict(status="SUCCESS", response="好"))
        self.assertIn("｜Antigravity（指定 gemini-4-neon-medium）｜", self.title("antigravity", answer, model="gemini-4-neon-medium"))
        self.assertIn("｜Antigravity｜", self.title("antigravity", answer))

    def test_no_record_means_no_name(self):
        self.assertIn("｜Claude Code｜", self.title("claude", self.claude({})))

    def test_used_up_allowance_is_said_plainly(self):
        log = "題目\nERROR: You\u2019ve hit your usage limit. Upgrade to Pro (https://x), or try again at 5:15 AM.\n".encode()
        self.assertEqual(sw.failure("codex", 1, b"", stderr=log), "Codex 的額度用完了，5:15 AM 之後才能再用")
        self.assertEqual(sw.failure("codex", 1, b"", stderr=log.replace(b"5:15 AM", b"<b>later")), "Codex 的額度用完了，要等額度恢復")
        credits = b"ERROR: Your workspace is out of credits. Add credits to continue.\n"
        self.assertEqual(sw.failure("codex", 1, b"", stderr=credits), "Codex 的額度用完了，要等額度恢復")
        self.assertEqual(sw.failure("codex", 1, b"", stderr=b"other"), "CLI 結束碼 1")


class SelfTest(unittest.TestCase):
    """`service.py selftest` has no Slack to confirm a receipt, so the job must not wait for one."""
    def run_it(self, worker, result, cfg=LIVE):
        self.assertTrue(cfg["ack_on_accept"])
        calls = []

        def runner(task, worker, prompt, should_stop):
            calls.append((task, worker, prompt))
            return result
        with patch("builtins.print") as said:
            code = s.cmd_selftest(cfg, worker, "你是誰", runner)
        return code, calls, "\n".join(str(c.args[0]) for c in said.call_args_list if c.args)

    def test_every_worker_and_auto(self):
        for worker, actual in (("claude", "claude"), ("codex", "codex"), ("antigravity", "antigravity"), ("auto", "claude")):
            code, calls, said = self.run_it(worker, sw.Result("done", text="自我介紹", seconds=1))
            self.assertEqual((code, len(calls)), (0, 1), worker)
            self.assertEqual(calls[0][:2], ("JOB-0001", actual))
            self.assertIn("你是誰", calls[0][2])
            self.assertIn("自我介紹", said)

    def test_failure_and_missing_cli_return_an_error(self):
        code, calls, said = self.run_it("claude", sw.Result("failed", reason="CLI 結束碼 1"))
        self.assertEqual((code, len(calls)), (1, 1))
        self.assertIn("CLI 結束碼 1", said)
        code, calls, said = self.run_it("claude", None, config(profiles={"codex": RAW["profiles"]["codex"]}))
        self.assertEqual((code, calls), (1, []))
        self.assertIn("沒有設定 Claude Code", said)


class Package(unittest.TestCase):
    def test_slack_app_asks_for_the_minimum(self):
        manifest = json.loads((ROOT / "slack-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["oauth_config"]["scopes"], {"bot": ["channels:history", "chat:write"]})
        self.assertEqual(manifest["settings"], dict(socket_mode_enabled=True,
                         event_subscriptions=dict(bot_events=["message.channels"])))

    def test_install_skill_starts_from_the_strictest_settings(self):
        text = (ROOT / "skills" / "install-slack-agent-desk" / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\nname: install-slack-agent-desk\n"))
        sample = json.loads(text.split("```json\n")[1].split("```")[0])
        self.assertEqual(set(sample["profiles"]), set(s.WORKERS))
        self.addCleanup(s.check_config, RAW)
        cfg = s.check_config(dict(sample, **{k: RAW[k] for k in ("team", "app", "owner", "bot_user", "channels")}))
        self.assertEqual((cfg["delegates"], cfg["ack_on_accept"]), ([], True))
        for key in ("natural_language", "acceptance_check", "catch_up", "handoff_card"):
            self.assertIs(sample[key], False, key)

    def test_installer_and_service_use_the_same_task_name(self):
        for name in ("install.ps1", "uninstall.ps1"):
            text = (ROOT / name).read_text(encoding="utf-8-sig")
            self.assertIn(f"$TaskPath = '{s.TASK_FOLDER}'", text)
            self.assertIn(f"$TaskName = '{s.TASK_NAME}'", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
