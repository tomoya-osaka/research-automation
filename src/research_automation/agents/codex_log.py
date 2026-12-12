"""Codex のセッションの記録（~/.codex/sessions/**/rollout-*.jsonl）から、ターンの終わり方を読む。

Orca は、Codex のターンが利用上限で止まったことを `orca agent wait` で区別せず、outcome failure と返す
（2026-12-06 に Orca 1.4.290 と Codex 0.167 で確認）。そこで Codex 自身の記録を見て、利用上限かどうかと、
上限が戻る時刻を調べる。

記録の形（1 行が 1 件の JSON）:
  session_meta                 payload.cwd に作業場所（研究用 Worktree）
  response_item（role user）   送った指示の本文（research-auto の見出しを含む）
  event_msg task_started       ターンの始まり
  event_msg task_complete      ターンの終わり。利用上限なら payload.error.codex_error_info が usage_limit_exceeded
  event_msg token_count        payload.rate_limits（limit_id "codex" の primary / secondary に used_percent と resets_at）
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

USAGE_LIMIT = "usage_limit_exceeded"


@dataclass
class TurnEnd:
    """指示を送った後の、最後のターンの様子。"""

    running: bool  # 最後のターンがまだ終わっていない
    limited: bool = False  # 最後のターンが利用上限で終わった
    resets_at: float | None = None  # 上限が戻る見込みの時刻（UNIX 時刻）
    error: str | None = None  # 利用上限以外のエラーで終わったときの内容


def default_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser()


class CodexLog:
    # Codex は利用上限でターンを終える（Orca は outcome failure を返す）ので、実行中には調べない
    limited_while_running = False

    def __init__(self, codex_home: Path, worktree: Path):
        self.sessions = codex_home / "sessions"
        self.worktree = _resolve(worktree)

    def find(self) -> Path | None:
        """研究用 Worktree で動いている Codex の記録のうち、いちばん新しく書かれたもの。"""
        if not self.sessions.is_dir():
            return None
        files = []
        for root, _dirs, names in os.walk(self.sessions):
            for n in names:
                if n.startswith("rollout-") and n.endswith(".jsonl"):
                    p = Path(root) / n
                    try:
                        files.append((p.stat().st_mtime, p))
                    except OSError:
                        continue
        for _mtime, p in sorted(files, reverse=True):
            if self._cwd(p) == self.worktree:
                return p
        return None

    @staticmethod
    def _cwd(path: Path) -> Path | None:
        try:
            with open(path, encoding="utf-8") as f:
                first = json.loads(f.readline() or "{}")
        except (OSError, json.JSONDecodeError):
            return None
        if first.get("type") != "session_meta":
            return None
        cwd = (first.get("payload") or {}).get("cwd")
        return _resolve(Path(cwd)) if cwd else None

    def last_turn(self, marker: str) -> TurnEnd | None:
        """marker を含む指示の後の、最後のターンの様子。指示が記録に見つからなければ None。"""
        path = self.find()
        if path is None or not marker:
            return None
        found = False
        running = False
        last_complete: dict[str, Any] | None = None
        last_limits: dict[str, Any] | None = None
        try:
            f = open(path, encoding="utf-8")
        except OSError:
            return None
        with f:
            for line in f:
                # 大きな記録でも速く読めるよう、関係のある行だけを JSON として読む
                if not found:
                    if marker not in line:
                        continue
                    row = _loads(line)
                    if row and row.get("type") == "response_item" and (row.get("payload") or {}).get("role") == "user":
                        found = True
                        running = True
                    continue
                if '"task_started"' in line or '"task_complete"' in line or '"token_count"' in line:
                    row = _loads(line)
                    if not row or row.get("type") != "event_msg":
                        continue
                    payload = row.get("payload") or {}
                    kind = payload.get("type")
                    if kind == "task_started":
                        running = True
                    elif kind == "task_complete":
                        running = False
                        last_complete = payload
                    elif kind == "token_count":
                        limits = payload.get("rate_limits") or {}
                        if limits.get("limit_id") in (None, "codex"):
                            last_limits = limits
        if not found:
            return None
        if running or last_complete is None:
            return TurnEnd(running=True)
        err = last_complete.get("error") or {}
        if err.get("codex_error_info") == USAGE_LIMIT:
            return TurnEnd(running=False, limited=True, resets_at=_resets_at(last_limits))
        message = err.get("message") if err else None
        return TurnEnd(running=False, error=str(message) if message else None)


def _loads(line: str) -> dict[str, Any] | None:
    try:
        row = json.loads(line)
    except json.JSONDecodeError:
        return None
    return row if isinstance(row, dict) else None


def _resolve(p: Path) -> Path:
    try:
        return p.expanduser().resolve()
    except OSError:
        return p


def _resets_at(limits: dict[str, Any] | None) -> float | None:
    """使い切った枠（used_percent が 100 以上）が戻る時刻。複数あれば遅いほう。"""
    if not limits:
        return None
    windows = [w for w in (limits.get("primary"), limits.get("secondary")) if isinstance(w, dict) and w.get("resets_at")]
    full = [float(w["resets_at"]) for w in windows if float(w.get("used_percent") or 0) >= 100]
    if full:
        return max(full)
    return None
