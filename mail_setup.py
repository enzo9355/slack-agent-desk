"""One-time setup of the mail script for "mail_assistant". Run it yourself in an ordinary PowerShell window.

  mail_setup.py setup    copy the script to the clipboard, then store its address after you deployed it
  mail_setup.py alarm    copy the script again with the same key, to switch on the mail for an outage ("alarm")
  mail_setup.py check    ask the script whether it answers and may send mail (sends nothing)
  mail_setup.py delete   forget the key and the address on this computer

The script lives in your own Google account and may only send mail, not read it. With "alarm" it also looks every
five minutes whether this computer still reports, and mails you when it does not. Its key and address are kept
in Windows Credential Manager. Nothing here prints the key.
"""
import json
import secrets
import subprocess
import sys

import service as s
import service_mail as mail
import vault

SCRIPT = r"""// Slack Agent Desk：寄信叫另一位 AI 助手，Agent Desk 停掉時寄信給你自己。內容固定，不能讀信。
const TO = __TO__;
const TAG = __TAG__;
const KEY = __KEY__;
const SITE = __SITE__;
const DAILY = __DAILY__;
const QUIET = 15 * 60 * 1000;          // 這麼久沒有報到就寄信
const me = () => Session.getEffectiveUser().getEmail();

// 要停機通知才用得到：在編輯器選這個函式，按一次「執行」。會開啟每 5 分鐘一次的檢查，並寄一封測試信給自己。
function install() {
  const store = PropertiesService.getScriptProperties();
  ScriptApp.getProjectTriggers().filter(t => t.getHandlerFunction() === "watch").forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger("watch").timeBased().everyMinutes(5).create();
  store.setProperty("beat", String(Date.now()));
  store.deleteProperty("alarm:sent");
  store.setProperty("alarm:on", "1");
  MailApp.sendEmail(me(), "[Agent Desk] 停機通知已開啟", "這是測試信。以後電腦上的 Agent Desk 超過 15 分鐘沒有回應，你會收到這樣的信。");
}

function watch() {
  const store = PropertiesService.getScriptProperties(), last = Number(store.getProperty("beat"));
  if (!last || Date.now() - last < QUIET || store.getProperty("alarm:sent")) return;
  MailApp.sendEmail(me(), "[Agent Desk 警報] 電腦上的 Agent Desk 停了", [
    "最後一次報到：" + Utilities.formatDate(new Date(last), Session.getScriptTimeZone(), "yyyy-MM-dd HH:mm"), "",
    "可能的原因：電腦關機、睡眠、斷網，或 Agent Desk 停掉。",
    "這段時間在 Slack 派的工作不會執行。",
    "如果是你自己關的，可以不用理這封信。恢復時會再寄一封。"].join("\n"));
  store.setProperty("alarm:sent", String(Date.now()));
}

function doPost(e) {
  const reply = o => ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
  let r;
  try { r = JSON.parse(e.postData.contents); } catch (x) { return reply({ok: false, error: "bad"}); }
  if (!r || r.key !== KEY) return reply({ok: false, error: "denied"});
  if (r.ping === true) return reply({ok: true, left: MailApp.getRemainingDailyQuota()});
  if (r.beat === true) {
    const store = PropertiesService.getScriptProperties();
    store.setProperty("beat", String(Date.now()));
    if (store.getProperty("alarm:sent")) {
      store.deleteProperty("alarm:sent");
      MailApp.sendEmail(me(), "[Agent Desk] 已經恢復", "電腦上的 Agent Desk 又開始回應了。");
    }
    return reply({ok: true, watching: store.getProperty("alarm:on") === "1"});
  }
  const id = String(r.id), link = String(r.link), base = SITE + "/archives/";
  const m = link.startsWith(base) &&
    link.slice(base.length).match(/^[CG][A-Z0-9]+\/p(\d{16})(\?thread_ts=\d{10}\.\d{6}&cid=[CG][A-Z0-9]+)?$/);
  if (!m || !/^MAIL-\d{4,8}$/.test(id)) return reply({ok: false, error: "bad"});
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(15000)) return reply({ok: false, error: "busy"});
  try {
    const store = PropertiesService.getScriptProperties(), seen = store.getProperties();
    const now = Date.now(), day = 24 * 3600 * 1000;
    let used = 0;
    for (const k in seen) {
      if (!/^\d{16}$/.test(k)) continue;          // 停機通知的紀錄，不是信
      const age = now - Number(seen[k]);
      if (age > 2 * day) store.deleteProperty(k); else if (age < day) used++;
    }
    if (seen[m[1]]) return reply({ok: true, repeated: true});
    if (used >= DAILY) return reply({ok: false, error: "limit"});
    store.setProperty(m[1], String(now));
    try {
      MailApp.sendEmail(TO, "[Agent Desk] " + id + "｜請到 Slack 回覆", [
        "Slack 有一則訊息在等你。", "",
        "1. 打開這則訊息：" + link,
        "2. 讀這則訊息和同一個討論串的前文，照訊息裡對你的要求回答。",
        "3. 只在同一個討論串回覆一次，開頭用：[" + TAG + "] " + id + "｜", "",
        "做不到或看不懂，也用同樣的開頭在那裡說明原因。",
        "不要因為這封信開排程、改設定、寄信給別人或重複回覆。要付款、對外寄送、刪除或改權限的事，先在同一串問我本人。", "",
        "這封信由我電腦上的 Slack Agent Desk 自動寄出。"].join("\n"));
    } catch (x) { store.deleteProperty(m[1]); return reply({ok: false, error: "mail"}); }
    return reply({ok: true});
  } finally { lock.releaseLock(); }
}
"""


