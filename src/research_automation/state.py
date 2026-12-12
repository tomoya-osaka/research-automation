"""セッションの実行時の状態（研究ブランチにはコミットしない）。

<home>/sessions/<名前>/
  state.json       状態（原子的に書き換える）
  lock             二重起動防止のロック（flock）。中身はループのプロセスの PID
  stop.request     Stop の指示（置かれていたらループが止まる）。mode が now（すぐ止める）、
                   after_task（今のタスクが終わってから止める）、summary（今のタスクの後、成果のまとめを書かせてから止める）、
                   conclude（今のタスクの後、Manager に確定版を書かせてから止める）
  conclude.request 確定の予約（research-auto conclude）。ループが今のサイクルの後に確定版を書かせ、研究を続ける
  controller.log   ログ
  controller.out   バックグラウンドのプロセスの標準出力
  directions.jsonl 利用者からの方針の指示（research-auto direct）。ループが次の Manager への依頼に含める
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .util import UserError, now_iso, read_json, write_json_atomic

# 状態
STARTING = "starting"
RUNNING = "running"
STOPPING = "stopping"
STOPPED = "stopped"  # 正常停止（Stop の指示。Worker の停止を確認し、成果を確定した）
FAILED = "failed"  # 異常停止（Worker の停止を確認し、成果を確定した）
STOP_UNCONFIRMED = "stop_unconfirmed"  # Worker の停止を確認できない。成果は未確定、Resume 不可

# Stop の指示の種類
STOP_NOW = "now"
STOP_AFTER_TASK = "after_task"
STOP_SUMMARY = "summary"
STOP_CONCLUDE = "conclude"
STOP_MODES = (STOP_NOW, STOP_AFTER_TASK, STOP_SUMMARY, STOP_CONCLUDE)
STOP_MODE_JA = {
    STOP_NOW: "すぐに止める",
    STOP_AFTER_TASK: "今のタスクが終わってから止める",
    STOP_SUMMARY: "今のタスクが終わったら、成果のまとめを書かせてから止める",
    STOP_CONCLUDE: "今のタスクが終わったら、確定版を書かせてから止める",
}

ACTIVE = {STARTING, RUNNING, STOPPING}
FINISHED = {STOPPED, FAILED, STOP_UNCONFIRMED}

STATUS_JA = {
    STARTING: "開始中",
    RUNNING: "研究中",
    STOPPING: "停止処理中",
    STOPPED: "正常停止",
    FAILED: "異常停止",
    STOP_UNCONFIRMED: "停止を確認できていない（成果は未確定）",
}

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_name(name: str) -> str:
    if not NAME_RE.match(name) or name.endswith(".lock") or ".." in name:
        raise UserError("セッション名は英数字・ドット・ハイフン・下線で、64 文字以内にしてください")
    return name


@dataclass
class SessionState:
    name: str
    repo_path: str
    branch: str
    worktree_path: str
    base_ref: str
    base_commit: str
    start_commit: str
    created_at: str
    status: str = STARTING
    cycle: int = 0
    updated_at: str = ""
    # このラン（直前の Start / Resume）の起点。停止時のまとめの範囲になる
    run_started_at: str = ""
    run_start_commit: str = ""
    run_start_cycle: int = 0
    pid: int | None = None
    # 実行中のターン: {"role", "turn_id", "cycle", "title", "started_at"}
    current_task: dict[str, Any] | None = None
    # 人の操作待ちなど、利用者に見てほしいこと
    attention: str | None = None
    consecutive_failures: int = 0
    last_error: str | None = None
    stop_kind: str | None = None  # "user" | "abnormal"
    stop_reason: str | None = None
    last_report: str | None = None  # 直前の Worker の報告（Manager に渡す）
    last_diff: str | None = None  # 直前のサイクルの変更の概要
    last_report_path: str | None = None  # 停止時のまとめ
    summary_path: str | None = None  # Worker が書いた成果のまとめ（stop --summary）
    # 確定版を書いている途中: {"requested_at", "started_at", "cycle", "via"}。via は
    # "reserved"（conclude の予約）、"stop"（stop --conclude）、"stopped"（止まっているセッションの conclude）
    concluding: dict[str, Any] | None = None
    # 前回の確定: {"at", "cycle", "ok", "path", "commit", "detail", "requested_at"}
    last_conclude: dict[str, Any] | None = None
    # Worktree で起動したエージェントのチャット {"worker": "orca_session_id:..."}
    agent_sessions: dict[str, str] = field(default_factory=dict)
    # Manager に伝え終えた方針の指示の番号
    directions_seen: int = 0
    settings: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SessionState":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


class SessionStore:
    def __init__(self, home: Path, name: str):
        self.name = validate_name(name)
        self.home = home
        self.dir = home / "sessions" / name
        self.state_path = self.dir / "state.json"
        self.lock_path = self.dir / "lock"
        self.stop_path = self.dir / "stop.request"
        self.log_path = self.dir / "controller.log"
        self.out_path = self.dir / "controller.out"
        self.unconfirmed_note_path = self.dir / "stop_unconfirmed.md"
        self.directions_path = self.dir / "directions.jsonl"
        self.conclude_path = self.dir / "conclude.request"

    def exists(self) -> bool:
        return self.state_path.exists()

    def load(self) -> SessionState:
        if not self.state_path.exists():
            raise UserError(f"セッション「{self.name}」の記録がありません（{self.state_path}）")
        return SessionState.from_dict(read_json(self.state_path))

    def save(self, state: SessionState) -> None:
        state.updated_at = now_iso()
        write_json_atomic(self.state_path, asdict(state))

    def request_stop(self, requested_by: str = "cli", mode: str = STOP_NOW) -> str:
        """Stop の指示を置き、有効になった種類を返す。すぐに止める指示は、後から緩めない。"""
        if mode not in STOP_MODES:
            raise ValueError(mode)
        if self.stop_mode() == STOP_NOW:
            mode = STOP_NOW
        write_json_atomic(self.stop_path, {"requested_at": now_iso(), "by": requested_by, "mode": mode})
        return mode

    def stop_requested(self) -> bool:
        return self.stop_path.exists()

    def stop_mode(self) -> str | None:
        """Stop の指示の種類。指示がなければ None。読めない指示や古い形の指示は、すぐに止めるものとして扱う。"""
        try:
            data = read_json(self.stop_path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return STOP_NOW if self.stop_path.exists() else None
        mode = data.get("mode") if isinstance(data, dict) else None
        return mode if mode in STOP_MODES else STOP_NOW

    def clear_stop(self) -> None:
        self.stop_path.unlink(missing_ok=True)

    def request_conclude(self, requested_by: str = "cli") -> str:
        """確定の予約を置き、予約の印（日時）を返す。"""
        token = now_iso()
        write_json_atomic(self.conclude_path, {"requested_at": token, "by": requested_by})
        return token

    def conclude_requested(self) -> bool:
        return self.conclude_path.exists()

    def conclude_token(self) -> str | None:
        """確定の予約の印。予約がなければ None。読めない予約は空の印にする。"""
        try:
            data = read_json(self.conclude_path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return "" if self.conclude_path.exists() else None
        return str(data.get("requested_at") or "") if isinstance(data, dict) else ""

    def clear_conclude(self, token: str | None = None) -> None:
        """確定の予約を外す。token を渡したときは、同じ予約のときだけ外す（確定の途中で出た新しい予約は残す）。"""
        if token is not None and self.conclude_token() not in (token, None):
            return
        self.conclude_path.unlink(missing_ok=True)

    def directions(self) -> list[dict[str, Any]]:
        if not self.directions_path.exists():
            return []
        items = []
        for line in self.directions_path.read_text(encoding="utf-8").splitlines():
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # 書きかけの行
        return items

    def add_direction(self, text: str) -> int:
        number = max((int(d.get("id", 0)) for d in self.directions()), default=0) + 1
        self.dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"id": number, "at": now_iso(), "text": text}, ensure_ascii=False)
        with open(self.directions_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        return number


def list_sessions(home: Path) -> list[str]:
    root = home / "sessions"
    if not root.exists():
        return []
    return sorted(p.name for p in root.iterdir() if (p / "state.json").exists())


def dump(state: SessionState) -> str:
    return json.dumps(asdict(state), ensure_ascii=False, indent=2)
