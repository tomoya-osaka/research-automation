"""テスト用の Manager と Worker。

MockManager はその場で JSON を返す。
MockWorker は別のプロセス（mock_worker_proc）として動き、Controller が落ちても動き続ける。
ターンごとのファイルは <セッションのディレクトリ>/mock_turns/<ターン ID>/ に置く。

設定（[manager] / [worker] に書く。サイクル番号のリストで、そのサイクルだけ動きを変える）:
  manager: delay_s, fail_cycles, broken_json_once_cycles, broken_json_always_cycles, suggest_stop,
           write_status（研究の状況のファイルに 1 行足す）, other_file_cycles（状況のファイル以外も書く）,
           frozen_edit_cycles（確定版のファイルを書き換える）, record_prompts（指示を <セッション>/manager_prompts/ に残す）,
           tasks（[{title, instructions, success_criteria, request_to_user}, ...]。サイクル 1 から順に使い、尽きたら最後のものを繰り返す。
           本物の Worker との接続確認で、Manager だけ Mock にするときに使う）
  worker:  duration_s, ignore_interrupt, write_files, fail_cycles, needs_human_cycles, needs_human_s,
           status_edit_cycles, frozen_edit_cycles（研究の状況のファイル、確定版のファイルを書き換える）,
           big_file_cycles, big_file_mb, switch_branch_cycles, push_attempt_cycles, merge_to_main_cycles
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from ..prompts import parse_header
from ..util import child_env, pid_alive, read_json, write_json_atomic
from .base import Agent, AgentContext, AgentError, TurnState, TurnStatus


def _cycles(config: dict[str, Any], key: str) -> set[int]:
    return {int(x) for x in config.get(key, [])}


class MockManager(Agent):
    def __init__(self, role: str, config: dict[str, Any], ctx: AgentContext):
        super().__init__(role, config, ctx)
        self._turns: dict[str, dict[str, Any]] = {}

    def start_turn(self, prompt: str) -> str:
        h = parse_header(prompt)
        cycle = int(h.get("cycle", 0))
        kind = h.get("kind", "")
        turn_id = uuid.uuid4().hex[:12]
        if self.config.get("record_prompts"):
            d = self.ctx.session_dir / "manager_prompts"
            d.mkdir(exist_ok=True)
            (d / f"{cycle:03d}-{kind}-{turn_id}.md").write_text(prompt, encoding="utf-8")
        status = TurnStatus.DONE
        if cycle in _cycles(self.config, "fail_cycles") and kind != "stop":
            status, reply = TurnStatus.FAILED, "（モック）Manager が失敗しました"
        elif kind == "stop":
            reply = "（モック）止めました"
        elif (kind == "decide" and cycle in _cycles(self.config, "broken_json_once_cycles") | _cycles(self.config, "broken_json_always_cycles")) or (
            kind == "retry" and cycle in _cycles(self.config, "broken_json_always_cycles")
        ):
            reply = "（モック）次は良い実験をしましょう。JSON は書き忘れました。"
        else:
            # 「利用者からの方針の指示」の【新規】の行（「- 【新規】日時: 本文」）
            new = [line.split(": ", 1)[-1] for line in prompt.splitlines() if line.startswith("- 【新規】")]
            self._edit_files(cycle, prompt)
            reply = self._decision(cycle, new)
        self._turns[turn_id] = {"status": status, "reply": reply, "start": time.monotonic(), "interrupted": False}
        return turn_id

    def _edit_files(self, cycle: int, prompt: str) -> None:
        """本物の Manager の代わりに、研究の状況のファイルを書き換える（設定したときだけ）。"""
        wt = self.ctx.worktree
        m = re.search(r"## 研究の状況のファイル（`([^`]+)`）", prompt)
        if m and self.config.get("write_status"):
            path = wt / m.group(1)
            text = path.read_text(encoding="utf-8") if path.exists() else "# 研究の状況（モック）\n\n## 更新の記録\n\n"
            path.write_text(text + f"- サイクル {cycle}: Manager（モック）が更新\n", encoding="utf-8")
        if cycle in _cycles(self.config, "other_file_cycles"):
            (wt / f"manager_note_{cycle}.md").write_text("Manager（モック）が書いたメモ\n", encoding="utf-8")
        for name in re.findall(r"確定版のファイル（`([^`]+)`", prompt) if cycle in _cycles(self.config, "frozen_edit_cycles") else []:
            (wt / name).write_text("Manager（モック）が確定版を書き換えました\n", encoding="utf-8")

    def _decision(self, cycle: int, directions: list[str]) -> str:
        task = {
            "title": f"モックのタスク {cycle}",
            "instructions": f"モックの実験 {cycle} を行い、結果を mock_results/ に書いてください。",
            "success_criteria": "結果のファイルができていること",
        }
        tasks = self.config.get("tasks") or []
        if tasks:
            given = tasks[min(cycle, len(tasks)) - 1]
            task = {k: str(given.get(k, task[k])).replace("{cycle}", str(cycle)) for k in task}
        data: dict[str, Any] = {
            "evaluation": "" if cycle <= 1 else f"（モック）サイクル {cycle - 1} の作業を確認しました。",
            "next_task": task,
        }
        if tasks and tasks[min(cycle, len(tasks)) - 1].get("request_to_user"):
            data["request_to_user"] = str(tasks[min(cycle, len(tasks)) - 1]["request_to_user"]).replace("{cycle}", str(cycle))
        if directions:
            data["next_task"]["instructions"] += " 利用者の方針を反映します: " + " / ".join(directions)
        text = "（モック）評価と次のタスクです。"
        if self.config.get("suggest_stop"):
            data["action"] = "stop"
            text = "（モック）目的は達成できたので、研究を終えてよいと考えます。"
        return f"{text}\n\n```json\n{json.dumps(data, ensure_ascii=False, indent=2)}\n```\n"

    def _get(self, turn_id: str) -> dict[str, Any]:
        if turn_id not in self._turns:
            # Controller が落ちて再開した場合: Manager のターンは同じプロセスにしかないので、終わったものとして扱う
            self._turns[turn_id] = {"status": TurnStatus.DONE, "reply": "", "start": 0.0, "interrupted": True}
        return self._turns[turn_id]

    def wait_turn(self, turn_id: str, timeout_s: float) -> TurnState:
        t = self._get(turn_id)
        delay = float(self.config.get("delay_s", 0))
        remaining = t["start"] + delay - time.monotonic()
        if remaining > 0 and not t["interrupted"]:
            time.sleep(min(timeout_s, remaining))
            if t["start"] + delay - time.monotonic() > 0:
                return TurnState(TurnStatus.RUNNING)
        return TurnState(t["status"])

    def read_reply(self, turn_id: str) -> str:
        return self._get(turn_id)["reply"]

    def interrupt(self, turn_id: str, message: str) -> None:
        self._get(turn_id)["interrupted"] = True


class MockWorker(Agent):
    def __init__(self, role: str, config: dict[str, Any], ctx: AgentContext):
        super().__init__(role, config, ctx)
        self.turns_dir = ctx.session_dir / "mock_turns"
        self._procs: dict[str, subprocess.Popen] = {}

    def _dir(self, turn_id: str) -> Path:
        return self.turns_dir / turn_id

    def start_turn(self, prompt: str) -> str:
        turn_id = uuid.uuid4().hex[:12]
        d = self._dir(turn_id)
        d.mkdir(parents=True)
        (d / "prompt.md").write_text(prompt, encoding="utf-8")
        params = dict(self.config)
        params.update(worktree=str(self.ctx.worktree), repo=str(self.ctx.repo), branch=self.ctx.branch)
        write_json_atomic(d / "params.json", params)
        write_json_atomic(d / "status.json", {"status": "running"})
        with open(d / "proc.log", "ab") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", "research_automation.agents.mock_worker_proc", str(d)],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # Controller が落ちても動き続ける
                env=child_env(),
            )
        (d / "pid").write_text(str(proc.pid))
        self._procs[turn_id] = proc
        return turn_id

    def _alive(self, turn_id: str) -> bool:
        proc = self._procs.get(turn_id)
        if proc is not None:
            return proc.poll() is None
        try:
            return pid_alive(int((self._dir(turn_id) / "pid").read_text()))
        except (OSError, ValueError):
            return False

    def _status(self, turn_id: str) -> str:
        path = self._dir(turn_id) / "status.json"
        if not path.exists():
            raise AgentError(f"モックのターン {turn_id} がありません")
        return read_json(path)["status"]

    def wait_turn(self, turn_id: str, timeout_s: float) -> TurnState:
        deadline = time.monotonic() + timeout_s
        while True:
            status = self._status(turn_id)
            if status == "done":
                return TurnState(TurnStatus.DONE)
            if status == "failed":
                return TurnState(TurnStatus.FAILED, "（モック）Worker が失敗しました")
            if not self._alive(turn_id):
                # 終わりの状態を書かずにプロセスが消えた
                if self._status(turn_id) in ("running", "needs_human"):
                    return TurnState(TurnStatus.FAILED, "（モック）Worker のプロセスが途中で終わりました")
                continue
            if time.monotonic() >= deadline:
                return TurnState(TurnStatus.NEEDS_HUMAN if status == "needs_human" else TurnStatus.RUNNING)
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    def read_reply(self, turn_id: str) -> str:
        path = self._dir(turn_id) / "reply.md"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def interrupt(self, turn_id: str, message: str) -> None:
        (self._dir(turn_id) / "interrupt").write_text(message, encoding="utf-8")
