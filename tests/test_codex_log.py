"""Codex の記録から、ターンの終わり方（利用上限か）を読む。"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

import helpers  # noqa: F401  （src を import できるようにする）

from research_automation.agents.codex_log import CodexLog
from research_automation.prompts import header


def row(kind: str, payload: dict) -> str:
    return json.dumps({"timestamp": "2026-12-06T00:00:00Z", "type": kind, "payload": payload}, ensure_ascii=False) + "\n"


def user(text: str) -> str:
    return row("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]})


def event(kind: str, **payload) -> str:
    return row("event_msg", {"type": kind, **payload})


def limits(used: float, resets: float, secondary_used: float = 20.0) -> str:
    return event(
        "token_count",
        rate_limits={
            "limit_id": "codex",
            "primary": {"used_percent": used, "window_minutes": 300, "resets_at": resets},
            "secondary": {"used_percent": secondary_used, "window_minutes": 10080, "resets_at": resets + 86400},
        },
    )


LIMIT_ERROR = {"message": "You've hit your usage limit.", "codex_error_info": "usage_limit_exceeded"}


class CodexLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ra-codex-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "codex"
        self.wt = self.tmp / "wt"
        self.wt.mkdir()
        self.task = header("s1", 3, "worker", "task", "m-task")

    def write(self, name: str, cwd: Path, rows: list[str], mtime: float | None = None) -> Path:
        d = self.home / "sessions" / "2026" / "12" / "06"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"rollout-{name}.jsonl"
        p.write_text(row("session_meta", {"cwd": str(cwd)}) + "".join(rows), encoding="utf-8")
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def test_limited_turn_and_reset_time(self):
        resets = time.time() + 3600
        self.write("a", self.wt, [
            user(self.task + "\n作業"), event("task_started"),
            limits(99, resets), limits(100, resets),
            event("task_complete", last_agent_message=None, error=LIMIT_ERROR),
        ])
        end = CodexLog(self.home, self.wt).last_turn("m-task")
        self.assertTrue(end.limited)
        self.assertFalse(end.running)
        self.assertAlmostEqual(end.resets_at, resets)

    def test_turns_before_the_marker_are_ignored_and_continuation_counts(self):
        self.write("a", self.wt, [
            user(header("s1", 2, "worker", "task", "m-old")), event("task_started"),
            event("task_complete", last_agent_message=None, error=LIMIT_ERROR),
            user(self.task), event("task_started"),
            limits(100, time.time()), event("task_complete", last_agent_message=None, error=LIMIT_ERROR),
            user("Continue where you left off."), event("task_started"),
            limits(5, time.time() + 9000), event("task_complete", last_agent_message="終わりました"),
        ])
        end = CodexLog(self.home, self.wt).last_turn("m-task")
        self.assertFalse(end.limited)
        self.assertFalse(end.running)
        self.assertIsNone(end.error)

    def test_running_turn(self):
        self.write("a", self.wt, [user(self.task), event("task_started")])
        self.assertTrue(CodexLog(self.home, self.wt).last_turn("m-task").running)

    def test_other_errors_and_missing_marker(self):
        self.write("a", self.wt, [user(self.task), event("task_started"), event("task_complete", error={"message": "boom"})])
        log = CodexLog(self.home, self.wt)
        end = log.last_turn("m-task")
        self.assertFalse(end.limited)
        self.assertEqual(end.error, "boom")
        self.assertIsNone(log.last_turn("m-nothing"))

    def test_picks_the_newest_record_of_this_worktree(self):
        other = self.tmp / "other"
        other.mkdir()
        now = time.time()
        self.write("old", self.wt, [user(self.task), event("task_started"), event("task_complete", error=LIMIT_ERROR)], mtime=now - 100)
        self.write("new", self.wt, [user(self.task), event("task_started"), event("task_complete", last_agent_message="ok")], mtime=now - 50)
        self.write("elsewhere", other, [user(self.task), event("task_started")], mtime=now)
        log = CodexLog(self.home, self.wt)
        self.assertEqual(log.find().name, "rollout-new.jsonl")
        self.assertFalse(log.last_turn("m-task").limited)

    def test_no_records(self):
        self.assertIsNone(CodexLog(self.home, self.wt).last_turn("m-task"))


if __name__ == "__main__":
    unittest.main()
