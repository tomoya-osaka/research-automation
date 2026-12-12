"""研究ブランチにコミットする研究の記録（research-log/<セッション名>/）。

  objective.md     研究目的
  session.json     セッションの基本情報（Resume でブランチだけから状態を戻すため）
  journal.jsonl    サイクルとイベントの記録（追記のみ）
  reports/         停止時のまとめ
  STATUS.md        研究の状況（設定 status_file の既定。Manager が毎サイクル書き換える）
  CONCLUSIONS.md   この研究の確定版（設定 conclusions_file の既定。利用者が確定を頼んだときに Manager が書く）

研究ごとにフォルダを分けるのは、研究ブランチを main にマージした後も、記録が混ざらないようにするため
（次に main から始めた研究が、前の研究の journal を自分の経過として読まないように。2 つの研究を順に
マージしても、記録がぶつからないように）。

前の版は research-log/ の直下に記録を置いていた。resume のときに migrate_legacy で新しい場所に移す。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .config import LOG_DIR, LOG_ITEMS
from .gitops import commit_paths, move_path
from .util import now_iso, read_json, write_json_atomic

LEGACY_ITEMS = LOG_ITEMS


def log_rel(name: str) -> str:
    """研究の記録のフォルダ（Worktree からの相対パス）。"""
    return f"{LOG_DIR}/{name}"


def _legacy_is(worktree: Path, name: str) -> bool:
    """research-log/ の直下に、このセッションの前の版の記録があるか。"""
    legacy = worktree / LOG_DIR / "session.json"
    if not legacy.is_file():
        return False
    try:
        return read_json(legacy).get("name") == name
    except (OSError, ValueError, AttributeError):
        return False


def migrate_legacy(worktree: Path, name: str) -> bool:
    """前の版の記録（research-log/ の直下）を research-log/<name>/ に移してコミットする。移したら True。

    直下の session.json がこのセッションのものでなければ（main にマージされた別の研究のものなど）、何もしない。
    """
    root = worktree / LOG_DIR
    if (root / name / "session.json").exists() or not _legacy_is(worktree, name):
        return False
    moved: list[str] = []
    for item in LEGACY_ITEMS:
        if (root / item).exists():
            move_path(worktree, f"{LOG_DIR}/{item}", f"{log_rel(name)}/{item}")
            moved += [f"{LOG_DIR}/{item}", f"{log_rel(name)}/{item}"]
    commit_paths(worktree, f"[research-auto] {name}: 研究の記録を {log_rel(name)}/ に移す", moved)
    return True


class ResearchLog:
    def __init__(self, worktree: Path, name: str):
        self.name = name
        self.rel = log_rel(name)
        if not (worktree / self.rel / "session.json").exists() and _legacy_is(worktree, name):
            # 前の版の場所（resume で移すまで、status と digest はここを読む）
            self.rel = LOG_DIR
        self.dir = worktree / self.rel
        self.objective_path = self.dir / "objective.md"
        self.session_path = self.dir / "session.json"
        self.journal_path = self.dir / "journal.jsonl"
        self.reports_dir = self.dir / "reports"

    def init(self, objective: str, session_meta: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.objective_path.write_text(objective.rstrip() + "\n", encoding="utf-8")
        write_json_atomic(self.session_path, session_meta)
        self.journal_path.touch()

    def exists(self) -> bool:
        return self.session_path.exists()

    def objective(self) -> str:
        return self.objective_path.read_text(encoding="utf-8") if self.objective_path.exists() else ""

    def session_meta(self) -> dict[str, Any]:
        return read_json(self.session_path)

    def append(self, entry: dict[str, Any]) -> None:
        entry = {"time": now_iso(), **entry}
        with open(self.journal_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def entries(self) -> list[dict[str, Any]]:
        if not self.journal_path.exists():
            return []
        out = []
        for line in self.journal_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                # 途中で落ちて最後の行が欠けていても、残りは読めるようにする
                continue
        return out

    def cycles(self) -> list[dict[str, Any]]:
        return [e for e in self.entries() if e.get("type") == "cycle"]

    def last_cycle_number(self) -> int:
        numbers = [int(e.get("cycle", 0)) for e in self.cycles()]
        return max(numbers, default=0)

    def write_report(self, filename: str, text: str) -> Path:
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        path = self.reports_dir / filename
        path.write_text(text, encoding="utf-8")
        return path
