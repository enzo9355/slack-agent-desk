"""install.ps1 and uninstall.ps1 on a copy, with stand-ins for Windows and for our own Python files.

These tests also run on users' computers during installation. Three things keep them harmless: the
copy uses another task name, its Startup folder is a temporary one, and every command that changes
Windows is replaced by a function that only writes down that it was called."""
import json
import os
import subprocess
import tempfile
import unittest
import venv
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STUB = '''import json, os, sys
from pathlib import Path
here = Path(os.environ["ADESK_TEST"])
with open(here / "calls.txt", "a", encoding="utf-8") as f: print(Path(sys.argv[0]).stem, *sys.argv[1:], file=f)
if sys.argv[1] == "status" and "service" in sys.argv[0]: print((here / "status.json").read_text("utf-8"))
if sys.argv[1] == "status" and "vault" in sys.argv[0]: sys.exit(1)
'''
WINDOWS = r'''
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$note = { param($what) [IO.File]::AppendAllText("$env:ADESK_TEST\calls.txt", "$what`n") }
function Get-ScheduledTask { if ($env:ADESK_TASK) { [pscustomobject]@{ Actions = @([pscustomobject]@{ Execute = $env:ADESK_TASK }) } } }
function New-ScheduledTaskAction { 'x' }
function New-ScheduledTaskTrigger { 'x' }
function New-ScheduledTaskPrincipal { 'x' }
function New-ScheduledTaskSettingsSet { 'x' }
function Register-ScheduledTask { & $note 'register'; if ($env:ADESK_DENY) { throw 'denied' } }
function Unregister-ScheduledTask { & $note 'unregister' }
function Start-ScheduledTask { & $note 'start task' }
function Start-Process { & $note 'start process' }
function Start-Sleep { }
function Read-Host { & $note 'asked'; $env:ADESK_ANSWER }
try { & "$PSScriptRoot\SCRIPT" } catch { "STOPPED: $_"; exit 1 }
'''


@unittest.skipUnless(os.name == "nt", "Windows only")
class Installer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name).resolve() / "agent desk"          # a folder name with a space
        cls.root.mkdir()
        venv.create(cls.root / ".venv", with_pip=False)
        for name in ("service.py", "vault.py"):
            (cls.root / name).write_text(STUB, encoding="utf-8")
        (cls.root / "service.json").write_text("{}", encoding="utf-8")
        (cls.root / "slack_sdk.py").write_text("", encoding="utf-8")
        (cls.root / "test_stub.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test(self): pass\n",
                                               encoding="utf-8")
        for name in ("install.ps1", "uninstall.ps1"):
            raw = (ROOT / name).read_bytes()
            assert raw.startswith(b"\xef\xbb\xbf"), name        # PowerShell 5.1 misreads Chinese without it
            text = raw.decode("utf-8-sig")
            for real, test in ((r"'\SlackAgentDesk\'", r"'\SlackAgentDeskTest\'"),
                               ("[Environment]::GetFolderPath('Startup')", '"$env:ADESK_TEST"')):
                assert text.count(real) == 1, (name, real)
                text = text.replace(real, test)
            (cls.root / name).write_bytes(text.encode("utf-8-sig"))        # keep the line endings
            (cls.root / ("run-" + name)).write_text(WINDOWS.replace("SCRIPT", name), encoding="utf-8-sig")
        cls.own = str(cls.root / ".venv" / "Scripts" / "pythonw.exe")
        cases = dict(
            cancel=dict(answer=""),
            install=dict(answer="INSTALL"),
            again=dict(answer="INSTALL", task=cls.own),
            foreign=dict(answer="INSTALL", task=r"C:\other\pythonw.exe"),
            stopped=dict(answer="INSTALL", stop=True),
            denied=dict(answer="INSTALL", deny="1"),
            offline=dict(answer="INSTALL", slack="auth_error"),
            remove=dict(script="uninstall.ps1", task=cls.own),
            keep=dict(script="uninstall.ps1", task=r"C:\other\pythonw.exe"))
        with ThreadPoolExecutor(4) as pool:
            cls.done = dict(zip(cases, pool.map(lambda item: cls.run_script(*item), cases.items())))

    @classmethod
    def run_script(cls, name, case):
        here = cls.root / ("case-" + name)
        here.mkdir()
        slack = case.get("slack", "connected")
        (here / "status.json").write_text(json.dumps(dict(stop_marker=case.get("stop", False), slack=slack,
                                          service="running" if slack == "connected" else "stopped")), encoding="utf-8")
        env = dict(os.environ, ADESK_TEST=str(here), ADESK_ANSWER=case.get("answer", ""), ADESK_TASK=case.get("task", ""),
                   ADESK_DENY=case.get("deny", ""))
        for token in ("SLACK_APP_TOKEN", "SLACK_BOT_TOKEN"):
            env.pop(token, None)
        out = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "RemoteSigned", "-File",
                              str(cls.root / ("run-" + case.get("script", "install.ps1")))],
                             env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        calls = (here / "calls.txt").read_text(encoding="utf-8").splitlines() if (here / "calls.txt").exists() else []
        return out.returncode, out.stdout.decode("utf-8", "replace"), calls, sorted(p.name for p in here.glob("*.lnk"))

    def changes(self, name):
        return [c for c in self.done[name][2] if c not in ("service status", "service doctor", "asked")]

    def test_cancel_stores_and_starts_nothing(self):
        code, said, calls, links = self.done["cancel"]
        self.assertEqual((code, self.changes("cancel"), links), (0, [], []), said)
        self.assertIn("asked", calls)
        self.assertIn("這次沒有存 token", said)

    def test_install_asks_first_then_stores_checks_and_starts(self):
        for name in ("install", "again"):
            code, said, calls, links = self.done[name]
            self.assertEqual((code, links), (0, []), said)
            self.assertEqual(self.changes(name), ["vault repair", "vault status", "vault set", "service check-slack",
                                                  "register", "start task"])
            self.assertLess(calls.index("asked"), calls.index("vault repair"))
            self.assertIn("安裝完成", said)

    def test_another_copy_or_a_stop_marker_ends_the_install_before_asking(self):
        for name, hint in (("foreign", "另一個資料夾"), ("stopped", "resume")):
            code, said, calls, links = self.done[name]
            self.assertEqual((code, self.changes(name), links), (1, [], []), said)
            self.assertNotIn("asked", calls)
            self.assertIn(hint, said)

    def test_startup_shortcut_when_the_task_is_refused(self):
        code, said, calls, links = self.done["denied"]
        self.assertEqual((code, self.changes("denied")[-2:]), (0, ["register", "start process"]), said)
        self.assertEqual(links, ["slack-agent-desk.lnk"])

    def test_no_connection_says_autostart_is_already_on(self):
        code, said, _, _ = self.done["offline"]
        self.assertNotIn("安裝完成", said)
        self.assertIn("自動啟動已經設定好", said)

    def test_uninstall_leaves_another_copy_alone(self):
        self.assertEqual(self.changes("remove"), ["service stop", "unregister"])
        code, said, _, _ = self.done["keep"]
        self.assertEqual((code, self.changes("keep")), (1, []), said)


if __name__ == "__main__":
    unittest.main(verbosity=2)
