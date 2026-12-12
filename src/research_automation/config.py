"""設定の読み込み。

設定ファイル（TOML）の場所は、指定がなければ `<home>/config.toml`。
home は環境変数 RESEARCH_AUTOMATION_HOME、なければ ~/.research-automation。

設定ファイルの文字列には `${RA_MANAGER_MODEL}` のように環境変数を書ける（.env の値も使える。envfile.py）。
どこにもない変数を書くと、読み込みを失敗にする。空にしておきたい変数は .env に `NAME=` と書く。
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path, PurePosixPath
from typing import Any

from .util import UserError


def home_dir() -> Path:
    return Path(os.environ.get("RESEARCH_AUTOMATION_HOME", "~/.research-automation")).expanduser()


def _default_worktree_root() -> str:
    return os.environ.get("RA_WORKTREE_ROOT") or "~/research-worktrees"


@dataclass
class Settings:
    # Worktree を作る場所。<worktree_root>/<リポジトリ名>/<セッション名>。既定は .env の RA_WORKTREE_ROOT
    worktree_root: str = field(default_factory=_default_worktree_root)
    remote: str = "origin"
    base_branch: str = "main"
    # Manager / Worker の完了を何秒ずつ待つか（この間隔で Stop の指示も確認する）
    poll_interval_s: float = 30
    # 停止の指示を送ってから、止まったことを確認できるまで待つ時間
    stop_grace_s: float = 300
    manager_timeout_s: float = 1800
    task_timeout_s: float = 3 * 3600
    # 続けてこの回数失敗したら異常停止する
    max_consecutive_failures: int = 3
    # これを超えるファイルはコミットしない
    max_file_size_mb: float = 50
    # Manager に渡す経過の件数
    history_cycles: int = 10
    # macOS でループの間スリープを防ぐ
    caffeinate: bool = True
    # 研究用 Worktree を作った直後に、その中で実行する準備のコマンド（シェル）。
    # git に入っていないデータの複製や仮想環境の用意に使う。git で管理するファイルは変えてはいけない。
    # 環境変数 RA_SOURCE_REPO（元のチェックアウト）、RA_WORKTREE、RA_SESSION を渡す
    setup_command: str = ""
    setup_timeout_s: float = 3600
    # 研究用 Worktree のディスクの空き容量（GB）。warn を下回ると Manager に片付けを促し、
    # min を下回ると実行中のタスクを止めて研究を止める（異常停止）。0 なら確かめない
    min_free_gb: float = 10
    warn_free_gb: float = 30
    # AI との接続で状態の取得に失敗したときの再試行
    agent_retries: int = 3
    agent_retry_backoff_s: float = 10
    # AI の利用上限で止まったタスクの扱い。上限の待ち時間はタスクの上限時間に数えない。
    # 上限が戻る時刻から grace 秒たっても Orca が自動で続けなければ、research-auto が続きを指示する。
    # max_wait 秒待っても再開しなければ異常停止する（0 なら待ち続ける）。
    # 戻る時刻が記録から分からないときは、retry 秒ごとに続きを指示してみる
    usage_limit_grace_s: float = 900
    usage_limit_max_wait_s: float = 12 * 3600
    usage_limit_retry_s: float = 3600
    # 研究の状況のファイル（Worktree からの相対パス）。研究の引き継ぎの中心になる。
    # Manager が毎サイクル書き換え、research-auto がコミットする。Worker は書き換えない。空なら使わない
    status_file: str = "RESEARCH_STATUS.md"
    # Manager への指示に入れる、研究の状況のファイルの長さの上限（字）。超えた分は Manager がファイルを読む
    status_max_chars: int = 40000
    # 確定版のファイル（Worktree からの相対パス）。Manager も Worker も書き換えてはいけない。
    # 書き換えられていたら、research-auto がコミットの前に元に戻す（Worktree にあるものだけ）
    frozen_files: list[str] = field(default_factory=lambda: ["RESEARCH_SUMMARY.md"])
    # 研究ループの起動方法。"auto" は macOS なら launchd、それ以外は子プロセス。
    # launchd で起動すると、Orca の Bot など起動した側のプロセスが片付けられても止まらない
    launcher: str = "auto"
    manager: dict[str, Any] = field(default_factory=lambda: {"backend": "orca", "bot": "Research Manager"})
    worker: dict[str, Any] = field(default_factory=lambda: {"backend": "orca", "bot": "Research Worker"})

    @property
    def base_ref(self) -> str:
        return f"{self.remote}/{self.base_branch}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Settings":
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise UserError(f"設定に知らない項目があります: {', '.join(unknown)}")
        settings = cls(**data)
        if settings.min_free_gb < 0 or settings.warn_free_gb < 0:
            raise UserError("min_free_gb と warn_free_gb は 0 以上にしてください")
        if settings.min_free_gb and settings.warn_free_gb and settings.warn_free_gb < settings.min_free_gb:
            raise UserError("warn_free_gb は min_free_gb 以上にしてください")
        if settings.usage_limit_grace_s < 0 or settings.usage_limit_max_wait_s < 0:
            raise UserError("usage_limit_grace_s と usage_limit_max_wait_s は 0 以上にしてください")
        if settings.usage_limit_retry_s <= 0:
            raise UserError("usage_limit_retry_s は 0 より大きくしてください")
        if settings.status_file and not _relative_ok(settings.status_file):
            raise UserError("status_file は Worktree からの相対パスにしてください（research-log/ の中は使えません）")
        if not isinstance(settings.frozen_files, list) or not all(isinstance(f, str) and _relative_ok(f) for f in settings.frozen_files):
            raise UserError("frozen_files は Worktree からの相対パスのリストにしてください（research-log/ の中は使えません）")
        if settings.status_file and settings.status_file in settings.frozen_files:
            raise UserError("status_file を frozen_files に入れることはできません")
        if settings.status_max_chars < 1000:
            raise UserError("status_max_chars は 1000 以上にしてください")
        if settings.launcher not in ("auto", "launchd", "process"):
            raise UserError('launcher は "auto"、"launchd"、"process" のどれかにしてください')
        for role in ("manager", "worker"):
            agent = getattr(settings, role)
            if not isinstance(agent, dict) or agent.get("backend") not in ("mock", "orca"):
                raise UserError(f"[{role}] の backend は \"mock\" か \"orca\" にしてください")
            if agent["backend"] == "orca":
                given = [k for k in ("bot", "session", "launch") if agent.get(k)]
                if len(given) != 1:
                    raise UserError(
                        f"[{role}] には bot（Bot の名前）、session、launch（Worktree で起動するエージェント）のどれか 1 つを書いてください"
                    )
                if agent.get("effort") and not agent.get("model"):
                    raise UserError(f"[{role}] の effort を使うときは model も書いてください")
        return settings


def _relative_ok(path: str) -> bool:
    p = PurePosixPath(path)
    return bool(path.strip()) and not p.is_absolute() and ".." not in p.parts and p.parts[0] != "research-log"


def load_settings(path: str | Path | None) -> Settings:
    if path is None:
        default = home_dir() / "config.toml"
        if not default.exists():
            return Settings()
        path = default
    path = Path(path).expanduser()
    if not path.exists():
        raise UserError(f"設定ファイルがありません: {path}")
    with open(path, "rb") as f:
        try:
            data = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise UserError(f"設定ファイルを読めません: {path}: {e}") from e
    return Settings.from_dict(expand_env(data, path))


_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_env(value: Any, source: str | Path = "設定ファイル") -> Any:
    """設定の文字列の ${NAME} を環境変数（.env の値を含む）に置き換える。"""
    if isinstance(value, dict):
        return {k: expand_env(v, source) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v, source) for v in value]
    if not isinstance(value, str):
        return value

    def sub(m: re.Match[str]) -> str:
        name = m.group(1)
        if name not in os.environ:
            raise UserError(f"{source} の ${{{name}}} が、.env にも環境変数にもありません（空でよければ .env に {name}= と書いてください）")
        return os.environ[name]

    return _VAR_RE.sub(sub, value)
