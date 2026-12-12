"""Orca のチャットエージェント（Bot）との接続。

外部のプログラムから使えるのは `orca agent send / wait / read / show` と `orca bot chats`。
`orca orchestration send`（メール、handoff、--interrupt）は Orca のターミナルの中からしか
使えないので使わない（2026-12-05 に Orca 1.4.290 で確認）。

  指示     orca agent send <session> <text> --json         → result.receipt.requestId
  完了検知 orca agent wait <requestId> --timeout <秒>      → status done / timed_out / ...
  状態     orca agent show <session> --json                → places[0].state（working / done / blocked / waiting）
  返答     orca agent read <session> --limit <n> --json    → entries
  停止     orca agent send <session> <停止指示> --now       → 実行中のターンに割り込む

作業エージェントを研究用 Worktree で起動する（設定の launch）:
  Worktree の ID  orca worktree show --worktree path:<path> --json   → result.worktree.id
  起動            orca agent launch --agent <id> --worktree id:<Worktree の ID> --surface chat --json
                  → result.outcome（kind が structured のとき sessionId）
  Orca は外で作った Worktree をサイドバーに出さない（externalWorktreeVisibility: hide）が、
  path: で指定すれば見つけられる（2026-12-05 に確認）。

設定（[manager] / [worker]）。bot / session / launch のどれか 1 つ:
  bot        Bot の名前（Home のチャットに送る）
  session    チャットの Orca セッション ID（直接指定する）
  launch     Start / Resume のときに研究用 Worktree で起動するエージェント（orca agent installed の id。例 "codex"）
  model, effort  launch で起動するときのモデルと推論の強さ（任意。effort には model が要る）
  orca_bin   orca コマンドのパス（既定 "orca"）
  retries, retry_backoff_s, cli_timeout_s, read_limit
  usage_log  利用上限を調べる記録。"codex"（codex_log.py）、"claude"（claude_log.py）、"none"。
             既定は launch で決める（"codex" なら codex、"claude" / "claude-agent-teams" なら claude、ほかは none）
  codex_home Codex の記録の場所（既定は環境変数 CODEX_HOME か ~/.codex）
  claude_home Claude Code の記録の場所（既定は環境変数 CLAUDE_CONFIG_DIR か ~/.claude）

利用上限（2026-12-06 に確認）:
  Codex のターンが利用上限で止まると、orca agent wait は status done・outcome failure を返す。
  上限が戻ると、Orca が利用者のメッセージとして "Continue where you left off. ..." を送って続ける
  （設定が有効で、チャットのタブが表示中かバックグラウンドにあり、続けての再開が 5 回までのとき）。
  そのため、research-auto の見出しのない利用者のメッセージは、同じタスクの続きとして扱う。
  ターンが失敗で終わったら、記録で利用上限かどうかと戻る時刻を調べる。Claude Code は上限が戻るまで
  ターンを終えずに待つことがあるので、Claude は実行中でも記録の最後が利用上限のエラーなら利用上限とする。
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

from ..logging_setup import get_logger
from ..prompts import parse_header
from ..util import clip
from .base import Agent, AgentContext, AgentError, TurnState, TurnStatus
from .claude_log import ClaudeLog, default_claude_home
from .codex_log import CodexLog, default_codex_home

CLAUDE_AGENTS = ("claude", "claude-agent-teams")

SESSION_PREFIX = "orca_session_id:"


def run_orca(bin_path: str, args: list[str], timeout: float = 120) -> dict[str, Any]:
    """orca コマンドを 1 回呼び、result を返す。失敗は AgentError。"""
    cmd = [bin_path, *args, "--json"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise AgentError(f"orca コマンドが見つかりません: {bin_path}") from e
    except subprocess.TimeoutExpired as e:
        raise AgentError(f"orca {' '.join(args[:2])} が応答しません") from e
    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError as e:
        detail = clip((p.stdout or p.stderr).strip(), 300)
        raise AgentError(f"orca {' '.join(args[:2])} の出力を読めません（exit {p.returncode}）: {detail}") from e
    if not data.get("ok"):
        err = data.get("error") or {}
        raise AgentError(f"orca {' '.join(args[:2])} が失敗しました: {err.get('code')}: {clip(err.get('message'), 300)}")
    return data.get("result") or {}


def session_exists(config: dict[str, Any], session: str) -> bool:
    """前に起動したチャットがまだあるか。"""
    try:
        run_orca(str(config.get("orca_bin", "orca")), ["agent", "show", session], float(config.get("cli_timeout_s", 120)))
        return True
    except AgentError:
        return False


def launch_in_worktree(config: dict[str, Any], worktree: Path, title: str) -> str:
    """研究用 Worktree でエージェントをチャットとして起動し、セッション ID を返す。"""
    bin_path = str(config.get("orca_bin", "orca"))
    timeout = float(config.get("cli_timeout_s", 120))
    try:
        res = run_orca(bin_path, ["worktree", "show", "--worktree", f"path:{worktree}"], timeout)
    except AgentError as e:
        raise AgentError(f"Orca が研究用 Worktree を見つけられません（リポジトリを Orca に登録してください）: {e}") from e
    wt_id = (res.get("worktree") or {}).get("id")
    if not wt_id:
        raise AgentError(f"orca worktree show の結果に Worktree の ID がありません: {worktree}")
    args = ["agent", "launch", "--agent", str(config["launch"]), "--worktree", f"id:{wt_id}", "--surface", "chat"]
    if config.get("model"):
        args += ["--model", str(config["model"])]
    if config.get("effort"):
        args += ["--effort", str(config["effort"])]
    # 起動は二重にしないよう、再試行しない
    res = run_orca(bin_path, args, max(timeout, 300))
    outcome = res.get("outcome") or {}
    sid = outcome.get("sessionId")
    if outcome.get("kind") != "structured" or not sid:
        detail = (res.get("receipt") or {}).get("detail") or outcome.get("kind")
        raise AgentError(
            f"エージェント「{config['launch']}」をチャットとして起動できませんでした（{detail}）。"
            "Orca の設定でこのエージェントをチャットで使えるか確かめてください"
        )
    try:
        run_orca(bin_path, ["chat", "rename", "--session", sid, "--name", title], timeout)
    except AgentError as e:
        get_logger().warning("起動したチャットの名前を変えられませんでした: %s", e)
    return SESSION_PREFIX + sid


class OrcaChatAgent(Agent):
    def __init__(self, role: str, config: dict[str, Any], ctx: AgentContext):
        super().__init__(role, config, ctx)
        self.bin = str(config.get("orca_bin", "orca"))
        self.bot = config.get("bot")
        self.session = config.get("session")
        if not self.bot and not self.session:
            if config.get("launch"):
                raise AgentError(f"[{role}] のエージェントがまだ起動されていません（start か resume で起動します）")
            raise AgentError(f"[{role}] に bot か session を設定してください")
        self.retries = max(1, int(config.get("retries", 3)))
        self.backoff = float(config.get("retry_backoff_s", 5))
        self.cli_timeout = float(config.get("cli_timeout_s", 120))
        self.read_limit = int(config.get("read_limit", 100))
        self.log = get_logger()
        self.usage_log: CodexLog | ClaudeLog | None = None
        kind = config.get("usage_log")
        if kind is None:
            launch = config.get("launch")
            kind = "codex" if launch == "codex" else "claude" if launch in CLAUDE_AGENTS else "none"
        if kind == "codex":
            home = Path(str(config["codex_home"])).expanduser() if config.get("codex_home") else default_codex_home()
            self.usage_log = CodexLog(home, ctx.worktree)
        elif kind == "claude":
            home = Path(str(config["claude_home"])).expanduser() if config.get("claude_home") else default_claude_home()
            self.usage_log = ClaudeLog(home, ctx.worktree)
        elif kind != "none":
            raise AgentError(f'[{role}] の usage_log は "codex"、"claude"、"none" のどれかにしてください')

    def describe(self) -> str:
        if self.config.get("launch"):
            return f"orca:{self.config['launch']}@worktree"
        return f"orca:{self.bot or self.session}"

    # --- orca コマンドの呼び出し ---------------------------------------------------

    def _call_once(self, args: list[str], timeout: float | None = None) -> dict[str, Any]:
        return run_orca(self.bin, args, timeout or self.cli_timeout)

    def _call(self, args: list[str], timeout: float | None = None, retry: bool = True) -> dict[str, Any]:
        """状態を読むだけの呼び出しは、失敗しても何度か試す。"""
        attempts = self.retries if retry else 1
        last: AgentError | None = None
        for i in range(attempts):
            try:
                return self._call_once(args, timeout)
            except AgentError as e:
                last = e
                if i < attempts - 1:
                    self.log.warning("%s（%d 回目、再試行します）", e, i + 1)
                    time.sleep(self.backoff * (i + 1))
        assert last is not None
        raise last

    # --- セッションとターン ---------------------------------------------------------

    def _session_id(self) -> str:
        if self.session:
            s = str(self.session)
            return s if s.startswith(SESSION_PREFIX) else SESSION_PREFIX + s
        res = self._call(["bot", "chats", "--bot", str(self.bot)])
        homes = [c for c in res.get("chats", []) if c.get("home") and not c.get("closed")]
        if not homes:
            raise AgentError(f"Bot「{self.bot}」の Home のチャットが見つかりません")
        self.session = SESSION_PREFIX + homes[0]["id"]
        return self.session

    @staticmethod
    def _split(turn_id: str) -> tuple[str, str, str]:
        parts = turn_id.split("|")
        if len(parts) != 3:
            raise AgentError(f"ターン ID の形式が違います: {turn_id}")
        return parts[0], parts[1], parts[2]

    def _session_state(self, sid: str) -> str | None:
        res = self._call(["agent", "show", sid])
        places = res.get("places") or []
        return places[0].get("state") if places else None

    def start_turn(self, prompt: str) -> str:
        sid = self._session_id()
        # 送信は二重に送らないよう、ここでは再試行しない
        res = self._call(["agent", "send", sid, prompt], retry=False)
        req = (res.get("receipt") or {}).get("requestId") or res.get("requestId")
        if not req:
            raise AgentError("orca agent send の結果に requestId がありません")
        marker = parse_header(prompt).get("turn", "")
        return f"{sid}|{req}|{marker}"

    def wait_turn(self, turn_id: str, timeout_s: float) -> TurnState:
        sid, req, marker = self._split(turn_id)
        t = max(1, min(600, int(round(timeout_s))))
        res = self._call(["agent", "wait", req, "--timeout", str(t)], timeout=t + 60)
        status = res.get("status")
        if status == "done":
            if res.get("outcome") not in (None, "success") and res.get("turn") != "shared":
                return self._after_failure(sid, marker, f"outcome={res.get('outcome')}")
            return self._from_session_state(sid, default=TurnStatus.DONE)
        if status == "timed_out":
            ts = self._from_session_state(sid, default=TurnStatus.RUNNING)
            if ts.status == TurnStatus.RUNNING:
                return self._limited_while_running(marker) or ts
            return ts
        if status in ("fenced", "refused"):
            return TurnState(TurnStatus.FAILED, f"status={status}")
        # unproven など: チャット全体の状態で判断する
        return self._from_session_state(sid, default=TurnStatus.UNKNOWN, detail=f"status={status}")

    def _from_session_state(self, sid: str, default: TurnStatus, detail: str = "") -> TurnState:
        state = self._session_state(sid)
        if state in ("blocked", "waiting"):
            return TurnState(TurnStatus.NEEDS_HUMAN, f"state={state}")
        if state == "working":
            # 自分のターンが終わっていても、停止指示への返答などがまだ動いていれば止まっていない
            return TurnState(TurnStatus.RUNNING, f"state={state}")
        if state == "done" and default == TurnStatus.UNKNOWN:
            return TurnState(TurnStatus.DONE, detail)
        return TurnState(default, detail)

    def _usage_end(self, marker: str):
        if self.usage_log is None:
            return None
        try:
            return self.usage_log.last_turn(marker)
        except OSError as e:
            self.log.warning("利用上限の記録を読めませんでした: %s", e)
            return None

    def _limited_while_running(self, marker: str) -> TurnState | None:
        """ターンは終わっていないが、記録の最後が利用上限のエラー（Claude Code が上限が戻るのを待っている）。"""
        if self.usage_log is None or not self.usage_log.limited_while_running:
            return None
        end = self._usage_end(marker)
        if end is not None and end.limited and not end.running:
            return TurnState(TurnStatus.LIMITED, "利用上限（ターンは終わらずに待っています）", resets_at=end.resets_at)
        return None

    def _after_failure(self, sid: str, marker: str, detail: str) -> TurnState:
        """ターンが失敗で終わったとき、利用上限か、その後に Orca が続けたかを確かめる。"""
        state = self._session_state(sid)
        if state in ("blocked", "waiting"):
            return TurnState(TurnStatus.NEEDS_HUMAN, f"state={state}")
        if state == "working":
            # Orca の自動再開（または停止指示への返答）が動いている
            return TurnState(TurnStatus.RUNNING, f"{detail}、続きを実行中")
        end = self._usage_end(marker)
        if end is not None:
            if end.running:
                return TurnState(TurnStatus.RUNNING, f"{detail}、記録ではまだ動いています")
            if end.limited:
                return TurnState(TurnStatus.LIMITED, "利用上限", resets_at=end.resets_at)
        entries, _ = self._messages(sid)
        if self._continued(entries, marker):
            # 失敗の後に続きが実行され、それも終わった
            if end is not None and end.error:
                return TurnState(TurnStatus.FAILED, f"{detail}（続きの後のエラー: {clip(end.error, 200)}）")
            return TurnState(TurnStatus.DONE, f"{detail} の後、続きが終わりました")
        if end is not None and end.error:
            return TurnState(TurnStatus.FAILED, f"{detail}: {clip(end.error, 200)}")
        return TurnState(TurnStatus.FAILED, detail)

    def _messages(self, sid: str) -> tuple[list[dict[str, Any]], str | None]:
        res = self._call(["agent", "read", sid, "--limit", str(self.read_limit)])
        return [e for e in res.get("entries", []) if e.get("kind") == "message"], res.get("state")

    @staticmethod
    def _start_index(entries: list[dict[str, Any]], marker: str) -> int | None:
        """自分の指示の位置。取得した範囲になければ None。"""
        for i, e in enumerate(entries):
            if e.get("role") == "user" and marker and parse_header(e.get("text") or "").get("turn") == marker:
                return i
        return None

    @staticmethod
    def _ends_turn(e: dict[str, Any]) -> bool:
        """このメッセージでタスクのターンが終わるか（research-auto が送った、続き以外の指示）。

        見出しのない利用者のメッセージ（Orca の自動再開など）と、research-auto の続きの指示は、同じタスクの続き。
        """
        if e.get("role") != "user":
            return False
        kind = parse_header(e.get("text") or "").get("kind")
        return bool(kind) and kind != "continue"

    def _continued(self, entries: list[dict[str, Any]], marker: str) -> bool:
        """自分の指示の後に、続きのメッセージ（見出しのない利用者のメッセージか、続きの指示）があるか。"""
        start = self._start_index(entries, marker)
        for e in entries[(start + 1 if start is not None else 0):]:
            if e.get("role") != "user":
                continue
            return not self._ends_turn(e)
        return False

    def read_reply(self, turn_id: str) -> str:
        texts, stop_texts = self._turn_texts(turn_id)
        reply = "\n\n".join(texts)
        # 停止指示で止めたタスクなら、停止指示への返答（何をどこまでやって止めたか）も付ける
        if stop_texts:
            reply = (reply + "\n\n" if reply else "") + "【停止指示への返答】\n" + "\n\n".join(stop_texts)
        return reply

    def read_final(self, turn_id: str) -> str:
        texts, _ = self._turn_texts(turn_id)
        return texts[-1] if texts else ""

    def _turn_texts(self, turn_id: str) -> tuple[list[str], list[str]]:
        """ターンの返答（メッセージごと）と、停止指示への返答（停止指示で止めたときだけ）。"""
        sid, _, marker = self._split(turn_id)
        entries, _ = self._messages(sid)
        start = self._start_index(entries, marker)
        if start is None:
            # 自分の指示は、取得した範囲より前にある（ツールの呼び出しが多かった）。
            # 範囲の中に research-auto のほかの指示（停止指示を除く）があればその後を、なければ範囲のすべてを使う
            start = -1
            for i, e in enumerate(entries):
                if self._ends_turn(e) and parse_header(e.get("text") or "").get("kind") != "stop":
                    start = i
            self.log.info("返答の始まりが取得した範囲より前にあるので、範囲の中の返答を使います（%s）", self.describe())
        texts, end = self._assistant_texts(entries, start + 1)
        stop_texts: list[str] = []
        if end < len(entries) and parse_header(entries[end].get("text") or "").get("kind") == "stop":
            stop_texts, _ = self._assistant_texts(entries, end + 1)
        return texts, stop_texts

    @classmethod
    def _assistant_texts(cls, entries: list[dict[str, Any]], begin: int) -> tuple[list[str], int]:
        """begin から、ターンを終わらせる次の指示の手前までの返答と、その指示の位置を返す。"""
        texts = []
        for i in range(begin, len(entries)):
            e = entries[i]
            if cls._ends_turn(e):
                return texts, i
            if e.get("role") == "assistant" and e.get("text"):
                texts.append(e["text"])
        return texts, len(entries)

    def interrupt(self, turn_id: str, message: str) -> None:
        sid, _, _ = self._split(turn_id)
        self._call(["agent", "send", sid, message, "--now"], retry=False)

    def continue_turn(self, turn_id: str, message: str) -> str:
        sid, _, marker = self._split(turn_id)
        # 送信は二重に送らないよう、ここでは再試行しない
        res = self._call(["agent", "send", sid, message], retry=False)
        req = (res.get("receipt") or {}).get("requestId") or res.get("requestId")
        if not req:
            raise AgentError("orca agent send の結果に requestId がありません")
        # 返答の始まりは、最初の指示（marker）のまま
        return f"{sid}|{req}|{marker}"
