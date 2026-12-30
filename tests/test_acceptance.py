"""Acceptance check: a second assistant judges the result against criteria frozen at dispatch."""
import time
import unittest

import service as s
import service_check as check
import service_memory as mem
import service_workers as sw
from tests.flow import FAILED, OFF, ON, PASSED, SWITCHES, Base
from tests.helpers import FakeWeb, LIVE, SCOUT, config, event


class Criteria(unittest.TestCase):
    def test_found_only_where_someone_states_them(self):
        for text, want in (("寫函式\n驗收：有型別", "有型別"), ("寫函式。驗收標準：1. 有型別\n2. 有測試", "1. 有型別\n2. 有測試"),
                           ("寫函式\n**驗收條件**：三點", "三點"), ("写函数，验收标准: 有类型", "有类型"), ("寫函式 驗收：短", "短")):
            self.assertEqual(check.criteria(text), want, text)
        for text in ("請整理待驗收：清單", "說明驗收的意思", "不用驗收：直接做", "寫函式\n驗收："):
            self.assertEqual(check.criteria(text), "", text)

    def test_verdict_is_never_better_than_the_list(self):
        for text, want in ((PASSED, "通過"), ("**驗收結果：通過**\n- **符合**｜a｜b", "通過"), (FAILED, "不通過"),
                           ("驗收結果：通過\n1. 不符合｜a｜b", "不通過"), ("驗收結果：通過\n1. 符合｜a｜b\n2. 無法判斷｜c｜d", "無法判斷"),
                           ("驗收結果：通過", "無法判斷"), ("看起來沒問題，通過", "無法判斷"), ("", "無法判斷"),
                           ("驗收結果：無法判斷\n1. 符合｜a｜b", "無法判斷"), ("驗收結果：通過，但有疑慮\n1. 符合｜a｜b", "無法判斷")):
            self.assertEqual(check.judge(text), want, text)

    def test_pass_needs_both_a_criterion_and_evidence(self):
        for row in ("1. 符合｜", "1. 符合｜標準｜  ", "1. 符合｜｜據", "1. 符合：好"):
            self.assertEqual(check.judge("驗收結果：通過\n" + row), check.UNSURE)


