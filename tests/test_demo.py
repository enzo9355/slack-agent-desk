"""The demo in the README must keep running, stay offline and print what the README says."""
import re
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import demo

ROOT = Path(__file__).resolve().parent.parent


def run():
    lines = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
            patch.object(socket.socket, "connect", side_effect=AssertionError("network")), \
            patch("subprocess.Popen", side_effect=AssertionError("process")):
        demo.play(tmp, lines.append)
    return "\n".join(lines)


class Demo(unittest.TestCase):
    def test_desk_has_real_state_transitions_without_network(self):
        lines = []
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(socket.socket, "connect", side_effect=AssertionError("network")), \
                patch("subprocess.Popen", side_effect=AssertionError("process")):
            demo.play_desk(tmp, lines.append)
        text = "\n".join(lines)
        self.assertIn("[Relay] WAKE-0001｜D0001", text)
        self.assertNotIn("!confirm", text)
        self.assertIn("本機工作數為 0", text)
        self.assertIn("待原秘書回報", text)
        self.assertIn("原串已回報", text)
        self.assertIn("下一步 分列兩個欄位", text)

    def test_story_is_offline_and_repeatable(self):
        text = run()
        self.assertEqual(text, run())
        steps = re.split(r"\n━━ ", text)
        self.assertEqual(len(steps), 11)
        self.assertIn("沒有執行", steps[2])
        self.assertNotIn("資料夾清空", steps[2])
        self.assertIn("任務數：1 → 1", steps[3])
        self.assertIn("🟡", steps[4])
        self.assertNotIn("🟢", steps[4])
        self.assertIn("所以改判「無法判斷」", steps[4])
        self.assertIn("🟢", steps[5])
        self.assertLess(steps[6].index("待回執（逾時）"), steps[6].index("已接手，待成果"))
        self.assertIn("M0001", steps[7])
        self.assertIn("Muse", steps[7])
        self.assertIn("recent-activity.txt", steps[8])
        self.assertIn("MAIL-0001", steps[8])
        self.assertIn("新增任務數：2 → 2", steps[8])
        self.assertIn("M0001 仍在 shared-memory.txt：False", steps[9])
        self.assertIn("引用 M0001 的統整答案仍在 recent-activity.txt：False", steps[9])
        self.assertIn("引用 M0001 的統整答案仍在 JOB-0007.txt：False", steps[9])
        self.assertIn("錯過的派工 1", steps[10])
        self.assertIn("W0001 已重跑，新編號 JOB-0008", steps[10])

    def test_readme_excerpt_matches(self):
        text = run()
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        excerpt = re.search(r"<!-- demo -->\n```text\n(.*?)```", readme, re.S)[1]
        for line in filter(None, excerpt.splitlines()):
            if line != "…":
                self.assertIn(line, text)


if __name__ == "__main__":
    unittest.main()
