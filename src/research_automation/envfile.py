"""利用者ごとの値（.env）の読み込み。

研究対象のリポジトリ、モデル、パス、指示の一部の文面など、利用者ごとに違う値は .env に書く。
.env は公開しない（.gitignore に入れる）。書ける変数と説明は .env.example にある。

探す順（最初に見つかった 1 つだけを読む）:
  1. 環境変数 RESEARCH_AUTOMATION_ENV_FILE で指定したファイル（空にすると、どれも読まない）
  2. このリポジトリの一番上の .env（editable でインストールした場合）
  3. <home>/.env（home は RESEARCH_AUTOMATION_HOME、既定 ~/.research-automation）

すでに環境変数にある値は上書きしない。優先順は「環境変数 → .env → コードの既定値」。
読んだ値は os.environ に入るので、準備のコマンド（setup_command）にもそのまま渡る。

書き方は KEY=VALUE。# で始まる行は注釈。値を "..." か '...' で囲むと、空白や # をそのまま書ける。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .config import home_dir
from .util import UserError

ENV_FILE_VAR = "RESEARCH_AUTOMATION_ENV_FILE"
_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def candidates() -> list[Path]:
    given = os.environ.get(ENV_FILE_VAR)
    if given is not None:
        return [Path(given).expanduser()] if given.strip() else []
    return [Path(__file__).resolve().parents[2] / ".env", home_dir() / ".env"]


def parse(text: str, source: str = ".env") -> dict[str, str]:
    values: dict[str, str] = {}
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[len("export ") :].lstrip()
        key, sep, value = s.partition("=")
        key = key.strip()
        if not sep or not _KEY_RE.fullmatch(key):
            raise UserError(f"{source} の {n} 行目を読めません（KEY=VALUE の形にしてください）: {line}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        values[key] = value
    return values


def load_env() -> Path | None:
    """.env を読んで os.environ に入れる（すでにある値は変えない）。読んだファイルを返す。"""
    given = os.environ.get(ENV_FILE_VAR, "").strip()
    for path in candidates():
        if not path.is_file():
            continue
        for key, value in parse(path.read_text(encoding="utf-8"), str(path)).items():
            os.environ.setdefault(key, value)
        return path
    if given:
        raise UserError(f"{ENV_FILE_VAR} で指定したファイルがありません: {given}")
    return None


def get(name: str, default: str = "") -> str:
    """環境変数（.env を読んだ後）の値。空なら default。"""
    return os.environ.get(name) or default