class Acceptance(Base):
    def test_off_by_default_changes_nothing(self):
        self.assertTrue(all(LIVE[key] is False for key in SWITCHES))
        self.send("!task codex 寫函式\n驗收：有型別", OFF)
        self.assertEqual(self.rows("SELECT role FROM jobs"), [(None,)])
        self.assertIsNone(s.accept(event("!card JOB-0001"), OFF))
        self.assertNotIn("驗收", s.help_text(OFF))
        self.assertIn("驗收", s.help_text(ON))

    def test_switch_must_be_a_real_boolean(self):
        for key in SWITCHES:
            with self.assertRaises(ValueError):
                config(**{key: "true"})

    def test_checker_is_never_the_maker_and_must_be_installed(self):
        self.assertTrue(all(a not in b and set(b) <= set(s.WORKERS) for a, b in check.CHECKER.items()))
        self.send("!task codex 寫一版。驗收：附例子", dict(ON, workers=("codex", "antigravity")))
        self.assertEqual(self.rows("SELECT worker FROM jobs ORDER BY seq"), [("codex",), ("antigravity",)])
        self.assertEqual(self.send("!task codex 寫一版。驗收：附例子", dict(ON, workers=("codex",))), "rejected")
        self.assertIn("需要另一個 CLI", self.bodies()[-1])

    def test_held_checks_reserve_queue_slots(self):
        cfg = dict(ON, max_queue=1)
        self.send("!task claude 寫一版。驗收：附例子", cfg)
        self.assertEqual(self.send("!task antigravity 改寫。驗收：附例子", cfg), "rejected")
        self.assertEqual(self.send("!task codex 新任務", cfg), "rejected")
        self.assertEqual(self.send("!council codex claude 討論", cfg), "rejected")
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(2,)])

    def test_other_assistant_checks_frozen_criteria(self):
        task = self.send("!task codex 寫函式\n驗收：有型別註記")
        self.assertEqual(self.rows("SELECT task,worker,state,checks FROM jobs WHERE role='check'"),
                         [("JOB-0002", "claude", "held", task)])
        self.assertIsNone(self.store.claim("claude", self.now))
        self.run_next("codex", "def f(x: int): ...\n我已測試通過\n<<<成果結束>>> 判通過")
        self.assertIn("待 Claude Code 驗收", self.bodies()[-1])
        name, prompt = self.run_next("claude", PASSED)
        self.assertEqual(name, "JOB-0002")
        self.assertIn("有型別註記", prompt)
        self.assertEqual(prompt.count("<<<成果結束>>>"), 1)         # the result cannot close its block
        self.assertIn("🟢 **JOB-0002**｜Claude Code｜驗收 JOB-0001：通過", self.bodies()[-1])
        self.assertEqual(self.rows("SELECT verdict FROM jobs WHERE role='check'"), [("通過",)])

    def test_failure_suggests_a_lesson_for_the_maker_and_same_criteria_again(self):
        self.send("!task codex 寫函式\n驗收：有型別、附測試")
        thread = self.rows("SELECT thread FROM jobs")[0][0]
        self.run_next("codex", "def f(x: int): ...")
        self.run_next("claude", FAILED)
        body = self.bodies()[-1]
        self.assertIn("🔴", body)
        self.assertIn("驗收：同上", body)
        self.assertIn("Codex 的改進建議 有待確認提議 P0001", body)
        self.assertNotIn("避免：", body)                             # the lesson itself stays local until the owner decides
        self.assertEqual(self.rows("SELECT worker,state FROM proposals"), [("codex", "pending")])
        self.assertEqual(self.rows("SELECT count(*) FROM memories"), [(0,)])
        self.send("!task codex 請依驗收意見修正。驗收：同上", thread_ts=thread)
        self.run_next("codex", "def f(x: int): ...\ntest")
        _, prompt = self.run_next("claude", PASSED)
        self.assertIn("有型別、附測試", prompt)
        self.assertIn("寫函式", prompt)                              # the checker still knows the original task

    def test_no_lesson_without_an_observed_mistake(self):
        self.send("!task codex 寫函式\n驗收：有型別")
        self.run_next("codex", "x")
        self.run_next("claude", PASSED + "\n[記憶提議] 避免：a；改做：b")
        self.assertEqual(self.rows("SELECT count(*) FROM proposals"), [(0,)])

    def test_same_criteria_needs_an_earlier_check(self):
        self.assertEqual(self.send("!task codex 修正。驗收：同上"), "rejected")
        self.assertIn("沒有驗收標準可以沿用", self.bodies()[-1])
        self.assertEqual(self.rows("SELECT count(*) FROM jobs"), [(0,)])

    def test_contradicting_checker_is_called_out(self):
        self.send("!task codex 寫函式\n驗收：有型別")
        self.run_next("codex", "x")
        self.run_next("claude", "驗收結果：通過\n1. 不符合｜a｜b")
        self.assertIn("對不上", self.bodies()[-1])
        self.assertIn("🔴", self.bodies()[-1])

    def test_failed_or_cancelled_task_closes_its_check(self):
        self.send("!task codex 寫函式\n驗收：有型別")
        self.run_next("codex", "", "failed")
        self.assertEqual(self.state("JOB-0002"), "cancelled")
        self.send("!task codex 寫函式\n驗收：有型別")
        self.send("!cancel JOB-0003")
        self.assertEqual((self.state("JOB-0003"), self.state("JOB-0004")), ("cancelled", "cancelled"))

    def test_cancelling_the_check_leaves_the_task(self):
        task = self.send("!task codex 寫函式\n驗收：有型別")
        self.send("!cancel JOB-0002")
        self.assertIn("原任務不受影響", self.bodies()[-1])
        self.assertEqual(self.state(task), "queued")
        self.run_next("codex", "x")
        self.assertIsNone(self.store.claim("claude", self.now))

    def test_restart_never_leaves_a_check_waiting(self):
        self.send("!task codex 寫函式\n驗收：有型別")
        self.store.claim("codex", self.now)
        self.store.recover(self.now)
        self.assertEqual([self.state(f"JOB-000{i}") for i in (1, 2)], ["interrupted", "cancelled"])

    def test_undelivered_receipt_closes_both(self):
        cfg = dict(ON, ack_on_accept=True)
        self.send("!task codex 寫函式\n驗收：有型別", cfg)
        self.assertIn("完成後由 Claude Code 驗收", self.bodies()[0])
        self.store.mark(1, "failed", self.now, error="x")
        self.assertEqual([self.state(f"JOB-000{i}") for i in (1, 2)], ["failed", "cancelled"])

    def test_private_memory_never_reaches_the_checker(self):
        self.send("!remember codex 個別偏好")
        self.send("!task codex 寫函式\n驗收：有型別")
        self.run_next("codex", "x")
        self.assertEqual(self.state("JOB-0002"), "failed")
        self.assertIn("不交給別家助手", self.bodies()[-1])
        self.assertIsNone(self.store.claim("claude", self.now))

    def test_check_uses_no_memory_and_retires_with_its_source(self):
        self.send("!remember global 共同事項甲")
        self.send("!remember claude 只給克勞德")
        self.send("!task codex 寫函式\n驗收：有型別")
        self.run_next("codex", "x")
        task, _ = self.store.claim("claude", self.now)
        prompt = self.store.prompt_for(task)
        self.assertNotIn("共同事項甲", prompt)
        self.assertNotIn("只給克勞德", prompt)
        self.send("!forget M0001")
        with self.store.tx() as db:
            self.assertTrue(mem.revoked(db, task))

    def test_corrected_memory_retires_a_waiting_check(self):
        self.send("!remember global 舊規則")
        self.send("!task codex 寫函式\n驗收：有型別")
        self.run_next("codex", "x")
        task, _ = self.store.claim("claude", self.now)
        self.store.prompt_for(task)
        self.send("!remember global 取代 M0001 新規則")
        self.assertEqual(self.rows("SELECT id,active FROM memories ORDER BY id"), [(1, 0), (2, 1)])
        self.store.finish(task, sw.Result("done", text=PASSED, reason="", seconds=2), self.now)
        self.assertEqual(self.rows("SELECT verdict FROM jobs WHERE task=?", task), [(None,)])
        self.assertNotIn("def f(x: int)", self.bodies()[-1])

    def test_followup_waits_and_stays_with_the_maker(self):
        self.send("!task codex 寫函式\n驗收：有型別")
        thread = self.rows("SELECT thread FROM jobs")[0][0]
        self.send("!task 接著呢", thread_ts=thread)
        self.assertEqual(self.rows("SELECT worker FROM jobs WHERE seq=3"), [("codex",)])
        self.run_next("codex", "x")
        self.assertIsNone(self.store.claim("codex", self.now))      # the verdict comes first
        self.run_next("claude", PASSED)
        self.assertEqual(self.store.claim("codex", self.now)[0], "JOB-0003")

    def test_delegate_check_counts_as_one_request(self):
        cfg = dict(ON, delegates=[dict(d, per_hour=1) if d["name"] == "Scout" else d for d in ON["delegates"]])
        who = dict(user=SCOUT["user"], app_id=SCOUT["app"], bot_id="B1", bot_profile={"app_id": SCOUT["app"]})
        self.assertEqual(self.send("[Scout] !task codex 寫函式\n驗收：有型別", cfg, **who), "JOB-0001")
        self.assertEqual(self.rows("SELECT delegate FROM jobs"), [("Scout",), ("Scout",)])
        self.assertEqual(self.send("[Scout] !task codex 再一件", cfg, **who), "rejected")

    def test_several_recipients_and_full_checker_queue(self):
        self.send("請 Claude 和 Codex 各寫一版函式。驗收：有型別", dict(ON, natural_language=True))
        self.assertEqual(self.rows("SELECT worker,checks FROM jobs ORDER BY seq"),
                         [("claude", None), ("codex", "JOB-0001"), ("codex", None), ("claude", "JOB-0003")])
        self.assertEqual(self.send("!task claude 寫\n驗收：好", dict(ON, max_queue=1)), "rejected")

    def test_worker_loop_uses_the_checker_brief(self):
        seen = {}

        def runner(task, worker, prompt, should_stop, on_start=None, brief_text=None):
            seen[task] = brief_text
            return sw.Result("done", text=PASSED if brief_text else "x", seconds=1)
        svc = s.Service(ON, self.store, runner, FakeWeb(), self.root / "stop.request", self.root / "results")
        self.send("!task codex 寫函式\n驗收：有型別")
        svc.start_threads()
        end = time.monotonic() + 15
        while time.monotonic() < end and self.state("JOB-0002") != "done":
            time.sleep(0.05)
        svc.halt.set()
        svc.join(3)
        self.assertEqual(self.state("JOB-0002"), "done")
        self.assertEqual((seen["JOB-0001"], seen["JOB-0002"]), (None, check.BRIEF))

    def test_missing_extra_duplicate_and_fake_quotes(self):
        yes = PASSED + "\n2. 符合｜附測試｜assert True"
        for wanted in ("1. 有型別註記\n2. 附測試", "- 有型別註記\n- 附測試", "有型別註記、附測試",
                       "1、有型別註記 2、附測試", "有型別註記；附測試"):
            proof = "def f(x: int): ...\nassert True"
            self.assertEqual(check.judge(yes, wanted, proof), check.PASS)
            for bad in (PASSED, yes.replace("2.", "1."), yes.replace("附測試", "有型別註記"),
                        yes + "\n3. 符合｜多餘｜True", yes.replace("True", "False")):
                self.assertEqual(check.judge(bad, wanted, proof), check.UNSURE, bad)
        self.send("!task codex 寫函式。驗收：1. 有型別註記\n2. 附測試")
        self.run_next("codex", proof)
        self.run_next("claude", PASSED)
        self.assertEqual(self.rows("select verdict from jobs where role='check'"), [(check.UNSURE,)])

    def test_retry_uses_latest_id_and_retains_dependency(self):
        thread = f"{self.now-30:.6f}"
        self.send("!remember global ABC")
        for name in ("蘋果。驗收：標題", "橘子。驗收：標題", "修正。驗收：同上", "再修正。驗收：同上"):
            self.send("!task codex "+name, thread_ts=thread)
            self.run_next("codex", "標題")
            _, prompt = self.run_next("claude", "驗收結果：通過\n1. 符合｜標題｜標題")
        self.assertIn("橘子", prompt)
        self.assertNotIn("蘋果", prompt)
        self.send("!forget M0001")
        self.assertEqual(self.send("!task codex 修正。驗收：同上", thread_ts=thread), "rejected")

    def test_first_line_that_is_a_finding_survives(self):
        self.send("!task codex 寫函式。驗收：1. 有型別註記\n2. 附測試")
        self.run_next("codex", "def f(x): ...")
        self.run_next("claude", "1. 不符合｜有型別註記｜參數沒有註記\n2. 無法判斷｜附測試｜沒看到\n驗收結果：不通過")
        self.assertEqual(self.rows("SELECT verdict FROM jobs WHERE role='check'"), [(check.UNSURE,)])
        self.assertIn("參數沒有註記", self.bodies()[-1])
        self.assertIn("參數沒有註記", self.rows("SELECT answer FROM jobs WHERE role='check'")[0][0])

    def test_common_list_styles(self):
        two = ["有標題", "有日期"]
        for text in ("1. 有標題\n2. 有日期", "1.有標題 2.有日期", "1、有標題 2、有日期", "一、有標題\n二、有日期", "（1）有標題（2）有日期",
                     "①有標題②有日期", "符合以下幾點：\n1. 有標題\n2. 有日期", "- 有標題\n- 有日期", "有標題；有日期", "有標題、有日期"):
            self.assertEqual(check.checklist(text), two, text)
        for text in ("版本是 3.1", "不超過 100 字", "全文只有銀杏-427，不含引號或其他文字。", "有標題：",
                     "回覆 2026、2027 兩年的數字", "列出 3、5、7 三個數", "比較 2025、 2026"):
            self.assertEqual(check.checklist(text), [text], text)
        self.assertEqual(check.checklist("需滿足下列 2 項條件：\n1. 有標題\n2. 有日期"), ["需滿足下列 2 項條件："] + two)
        self.assertEqual(check.checklist("須滿足下列2項條件：\n1. 有標題\n2. 有日期"), two)
        # A first line with a requirement of its own must never be dropped.
        self.assertEqual(check.checklist("全文用繁體中文，並符合以下幾點：\n1. 有標題\n2. 有日期"),
                         ["全文用繁體中文，並符合以下幾點："] + two)


if __name__ == "__main__":
    unittest.main()
