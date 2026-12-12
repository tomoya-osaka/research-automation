"""研究ループを launchd で起動する。

実際に launchd のジョブを作るテストは、環境変数 RA_TEST_LAUNCHD=1 のときだけ動かす（macOS のみ）。
"""

from __future__ import annotations

import os
import signal
import subprocess
import unittest
import uuid
from pathlib import Path

from helpers import ScenarioTestCase

from research_automation import launchd
from research_automation.cli import use_launchd
from research_automation.config import Settings
from research_automation.util import UserError


class LaunchdUnitTest(unittest.TestCase):
    def test_plist_keeps_only_safe_environment(self):
        env = {
            "PATH": "/usr/bin",
            "HOME": "/Users/x",
            "LANG": "ja_JP.UTF-8",
            "LC_ALL": "C",
            "RESEARCH_AUTOMATION_HOME": "/tmp/h",
            "PYTHONPATH": "/src",
            "ORCA_TERMINAL_ID": "t-1",
            "ORCA_CLI_COMMAND": "orca",
            "ANTHROPIC_API_KEY": "secret",
        }
        data = launchd.plist_data("s1", ["/usr/bin/python3", "-m", "research_automation", "_loop", "s1"], env, Path("/tmp/d"), Path("/tmp/d/out"))
        self.assertEqual(data["Label"], "com.research-automation.s1")
        self.assertEqual(data["ProgramArguments"][-2:], ["_loop", "s1"])
        self.assertFalse(data["KeepAlive"])
        self.assertTrue(data["RunAtLoad"])
        self.assertTrue(data["AbandonProcessGroup"])
        self.assertEqual(data["StandardOutPath"], "/tmp/d/out")
        self.assertEqual(set(data["EnvironmentVariables"]), {"PATH", "HOME", "LANG", "LC_ALL", "RESEARCH_AUTOMATION_HOME", "PYTHONPATH"})

    def test_launcher_setting(self):
        self.assertFalse(use_launchd(Settings(launcher="process")))
        self.assertEqual(use_launchd(Settings(launcher="auto")), launchd.available())
        with self.assertRaises(UserError):
            Settings.from_dict({"launcher": "systemd"})


@unittest.skipUnless(os.environ.get("RA_TEST_LAUNCHD") == "1" and launchd.available(), "RA_TEST_LAUNCHD=1 のときだけ（macOS）")
class LaunchdRealTest(ScenarioTestCase):
    def test_loop_runs_as_a_launchd_job_outside_the_starting_process(self):
        name = f"ld-{uuid.uuid4().hex[:8]}"
        self.addCleanup(launchd.bootout, name)
        config = self.write_config(launcher="launchd")
        objective = self.tmp / "objective.md"
        objective.write_text("# 目的\nlaunchd で起動する\n")
        r = self.cli("start", "--repo", self.repo, "--name", name, "--objective", objective, "--config", config)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("launchd で起動しました", r.stdout)
        info = self.wait_for(name, lambda i: i["cycle"] >= 1, what="サイクル 1")
        pid = info["loop_pid"]
        # 親は launchd（PID 1）。start のプロセスはもう終わっている
        ppid = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        self.assertEqual(ppid, "1")
        printed = subprocess.run(["launchctl", "print", launchd.target(name)], capture_output=True, text=True)
        self.assertEqual(printed.returncode, 0, printed.stderr)
        self.assertIn(f"pid = {pid}", printed.stdout)

        # 強制終了されたら、status に launchd の記録（終了のシグナル）が出る。resume も launchd で起動する
        os.kill(pid, signal.SIGKILL)
        info = self.wait_for(name, lambda i: i["crashed"], what="落ちたことの検出")
        self.assertIn("signal", info["exit_info"] or "")
        self.assertIn("落ちたときの記録（launchd）", self.cli("status", name).stdout)
        r = self.cli("resume", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("launchd で起動しました", r.stdout)
        self.wait_for(name, lambda i: i["alive"] and i["loop_pid"] != pid, what="再開したループ")
        self.assertEqual(self.stop(name).returncode, 0)
        self.assertEqual(self.status(name)["status"], "stopped")
        self.assertIn("last exit code", launchd.last_exit(name) or "")


if __name__ == "__main__":
    unittest.main()
