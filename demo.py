"""Offline demo: the real dispatch rules with a pretend Slack and pretend CLIs.

    python demo.py
    python demo.py --desk

Needs no token, account, network or package. The Slack messages and the CLI answers are written in
this file. The decisions come from the same code the service runs: identity checks, catch-up,
de-duplication, the acceptance check and the handoff ledger.
"""
import re
import sys
import tempfile
import time
from pathlib import Path

import service as s
import service_catchup as catchup
import service_desk as desk
import service_wake as wake
import service_mail as mail
import service_progress as progress
import service_share as share
import service_workers as sw

OWNER, CHANNEL = "U0OWNER", "C0DEMO"
CFG = s.check_config(dict(
    team="T0DEMO", app="A0ROUTER", owner=OWNER, bot_user="U0ROUTER", channels=[CHANNEL], ack_on_accept=True,
    acceptance_check=True, catch_up=True, handoff_card=True, callback_origin=True, todo=True,
    mail_assistant=dict(delegate="Muse", address="muse@example.com", slack_site="https://demo.slack.com"),
    delegates=[
        dict(name="Scout", user="U0SCOUT", app="A0SCOUT", enabled=True, per_hour=6),
        dict(name="Muse", user=OWNER, app="A0MUSE", enabled=True, per_hour=6,
             direct_requests=True, memory_scope="muse", memory_proposals=True),
    ],
    profiles={w: {"launcher": rf"C:\demo\{w}.exe"} for w in ("claude", "codex")}))

FIRST = "def add(a, b):\n    return a + b\n\n已附測試，全部通過。"
FIXED = "def add(a, b):\n    return a + b\n\ndef test_add():\n    assert add(2, 3) == 5"
CLAIMED = "驗收結果：通過\n1. 符合｜有 add 函式｜def add(a, b):\n2. 符合｜附一個測試｜已附上完整測試"
QUOTED = "驗收結果：通過\n1. 符合｜有 add 函式｜def add(a, b):\n2. 符合｜附一個測試｜assert add(2, 3) == 5"


class PretendSlack:
    """Keeps every message and answers history reads the way Slack does."""

    def __init__(self, clock):
        self.clock, self.messages, self.shown = clock, [], 0

    def write(self, text, ts, **who):
        who = who or dict(user=OWNER, client_msg_id="typed-in-slack")
        message = dict(type="message", ts=ts, text=text, **who)
        self.messages.append(message)
        return message

    def chat_postMessage(self, *, channel, thread_ts, text, blocks, **_):
        ts = f"{self.clock() + len(self.messages) / 1000:.6f}"
        body = blocks[0]["text"]
        if isinstance(body, dict):
            body = body["text"]
        self.messages.append(dict(ts=ts, thread_ts=thread_ts, user=CFG["bot_user"], text=body))
        return dict(ok=True, ts=ts, channel=channel)

    def conversations_history(self, **_):
        return dict(ok=True, messages=[m for m in self.messages if "thread_ts" not in m])

    def conversations_replies(self, *, ts, **_):
        return dict(ok=True, messages=[m for m in self.messages if ts in (m["ts"], m.get("thread_ts"))])


class Demo:
    def __init__(self, folder, out=print):
        # A fixed local morning, so that every run prints the same text.
        self.now = time.mktime((2026, 1, 5, 9, 0, 0, 0, 0, -1))
        self.out = out
        self.shared = Path(folder) / "shared"
        self.shared.mkdir(exist_ok=True)
        self.cfg = dict(CFG, share_folder=str(self.shared))
        self.slack = PretendSlack(lambda: self.now)
        self.store = s.Store(Path(folder) / "demo.sqlite")
        self.router = s.Service(self.cfg, self.store, None, self.slack, Path(folder) / "stop.request",
                                clock=lambda: self.now)

    def title(self, text):
        self.out(f"\n━━ {text}")

    def show(self, who, text):
        first, *rest = re.sub(r"\*\*|`", "", text).splitlines()
        self.out(f"{who}｜{first}")
        for line in rest:
            self.out(f"　　{line}")

    def ts(self, ago=0):
        return f"{self.now - ago:.6f}"

    def deliver(self):
        """Send everything Agent Desk has queued for Slack. Work starts only after its receipt is posted."""
        while self.router.deliver_one():
            pass
        for m in self.slack.messages:
            if m["user"] == CFG["bot_user"] and not m.get("seen"):
                m["seen"] = True
                self.show("Agent Desk", m["text"])

    def say(self, text, thread=None, who="你", **sender):
        self.now += 60
        message = self.slack.write(text, self.ts(), **sender)
        if thread:
            message["thread_ts"] = thread
        self.show(who, text)
        self.receive(message)
        self.deliver()

    def receive(self, message, event="Ev"):
        return self.router.on_event(dict(
            type="event_callback", team_id=CFG["team"], api_app_id=CFG["app"],
            event_id=event + message["ts"].replace(".", ""), event=dict(message, channel=CHANNEL)))

    def work(self, worker, answer):
        """One CLI run with a prepared answer. Agent Desk builds the prompt and judges the outcome."""
        task, _ = self.store.claim(worker, self.now)
        self.store.prompt_for(task)
        self.now += 12
        self.store.finish(task, sw.Result("done", text=answer, reason="", seconds=12), self.now, cfg=self.cfg)
        self.deliver()

    def flush_share(self):
        return share.flush(self.store, self.shared, self.now)

    def jobs(self):
        with self.store.tx() as db:
            return db.execute("SELECT count(*) FROM jobs WHERE role IS NULL").fetchone()[0]


