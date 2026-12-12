"""AI との接続のインターフェース。

Controller はここにある操作（指示、待つ、返答を読む、停止、利用上限の後の続き）だけを使い、
相手が Mock か Orca かを区別しない。
ターン ID は文字列で、Controller が状態に保存する。Controller が落ちて別のプロセスで
再開したときも、同じ ID で状態を確かめられるようにすること。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any


class TurnStatus(str, Enum):
    RUNNING = "running"
    DONE = "done"
    NEEDS_HUMAN = "needs_human"  # 権限の確認など、人の操作を待っている
    # AI の利用上限で止まっている（動いてはいない）。上限が戻ると、Orca の自動再開か continue_turn で続く
    LIMITED = "limited"
    FAILED = "failed"
    UNKNOWN = "unknown"  # 状態を判断できない


@dataclass
class TurnState:
    status: TurnStatus
    detail: str = ""
    # LIMITED のとき、上限が戻る見込みの時刻（UNIX 時刻）。分からなければ None
    resets_at: float | None = None


class AgentError(Exception):
    """接続や実行の失敗。"""


@dataclass
class AgentContext:
    session_name: str
    session_dir: Path
    worktree: Path
    repo: Path
    branch: str


class Agent(ABC):
    def __init__(self, role: str, config: dict[str, Any], ctx: AgentContext):
        self.role = role
        self.config = config
        self.ctx = ctx

    @abstractmethod
    def start_turn(self, prompt: str) -> str:
        """指示を送り、ターン ID を返す。"""

    @abstractmethod
    def wait_turn(self, turn_id: str, timeout_s: float) -> TurnState:
        """最長 timeout_s 秒待って、ターンの状態を返す。"""

    @abstractmethod
    def read_reply(self, turn_id: str) -> str:
        """終わったターンの返答を返す。"""

    def read_final(self, turn_id: str) -> str:
        """終わったターンの、最後のメッセージを返す。メッセージに分けられない実装では、返答の全体。"""
        return self.read_reply(turn_id)

    @abstractmethod
    def interrupt(self, turn_id: str, message: str) -> None:
        """実行中のターンに停止の指示を送る。止まったかどうかは wait_turn で確かめる。"""

    def continue_turn(self, turn_id: str, message: str) -> str:
        """利用上限で止まったターンに、続きを指示する。同じタスクの新しいターン ID を返す。"""
        raise AgentError(f"{self.describe()} は続きの指示に対応していません")

    def describe(self) -> str:
        return f"{self.config.get('backend')}:{self.role}"