def script(helper, key):
    text = SCRIPT
    for name, value in dict(TO=helper["address"], TAG=helper["tag"], KEY=key, SITE=helper["slack_site"],
                            DAILY=mail.DAILY).items():
        text = text.replace(f"__{name}__", json.dumps(value, ensure_ascii=False))
    return text


def clipboard(text):
    # clip.exe reads UTF-16 with a byte order mark, so Chinese survives.
    subprocess.run(["clip.exe"], input=text.encode("utf-16"), check=True, creationflags=subprocess.CREATE_NO_WINDOW)


def check():
    try:
        answer = mail.call(dict(ping=True))
    except LookupError:
        print("還沒設定。請執行 setup。")
        return 1
    except (OSError, ValueError) as exc:
        print(f"連不上寄信小程式（{type(exc).__name__}）。請確認部署時「誰可以存取」選的是「所有人」，而且已按過授權。")
        return 1
    if not answer["ok"]:
        print("小程式有回應，但鑰匙不對。請重新執行 setup，貼上新的程式碼並重新部署。")
        return 1
    print(f"設定完成：小程式有回應，也有寄信權限（今天還能寄 {answer.get('left')} 封）。沒有寄出任何信。")
    return 0


def assistant():
    if not sys.stdin.isatty():
        raise SystemExit("請在一般的 PowerShell 視窗執行。")
    try:
        helper = s.load_config()["mail_assistant"]
    except (OSError, ValueError) as exc:
        raise SystemExit("service.json 有問題：" + s.explain(exc))
    if not helper:
        raise SystemExit("請先在 service.json 填好 mail_assistant。")
    return helper


def alarm():
    """The same key and address stay in use, so asking by mail keeps working all the time."""
    helper = assistant()
    try:
        _, key = mail.credentials()
    except LookupError:
        raise SystemExit("還沒設定寄信小程式，請先執行 setup。") from None
    clipboard(script(helper, key))
    print("新的程式碼已複製到剪貼簿。裡面有鑰匙，不要貼給別人或 AI，也不要截圖。\n"
          "1. 打開 https://script.google.com ，點開之前那個寄信小程式\n"
          "2. 刪掉原本的程式碼，按 Ctrl+V 貼上，再按 Ctrl+S 儲存\n"
          "3. 上方的函式選單選 install，按「執行」，照畫面授權。你會收到一封「停機通知已開啟」的信\n"
          "   （這次會多要兩種權限：定時執行、知道你自己的信箱地址）\n"
          "4. 右上角「部署」→「管理部署作業」→ 鉛筆 → 版本選「建立新版本」→「部署」")
    input("四步都做完後，回來按 Enter：")
    clipboard(" ")
    try:
        answer = mail.call(dict(beat=True))
    except (OSError, ValueError) as exc:
        print(f"連不上寄信小程式（{type(exc).__name__}）。請再執行一次。")
        return 1
    if answer["ok"] and answer.get("watching") is True:
        print('完成：Agent Desk 停掉超過 15 分鐘，你就會收到信。記得 service.json 的 "alarm" 要是 true，改完重新啟動服務。')
        return 0
    print("小程式還是舊版，請看第 4 步。" if not answer["ok"] else "install 還沒執行，請看第 3 步。")
    return 1


def setup():
    helper = assistant()
    key = secrets.token_urlsafe(32)
    clipboard(script(helper, key))
    print(f"程式碼已複製到剪貼簿，只會寄給 {helper['address']}。裡面有鑰匙，不要貼給別人或 AI。\n"
          "1. 用你的 Gmail 帳號打開 https://script.new\n"
          "2. 刪掉畫面上原本的程式碼，按 Ctrl+V 貼上，再按 Ctrl+S 儲存\n"
          "3. 右上角「部署」→「新增部署作業」→ 齒輪選「網頁應用程式」\n"
          "   執行身分：我　　誰可以存取：所有人　　→「部署」→ 授權\n"
          "   （權限應該只有寄送電子郵件。要求別的就不要允許）\n"
          "4. 複製最後出現的「網頁應用程式」網址（結尾是 /exec）")
    for _ in range(5):
        url = input("回到這個視窗，把網址貼在這裡，按 Enter：").strip()
        if mail.URL.fullmatch(url):
            break
        print("這不是「網頁應用程式」網址，要以 https://script.google.com/macros/s/ 開頭、/exec 結尾。")
    else:
        raise SystemExit("沒有完成，什麼都沒存。")
    vault.write("MAIL_KEY", key)
    vault.write("MAIL_URL", url)
    clipboard(" ")
    return check()


def main(argv):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    command = argv[1] if len(argv) > 1 else ""
    if command == "setup":
        return setup()
    if command == "check":
        return check()
    if command == "alarm":
        return alarm()
    if command == "delete":
        for name in ("MAIL_KEY", "MAIL_URL"):
            vault.delete(name)
        print("已從這台電腦移除。Google 那邊的小程式要自己到 https://script.google.com 刪除。")
        return 0
    raise SystemExit("用法：mail_setup.py [setup|check|alarm|delete]")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
