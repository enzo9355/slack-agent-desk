"""Shared base for tests that drive the durable store: a temporary database and a fake CLI."""
import tempfile
import time
import unittest
from pathlib import Path

import service as s
import service_workers as sw
from tests.helpers import CFG, event

SWITCHES = ("acceptance_check", "catch_up", "handoff_card")
OFF = dict(CFG)
ON = dict(CFG, **{key: True for key in SWITCHES})
PASSED = "驗收結果：通過\n1. 符合｜有型別註記｜def f(x: int)"
FAILED = ("驗收結果：不通過\n1. 符合｜有型別註記｜def f(x: int)\n2. 不符合｜附測試｜成果裡沒有測試\n要修正：補上測試\n"
          "[記憶提議] 避免：交程式沒附測試；改做：一律附最小測試")


class Base(unittest.TestCase):
    cfg = ON

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = s.Store(self.root / "q.sqlite")
        self.now = time.time()
        self.n = 0

    def send(self, text, cfg=None, **kw):
        self.n += 1
        cfg = cfg or self.cfg
        kw.setdefault("ts", f"{self.now + self.n / 1000:.6f}")
        c = s.accept(event(text, eid=f"Ev{self.n}", **kw), cfg)
        return self.store.ingest(c, cfg, self.now) if c else None

    def rows(self, sql, *args):
        with self.store.tx() as db:
            return [tuple(r) for r in db.execute(sql, args)]

    def bodies(self):
        return [r[0] for r in self.rows("SELECT body FROM outbox ORDER BY id")]

    def state(self, task):
        return self.rows("SELECT state FROM jobs WHERE task=?", task)[0][0]

    def run_next(self, worker, text, status="done"):
        task, _ = self.store.claim(worker, self.now)
        prompt = self.store.prompt_for(task)
        self.store.finish(task, sw.Result(status, text=text, reason="" if status == "done" else "壞了", seconds=2), self.now)
        return task, prompt
