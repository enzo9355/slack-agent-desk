"""Stores the key that starts the scheduled task of "wake_assistant". Run it yourself and copy the key while it waits.

  wake_setup.py          wait for the key in the clipboard and store it
  wake_setup.py delete   forget the key on this computer

The key comes from claude.ai: the task's page, edit, trigger API, create a token. It can start that one task and
nothing else. It goes from the clipboard to Windows Credential Manager, is never shown, and the clipboard is
emptied. Nothing is pasted, so a wrong clipboard cannot end up as commands in the terminal.
"""
import ctypes as c
import re
import sys
import time
from ctypes import wintypes as w

import service_wake as wake
import vault

SHAPE = re.compile(r"sk-ant-oat01-[A-Za-z0-9_-]{40,1000}")
WAIT = 300
UNICODE = 13

user, kernel = c.WinDLL("user32", use_last_error=True), c.WinDLL("kernel32", use_last_error=True)
user.OpenClipboard.argtypes = (w.HWND,)
user.GetClipboardData.argtypes, user.GetClipboardData.restype = (w.UINT,), w.HANDLE
kernel.GlobalLock.argtypes, kernel.GlobalLock.restype = (w.HGLOBAL,), c.c_void_p
kernel.GlobalUnlock.argtypes = (w.HGLOBAL,)


def clipboard(empty=False):
    """The text in the clipboard, '' without one, None while another program holds it."""
    if not user.OpenClipboard(None):
        return None
    try:
        if empty:
            user.EmptyClipboard()
            return ""
        handle = user.GetClipboardData(UNICODE)
        if not handle:
            return ""
        text = c.wstring_at(kernel.GlobalLock(handle))
        kernel.GlobalUnlock(handle)
        return text
    finally:
        user.CloseClipboard()


def main(argv=()):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if "delete" in argv:
        vault.delete(wake.KEY)
        print("已從這台電腦移除。排程任務和它的權杖要自己到原本的頁面刪除。")
        return
    print("等你複製權杖，複製後會自動存好，不用貼上。", flush=True)
    end = time.monotonic() + WAIT
    while time.monotonic() < end:
        keys = set(SHAPE.findall(clipboard() or ""))      # also inside a copied example command
        if len(keys) == 1:
            key = keys.pop()
            vault.write(wake.KEY, key)
            if vault.read(wake.KEY) != key:
                raise SystemExit("存進去的和複製的不同，請再執行一次。")
            while clipboard(empty=True) is None:
                time.sleep(0.2)
            print("存好了，剪貼簿也清掉了。改完 service.json 後重新啟動服務就會生效。")
            return
        time.sleep(0.5)
    raise SystemExit("五分鐘內沒有看到權杖，什麼都沒存。請再執行一次，然後複製權杖。")


if __name__ == "__main__":
    main(sys.argv[1:])