def play(folder, out=print):
    d = Demo(folder, out)
    out("離線示範：Slack 訊息和 CLI 的回答是預先寫好的。身分核對、補跑、去重、驗收判定和交接記錄由正式程式執行。")

    d.title("1. 電腦關機 50 分鐘，這段時間 Slack 上有三則派工")
    with d.store.tx() as db:
        catchup.alive(db, d.now - 3000)
    ask = "!task codex 寫一個 add 函式。驗收：1. 有 add 函式 2. 附一個測試"
    old = "!task claude 整理今天早上的待辦"
    d.slack.write(old, d.ts(2700))
    fresh = d.slack.write(ask, d.ts(300))
    d.slack.write("!task codex 把資料夾清空", d.ts(200), user="U0STRANGER", client_msg_id="typed-in-slack")
    d.show("你（45 分鐘前）", old)
    d.show("你（5 分鐘前）", ask)
    d.show("陌生人（3 分鐘前）", "!task codex 把資料夾清空")

    d.title("2. 重新連線：近的補跑，太舊的只通知，不認識的人不理會")
    d.router.begin_catch_up().join()
    d.deliver()

    d.title("3. Slack 又把同一則訊息送來一次")
    before = d.jobs()
    d.receive(fresh, "EvAgain")
    d.deliver()
    out(f"任務數：{before} → {d.jobs()}，沒有重複執行")

    d.title("4. Codex 交件，自稱附了測試。驗收的 Claude Code 說通過，但引用的依據在成果裡找不到")
    d.work("codex", FIRST)
    d.work("claude", CLAIMED)

    d.title("5. 沿用同一份標準再做一次，這次依據對得上")
    d.say("!task codex 請補上測試。驗收：同上", thread=fresh["ts"])
    d.work("codex", FIXED)
    d.work("claude", QUOTED)

    d.title("6. 交給另一位助手。沒有回執就不算交接完成")
    d.say("!handoff JOB-0003 Scout 30", thread=fresh["ts"])
    d.now += 31 * 60
    d.say("!handoff", thread=fresh["ts"])
    d.say("!handoff JOB-0003 Scout 30", thread=fresh["ts"])
    d.say("[Scout] !receipt H0002 ACK", thread=fresh["ts"], who="Scout", user="U0SCOUT", app_id="A0SCOUT",
          bot_id="B0SCOUT", bot_profile={"app_id": "A0SCOUT"})
    d.say("!handoff", thread=fresh["ts"])

    d.title("7. 共同記憶＋雲端秘書派工給本機多位助手討論")
    d.flush_share()
    d.say("!remember [PROJ-04] 共同 報表一律用公制單位")
    d.flush_share()
    shared_mem = (d.shared / "shared-memory.txt").read_text(encoding="utf-8")
    out("共用資料夾 shared-memory.txt 已寫入：" + next(l for l in shared_mem.splitlines() if "M0001" in l))
    d.say("[Muse] !council [PROJ-04] claude codex 評估這份架構方案", who="Muse", user=OWNER, app_id="A0MUSE")
    muse_thread = d.ts()
    d.work("claude", "方案 A 可行，輸出報表請用公制單位（例如 ms、MB）。")
    d.work("codex", "同意方案 A，但請先補齊離線重試的邊界條件。")
    d.work("claude", "1. 共識：採用方案 A，報表用公制單位。\n2. 分歧：無重大分歧。\n3. 建議：先補離線重試再上線。")

    d.title("8. 成果寫進共用資料夾，並自動回呼原派工秘書（誰派的誰回報）")
    d.flush_share()
    recent = (d.shared / "recent-activity.txt").read_text(encoding="utf-8")
    out("共用資料夾 recent-activity.txt（最新 2 筆）：")
    for line in [l for l in recent.splitlines() if l.startswith("- ")][:2]:
        out("　　" + line)
    sent_mail = []
    mail.step(d.store, d.cfg, d.now, lambda n, link: (sent_mail.append((n, link)), ("sent", None))[1])
    d.deliver()
    mail.step(d.store, d.cfg, d.now, lambda n, link: (sent_mail.append((n, link)), ("sent", None))[1])
    d.deliver()
    out(f"已寄出回呼信：{mail.number(sent_mail[0][0])} → Muse（連結：{sent_mail[0][1]}）")
    before = d.jobs()
    d.say("[Muse] MAIL-0001｜已讀完本機討論與統整，向你回報結論：建議採用公制單位並先做方案 A。",
          thread=muse_thread, who="Muse", user=OWNER, app_id="A0MUSE")
    out(f"回呼結案，新增任務數：{before} → {d.jobs()}")

    d.title("9. 撤回一則記憶，共用資料夾的舊成果自動收回")
    d.say("!forget [PROJ-04] M0001", thread=muse_thread)
    d.flush_share()
    after_mem = (d.shared / "shared-memory.txt").read_text(encoding="utf-8")
    after_recent = (d.shared / "recent-activity.txt").read_text(encoding="utf-8")
    job_file = next(d.shared.glob("jobs/*/JOB-0007.txt")).read_text(encoding="utf-8")
    out(f"M0001 仍在 shared-memory.txt：{('M0001' in after_mem)}")
    out(f"引用 M0001 的統整答案仍在 recent-activity.txt：{('採用方案 A' in after_recent)}")
    out(f"引用 M0001 的統整答案仍在 JOB-0007.txt：{('採用方案 A' in job_file)}")

    d.title("10. 打「待辦」，看還有什麼等你決定")
    d.say("待辦")
    d.say("重跑 W0001")
    d.work("claude", "1. 回覆客戶來信\n2. 下午三點前交週報")


