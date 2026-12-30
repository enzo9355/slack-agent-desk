"""Offline memory acceptance. All data and all processes are fixtures."""
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import service as s
import service_memory as mem
import service_workers as sw
from tests.helpers import CFG, CHANNEL, event


A, B, C = "1700001000.100000", "1700001000.200000", "1700001000.300000"
PROJECT = "PROJ-04"


class Project(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "db.sqlite"
        self.views = self.root / "memory"
        self.store = s.Store(self.path, self.views)
        self.count = 0

    def post(self, text, thread=A):
        self.count += 1
        ts = f"1700001001.{self.count:06d}"
        self.cmd = s.accept(event(text, thread_ts=thread, eid=f"Ev{self.count}", ts=ts), CFG)
        return self.store.ingest(self.cmd, CFG, float(ts))

    def context(self, name, project):
        """(memory ids, text) that one assistant gets for one project."""
        with self.store.tx() as db:
            text, ids, _ = mem.selected(db, name, project)
        return [mem.mid(n) for n in sorted(ids)], text

    def last(self):
        with self.store.tx() as db:
            return db.execute("SELECT body FROM outbox ORDER BY id DESC LIMIT 1").fetchone()[0]

    def answer(self, worker, response="OK"):
        task,_ = self.store.claim(worker,time.time())
        prompt = self.store.prompt_for(task)
        self.store.finish(task,sw.Result("done",text=response),time.time())
        return prompt

    def test_every_assistant_has_private_global_and_project_scopes_after_reopen(self):
        self.assertEqual(set(mem.ASSISTANTS),{"codex","claude","antigravity","pilot","scout","bridge"})
        self.post("!remember global SharedNote")
        for name in mem.ASSISTANTS:
            self.post(f"!remember {name} Global-{name}")
            self.post(f"!remember [PROJ-04] {name} Four-{name}",B)
            self.post(f"!remember [PROJ-05] {name} Five-{name}",C)
        self.post("!remember 共用 FourCommon",B)
        self.post("!remember FiveCommon",C)
        self.store=s.Store(self.path,self.views)
        for name in mem.ASSISTANTS:
            ids, text = self.context(name,PROJECT)
            self.assertEqual(len(ids),4)
            for word in ("SharedNote", "Global-"+name, "FourCommon", "Four-"+name):
                self.assertIn(word,text)
            self.assertNotIn("Five",text)
            for other in set(mem.ASSISTANTS)-{name}:
                self.assertNotIn("Global-"+other,text)
                self.assertNotIn("Four-"+other,text)
            view=(self.views/PROJECT/(name+".md")).read_text("utf-8")
            self.assertIn("Four-"+name,view)
            self.assertNotIn("FourCommon",view)

    def test_project_binding_aliases_and_mismatch(self):
        self.post("!project proj-004")
        self.post("!remember Pilot PilotOnly")
        self.post("!remember Scout ScoutOnly")
        self.post("!remember agy AgyOnly")
        self.post("!remember 任務內容")
        self.assertEqual(self.post("!task [PROJ-05] codex 答題"),"rejected")
        self.assertEqual(self.post("!remember PROJ-05 共同 wrong"),"rejected")
        self.assertEqual(self.post("!project PROJ-05"),"rejected")
        self.post("!remember global wrong")
        self.post("!task codex [PROJ-04] 問題")
        prompt=self.answer("codex")
        self.assertIn("任務內容",prompt)
        self.assertNotIn("Only",prompt)
        self.assertNotIn("wrong",prompt)
        self.post("!task [PROJ-04] agy 問題",B)
        self.assertIn("AgyOnly",self.answer("antigravity"))
        with self.store.tx() as db:
            self.assertEqual(mem.current_project(db,CHANNEL,A),PROJECT)
            self.assertIn("PilotOnly",mem.block(db,"pilot",PROJECT))
            self.assertIn("ScoutOnly",mem.block(db,"scout",PROJECT))
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0],4)

    def test_no_unqualified_global_and_malformed_inputs(self):
        self.post("!remember 無意送給大家")
        self.assertIn("未指定範圍",self.last())
        for selector in ("PROJ-00","PROJ-1","[PROJ-04]x","PROJ-05X","[PROJ-04","PROJ-0000"):
            self.assertEqual(self.post(f"!remember {selector} claude X"),"help")
        for bad in ("--wrong X","[PROJ-04] P00001X"):
            self.assertEqual(self.post("!remember "+bad),"help")
        self.post("!remember [PROJ-04] claude A\x00B")
        self.post("!remember [PROJ-04] global A")
        with self.store.tx() as db:
            self.assertEqual(mem.current_project(db,CHANNEL,A),"")
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0],0)
        for name, bad in (("scout","../PROJ-04"),("scout","PROJ-1"),("scout","PROJ-0004"),("unauthorized",PROJECT)):
            with self.assertRaises(ValueError):
                self.context(name,bad)

    def test_no_external_dispatch_or_received_bot_commands(self):
        for name in ("pilot","scout","bridge","pilot","Scout"):
            self.assertEqual(self.post(f"!task [PROJ-04] {name} do"),"help")
        for flags in (dict(user="U0X"),dict(app_id="A0X"),dict(bot_id="B0X"),dict(edited={})):
            self.assertIsNone(s.accept(event("!remember [PROJ-04] 共同 X",**flags),CFG))
        with self.store.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0],0)

    def test_atomic_batch_and_project_forget(self):
        self.post("!remember [PROJ-04] --batch\n共同 Keep\nclaude " + "xap" + "p-1234567890")
        self.assertIn("沒有記住",self.last())
        self.post("!remember [PROJ-04] --batch\n共同 SharedCode\ncodex OwnCode")
        self.post("!remember [PROJ-05] 共同 Different",B)
        self.post("!forget M0001 M0003")
        self.assertIn("沒有變更",self.last())
        self.post("!memory")
        self.assertNotIn("OwnCode",self.last())
        self.assertNotIn("SharedCode",self.last())
        self.assertIn("M0001",self.last())
        self.assertIn("M0002",self.last())
        self.assertNotIn("M0003",self.last())
        self.post("!forget M0001 M0002")
        self.assertEqual(self.context("codex",PROJECT)[0],[])
        self.assertEqual(self.context("codex","PROJ-05")[0],["M0003"])
        self.assertNotIn("SharedCode",(self.views/PROJECT/"project.md").read_text("utf-8"))

    def test_private_turn_never_replayed_to_another_worker_even_after_forget(self):
        self.post("!remember [PROJ-04] claude Personal")
        self.post("!task claude SensitiveQuestion")
        self.assertIn("Personal",self.answer("claude","DerivedAnswer"))
        self.post("!task claude own follow-up")
        self.assertIn("DerivedAnswer",self.answer("claude","DerivedAgain"))
        self.post("!task codex other")
        prompt=self.answer("codex","PublicResult")
        for secret in ("SensitiveQuestion","Personal","DerivedAnswer","DerivedAgain"):
            self.assertNotIn(secret,prompt)
        self.post("!forget M0001")
        self.post("!task claude follow-up")
        prompt=self.answer("claude")
        self.assertIn("PublicResult",prompt)
        self.assertNotIn("Derived",prompt)

    def test_fresh_keeps_only_relevant_long_term_and_different_thread_same_project(self):
        self.post("!remember [PROJ-04] 共同 CommonCode")
        self.post("!task codex request1")
        self.answer("codex","OldAnswer")
        self.post("!task claude --fresh test")
        p=self.answer("claude","NewAnswer")
        self.assertIn("CommonCode",p)
        self.assertNotIn("OldAnswer",p)
        self.assertNotIn("--fresh",p)
        self.post("!task [PROJ-04] agy test",B)
        p=self.answer("antigravity")
        self.assertNotIn("NewAnswer",p)
        self.assertIn("CommonCode",p)

    def test_forget_invalidates_transitive_history_and_proposals(self):
        self.post("!remember [PROJ-04] 共同 ShortLived")
        self.post("!task codex test")
        self.answer("codex","DerivedOne")
        with patch.object(mem,"SCOPE_BUDGET",1):
            self.post("!task claude next")
            p=self.answer("claude","DerivedTwo\n[記憶提議] DerivedThree")
            self.assertIn("DerivedOne",p)
            self.post("!task agy next")
            self.assertIn("DerivedTwo",self.answer("antigravity","DerivedFour"))
        self.post("!forget M0001")
        self.post("!remember P0001 共同")
        self.assertIn("處理過",self.last())
        self.post("!task codex test")
        self.assertNotIn("Derived",self.answer("codex"))
        self.assertNotIn("DerivedThree",(self.views/PROJECT/"pending.md").read_text("utf-8"))

    def test_proposals_project_only_explicit_promotion(self):
        self.post("!task [PROJ-04] claude test")
        self.answer("claude","Answer\n[記憶提議] OnlyAfterReview")
        self.assertNotIn("OnlyAfterReview",self.last())
        self.post("!remember [PROJ-05] P0001",B)
        self.assertIn("找不到",self.last())
        self.post("!remember P0001 codex")
        self.assertIn("僅可",self.last())
        self.post("!remember P0001 共同")
        self.assertIn("M0001",self.last())
        self.post("!task codex --fresh follow")
        self.assertIn("OnlyAfterReview",self.answer("codex"))
        for text in ("~~~\n[記憶提議] x\n~~~","> [記憶提議] x","[記憶提議] x\nsuffix",
                     "[記憶提議] x\n[記憶提議] y"):
            self.assertIsNone(mem.extract_proposal(text)[1])

    def test_legacy_upgrade_twice_preserves_ids_no_cross_worker_legacy_replay(self):
        old=self.root/"old.sqlite"
        with sqlite3.connect(old) as db:
            for sql in s.SCHEMA:
                db.execute(sql)
            db.execute("ALTER TABLE jobs ADD COLUMN answer TEXT")
            db.execute("INSERT INTO memories(id,scope,text) VALUES(7,'global','LegacyShared')")
            db.execute("INSERT INTO proposals(id,worker,text) VALUES(8,'claude','OldIdea')")
            db.execute("INSERT INTO jobs(worker,task,channel,thread,state,prompt,answer) "
                       "VALUES('claude','J1',?,?,'done','old','LegacyPrivate')",(CHANNEL,A))
        db.close()
        s.Store(old)
        self.store=s.Store(old)
        self.post("!remember P0008")
        self.assertIn("M0008",self.last())
        self.post("!task codex follow-up")
        p=self.answer("codex")
        self.assertIn("LegacyShared",p)
        self.assertNotIn("OldIdea",p)
        self.assertNotIn("LegacyPrivate",p)

    def test_mirror_failure_does_not_drop_messages_or_stall_queue(self):
        with patch.object(mem,"mirror",side_effect=PermissionError("busy")):
            self.post("!remember [PROJ-04] 共同 shared")
            self.assertIn("未同步",self.last())
            self.post("!task codex q")
            self.answer("codex","a\n[記憶提議] Retry")
            self.assertIn("未同步",self.last())
        self.post("!memory")
        self.assertIn("Retry",(self.views/PROJECT/"pending.md").read_text("utf-8"))

    def test_unrelated_thread_runs_while_same_thread_waits(self):
        first=self.post("!task [PROJ-04] codex A")
        self.post("!task claude B")
        third=self.post("!task [PROJ-04] claude C",B)
        self.assertEqual(self.store.claim("claude",time.time())[0],third)
        self.assertIsNone(self.store.claim("claude",time.time()))
        self.post("!cancel "+first)
        self.assertIsNotNone(self.store.claim("claude",time.time()))

    def test_long_unicode_and_quotes_count_windows_units(self):
        self.assertEqual(sw.command_units(["a😀"])-sw.command_units(["a"]),2)
        with patch.object(sw,"resolve",return_value="test.exe"),patch.object(sw.Runner,"_spawn") as spawn:
            r=sw.Runner(CFG["profiles"],self.root,{})("test","antigravity",'😀 "'*9000,lambda:None)
            self.assertEqual(r.status,"failed")
            self.assertIn("長度超限",r.reason)
            spawn.assert_not_called()

    @unittest.skipUnless(os.name=="nt","Windows Job Object")
    def test_stalled_read_cannot_block_timeout(self):
        runner=sw.Runner({},self.root,{},poll=0.05)
        start=time.monotonic()
        argv=[sw.launcher_python(),"-I","-S","-B","-c","import time;time.sleep(8)"]
        outcome,_=runner._spawn(argv,self.root,dict(os.environ),b"1"+b"z"*1000000,0.4,lambda:None,None)
        self.assertEqual(outcome,"timeout")
        self.assertLess(time.monotonic()-start,5)


if __name__=="__main__":
    unittest.main()
