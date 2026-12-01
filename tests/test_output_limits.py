import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CLI = Path(__file__).resolve().parents[1] / "scripts" / "grep-sessions.py"


class OutputLimitsTest(unittest.TestCase):
    def show(self, prompts, mode):
        with tempfile.TemporaryDirectory() as home:
            project = Path(home) / ".claude" / "projects" / "example"
            project.mkdir(parents=True)
            with (project / "demo-session.jsonl").open("w", encoding="utf-8") as transcript:
                for prompt in prompts:
                    record = {"type": "user", "message": {"content": prompt}}
                    print(json.dumps(record), file=transcript)
            return subprocess.check_output(
                [sys.executable, str(CLI), "show", "demo-session", "--tool", "claude", mode],
                env={**os.environ, "HOME": home, "USERPROFILE": home, "PYTHONIOENCODING": "utf-8"},
            )

    def test_one_long_utf8_line(self):
        output = self.show(["start-" + "文" * 30000 + "-end"], "--pure")
        self.assertLessEqual(len(output), 60000)
        self.assertIn("output truncated", output.decode("utf-8"))
        self.assertIn(b"start-", output)
        self.assertIn(b"-end", output)

    def test_long_outline(self):
        output = self.show(["Turn {}".format(i) for i in range(500)], "--outline")
        self.assertLessEqual(len(output.splitlines()), 400)
        self.assertIn(b"output truncated", output)
        self.assertIn(b"Turn 499", output)

    def test_short_transcript(self):
        output = self.show(["Example question"], "--pure")
        self.assertIn(b"Example question", output)
        self.assertNotIn(b"output truncated", output)