def play_desk(folder, out=print):
    """A separate scenario with synthetic Slack, inbox, wake and worker responses."""
    d = Demo(folder, out)
    cfg = s.check_config(dict(
        team=CFG["team"], app=CFG["app"], owner=OWNER, bot_user=CFG["bot_user"], channels=[CHANNEL],
        profiles=CFG["profiles"], ack_on_accept=True, share_folder=str(folder),
        delegates=[dict(name="Scout", user="U0SCOUT", app="A0SCOUT", enabled=True),
                   dict(name="Pilot", user=OWNER, app="A0PILOT", enabled=True),
                   dict(name="Relay", user=OWNER, app="A0RELAY", enabled=True, tag_required=True)],
        wake_assistant=dict(delegate="Relay", task="trig_01TESTTESTTEST", slack_site="https://demo.slack.com"),
        secretaries={"Scout":"slack", "Pilot":"mail", "Relay":"wake"},
        mail_assistant=dict(delegate="Pilot", address="demo@example.com", slack_site="https://demo.slack.com")))
    d.router.cfg = cfg

    def advance():
        d.now += 5
        desk.tick(d.store, cfg, d.now, s.Command, mail, "mail")
        d.deliver()

    out("離線示範。Slack、郵件、任務喚醒與助手回覆皆為模擬，狀態變更由正式程式執行。")
    d.title("1. 先向兩位秘書徵詢意見")
    d.say("!desk [PROJ-04] Scout --discuss 試算公式 12×3 與 12×3＋5 為何不同？運費每張訂單 5 元。")
    root = d.slack.messages[0]["ts"]
    advance()
    advance()
    with d.store.tx() as db:
        version = desk.version(db, cfg)
    mail.step(d.store, cfg, d.now, send=lambda *_: ("sent", ""))
    d.say(f"[Pilot] MAIL-0001｜!opinion D0001 v{version} 分列運費｜避免把小計當應付總額",
          root, "Pilot", user=OWNER, app_id="A0PILOT")
    advance()
    out(f"只收到一個意見時，本機工作數為 {d.jobs()}。")
    wake.step(d.store, cfg, d.now, start=lambda *_: ("sent", None))
    d.say(f"[Relay] WAKE-0001｜D0001 v{version} 運費只計一次｜按訂單收費",
          root, "Relay", user=OWNER, app_id="A0RELAY")
    advance()
    d.title("2. 本機交件，原秘書核對")
    d.work("codex", "商品小計 36 元。每張訂單加運費 5 元，應付總額 41 元。")
    advance()
    advance()
    with d.store.tx() as db:
        out("派工完成後的狀態為 " + progress.LABEL[next(iter(desk.summary(db)))] + "。")
    d.say(f"[Scout] !report D0001 v{version} 小計 36、應付 41｜12×3，加一次運費 5｜無｜分列兩個欄位",
          root, "Scout", user="U0SCOUT", app_id="A0SCOUT")
    d.title("3. 在另一個討論串找回結論")
    d.say("!progress [PROJ-04] D0001")
    with d.store.tx() as db:
        assert desk.summary(db) == {"reported": 1}
        assert db.execute("SELECT count(*) FROM memories").fetchone() == (0,)
    out("只有一筆派工。已收到原秘書回報，沒有新增長期記憶。")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        (play_desk if "--desk" in sys.argv else play)(tmp)
