"""小さな共通処理。"""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any


class UserError(Exception):
    """利用者に理由を伝えて終える失敗（トレースバックを出さない）。"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def clip(text: str | None, limit: int) -> str:
    """長い文字列を limit 文字で切る。"""
    if not text:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"…（以下 {len(text) - limit} 文字を省略）"


def clip_tail(text: str | None, limit: int) -> str:
    """長い報告を、終わりを残して limit 文字で切る（最後のまとめが報告の本体なので）。"""
    if not text:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    return f"（前半の {len(text) - limit} 文字を省略）…" + text[-limit:]


# テスト用: このファイルに書いた数値（GB）を空き容量として使う
FAKE_FREE_GB_ENV = "RESEARCH_AUTOMATION_FAKE_FREE_GB_FILE"


def free_gb(path: str | Path) -> float | None:
    """path のあるディスクの空き容量（GB、10^9 バイト）。取れなければ None。"""
    fake = os.environ.get(FAKE_FREE_GB_ENV)
    if fake:
        try:
            return float(Path(fake).read_text().strip())
        except (OSError, ValueError):
            return None
    try:
        return shutil.disk_usage(Path(path).expanduser()).free / 1e9
    except OSError:
        return None


def disk_text(free: float | None, min_gb: float, warn_gb: float) -> str:
    """Manager と Worker に渡す、空き容量の説明。"""
    if free is None:
        return "空き容量を取得できませんでした。`df -h` で確かめてください。"
    lines = [f"いまの空き容量は {free:.1f}GB です。"]
    if warn_gb:
        lines.append(f"{warn_gb:g}GB を下回ったら、片付けを優先してください。")
    if min_gb:
        lines.append(f"{min_gb:g}GB を下回ると、制御プログラムが作業を止めて研究を止めます。")
    text = "".join(lines)
    if warn_gb and free < warn_gb:
        text = "【注意】空き容量が少なくなっています。使い終わったファイルを消して、容量を空けてください。" + text
    return text


def fmt_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds >= 3600:
        h, rem = divmod(seconds, 3600)
        return f"{h} 時間" + (f" {rem // 60} 分" if rem >= 60 else "")
    if seconds >= 60:
        return f"{seconds // 60} 分"
    return f"{max(seconds, 1)} 秒"


def elapsed_since(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        start = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    return fmt_duration((datetime.now().astimezone() - start).total_seconds())


def write_json_atomic(path: Path, data: Any) -> None:
    """一時ファイルに書いてから置き換える。途中で落ちても壊れたファイルを残さない。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path: Path) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def package_parent() -> Path:
    """research_automation パッケージを含むディレクトリ（src）。"""
    return Path(__file__).resolve().parents[1]


def child_env() -> dict[str, str]:
    """子プロセスがこのパッケージを import できる環境変数。"""
    env = os.environ.copy()
    parent = str(package_parent())
    current = env.get("PYTHONPATH")
    env["PYTHONPATH"] = parent if not current else parent + os.pathsep + current
    return env
