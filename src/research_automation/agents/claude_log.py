"""Claude Code の記録から、ターンが利用上限で止まったかと、上限が戻る時刻を読む。

Claude Code（2.1.322 で確認）は、会話の記録を `~/.claude/projects/<作業フォルダ>/<セッション ID>.jsonl` に書く。
作業フォルダの名前は、パスの英数字以外を "-" にしたもの。Orca が Worktree で起動した Claude のチャットも、
ここに記録が残る（entrypoint は "orca"）。

利用上限に当たると、Claude Code は API のエラーとして、次のような assistant の行を書く。
  {"type": "assistant", "isApiErrorMessage": true, "error": "rate_limit",
   "apiError": "usage_limit_reached", "apiErrorParams": {"rate_limit_info": {"resetsAt": <UNIX 秒>, ...}},
   "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "You've hit your limit · resets 3pm"}]}}
apiError と apiErrorParams が残らない版もありうるので、error が "rate_limit" の行と、
本文が利用上限の文言の API エラーの行も、利用上限として扱う。戻る時刻が分からなければ None。

Claude Code は、上限が戻るまでターンを終えずに待つことがある。そのときも、記録の最後が利用上限のエラーなら、
利用上限で止まっているものとして扱う（limited_while_running）。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from ..prompts import parse_header
from .codex_log import TurnEnd

LIMIT_TEXT = re.compile(r"limit reached|hit your limit|usage limit|rate limit", re.IGNORECASE)


def default_claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()


def project_dir_name(path: str | Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def _resets_at(row: dict[str, Any]) -> float | None:
    info = ((row.get("apiErrorParams") or {}).get("rate_limit_info")) or {}
    value = info.get("resetsAt")
    if isinstance(value, (int, float)) and value > 0:
        return float(value) / 1000 if value > 1e12 else float(value)
    return None


def is_limit(row: dict[str, Any]) -> bool:
    if row.get("error") == "rate_limit" or row.get("apiError") == "usage_limit_reached":
        return True
    return bool(row.get("isApiErrorMessage")) and bool(LIMIT_TEXT.search(_text(row.get("message") or {})))


class ClaudeLog:
    limited_while_running = True

    def __init__(self, claude_home: Path, worktree: Path):
        self.home = Path(claude_home)
        self.worktree = Path(worktree)

    def _dirs(self) -> list[Path]:
        names = {project_dir_name(self.worktree), project_dir_name(self.worktree.resolve())}
        return [self.home / "projects" / n for n in sorted(names)]

    def find(self, marker: str | None = None) -> Path | None:
        """この Worktree の記録のうち、新しいもの（marker があれば、それを含むもののうち新しいもの）。"""
        files: list[tuple[float, Path]] = []
        for d in self._dirs():
            if d.is_dir():
                files += [(p.stat().st_mtime, p) for p in d.glob("*.jsonl")]
        for _, path in sorted(files, reverse=True):
            if marker is None:
                return path
            try:
                if marker in path.read_text(encoding="utf-8", errors="replace"):
                    return path
            except OSError:
                continue
        return None

    def last_turn(self, marker: str) -> TurnEnd | None:
        """marker の指示から後の記録で、ターンが利用上限で止まっているか。marker が見つからなければ None。"""
        path = self.find(marker)
        if path is None:
            return None
        found = False
        limited = False
        resets: float | None = None
        error: str | None = None
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            kind = row.get("type")
            if kind == "user":
                h = parse_header(_text(row.get("message") or {}))
                if h.get("turn") == marker and not found:
                    found = True
                    limited, resets, error = False, None, None
                elif found and h.get("kind") and h.get("kind") != "continue" and h.get("turn") != marker:
                    # research-auto の次の指示（停止指示を除く）からは、別のターン
                    if h.get("kind") != "stop":
                        break
                continue
            if not found or kind != "assistant":
                continue
            if is_limit(row):
                limited, resets, error = True, _resets_at(row), None
            elif row.get("isApiErrorMessage"):
                limited, resets, error = False, None, _text(row.get("message") or {}) or "API のエラー"
            else:
                # 普通の返答が続いた（上限から戻った）
                limited, resets, error = False, None, None
        if not found:
            return None
        return TurnEnd(running=False, limited=limited, resets_at=resets if limited else None, error=error)
