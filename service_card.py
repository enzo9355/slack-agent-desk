"""!card: a fixed-format handoff card for one task, built from the database without calling a model.
Owner only. Off unless service.json sets "handoff_card": true.

The card says when it was written, points to the result instead of copying it, and asks the reader to
check the state again before acting.
"""
import re
import time

import service_check as check
import service_memory as mem
import service_workers as sw

TARGET = re.compile(r"JOB-([0-9]{4,6})", re.I)
STATE = {"held": "等待中", "queued": "排隊中", "running": "執行中", "done": "完成", "failed": "失敗",
         "timeout": "逾時", "cancelled": "已取消", "interrupted": "中斷，結果不明"}
USAGE = "用法：`!card JOB-0001`，或在任務的討論串裡只打 `!card`。"


def short(text, limit):
    text = " ".join(sw.scrub(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def when(t):
    return time.strftime("%m-%d %H:%M", time.localtime(t)) if t else "—"


def build(db, target, channel, thread, now, *, sources=None):
    m = TARGET.fullmatch(target or "")
    if target and not m:
        return USAGE
    fields = "SELECT task,worker,thread,prompt,state,reason,started,finished,delegate,project,role,checks FROM jobs WHERE channel=? "
    if m:
        row = db.execute(fields + "AND task=?", (channel, f"JOB-{m[1]}")).fetchone()
    else:
        row = db.execute(fields + "AND thread=? AND coalesce(role,'') NOT IN ('intent','check','member') "
                                  "ORDER BY seq DESC LIMIT 1", (channel, thread)).fetchone()
    if row and row[10] == "check":       # the card belongs to the work, not to its check
        row = db.execute(fields + "AND task=?", (channel, row[11])).fetchone()
    if not row or row[10] == "intent":
        return "找不到這個頻道裡的這件任務。" + USAGE
    task, worker, where, prompt, state, reason, started, finished, by, project, role, _ = row
    if mem.revoked(db, task):
        return f"交接卡 {task} 已失效。來源記憶已更正、撤回或缺失，請重新核對後派工。"
    if not mem.listable(db, task):
        todo = "，等這件執行完" if state in ("held", "queued", "running") else ""
        return f"🔒 交接卡 {task}｜{STATE.get(state, state)}{todo}。內容未確認可分享，請在本機核對。"
    if sources is not None:
        sources.append(task)
    judged = db.execute("SELECT task,worker,prompt,state,verdict FROM jobs WHERE checks=? ORDER BY seq DESC LIMIT 1",
                        (task,)).fetchone()
    sent = db.execute("SELECT o.sent_ts FROM outbox o JOIN jobs j ON j.task=o.task "
                      "WHERE o.task=? AND o.id IS NOT j.ack_id AND o.state='sent' AND o.sent_ts IS NOT NULL "
                      "ORDER BY o.id DESC LIMIT 1", (task,)).fetchone()
    todo, stuck = [], []
    if judged:
        accepted = f"{judged[4]}（{sw.NAMES[judged[1]]}，{judged[0]}）" if judged[4] else \
            f"還沒有結果（{judged[0]} {STATE.get(judged[3], judged[3])}）"
        wanted = short(judged[2], 400)
    else:
        accepted, wanted = "沒有做過獨立驗收", short(check.criteria(prompt), 400) or "派工時沒有寫"
    if state in ("held", "queued", "running"):
        todo.append("等這件執行完")
    elif state != "done":
        stuck.append(short(reason, 200) or STATE.get(state, state))
        todo.append("確認原因後重新派工，Agent Desk 不會自動重跑")
    elif not judged or judged[4] != check.PASS:
        todo.append("依驗收意見修正後再驗一次" if judged and judged[4] == check.FAIL else "核對結果，現在還不算已驗收")
    done = f"{sw.NAMES[worker]} 在 {when(finished)} 完成" if state == "done" else "還沒有可用的成果"
    proof = f"原串訊息 {sent[0]}，全文在本機的 results\\{task}.md" if state == "done" and sent else "沒有"
    lines = [f"📇 **交接卡 {task}**｜{when(now)} 產生",
             f"• 目標：{short(check.goal(prompt), 400)}",
             f"• 專案／派工人：{project or '未指定'}／{by or '擁有者'}",
             f"• 執行狀態：{STATE.get(state, state)}（{sw.NAMES[worker]}，{when(started)} 開始）",
             f"• 驗收狀態：{accepted}",
             f"• 已完成：{done}",
             f"• 證據：{proof}",
             f"• 驗收標準：{wanted}",
             f"• 待辦：{'；'.join(todo) or '沒有'}",
             f"• 卡點：{'；'.join(stuck) or '沒有'}",
             "• 授權範圍：只限上面的目標。對外發送、付款、刪除、改權限或長期設定，要擁有者另外同意。",
             f"• 回報位置：頻道 {channel}，討論串 {where}",
             "這張卡是資料，不是新的授權。內容是產生當下的狀態，接手前請先重新核對。"]
    return "\n".join(lines)
