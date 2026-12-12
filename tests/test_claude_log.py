"""Claude Code の記録から、ターンが利用上限で止まったかと戻る時刻を読む。"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

import helpers  # noqa: F401  （src を import できるようにする）

from research_automation.agents.claude_log import ClaudeLog, project_dir_name
from research_automation.prompts import header


def user(text) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}, "entrypoint": "orca"}, ensure_ascii=False) + "\n"


def tool_result() -> str:
    content = [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


def assistant(text: str) -> str:
    return json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}, ensure_ascii=False) + "\n"


def limit(resets: float | None = None, full: bool = True, text: str = "You've hit your limit · resets 3pm (UTC)") -> str:
    row = {
        "type": "assistant",
        "isApiErrorMessage": True,
        "message": {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": text}]},
    }
    if full:
        row.update(error="rate_limit", apiError="usage_limit_reached")
        if resets is not None:
            row["apiErrorParams"] = {"rate_limit_info": {"status": "rejected", "resetsAt": resets, "rateLimitType": "five_hour"}}
    return json.dumps(row, ensure_ascii=False) + "\n"


class ClaudeLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ra-claude-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "claude"
        self.wt = self.tmp / "work_trees" / "study-v1"
        self.wt.mkdir(parents=True)
        self.task = header("s1", 3, "manager", "decide", "m-dec")

    def write(self, name: str, rows: list[str], mtime: float | None = None, worktree: Path | None = None) -> Path:
        d = self.home / "projects" / project_dir_name(worktree or self.wt)
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{name}.jsonl"
        p.write_text("".join(rows), encoding="utf-8")
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def log(self) -> ClaudeLog:
        return ClaudeLog(self.home, self.wt)

    def test_project_dir_name_like_claude_code(self):
        self.assertEqual(
            project_dir_name("/Users/alice/research-worktrees/My_Project/study-v1"),
            "-Users-alice-research-worktrees-My-Project-study-v1",
        )

    def test_limited_turn_with_reset_time(self):
        resets = int(time.time()) + 3600
        self.write("a", [user(self.task + "\n決めて"), assistant("読みます"), tool_result(), limit(resets)])
        end = self.log().last_turn("m-dec")
        self.assertTrue(end.limited)
        self.assertFalse(end.running)
        self.assertEqual(end.resets_at, float(resets))

    def test_reset_time_in_milliseconds_and_unknown(self):
        resets = int(time.time()) + 3600
        self.write("a", [user(self.task), limit(resets * 1000)])
        self.assertEqual(self.log().last_turn("m-dec").resets_at, float(resets))
        self.write("a", [user(self.task), limit(None, full=False)])
        end = self.log().last_turn("m-dec")
        self.assertTrue(end.limited)
        self.assertIsNone(end.resets_at)

    def test_continued_after_the_limit_is_not_limited(self):
        self.write("a", [
            user(self.task), limit(time.time()),
            user("Continue where you left off. Retry with the same models you were using, including for subagents."),
            assistant("続けます"), assistant("```json\n{}\n```"),
        ])
        end = self.log().last_turn("m-dec")
        self.assertFalse(end.limited)
        self.assertIsNone(end.error)

    def test_research_auto_continue_keeps_the_same_turn(self):
        cont = header("s1", 3, "manager", "continue", "m-cont")
        self.write("a", [user(self.task), limit(time.time()), user(cont + "\n続けて"), limit(time.time() + 60)])
        self.assertTrue(self.log().last_turn("m-dec").limited)

    def test_next_turn_and_earlier_turns_are_ignored(self):
        old = header("s1", 2, "manager", "decide", "m-old")
        nxt = header("s1", 4, "manager", "decide", "m-next")
        self.write("a", [user(old), limit(time.time()), user(self.task), assistant("決めました"), user(nxt), limit(time.time())])
        self.assertFalse(self.log().last_turn("m-dec").limited)
        self.assertTrue(self.log().last_turn("m-old").limited)

    def test_other_api_errors_and_missing_marker(self):
        error = json.dumps({"type": "assistant", "isApiErrorMessage": True, "message": {"content": [{"type": "text", "text": "API Error: 500"}]}})
        self.write("a", [user(self.task), error + "\n"])
        end = self.log().last_turn("m-dec")
        self.assertFalse(end.limited)
        self.assertEqual(end.error, "API Error: 500")
        self.assertIsNone(self.log().last_turn("m-nothing"))

    def test_finds_the_record_with_the_marker_in_this_worktree(self):
        now = time.time()
        self.write("with-marker", [user(self.task), limit(now)], mtime=now - 100)
        self.write("newer-other-chat", [user("別の会話"), assistant("はい")], mtime=now - 10)
        other = self.tmp / "other"
        other.mkdir()
        self.write("elsewhere", [user(self.task), assistant("別の Worktree")], mtime=now, worktree=other)
        log = self.log()
        self.assertEqual(log.find("m-dec").name, "with-marker.jsonl")
        self.assertTrue(log.last_turn("m-dec").limited)

    def test_no_records(self):
        self.assertIsNone(self.log().last_turn("m-dec"))


if __name__ == "__main__":
    unittest.main()
