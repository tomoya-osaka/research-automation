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
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any

from .util import UserError


def home_dir() -> Path:
    return Path(os.environ.get("RESEARCH_AUTOMATION_HOME", "~/.research-automation")).expanduser()


def _default_worktree_root() -> str:
    return os.environ.get("RA_WORKTREE_ROOT") or "~/research-worktrees"


# 研究の記録のフォルダ（research_log.LOG_DIR と同じ）と、research-auto が書くその中のファイル
LOG_DIR = "research-log"
LOG_ITEMS = ("objective.md", "session.json", "journal.jsonl", "reports")
NAME_PLACEHOLDER = "{name}"
DEFAULT_STATUS_FILE = "research-log/{name}/STATUS.md"
DEFAULT_CONCLUSIONS_FILE = "research-log/{name}/CONCLUSIONS.md"
DEFAULT_FROZEN_FILES = ("RESEARCH_SUMMARY.md", "research-log/*/CONCLUSIONS.md")
# 研究ごとに分ける前の既定値。前の版で保存した設定を resume で切り替えるときに使う
LEGACY_STATUS_FILE = "RESEARCH_STATUS.md"
LEGACY_FROZEN_FILES = ["RESEARCH_SUMMARY.md"]


def for_session(path: str, name: str) -> str:
    """設定のパスの {name} をセッション名に置き換える。"""
    return path.replace(NAME_PLACEHOLDER, name) if path else ""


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
    # 研究の状況のファイル（Worktree からの相対パス。{name} はセッション名に置き換える）。研究の引き継ぎの中心になる。
    # Manager が毎サイクル書き換え、research-auto がコミットする。Worker は書き換えない。空なら使わない。
    # research-log/ の中に置くときは、研究ごとのフォルダ research-log/{name}/ の中にする
    status_file: str = DEFAULT_STATUS_FILE
    # Manager への指示に入れる、研究の状況のファイルの長さの上限（字）。超えた分は Manager がファイルを読む。
    # Manager には、この 3 分の 2 をファイルの長さの目安として伝える
    status_max_chars: int = 15000
    # この研究の確定版のファイル（status_file と同じ書き方）。利用者が確定を頼んだとき（research-auto conclude、
    # stop --conclude）にだけ Manager が書き、research-auto がこのファイルと研究の状況のファイルだけをコミットする。
    # 普段のサイクルで書き換えられていたら、コミットの前に元に戻す（HEAD になければ消す）。空なら確定を使わない
    conclusions_file: str = DEFAULT_CONCLUSIONS_FILE
    # 確定版のファイル（Worktree からの相対パス。* などのパターンを使える）。Manager も Worker も書き換えてはいけない。
    # 書き換えられていたら、research-auto がコミットの前に元に戻す（HEAD にあるものだけ。新しいファイルは消さない）
    frozen_files: list[str] = field(default_factory=lambda: list(DEFAULT_FROZEN_FILES))
    # 研究ループの起動方法。"auto" は macOS なら launchd、それ以外は子プロセス。
    # launchd で起動すると、Orca の Bot など起動した側のプロセスが片付けられても止まらない
    launcher: str = "auto"
    manager: dict[str, Any] = field(default_factory=lambda: {"backend": "orca", "bot": "Research Manager"})
    worker: dict[str, Any] = field(default_factory=lambda: {"backend": "orca", "bot": "Research Worker"})

    @property
    def base_ref(self) -> str:
        return f"{self.remote}/{self.base_branch}"

    def status_path(self, name: str) -> str:
        """このセッションの研究の状況のファイル（Worktree からの相対パス）。使わないなら空。"""
        return for_session(self.status_file, name)

    def conclusions_path(self, name: str) -> str:
        """このセッションの確定版のファイル（Worktree からの相対パス）。使わないなら空。"""
        return for_session(self.conclusions_file, name)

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
        for key in ("status_file", "conclusions_file"):
            value = getattr(settings, key)
            if not isinstance(value, str) or (value and not _own_file_ok(value)):
                raise UserError(
                    f"{key} は Worktree からの相対パスにしてください。research-log/ の中に置くときは、研究ごとのフォルダ"
                    "（research-log/{name}/ の中。objective.md、session.json、journal.jsonl、reports/ 以外）にしてください"
                )
        if settings.status_file and settings.status_file == settings.conclusions_file:
            raise UserError("status_file と conclusions_file は別のファイルにしてください")
        if not isinstance(settings.frozen_files, list) or not all(isinstance(f, str) and _relative_ok(f) for f in settings.frozen_files):
            raise UserError("frozen_files は Worktree からの相対パス（パターン）のリストにしてください")
        protected = _protected_samples(settings.status_file)
        for pattern in settings.frozen_files:
            if pattern == settings.status_file or any(fnmatchcase(p, pattern) for p in protected):
                raise UserError(
                    f"frozen_files の「{pattern}」は、研究の状況のファイルか、research-auto の記録"
                    "（research-log/<名前>/ の journal.jsonl など）に当たります。入れることはできません"
                )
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
    return bool(path.strip()) and not p.is_absolute() and ".." not in p.parts


def _own_file_ok(path: str) -> bool:
    """研究の状況のファイルと確定版のファイルの置き場所として使えるか。

    research-log/ の中なら、研究ごとのフォルダ（research-log/{name}/）の中で、research-auto の記録と重ならないこと。
    """
    if not _relative_ok(path):
        return False
    parts = PurePosixPath(path).parts
    if parts[0] != LOG_DIR:
        return True
    return len(parts) >= 3 and parts[1] == NAME_PLACEHOLDER and parts[2] not in LOG_ITEMS


def _protected_samples(status_file: str) -> list[str]:
    """frozen_files のパターンが当たってはいけないパスの例（セッション名は仮に x とする）。"""
    samples = [f"{LOG_DIR}/x/{item}" for item in LOG_ITEMS[:3]] + [f"{LOG_DIR}/x/reports/x.md"]
    samples += [f"{LOG_DIR}/{item}" for item in LOG_ITEMS[:3]] + [f"{LOG_DIR}/reports/x.md"]  # 前の版の置き方
    if status_file:
        samples.append(for_session(status_file, "x"))
    return samples


def upgrade_stored(data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """前の版で保存したセッションの設定（conclusions_file がない）を、今の版の既定に合わせる。

    研究の状況のファイルが前の既定（一番上の RESEARCH_STATUS.md）なら研究ごとのファイルに、
    確定版が前の既定なら研究ごとの確定版を足したものに切り替える。前の RESEARCH_STATUS.md は消さない。
    返す 2 つ目の値は、研究の状況のファイルを切り替えたか。
    """
    if not isinstance(data, dict) or "conclusions_file" in data:
        return data, False
    data = dict(data)
    switched = data.get("status_file", LEGACY_STATUS_FILE) == LEGACY_STATUS_FILE
    if switched:
        data["status_file"] = DEFAULT_STATUS_FILE
    if data.get("frozen_files", LEGACY_FROZEN_FILES) == LEGACY_FROZEN_FILES:
        data["frozen_files"] = list(DEFAULT_FROZEN_FILES)
    data["conclusions_file"] = DEFAULT_CONCLUSIONS_FILE
    return data, switched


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
