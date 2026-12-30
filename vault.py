"""Slack tokens for the resident service, kept in Windows Credential Manager (DPAPI, per user).

Only the owner stores tokens, through `vault.py set` and masked console input. Nothing here
prints, logs or writes a token to disk outside Credential Manager.
"""
import ctypes as c
import getpass
import os
import re
import sys
from ctypes import wintypes as w

PREFIX = "slack-agent-desk:"
NAMES = {"SLACK_APP_TOKEN": "xapp-", "SLACK_BOT_TOKEN": "xoxb-"}
SHAPES = {"SLACK_APP_TOKEN": re.compile(r"xapp-1-A[A-Z0-9]+-[0-9]+-[0-9a-f]{32,}"),
          "SLACK_BOT_TOKEN": re.compile(r"xoxb-[0-9]+-[0-9]+-[A-Za-z0-9]{16,}")}
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168


class _Credential(c.Structure):
    _fields_ = [("Flags", w.DWORD), ("Type", w.DWORD), ("TargetName", w.LPWSTR),
                ("Comment", w.LPWSTR), ("LastWritten", w.FILETIME),
                ("CredentialBlobSize", w.DWORD), ("CredentialBlob", c.POINTER(c.c_ubyte)),
                ("Persist", w.DWORD), ("AttributeCount", w.DWORD), ("Attributes", c.c_void_p),
                ("TargetAlias", w.LPWSTR), ("UserName", w.LPWSTR)]


def _api():
    if os.name != "nt":
        raise OSError("Windows Credential Manager only")
    a = c.WinDLL("advapi32", use_last_error=True)
    a.CredReadW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(c.POINTER(_Credential)))
    a.CredReadW.restype = w.BOOL
    a.CredWriteW.argtypes = (c.POINTER(_Credential), w.DWORD)
    a.CredWriteW.restype = w.BOOL
    a.CredDeleteW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD)
    a.CredDeleteW.restype = w.BOOL
    a.CredFree.argtypes = (c.c_void_p,)
    return a


def _target(name, prefix=PREFIX):
    return prefix + name


def read(name, prefix=PREFIX):
    """Return the stored secret, or None when it is missing."""
    a = _api()
    ptr = c.POINTER(_Credential)()
    if not a.CredReadW(_target(name, prefix), CRED_TYPE_GENERIC, 0, c.byref(ptr)):
        err = c.get_last_error()
        if err == ERROR_NOT_FOUND:
            return None
        raise c.WinError(err)
    try:
        cred = ptr.contents
        raw = c.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        return raw.decode("utf-16-le")
    finally:
        a.CredFree(ptr)


def write(name, secret, prefix=PREFIX):
    a = _api()
    data = secret.encode("utf-16-le")
    blob = (c.c_ubyte * len(data)).from_buffer_copy(data)
    cred = _Credential()
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = _target(name, prefix)
    cred.Comment = "Slack Agent Desk"
    cred.CredentialBlobSize = len(data)
    cred.CredentialBlob = c.cast(blob, c.POINTER(c.c_ubyte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = name
    if not a.CredWriteW(c.byref(cred), 0):
        raise c.WinError(c.get_last_error())


def delete(name, prefix=PREFIX):
    a = _api()
    if not a.CredDeleteW(_target(name, prefix), CRED_TYPE_GENERIC, 0):
        err = c.get_last_error()
        if err != ERROR_NOT_FOUND:
            raise c.WinError(err)


def normalize(name, value):
    """(clean value, was_doubled). Masked input hides the paste, so a second Ctrl+V is common."""
    value = (value or "").strip()
    shape = SHAPES[name]
    if shape.fullmatch(value):
        return value, False
    half = len(value) // 2
    if len(value) % 2 == 0 and value[:half] == value[half:] and shape.fullmatch(value[:half]):
        return value[:half], True
    return value, False


def well_formed(name, value):
    return bool(value) and SHAPES[name].fullmatch(value) is not None


def tokens():
    """Both Slack tokens for the service. Raises when either is missing or malformed."""
    found = {}
    for name, prefix in NAMES.items():
        value = read(name)
        if not well_formed(name, value):
            raise LookupError(name + " missing or malformed; run install.ps1")
        found[name] = value
    return found


def status():
    out = {}
    for name in NAMES:
        value = read(name)
        if well_formed(name, value):
            out[name] = "stored"
        elif value and normalize(name, value)[1]:
            out[name] = "pasted twice (repairable)"
        else:
            out[name] = "malformed" if value else "missing"
    return out


def repair():
    """Collapse a stored token that was pasted twice. Prints names only, never values."""
    for name in NAMES:
        value = read(name)
        fixed, doubled = normalize(name, value)
        if value and doubled:
            write(name, fixed)
            print(f"{name}：偵測到同一個 token 貼了兩次，已改成一份。")


def _prompt(name, prefix):
    for _ in range(3):
        raw = getpass.getpass(f"貼上 {name}（{prefix} 開頭，畫面不會顯示，貼一次就按 Enter）: ")
        value, doubled = normalize(name, raw)
        if doubled:
            print("　偵測到貼了兩次，已自動改成一份。")
        if well_formed(name, value):
            print(f"　收到 {len(value)} 個字元，格式正確。")
            return value
        print(f"　收到 {len(raw.strip())} 個字元，但不是完整的 {prefix} token。再試一次。")
    raise SystemExit("取消：token 格式不符。")


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "status":
        states = status()
        for name, state in states.items():
            print(name, state)
        return 0 if all(v == "stored" for v in states.values()) else 1
    if cmd == "repair":
        repair()
        return 0 if all(v == "stored" for v in status().values()) else 1
    if cmd == "set":
        if not sys.stdin.isatty():
            raise SystemExit("請在一般的 PowerShell 視窗執行，不要用管線輸入。")
        for name, prefix in NAMES.items():
            write(name, _prompt(name, prefix))
        print("兩個 token 已存入 Windows 認證管理員（只有你的 Windows 帳號讀得到）。")
        return 0
    if cmd == "delete":
        for name in NAMES:
            delete(name)
        print("已從 Windows 認證管理員移除兩個 token。")
        return 0
    raise SystemExit("用法: vault.py [status|set|repair|delete]")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
