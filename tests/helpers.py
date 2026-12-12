"""テストの共通処理。

各テストは一時ディレクトリに、origin の代わりの bare リポジトリと、その clone（元のチェックアウト）を作る。
git の設定は一時ファイルに切り替え、利用者の ~/.gitconfig には触れない。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# テストの中で直接使う部品のログは表示しない（再試行の警告などが出力に混ざらないように）
logging.getLogger("research_automation").addHandler(logging.NullHandler())


def sh(*cmd: Any, cwd: Path | None = None, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, capture_output=True, text=True, check=check)


def toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{k} = {toml_value(x)}" for k, x in v.items()) + " }"
    raise TypeError(v)


def toml_dump(top: dict[str, Any], tables: dict[str, dict[str, Any]]) -> str:
    lines = [f"{k} = {toml_value(v)}" for k, v in top.items()]
    for name, table in tables.items():
        lines.append(f"\n[{name}]")
        lines += [f"{k} = {toml_value(v)}" for k, v in table.items()]
    return "\n".join(lines) + "\n"


class GitTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ra-test-")).resolve()
        self.addCleanup(self._cleanup)
        gitconfig = self.tmp / "gitconfig"
        gitconfig.write_text("[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n")
        isolated = {
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "RESEARCH_AUTOMATION_HOME": str(self.tmp / "home"),
            # 利用者の .env を読まない（テストはコードの既定値で動かす）
            "RESEARCH_AUTOMATION_ENV_FILE": "",
        }
        patcher = mock.patch.dict(os.environ, isolated)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = str(SRC)
        self.home = self.tmp / "home"
        self.origin = self.tmp / "origin.git"
        self.repo = self.tmp / "repo"
        sh("git", "init", "--quiet", "--bare", "-b", "main", self.origin)
        sh("git", "clone", "--quiet", self.origin, self.repo)
        (self.repo / "README.md").write_text("# test\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "--quiet", "-m", "init")
        self.git(self.repo, "push", "--quiet", "origin", "main")
        self.initial = self.git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def git(self, cwd: Path, *args: Any, check: bool = True) -> subprocess.CompletedProcess:
        return sh("git", "-C", cwd, *args, check=check)

    def origin_refs(self) -> dict[str, str]:
        out = self.git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)").stdout
        return dict(line.split() for line in out.splitlines())

    def _cleanup(self) -> None:
        # 残ったプロセス（ループと Mock Worker）を止めてから消す。
        # PID が別のプロセスに使い回されている場合に備え、このパッケージのプロセスだけを止める
        for pid_file in list(self.tmp.glob("home/sessions/*/mock_turns/*/pid")) + list(self.tmp.glob("home/sessions/*/lock")):
            try:
                pid = int(pid_file.read_text().strip())
            except (OSError, ValueError):
                continue
            if pid == os.getpid():
                continue
            cmd = sh("ps", "-p", pid, "-o", "command=", check=False).stdout
            if "research_automation" in cmd:
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)


class ScenarioTestCase(GitTestCase):
    """CLI をサブプロセスで動かす（バックグラウンドのループも本番と同じ経路）。"""

    def write_config(self, manager: dict | None = None, worker: dict | None = None, **over: Any) -> Path:
        top: dict[str, Any] = {
            "worktree_root": str(self.tmp / "worktrees"),
            "poll_interval_s": 0.2,
            "stop_grace_s": 2.0,
            "manager_timeout_s": 10.0,
            "task_timeout_s": 10.0,
            "agent_retry_backoff_s": 0.1,
            "caffeinate": False,
            # テストでは launchd のジョブを作らず、子プロセスで起動する
            "launcher": "process",
            # 空き容量の確認は、テストで偽の値を使うときだけ有効にする
            "min_free_gb": 0,
            "warn_free_gb": 0,
        }
        top.update(over)
        tables = {
            "manager": {"backend": "mock", **(manager or {})},
            "worker": {"backend": "mock", "duration_s": 0.3, **(worker or {})},
        }
        path = self.tmp / "config.toml"
        path.write_text(toml_dump(top, tables), encoding="utf-8")
        return path

    def cli(self, *args: Any) -> subprocess.CompletedProcess:
        return sh(sys.executable, "-m", "research_automation", *args, cwd=self.tmp, env=self.env, check=False)

    def start(self, name: str = "t1", manager: dict | None = None, worker: dict | None = None, **over: Any) -> str:
        config = self.write_config(manager, worker, **over)
        objective = self.tmp / "objective.md"
        objective.write_text("# 研究目的\n\nモックで制御プログラムを確かめる。\n", encoding="utf-8")
        r = self.cli("start", "--repo", self.repo, "--name", name, "--objective", objective, "--config", config)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return name

    def status(self, name: str) -> dict[str, Any]:
        r = self.cli("status", name, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def wait_for(self, name: str, pred: Callable[[dict], bool], timeout: float = 30, what: str = "") -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        info: dict[str, Any] = {}
        while time.monotonic() < deadline:
            info = self.status(name)
            if pred(info):
                return info
            time.sleep(0.1)
        self.fail(f"{what or '条件'}を待ちましたが、満たされませんでした: {json.dumps(info, ensure_ascii=False)[:2000]}")

    def wait_worker_running(self, name: str, timeout: float = 30) -> dict[str, Any]:
        return self.wait_for(name, lambda i: (i.get("current_task") or {}).get("role") == "worker", timeout, "Worker の実行")

    def stop(self, name: str, timeout: float = 30) -> subprocess.CompletedProcess:
        return self.cli("stop", name, "--wait", "--timeout", timeout)

    def worktree(self, name: str) -> Path:
        return self.tmp / "worktrees" / "repo" / name

    def subjects(self, name: str) -> list[str]:
        out = self.git(self.repo, "log", "--reverse", "--format=%s", f"{self.initial}..research/{name}").stdout
        return out.splitlines()

    def journal(self, name: str) -> list[dict[str, Any]]:
        text = self.git(self.repo, "show", f"research/{name}:research-log/{name}/journal.jsonl").stdout
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def mock_turn_dirs(self, name: str) -> list[Path]:
        return sorted((self.home / "sessions" / name / "mock_turns").glob("*"), key=lambda p: p.stat().st_mtime)

    def wait_mock_workers_finished(self, name: str, timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            states = [json.loads((d / "status.json").read_text())["status"] for d in self.mock_turn_dirs(name)]
            if all(s in ("done", "failed") for s in states):
                return
            time.sleep(0.1)
        self.fail("Mock Worker が終わりませんでした")

    def assert_main_and_origin_untouched(self) -> None:
        self.assertEqual(self.git(self.repo, "rev-parse", "main").stdout.strip(), self.initial)
        self.assertEqual(self.origin_refs(), {"refs/heads/main": self.initial})
