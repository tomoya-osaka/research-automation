"""研究ループ。

1 サイクル:
  1. Stop の指示と Git の安全を確認する
  2. Manager に評価と次のタスクを決めさせる（JSON。壊れていたら 1 回だけ書き直させる）
  3. Worker にタスクをさせ、poll_interval_s ずつ完了を待つ
  4. 変更と journal をコミットし、状態を保存する
Manager が研究の終了を提案しても止めない。止まるのは利用者の Stop と異常のときだけ。

研究の状況のファイル（settings.status_file、既定は research-log/<名前>/STATUS.md）:
  研究の引き継ぎの中心。研究ごとに 1 つ。Manager は 2 で、評価を書く前にこのファイルを直接書き換える（書き換えてよいのはこれだけ）。
  research-auto は Manager のターンの後、このファイルだけを別のコミットにする（「研究の状況を更新」）。
  Worker はこのファイルを書き換えない。書き換えていたら、サイクルのコミットの前に Manager の版（HEAD）に戻す。
  確定版のファイル（settings.frozen_files、既定は RESEARCH_SUMMARY.md と research-log/*/CONCLUSIONS.md）は、
  誰が書き換えても、コミットの前に HEAD に戻す。この研究の確定版（settings.conclusions_file）は、確定の外で
  作られていたら消す。戻したファイルと、Manager が状況のファイル以外に変えたファイルは、journal に残す（digest に出る）。

確定（research-auto conclude、stop --conclude）:
  サイクルの切れ目（コミットの後、次の Manager の判断の前）で、Manager に conclude.md を送り、この研究の確定版を
  書かせ、研究の状況のファイルを整理させる。research-auto はこの 2 つのファイルだけをコミットし（「確定（サイクル N まで）」）、
  journal に type "conclude" の記録を足す。予約（conclude.request）なら研究を続け、stop --conclude なら止める。
  止まっているセッションでは、確定だけをするジョブ（_conclude）を起動し、セッションは止まったままにする。

停止:
  Stop の指示には 3 種類ある（state.STOP_MODES）。now は実行中のタスクにすぐ割り込む。after_task は
  サイクルの切れ目まで待ってから止める（実行中のタスクには割り込まない）。summary はサイクルの切れ目で、
  Worker に成果のまとめ（summary.md）を書かせるサイクルを 1 つ足してから止める。
  実行中のタスクに停止の指示を送り、止まったことを確かめてから成果を確定する
  （WIP コミット、まとめ、状態 stopped / failed）。確かめられなければ成果を確定せず
  状態を stop_unconfirmed にする。stop_unconfirmed からは finalize でしか抜けない。

AI の利用上限:
  ターンが利用上限で止まったら（TurnStatus.LIMITED）、上限が戻るまで待つ。待つ時間は上限時間に数えない。
  上限が戻ってから usage_limit_grace_s たっても Orca が自動で続けなければ、continue.md で続きを指示する。
  usage_limit_max_wait_s 待っても再開しなければ異常停止する。

Controller が落ちた後:
  resume のときに、落ちていた間のタスクを確かめる（recover_after_crash）。終わっていれば
  サイクルとして取り込み、まだ動いていれば（利用上限で待っている場合も）新しいループが引き継いで待つ。
"""

from __future__ import annotations

import logging
import os
import signal
import time
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any

from .agents import Agent, AgentError, TurnState, TurnStatus
from .config import LEGACY_STATUS_FILE, LOG_DIR, Settings
from .gitops import (
    GitError,
    SafetyInputs,
    change_summary,
    changed_files,
    changed_from_head,
    commit_files,
    commit_paths,
    commit_staged,
    diff_stat,
    has_changes,
    head_files,
    last_commit_date,
    log_oneline,
    remove_new_file,
    restore_from_head,
    safety_problems,
    stage_all,
    status_lines,
)
from .prompts import (
    RESULT_JA,
    Decision,
    DecisionError,
    format_directions,
    format_history,
    header,
    parse_decision,
    render,
    report_for_manager,
)
from .report import build_report
from .research_log import ResearchLog
from .state import (
    FAILED,
    RUNNING,
    STOP_AFTER_TASK,
    STOP_CONCLUDE,
    STOP_NOW,
    STOP_SUMMARY,
    STOP_UNCONFIRMED,
    STOPPED,
    STOPPING,
    SessionState,
    SessionStore,
)
from .util import clip, clip_tail, disk_text, fmt_duration, free_gb, now_iso


class AbnormalStop(Exception):
    """異常停止（停止を確認できれば成果を確定して failed にする）。"""


class StopRequested(Exception):
    """利用者の Stop の指示。args[0] は指示の種類（state.STOP_MODES）。"""

    @property
    def mode(self) -> str:
        return self.args[0] if self.args else STOP_NOW


STOP_REASON = {
    STOP_NOW: "利用者の Stop 指示",
    STOP_AFTER_TASK: "利用者の Stop 指示（今のタスクが終わってから）",
    STOP_SUMMARY: "利用者の Stop 指示（成果のまとめを書いてから）",
    STOP_CONCLUDE: "利用者の Stop 指示（確定版を書いてから）",
}

# 確定の Manager のターンの題名（status と停止時のまとめに出る）
CONCLUDE_TITLE = "確定版の作成"


class StopUnconfirmed(Exception):
    """タスクを止めようとしたが、止まったことを確認できなかった。"""


ROLE_JA = {"manager": "Manager", "worker": "Worker"}


class Controller:
    def __init__(
        self,
        store: SessionStore,
        state: SessionState,
        settings: Settings,
        manager: Agent,
        worker: Agent,
        log: logging.Logger,
    ):
        self.store = store
        self.state = state
        self.s = settings
        self.agents: dict[str, Agent] = {"manager": manager, "worker": worker}
        self.log = log
        self.wt = Path(state.worktree_path)
        self.repo = Path(state.repo_path)
        self.rlog = ResearchLog(self.wt, state.name)
        # 研究の状況のファイルと、この研究の確定版（Worktree からの相対パス。設定の {name} を置き換えたもの）
        self.status_rel = settings.status_path(state.name)
        self.conclusions_rel = settings.conclusions_path(state.name)
        self._signalled = False
        # Git の安全確認に引っかかってコミットできなかった記録（まとめにだけ載せる）
        self._uncommitted: list[dict[str, Any]] = []
        # 直前に待った Worker のターンが終わったときの、最後のメッセージ（Manager に渡す報告に使う）
        self._final_reply = ""

    # --- 小さな処理 --------------------------------------------------------------

    def save(self) -> None:
        self.store.save(self.state)

    def install_signal_handlers(self) -> None:
        def handler(signum: int, frame: Any) -> None:  # noqa: ARG001
            self.log.warning("シグナル %s を受けたので、止めます", signal.Signals(signum).name)
            self._signalled = True

        def on_hup(signum: int, frame: Any) -> None:  # noqa: ARG001
            # 起動した端末が閉じられたなど。落ちた原因を追えるよう記録だけして続ける
            self.log.warning("SIGHUP を受けましたが、続けます")

        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGHUP, on_hup)

    def stop_mode(self) -> str | None:
        return STOP_NOW if self._signalled else self.store.stop_mode()

    def stop_requested(self) -> bool:
        """実行中のタスクにすぐ割り込む Stop か（after_task と summary はサイクルの切れ目まで待つ）。"""
        return self.stop_mode() == STOP_NOW

    def _max_bytes(self) -> int:
        return int(self.s.max_file_size_mb * 1_000_000)

    def _safety(self) -> list[str]:
        st = self.state
        return safety_problems(SafetyInputs(self.repo, self.wt, st.branch, st.start_commit, self.s.remote, self.s.base_branch))

    def _disk_text(self) -> str:
        return disk_text(free_gb(self.wt), self.s.min_free_gb, self.s.warn_free_gb)

    def _check_disk(self) -> None:
        """空き容量が下限を下回ったら、研究を止める（実行中のタスクは停止の処理で止める）。"""
        if not self.s.min_free_gb:
            return
        free = free_gb(self.wt)
        if free is not None and free < self.s.min_free_gb:
            raise AbnormalStop(
                f"空き容量が {free:.1f}GB になり、下限の {self.s.min_free_gb:g}GB を下回りました。容量を空けてから resume してください"
            )

    def _safe_reply(self, agent: Agent, turn_id: str) -> str:
        try:
            return agent.read_reply(turn_id)
        except AgentError as e:
            return f"（返答を読めませんでした: {e}）"

    def _safe_final(self, agent: Agent, turn_id: str) -> str:
        """ターンの最後のメッセージ。読めなければ空（Manager には返答の全体を渡す）。"""
        try:
            return agent.read_final(turn_id)
        except AgentError as e:
            self.log.warning("最後のメッセージを読めませんでした（返答の全体を使います）: %s", e)
            return ""

    def _clear_task(self) -> None:
        self.state.current_task = None
        self.state.attention = None
        self.save()

    def _check_safety(self) -> None:
        problems = self._safety()
        if problems:
            raise AbnormalStop("Git の安全確認に引っかかりました: " + " / ".join(problems))

    # --- 研究の状況のファイルと確定版 ------------------------------------------------

    def _frozen_matches(self) -> list[str]:
        """frozen_files のパターンに当たるファイル（HEAD にあるものと、Worktree で変わったもの）。研究の状況のファイルは除く。"""
        patterns = self.s.frozen_files
        if not patterns:
            return []
        try:
            candidates = set(head_files(self.wt)) | changed_files(self.wt)
        except GitError as e:
            self.log.warning("確定版のファイルを調べられませんでした: %s", e)
            return []
        return sorted(p for p in candidates if p != self.status_rel and any(fnmatchcase(p, pat) for pat in patterns))

    def _confirmed_files(self) -> list[str]:
        """Worktree にある確定版のファイル（この研究の確定版を除く）。"""
        return [p for p in self._frozen_matches() if p != self.conclusions_rel and (self.wt / p).is_file()]

    def _own_conclusions_exists(self) -> bool:
        return bool(self.conclusions_rel) and (self.wt / self.conclusions_rel).is_file()

    def _dated(self, path: str) -> str:
        """`パス`（最後にコミットした日）。"""
        try:
            date = last_commit_date(self.wt, path)
        except GitError:
            date = None
        return f"`{path}`（{'最後のコミット ' + date if date else 'コミットの日付は不明'}）"

    def _read_status(self) -> str | None:
        if not self.status_rel:
            return None
        path = self.wt / self.status_rel
        try:
            return path.read_text(encoding="utf-8") if path.is_file() else None
        except OSError:
            return None

    def _edit_rule(self) -> str:
        if not self.status_rel:
            return "Worktree のファイルは読んでかまいませんが、書き換えないでください。作業は Worker が行います。"
        return (
            f"Worktree のファイルは読んでかまいませんが、書き換えてよいのは研究の状況のファイル（`{self.status_rel}`）だけです。"
            "ほかの作業は Worker が行います。"
        )

    def _confirmed_section(self) -> str:
        """Manager への指示に入れる「確定版の一覧」。中身は長いので載せず、パスと日付だけにする。"""
        own = self._own_conclusions_exists()
        others = self._confirmed_files()
        if not own and not others:
            return ""
        lines = [
            "",
            "## 確定版の一覧",
            "",
            "確定した研究のまとめです。長いので、中身はここに載せていません。パスのファイルを開いて読んでください。",
            "",
        ]
        if own:
            lines.append(
                f"- {self._dated(self.conclusions_rel)}: この研究の確定版です。次のタスクを決める前に、必ず読んでください。"
                "利用者が確定を頼んだときにだけ書くファイルなので、普段のサイクルでは書き換えないでください。"
            )
        lines += [f"- {self._dated(p)}" for p in others]
        if others:
            where = f"`{self.status_rel}` の「否定されたこと、条件つきになったこと」" if self.status_rel else "評価（evaluation）"
            lines += [
                "",
                "ほかの確定版は、必要に応じて読み、研究の土台にしてください。"
                "書き換えないでください（書き換えても research-auto が元に戻します）。"
                f"新しい結果が確定版と食い違ったら、{where}に、どの確定版（パス）のどの節と食い違うかを書いてください。",
            ]
        return "\n".join(lines) + "\n"

    def _status_target_chars(self) -> int:
        """研究の状況のファイルの長さの目安（字）。指示に入れる上限（status_max_chars）の 3 分の 2 を、千字の単位で切り捨てる。"""
        return max(1000, self.s.status_max_chars * 2 // 3 // 1000 * 1000)

    def _status_section(self) -> str:
        """Manager への指示に入れる「確定版の一覧」と「研究の状況のファイル」の節。"""
        confirmed = self._confirmed_section()
        f = self.status_rel
        if not f:
            return confirmed
        content = self._read_status()
        if content is None or not content.strip():
            body = "（まだありません。上の決まりに沿って作ってください）"
        elif len(content) > self.s.status_max_chars:
            body = clip(content, self.s.status_max_chars) + f"\n\n（長いので、ここで切りました。続きは `{f}` を読んでください）"
        else:
            body = content.strip()
        c = self.conclusions_rel
        lines = [
            "",
            f"## 研究の状況のファイル（`{f}`）",
            "",
            "この研究の引き継ぎの中心になるファイルです。Manager のチャットが新しくなっても、次の Manager はこのファイルを読んで続きを考えます。"
            "利用者も、このファイルで研究の今の状況を知ります。",
            "",
            f"- 直前の Worker の作業を評価したら、JSON を書く前に、Worktree の `{f}` を直接書き換えて、今の研究の状況に合わせてください。"
            "書き換えてよいのは、このファイルだけです。コミットは research-auto が行います。",
            "- 次の節を、この順に置いてください。中身は要点と根拠のパスに絞ってください。",
            "  1. 研究の目的（要約）",
            "  2. 今の到達点（いちばん大事なことを 3〜7 点）",
            "  3. 今の主張と根拠（主張ごとに、数値、条件、根拠のファイルのパス）",
            "  4. 確かめられたこと",
            "  5. 否定されたこと、条件つきになったこと（いつ、どの結果で）",
            "  6. 決めたこと（利用者の方針、事前登録、論文の方針）",
            "  7. 未解決の問いとリスク",
            "  8. 次の計画",
            "  9. 成果物の場所（主なものと実験のフォルダ。ファイルの一覧は書かない）",
            "  10. 更新の記録（日付、サイクル、変わったこと。新しいものを上に）",
            f"- 冒頭に、最終更新の日時と「Manager（{self.state.name}、サイクル N）」を書いてください。",
            "- 数値は、根拠のファイルに書かれているとおりに書き、パスを添えてください。推測で補ったり、丸め方を変えたりしないでください。",
            "- 同じ数値を、いくつもの節に書かないでください。主張の数値は 3 節に書き、ほかの節からは 3 節を指してください。",
            "- 項目を消してよいのは、新しい結果で置き換えたことが確かめられたときだけです。否定された主張は消さずに、「否定されたこと、条件つきになったこと」に移してください。",
        ]
        if c:
            lines += [
                f"- この研究の確定版（`{c}`）に移した内容は、このファイルには 1 行とパスだけを残してください"
                f"（例:「確定版の 3 節を参照（`{c}`）」）。このファイルに書くのは、まだ確定していないことと次の計画です。",
                f"- この研究の確定版（`{c}`）は、利用者が確定を頼んだときにだけ書きます。普段のサイクルでは、作ったり書き換えたりしないでください"
                "（research-auto が元に戻します）。",
            ]
        lines += [
            f"- 長さは {self._status_target_chars():,} 字までを目安にしてください。細かい経過、照合や検算の細部（ハッシュ、時刻、照合の差など）、"
            "事前登録の一覧、ファイルの一覧は書かずに、実験の README や journal のパスを書いてください。"
            "根拠のファイルにまだ書かれていない細部は、Worker への指示で README に書かせてください。",
            "- 今の中身がこの目安より長ければ、このサイクルで整理してください。細部を根拠のパスに置き換えるのは、項目を消すことには当たりません。",
            f"- このファイルがないか、この研究ブランチでの進みが入っていなければ、研究目的、これまでの経過、journal（`{self.rlog.rel}/journal.jsonl`）、成果物から書き足してください。",
        ]
        if f != LEGACY_STATUS_FILE and (self.wt / LEGACY_STATUS_FILE).is_file():
            lines.append(
                f"- 一番上の `{LEGACY_STATUS_FILE}` は、研究ごとにファイルを分ける前の、研究の状況のファイルです。"
                "このファイルを作るときの材料にしてかまいませんが、書き換えないでください。"
            )
        lines += ["", "### 今の中身", "", body]
        return confirmed + "\n".join(lines) + "\n"

    def _file_rules(self) -> str:
        """Worker への指示の「守ること」に入れる、書き換えてはいけないファイル。"""
        lines = [f"- `{LOG_DIR}/` の中のファイルは書き換えないでください。"]
        if self.status_rel:
            lines.append(
                f"- 研究の状況のファイル（`{self.status_rel}`）は Manager が書くファイルです。"
                "研究のこれまでの状況が分かるので読んでかまいませんが、書き換えないでください。"
            )
        others = self._confirmed_files()
        if others:
            names = "、".join(f"`{x}`" for x in others)
            lines.append(f"- 確定版のファイル（{names}）は、確定した研究のまとめです。読んでかまいませんが、書き換えないでください（書き換えても元に戻されます）。")
        if self.conclusions_rel:
            what = "読んでかまいませんが、書き換えないでください" if self._own_conclusions_exists() else "作らないでください"
            lines.append(
                f"- この研究の確定版（`{self.conclusions_rel}`）は、利用者に頼まれたときに Manager だけが書くファイルです。"
                f"{what}（research-auto が元に戻します）。"
            )
        return "\n".join(lines)

    def _reading_extra(self) -> str:
        """まとめ（summary.md）の「読むもの」に足す、研究の状況と確定版。"""
        lines = []
        if self.status_rel and (self.wt / self.status_rel).exists():
            lines.append(f"- `{self.status_rel}`: 研究の状況（Manager が毎サイクル書き換えているもの）")
        if self._own_conclusions_exists():
            lines.append(f"- `{self.conclusions_rel}`: この研究の確定版（利用者に頼まれて Manager が書いたもの）。必ず読んでください")
        for x in self._confirmed_files():
            lines.append(f"- `{x}`: 確定版のまとめ（ほかの研究や、この研究より前に確定した成果）。必要に応じて読んでください")
        return "".join(line + "\n" for line in lines)

    def _status_path(self) -> str | None:
        f = self.status_rel
        return str(self.wt / f) if f and (self.wt / f).is_file() else None

    def _conclusions_path(self) -> str | None:
        return str(self.wt / self.conclusions_rel) if self._own_conclusions_exists() else None

    def _changed_paths(self) -> set[str]:
        try:
            return changed_files(self.wt)
        except GitError:
            return set()

    def _after_manager(self, cycle: int, entry: dict[str, Any], before: set[str]) -> None:
        """Manager のターンの後: 研究の状況のファイルの変更だけをコミットし、ほかに変えたファイルを記録する。"""
        f = self.status_rel
        if not f:
            return
        others = sorted(p for p in self._changed_paths() - before if p != f)
        if others:
            entry["manager_other_changes"] = others
            self.log.warning("サイクル %d: Manager が研究の状況のファイル以外を変えました: %s", cycle, ", ".join(others))
        try:
            if not changed_from_head(self.wt, f):
                entry["status_updated"] = False
                return
        except GitError:
            return
        self._check_safety()
        try:
            sha = commit_paths(self.wt, f"[research-auto] {self.state.name} サイクル {cycle}: 研究の状況を更新", [f])
        except GitError as e:
            raise AbnormalStop(f"研究の状況のファイルのコミットに失敗しました: {e}") from e
        entry["status_updated"] = sha is not None
        if sha:
            self.log.info("サイクル %d: Manager が研究の状況のファイルを更新しました（コミット %s）", cycle, sha[:10])

    def _guard_files(self, conclude: bool = False) -> list[str]:
        """書き換えてはいけないファイルが HEAD から書き換えられていたら、HEAD に戻す。戻したもの（消したもの）を返す。

        - 確定版のファイル（frozen_files のパターンに当たるもの）: HEAD に戻す。HEAD にない新しいファイルは消さない。
        - 研究の状況のファイル: Manager の変更は Manager のターンの後にコミットしているので、ここで HEAD と違えば、
          Manager のターンの外（Worker など）で書き換えられたもの。HEAD に戻す。
        - この研究の確定版: 確定の外で書き換えられていたら HEAD に戻し、HEAD になければ消す。

        conclude=True（確定のターンの後）では、この研究の確定版と研究の状況のファイルには触れない（それだけをコミットする）。
        """
        own = self.conclusions_rel
        targets = [p for p in self._frozen_matches() if not (conclude and p == own)]
        if not conclude:
            if own and own not in targets:
                targets.append(own)
            if self.status_rel:
                targets.append(self.status_rel)
        restored = []
        for f in targets:
            try:
                if restore_from_head(self.wt, f):
                    restored.append(f)
            except GitError as e:
                self.log.warning("%s を元に戻せませんでした: %s", f, e)
        if own and not conclude:
            try:
                if remove_new_file(self.wt, own):
                    restored.append(own)
            except (GitError, OSError) as e:
                self.log.warning("%s を消せませんでした: %s", own, e)
        if restored:
            self.log.warning("書き換えてはいけないファイルが書き換えられていたので、元に戻しました: %s", ", ".join(restored))
        return restored

    # --- ループ ------------------------------------------------------------------

    def run(self) -> None:
        st = self.state
        st.status = RUNNING
        st.pid = os.getpid()
        st.attention = None
        st.summary_path = None
        if not (st.current_task or {}).get("conclude"):
            st.concluding = None
        self.save()
        self.log.info("研究ループを始めます（セッション %s、サイクル %d から）", st.name, st.cycle + 1)
        try:
            if st.current_task:
                self._adopt_task()
            while True:
                mode = self.stop_mode()
                if mode == STOP_NOW:
                    raise StopRequested(mode)
                if mode == STOP_CONCLUDE or self.store.conclude_requested():
                    # 確定（サイクルの切れ目。前のサイクルはコミット済み、次の Manager の判断の前）
                    self._check_disk()
                    self._check_safety()
                    self._conclude_step("stop" if mode == STOP_CONCLUDE else "reserved")
                    after = self.stop_mode()
                    if mode == STOP_CONCLUDE or after in (STOP_CONCLUDE, STOP_NOW):
                        # 確定の途中で stop --conclude が来ても、確定は 1 回だけにする
                        raise StopRequested(after or STOP_CONCLUDE)
                    continue
                if mode == STOP_SUMMARY:
                    self._summary_cycle()
                    raise StopRequested(STOP_SUMMARY)
                if mode is not None:
                    raise StopRequested(mode)
                self._check_disk()
                problems = self._safety()
                if problems:
                    raise AbnormalStop("Git の安全確認に引っかかりました: " + " / ".join(problems))
                self._cycle()
        except StopRequested as e:
            self.log.info("Stop の指示を受けました（%s）", e.mode)
            self._stop("user", STOP_REASON.get(e.mode, STOP_REASON[STOP_NOW]))
        except StopUnconfirmed as e:
            self.log.error("%s", e)
            st.stop_kind = "abnormal"
            st.stop_reason = str(e)
            self._mark_unconfirmed()
        except AbnormalStop as e:
            self.log.error("異常停止: %s", e)
            self._stop("abnormal", str(e))
        except Exception as e:  # noqa: BLE001
            self.log.exception("想定外のエラー")
            self._stop("abnormal", f"想定外のエラー: {type(e).__name__}: {e}")

    def _cycle(self) -> None:
        st = self.state
        cycle = st.cycle + 1
        entry: dict[str, Any] = {"type": "cycle", "cycle": cycle, "started_at": now_iso()}
        before = self._changed_paths()
        decision, detail = self._decide(cycle)
        self._after_manager(cycle, entry, before)
        report = ""
        if decision is None:
            entry.update(task=None, result="manager_failed", detail=detail)
        else:
            if decision.suggested_stop:
                self.log.info("サイクル %d: Manager が研究の終了を提案しましたが、続けます", cycle)
            entry.update(
                task=decision.task(),
                evaluation_of_previous=decision.evaluation,
                manager_suggested_stop=decision.suggested_stop,
            )
            if decision.request_to_user:
                entry["request_to_user"] = decision.request_to_user
                self.log.info("サイクル %d: Manager から利用者への相談があります: %s", cycle, clip(decision.request_to_user, 200))
            prompt = render(
                "worker.md",
                header=header(st.name, cycle, "worker", "task"),
                cycle=cycle,
                title=decision.title,
                worktree=self.wt,
                branch=st.branch,
                max_file_mb=f"{self.s.max_file_size_mb:g}",
                task_timeout=fmt_duration(self.s.task_timeout_s),
                instructions=decision.instructions,
                success_criteria=decision.success_criteria or "（指定なし。指示の内容が終われば完了）",
                objective=self.rlog.objective().strip() or "（なし）",
                disk=self._disk_text(),
                research_started=str(st.created_at)[:16].replace("T", " "),
                file_rules=self._file_rules(),
            )
            extra = {"task": decision.task(), "evaluation_of_previous": decision.evaluation, "cycle_started_at": entry["started_at"]}
            if decision.request_to_user:
                extra["request_to_user"] = decision.request_to_user
            result, report = self._run_turn("worker", cycle, decision.title, prompt, self.s.task_timeout_s, extra)
            entry.update(result=result, report=clip_tail(report, 20000))
        entry["ended_at"] = now_iso()
        title = decision.title if decision else "Manager の判断に失敗"
        self._commit_cycle(entry, title, report, has_task=decision is not None, final=self._final_reply if decision else "")

    def _commit_cycle(
        self, entry: dict[str, Any], title: str, report: str, has_task: bool, count_failure: bool = True, final: str = ""
    ) -> None:
        """サイクルの記録と変更をコミットし、状態を進める。final は Worker の最後のメッセージ（タスクが終わったときだけ使う）。"""
        st = self.state
        cycle = int(entry["cycle"])
        problems = self._safety()
        if problems:
            self._uncommitted.append(entry)
            raise AbnormalStop("Git の安全確認に引っかかりました: " + " / ".join(problems))
        restored = self._guard_files()
        if restored:
            entry["restored_files"] = restored
        try:
            entry["skipped_files"] = stage_all(self.wt, self._max_bytes())
            if entry["skipped_files"]:
                self.log.warning("大きすぎるのでコミットしなかったファイル: %s", ", ".join(entry["skipped_files"]))
            self.rlog.append(entry)
            stage_all(self.wt, self._max_bytes())
            sha = commit_staged(self.wt, f"[research-auto] {st.name} サイクル {cycle}: {clip(title, 60)}")
        except GitError as e:
            raise AbnormalStop(f"コミットに失敗しました: {e}") from e

        st.cycle = cycle
        ok = entry["result"] == "done"
        if count_failure:
            st.consecutive_failures = 0 if ok else st.consecutive_failures + 1
        if has_task:
            st.last_report = clip_tail(report_for_manager(report, final if ok else ""), 8000) or "（報告なし）"
            st.last_diff = change_summary(self.wt, sha) if sha else "（変更なし）"
        self.save()
        self.log.info("サイクル %d が終わりました: %s（コミット %s）", cycle, RESULT_JA.get(entry["result"]), (sha or "なし")[:10])
        if st.consecutive_failures >= self.s.max_consecutive_failures:
            raise AbnormalStop(
                f"{st.consecutive_failures} 回続けて失敗しました（最後はサイクル {cycle}: {RESULT_JA.get(entry['result'])}）"
            )

    def _summary_cycle(self) -> None:
        """止める前に、Worker にここまでの成果のまとめを書かせる（stop --summary）。

        Manager は通さず、決まった指示（summary.md）を Worker に送る。Manager に渡す直前の報告（last_report）は、
        研究のタスクの報告のままにする（再開したとき、Manager が研究の続きを評価できるように）。
        """
        st = self.state
        cycle = st.cycle + 1
        started = now_iso()
        rel = f"{self.rlog.rel}/reports/{datetime.now().strftime('%Y%m%d-%H%M%S')}-summary.md"
        path = self.wt / rel
        title = "ここまでの成果のまとめ"
        task = {
            "title": title,
            "instructions": f"（research-auto の決まった指示）新しい実験はせず、ここまでの成果を {rel} にまとめる",
            "success_criteria": f"{rel} にまとめがある",
        }
        prompt = render(
            "summary.md",
            header=header(st.name, cycle, "worker", "summary"),
            cycle=cycle,
            worktree=self.wt,
            branch=st.branch,
            summary_path=rel,
            task_timeout=fmt_duration(self.s.task_timeout_s),
            history=format_history(self.rlog.entries(), 50, f"{self.rlog.rel}/journal.jsonl"),
            objective=self.rlog.objective().strip() or "（なし）",
            disk=self._disk_text(),
            log_dir=self.rlog.rel,
            reading_extra=self._reading_extra(),
        )
        self.log.info("サイクル %d: 止める前に、Worker に成果のまとめを書かせます（%s）", cycle, rel)
        extra = {"task": task, "summary": True, "cycle_started_at": started}
        result, report = self._run_turn("worker", cycle, title, prompt, self.s.task_timeout_s, extra)
        entry: dict[str, Any] = {"type": "cycle", "cycle": cycle, "kind": "summary", "started_at": started, "task": task}
        entry.update(result=result, report=clip_tail(report, 20000))
        if path.is_file():
            entry["summary_path"] = rel
            st.summary_path = str(path)
        else:
            entry["detail"] = f"まとめのファイル（{rel}）が書かれていません"
            self.log.warning("サイクル %d: %s", cycle, entry["detail"])
        entry["ended_at"] = now_iso()
        # この後すぐ止めるので、失敗しても続けての失敗には数えない
        self._commit_cycle(entry, title, report, has_task=False, count_failure=False)

    # --- 確定 ------------------------------------------------------------------

    def _conclude_prompt(self, cycle: int) -> str:
        st = self.state
        conc = self.conclusions_rel
        exists = self._own_conclusions_exists()
        entries = self.rlog.entries()
        return render(
            "conclude.md",
            header=header(st.name, cycle, "manager", "conclude"),
            cycle=cycle,
            name=st.name,
            now=now_iso()[:16].replace("T", " "),
            worktree=self.wt,
            branch=st.branch,
            log_dir=self.rlog.rel,
            conclusions_path=conc,
            conclusions_name=PurePosixPath(conc).name,
            conclusions_state="前に確定した内容があります。消さずに更新してください" if exists else "まだありません。新しく作ってください",
            status_path=self.status_rel,
            others="\n".join(f"- {self._dated(p)}" for p in self._confirmed_files()) or "（ありません）",
            objective=self.rlog.objective().strip() or "（なし）",
            history=format_history(entries, 50, f"{self.rlog.rel}/journal.jsonl"),
            directions=format_directions(entries, set()),
        )

    def _conclude_step(self, via: str) -> bool:
        """Manager に確定版を書かせ、確定版と研究の状況のファイルだけをコミットする。確定できたら True。

        via は "reserved"（conclude の予約）、"stop"（stop --conclude）、"stopped"（止まっているセッションの conclude）。
        """
        st = self.state
        cycle = st.cycle
        token = (st.concluding or {}).get("requested_at") if via == "stopped" else self.store.conclude_token()
        if not self.conclusions_rel:
            self.log.warning("設定の conclusions_file が空なので、確定の指示は取り消します")
            st.concluding = None
            self.save()
            self.store.clear_conclude(token)
            return False
        started = now_iso()
        st.concluding = {"requested_at": token, "started_at": started, "cycle": cycle, "via": via}
        self.save()
        before = sorted(self._changed_paths())
        prompt = self._conclude_prompt(cycle)
        self.log.info("サイクル %d までの確定版を、Manager に書かせます（%s）", cycle, self.conclusions_rel)
        extra = {"conclude": True, "via": via, "token": token, "conclude_before": before, "cycle_started_at": started}
        result, reply = self._run_turn("manager", cycle, CONCLUDE_TITLE, prompt, self.s.manager_timeout_s, extra)
        return self._conclude_finish({"cycle": cycle, **extra}, result, reply)

    def _conclude_finish(self, task: dict[str, Any], result: str, reply: str, reason: str = "") -> bool:
        """確定のターンの後: 確定版と研究の状況のファイルだけをコミットし、journal に記録する。確定できたら True。

        確定版が書き換えられていなければ失敗として記録し、コミットしない（2 つのファイルの書きかけは元に戻す）。
        Manager がほかに変えたファイルは記録するだけで、戻さない（確定版のファイルは元に戻す）。
        """
        st = self.state
        cycle = int(task.get("cycle", st.cycle))
        conc, status = self.conclusions_rel, self.status_rel
        entry: dict[str, Any] = {
            "type": "conclude",
            "cycle": cycle,
            "via": task.get("via"),
            "started_at": task.get("cycle_started_at") or task.get("started_at"),
            "result": result,
            "conclusions_path": conc,
            "status_path": status,
        }
        before = set(task.get("conclude_before") or [])
        others = sorted(p for p in self._changed_paths() - before if p not in (conc, status))
        restored: list[str] = []
        sha = None
        detail = reason
        problems = self._safety()
        if problems:
            detail = "Git の安全確認に引っかかったので、コミットしていません: " + " / ".join(problems)
        else:
            restored = self._guard_files(conclude=True)
            try:
                changed = changed_from_head(self.wt, conc)
            except GitError:
                changed = False
            if not detail and result != "done":
                detail = f"Manager のターンが{RESULT_JA.get(result, result)}: {clip(reply, 300)}"
            if not detail and not changed:
                detail = f"確定版のファイル（{conc}）が書き換えられていません"
            if not detail:
                try:
                    sha = commit_paths(self.wt, f"[research-auto] {st.name}: 確定（サイクル {cycle} まで）", [p for p in (conc, status) if p])
                except GitError as e:
                    detail = f"確定版のコミットに失敗しました: {e}"
                if sha is None and not detail:
                    detail = "コミットする変更がありませんでした"
            if sha is None:
                # 確定できなかったので、確定版と研究の状況のファイルの書きかけを元に戻す
                restored += [p for p in self._guard_files() if p not in restored]
        entry.update(ok=sha is not None, ended_at=now_iso(), report=clip_tail(reply, 20000))
        if sha:
            entry["commit"] = sha
            try:
                entry["changed_files"] = commit_files(self.wt, sha)
            except GitError:
                entry["changed_files"] = [conc]
        if detail:
            entry["detail"] = detail
        if restored:
            entry["restored_files"] = restored
        others = [p for p in others if p not in restored]
        if others:
            entry["manager_other_changes"] = others
            self.log.warning("確定のターンで、Manager が確定版と研究の状況のファイル以外を変えました: %s", ", ".join(others))
        self.rlog.append(entry)
        if not problems:
            try:
                commit_paths(self.wt, f"[research-auto] {st.name}: 確定の記録（サイクル {cycle} まで）", [f"{self.rlog.rel}/journal.jsonl"])
            except GitError as e:
                self.log.warning("確定の記録をコミットできませんでした（次のコミットに入ります）: %s", e)
        st.concluding = None
        st.last_conclude = {
            "at": entry["ended_at"],
            "cycle": cycle,
            "ok": sha is not None,
            "path": str(self.wt / conc),
            "commit": sha,
            "detail": detail or None,
            "requested_at": task.get("token"),
        }
        self.save()
        self.store.clear_conclude(task.get("token"))
        if sha:
            self.log.info("サイクル %d までを確定しました（%s、コミット %s）", cycle, conc, sha[:10])
        else:
            self.log.warning("サイクル %d までの確定に失敗しました: %s", cycle, detail)
        return sha is not None

    def run_conclude_only(self) -> bool:
        """止まっているセッションで、確定だけをする（research-auto conclude のジョブ）。セッションは止まったまま。"""
        st = self.state
        self.log.info("止まっているセッション %s の確定版を書きます（サイクル %d まで）", st.name, st.cycle)
        try:
            self._check_disk()
            return self._conclude_step("stopped")
        except StopRequested:
            return self._conclude_aborted("止める指示（シグナル）を受けたので、途中でやめました")
        except (AbnormalStop, StopUnconfirmed) as e:
            return self._conclude_aborted(str(e))
        except Exception as e:  # noqa: BLE001
            self.log.exception("確定の処理で想定外のエラーが起きました")
            return self._conclude_aborted(f"想定外のエラー: {type(e).__name__}: {e}")

    def _conclude_aborted(self, reason: str) -> bool:
        """止まっているセッションの確定が途中で終わったとき。Manager のターンを止めたことを確かめてから記録する。"""
        st = self.state
        task = st.current_task
        if task:
            if not self._interrupt_and_confirm(task):
                st.last_error = (
                    f"確定の Manager のターンが止まったことを確認できていません（{reason}）。"
                    "Orca でチャットを確かめてから、もう一度 conclude か resume を実行してください"
                )
                st.last_conclude = {
                    "at": now_iso(), "cycle": st.cycle, "ok": False, "detail": st.last_error,
                    "requested_at": (st.concluding or {}).get("requested_at"),
                }
                self.save()
                self.log.error("%s", st.last_error)
                return False
            reply = self._safe_reply(self.agents[task["role"]], task["turn_id"])
            self._clear_task()
            return self._conclude_finish(task, "failed", reply, reason=reason)
        token = (st.concluding or {}).get("requested_at")
        return self._conclude_finish({"cycle": st.cycle, "via": "stopped", "token": token}, "failed", "", reason=reason)

    def _adopt_task(self) -> None:
        """前の Controller が落ちたときに実行中だったタスクを引き継ぎ、終わるのを待つ。"""
        st = self.state
        task = st.current_task
        assert task is not None
        role = task["role"]
        cycle = int(task.get("cycle") or st.cycle + 1)
        self.log.info("サイクル %d の %s「%s」を引き継いで、終わるのを待ちます", cycle, ROLE_JA[role], clip(task.get("title"), 60))
        timeout = self.s.task_timeout_s if role == "worker" else self.s.manager_timeout_s
        result, reply = self._await_turn(role, cycle, timeout)
        if task.get("conclude"):
            # 確定のターン: 終わった返答を取り込み、確定版と研究の状況のファイルをコミットする
            self._conclude_finish(task, result, reply)
            return
        if role != "worker" or not task.get("task"):
            self.log.info("引き継いだ %s のターンが終わりました（%s）。次のタスクは決め直します", ROLE_JA[role], RESULT_JA.get(result, result))
            return
        entry: dict[str, Any] = {
            "type": "cycle",
            "cycle": cycle,
            "started_at": task.get("cycle_started_at") or task.get("started_at"),
            "task": task["task"],
            "evaluation_of_previous": task.get("evaluation_of_previous", ""),
        }
        if task.get("request_to_user"):
            entry["request_to_user"] = task["request_to_user"]
        entry.update(result=result, report=clip_tail(reply, 20000), ended_at=now_iso(), adopted=True)
        self._commit_cycle(entry, str(task.get("title") or ""), reply, has_task=True, final=self._final_reply)

    def _take_directions(self) -> set[int]:
        """利用者の新しい方針の指示を journal に記録し、その番号を返す（コミットはサイクルの終わりにまとめて）。"""
        st = self.state
        new = [d for d in self.store.directions() if int(d.get("id", 0)) > st.directions_seen]
        for d in new:
            self.rlog.append({"type": "event", "event": "direction", "id": d["id"], "at": d.get("at"), "text": d.get("text", "")})
            self.log.info("利用者の方針の指示 %d を Manager に伝えます: %s", d["id"], clip(d.get("text"), 100))
        if new:
            st.directions_seen = int(new[-1]["id"])
            self.save()
        return {int(d["id"]) for d in new}

    def _decide(self, cycle: int) -> tuple[Decision | None, str]:
        st = self.state
        new_directions = self._take_directions()
        entries = self.rlog.entries()
        prompt = render(
            "manager.md",
            header=header(st.name, cycle, "manager", "decide"),
            cycle=cycle,
            task_timeout=fmt_duration(self.s.task_timeout_s),
            objective=self.rlog.objective().strip() or "（なし）",
            worktree=self.wt,
            branch=st.branch,
            history=format_history(entries, self.s.history_cycles, f"{self.rlog.rel}/journal.jsonl", latest_report_shown=True),
            directions=format_directions(entries, new_directions),
            edit_rule=self._edit_rule(),
            log_dir=self.rlog.rel,
            status_section=self._status_section(),
            last_report=clip_tail(st.last_report, 6000) or "（なし）",
            last_diff=st.last_diff or "（なし）",
            disk=self._disk_text(),
        )
        result, reply = self._run_turn("manager", cycle, "次のタスクの決定", prompt, self.s.manager_timeout_s)
        if result != "done":
            return None, f"Manager のターンが{RESULT_JA.get(result, result)}: {clip(reply, 300)}"
        try:
            return parse_decision(reply), ""
        except DecisionError as e:
            error = str(e)
            self.log.warning("サイクル %d: Manager の返答を読めませんでした（%s）。書き直しを頼みます", cycle, error)
        retry = render("manager_retry.md", header=header(st.name, cycle, "manager", "retry"), error=error)
        result, reply = self._run_turn("manager", cycle, "次のタスクの決定（書き直し）", retry, self.s.manager_timeout_s)
        if result != "done":
            return None, f"Manager のターンが{RESULT_JA.get(result, result)}: {clip(reply, 300)}"
        try:
            return parse_decision(reply), ""
        except DecisionError as e2:
            self.log.error("サイクル %d: 書き直しの返答も読めませんでした（%s）", cycle, e2)
            return None, f"Manager の返答から次のタスクを読み取れませんでした: {e2}"

    def _run_turn(
        self,
        role: str,
        cycle: int,
        title: str,
        prompt: str,
        timeout_s: float,
        extra: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """1 ターンを実行する。("done" | "failed" | "timeout", 返答) を返す。"""
        agent = self.agents[role]
        st = self.state
        try:
            turn_id = agent.start_turn(prompt)
        except AgentError as e:
            self.log.error("サイクル %d: %s に指示を送れませんでした: %s", cycle, ROLE_JA[role], e)
            return "failed", f"指示を送れませんでした: {e}"
        st.current_task = {"role": role, "turn_id": turn_id, "cycle": cycle, "title": title, "started_at": now_iso(), **(extra or {})}
        st.attention = None
        self.save()
        self.log.info("サイクル %d: %s に「%s」を送りました（%s）", cycle, ROLE_JA[role], title, agent.describe())
        return self._await_turn(role, cycle, timeout_s)

    def _await_turn(self, role: str, cycle: int, timeout_s: float) -> tuple[str, str]:
        """state.current_task のターンが終わるまで待つ。("done" | "failed" | "timeout", 返答) を返す。

        人の操作待ちと、AI の利用上限で止まっている時間は、上限時間に数えない。
        """
        agent = self.agents[role]
        st = self.state
        task = st.current_task
        assert task is not None
        self._final_reply = ""
        running = 0.0
        errors = 0
        limited_since: float | None = None
        last_continue: float | None = None
        while True:
            if self.stop_requested():
                raise StopRequested()
            self._check_disk()
            turn_id = task["turn_id"]
            wait = max(0.05, min(self.s.poll_interval_s, timeout_s - running))
            t0 = time.monotonic()
            try:
                ts = agent.wait_turn(turn_id, wait)
            except AgentError as e:
                ts = TurnState(TurnStatus.UNKNOWN, str(e))
            elapsed = time.monotonic() - t0
            if ts.status == TurnStatus.UNKNOWN:
                errors += 1
                self.log.warning("サイクル %d: %s の状態を取得できません（%d 回目）: %s", cycle, ROLE_JA[role], errors, ts.detail)
                if errors >= self.s.agent_retries:
                    raise AbnormalStop(f"{ROLE_JA[role]} の状態を取得できません: {ts.detail}")
                time.sleep(min(self.s.agent_retry_backoff_s, 60))
                continue
            errors = 0
            if ts.status in (TurnStatus.RUNNING, TurnStatus.NEEDS_HUMAN, TurnStatus.LIMITED) and elapsed < wait:
                # 待った相手のターンはもう終わっていて、すぐに返ってきた（Orca の自動再開を見ているときなど）
                time.sleep(wait - elapsed)
                elapsed = wait
            if ts.status == TurnStatus.LIMITED:
                now = time.time()
                resets = _iso(ts.resets_at)
                if limited_since is None:
                    limited_since = now
                    task["usage_limit"] = {"since": now_iso(), "resets_at": resets}
                    self.save()
                    self.log.warning(
                        "サイクル %d: %s が AI の利用上限に達しました（戻る見込み: %s）。上限が戻って続きが始まるのを待ちます",
                        cycle, ROLE_JA[role], resets or "不明",
                    )
                elif (task.get("usage_limit") or {}).get("resets_at") != resets:
                    task["usage_limit"] = {**(task.get("usage_limit") or {}), "resets_at": resets}
                    self.save()
                if ts.resets_at is not None:
                    # 戻る時刻から grace 秒たっても続きが始まらなければ指示する。その後も始まらなければ同じ間隔で
                    due = now >= ts.resets_at + self.s.usage_limit_grace_s
                    gap = max(self.s.usage_limit_grace_s, 60.0)
                else:
                    # 戻る時刻が分からない（Claude の記録に残らなかったなど）: retry 秒ごとに試す
                    due = now - limited_since >= self.s.usage_limit_retry_s
                    gap = self.s.usage_limit_retry_s
                if due and (last_continue is None or now - last_continue >= gap):
                    last_continue = now
                    self._send_continue(role, cycle)
                    continue
                if self.s.usage_limit_max_wait_s and now - limited_since >= self.s.usage_limit_max_wait_s:
                    raise AbnormalStop(
                        f"サイクル {cycle} の {ROLE_JA[role]} が AI の利用上限に達し、{fmt_duration(self.s.usage_limit_max_wait_s)} 待っても"
                        f"再開しませんでした（戻る見込み: {resets or '不明'}）。上限が戻ってから resume してください"
                    )
                continue
            if limited_since is not None:
                limited_since = None
                task.pop("usage_limit", None)
                self.save()
                self.log.info("サイクル %d: %s が利用上限から戻り、続きを実行しています", cycle, ROLE_JA[role])
            if ts.status == TurnStatus.NEEDS_HUMAN:
                # 人の操作待ちは止めずに待つ。上限時間にも数えない
                if not st.attention:
                    st.attention = f"サイクル {cycle} の {ROLE_JA[role]} が人の操作を待っています（{ts.detail or '権限の確認など'}）"
                    self.save()
                    self.log.warning("%s", st.attention)
                continue
            if st.attention:
                st.attention = None
                self.save()
            if ts.status == TurnStatus.DONE:
                reply = self._safe_reply(agent, turn_id)
                if role == "worker":
                    self._final_reply = self._safe_final(agent, turn_id)
                self._clear_task()
                return "done", reply
            if ts.status == TurnStatus.FAILED:
                reply = self._safe_reply(agent, turn_id)
                self._clear_task()
                self.log.warning("サイクル %d: %s が失敗しました: %s", cycle, ROLE_JA[role], ts.detail)
                return "failed", "\n".join(x for x in (ts.detail, reply) if x)
            running += elapsed
            if running >= timeout_s:
                self.log.warning("サイクル %d: %s が上限時間（%s）を超えたので止めます", cycle, ROLE_JA[role], fmt_duration(timeout_s))
                if self._interrupt_and_confirm(task):
                    reply = self._safe_reply(agent, task["turn_id"])
                    self._clear_task()
                    return "timeout", reply
                raise StopUnconfirmed(
                    f"サイクル {cycle} の {ROLE_JA[role]} が上限時間を超えたので止めようとしましたが、止まったことを確認できませんでした"
                )

    def _send_continue(self, role: str, cycle: int) -> None:
        """利用上限が戻ったのに続きが始まらないので、research-auto から続きを指示する。"""
        st = self.state
        task = st.current_task
        assert task is not None
        message = render("continue.md", header=header(st.name, cycle, role, "continue"), cycle=cycle)
        try:
            task["turn_id"] = self.agents[role].continue_turn(task["turn_id"], message)
        except AgentError as e:
            self.log.warning("サイクル %d: %s に続きを指示できませんでした: %s", cycle, ROLE_JA[role], e)
            return
        task["continued"] = int(task.get("continued", 0)) + 1
        self.save()
        self.log.info("サイクル %d: 利用上限が戻ったはずなのに続きが始まらないので、%s に続きを指示しました", cycle, ROLE_JA[role])

    def _interrupt_and_confirm(self, task: dict[str, Any]) -> bool:
        """停止の指示を送り、stop_grace_s の間に止まったことを確かめる。"""
        agent = self.agents[task["role"]]
        message = render("stop.md", header=header(self.state.name, int(task.get("cycle", 0)), task["role"], "stop"))
        try:
            agent.interrupt(task["turn_id"], message)
            self.log.info("%s に停止の指示を送りました", ROLE_JA[task["role"]])
        except AgentError as e:
            self.log.warning("停止の指示を送れませんでした: %s", e)
        deadline = time.monotonic() + self.s.stop_grace_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                ts = agent.wait_turn(task["turn_id"], max(0.05, min(self.s.poll_interval_s, remaining)))
            except AgentError as e:
                self.log.warning("停止の確認中に状態を取得できません: %s", e)
                time.sleep(min(1.0, max(0.0, remaining)))
                continue
            if ts.status in (TurnStatus.DONE, TurnStatus.FAILED, TurnStatus.LIMITED):
                # 利用上限で止まっているタスクも、動いてはいない
                note = "（利用上限で止まっています）" if ts.status == TurnStatus.LIMITED else ""
                self.log.info("%s が止まったことを確認しました%s", ROLE_JA[task["role"]], note)
                return True
        self.log.error("%s が止まったことを、%s 待っても確認できませんでした", ROLE_JA[task["role"]], fmt_duration(self.s.stop_grace_s))
        return False

    # --- 停止 ------------------------------------------------------------------

    def _stop(self, kind: str, reason: str) -> None:
        st = self.state
        st.status = STOPPING
        st.stop_kind = kind
        st.stop_reason = reason
        self.save()
        try:
            if st.current_task and not self._interrupt_and_confirm(st.current_task):
                self._mark_unconfirmed()
                return
            self.finalize()
        except Exception as e:  # noqa: BLE001
            self.log.exception("停止処理でエラーが起きました")
            st.last_error = f"停止処理でエラー: {type(e).__name__}: {e}"
            if st.current_task:
                st.status = STOP_UNCONFIRMED
            else:
                st.status = FAILED
                st.stop_kind = "abnormal"
            self.save()

    def _mark_unconfirmed(self) -> None:
        """止まったことを確認できない。成果を確定せず、記録だけを研究ブランチの外に残す。"""
        st = self.state
        task = st.current_task or {}
        try:
            changes = status_lines(self.wt)
        except GitError as e:
            changes = [f"（取得できません: {e}）"]
        note = "\n".join(
            [
                f"# 停止を確認できていません: {st.name}",
                "",
                f"- 日時: {now_iso()}",
                f"- 理由: {st.stop_reason}",
                f"- 止まっていないタスク: サイクル {task.get('cycle')} の {ROLE_JA.get(task.get('role', ''), task.get('role'))}"
                f"「{task.get('title')}」（開始 {task.get('started_at')}、ターン `{task.get('turn_id')}`）",
                f"- Worktree: `{self.wt}`",
                "",
                "成果の確定（コミットとまとめ）も Resume もしていません。タスクがまだファイルを書き換えている可能性があります。",
                "",
                "## コミットしていない変更",
                "",
                "```",
                "\n".join(changes) or "（なし）",
                "```",
                "",
                "## この後の手順",
                "",
                "1. Orca などで、このタスクが止まったことを確かめてください。",
                f"2. `research-auto finalize {st.name}` を実行すると、止まったことを確かめ直してから成果を確定します。",
                f"3. 自動で確かめられないときは、ご自身で止まったことを確かめたうえで `research-auto finalize {st.name} --confirmed` を実行してください。",
                "",
            ]
        )
        self.store.unconfirmed_note_path.write_text(note, encoding="utf-8")
        st.status = STOP_UNCONFIRMED
        st.last_error = "タスクが止まったことを確認できていません。成果は未確定です"
        st.pid = None
        self.save()
        self.store.clear_stop()
        self.log.error("停止を確認できていません。成果は確定していません（%s）", self.store.unconfirmed_note_path)

    def finalize(self) -> None:
        """タスクが止まったことを確認した後の処理: WIP コミット、まとめ、状態の確定。"""
        st = self.state
        kind = st.stop_kind or "abnormal"
        reason = st.stop_reason or "（理由なし）"
        task = st.current_task
        interrupted = None
        if task:
            partial = self._safe_reply(self.agents[task["role"]], task["turn_id"])
            interrupted = {k: task.get(k) for k in ("role", "cycle", "title", "started_at")}
            interrupted["partial_report"] = clip_tail(partial, 8000)
        problems = self._safety()
        filename = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{'stopped' if kind == 'user' and not problems else 'failed'}.md"
        # 確定の予約が残っていれば、すぐに止めたので確定していない
        conclude_dropped = self.store.conclude_requested()
        st.concluding = None
        common = dict(
            state=st, objective=self.rlog.objective(), interrupted=interrupted, generated_at=now_iso(), summary_path=st.summary_path,
            status_path=self._status_path(), conclusions_path=self._conclusions_path(), conclude_dropped=conclude_dropped,
        )
        if problems:
            kind = "abnormal"
            report = build_report(
                **common, entries=self.rlog.entries() + self._uncommitted, kind=kind, reason=reason,
                wip_commit=None, commits=[], diffstat="", unsafe_problems=problems,
            )
            path = self.store.dir / filename
            path.write_text(report, encoding="utf-8")
        else:
            wip = None
            try:
                # 途中で止めた Manager の書きかけと、Worker が書き換えたものは、成果に入れない
                restored = self._guard_files()
                if has_changes(self.wt):
                    stage_all(self.wt, self._max_bytes())
                    wip = commit_staged(self.wt, f"[research-auto] {st.name}: 停止時点の作業（WIP）")
                event = {"type": "event", "event": "stop", "kind": kind, "reason": reason, "wip_commit": wip}
                if restored:
                    event["restored_files"] = restored
                if conclude_dropped:
                    event["conclude_dropped"] = True
                if interrupted:
                    event["interrupted_task"] = {k: interrupted[k] for k in ("role", "cycle", "title", "started_at")}
                    event["partial_report"] = interrupted["partial_report"]
                self.rlog.append(event)
                report = build_report(
                    **common, entries=self.rlog.entries(), kind=kind, reason=reason, wip_commit=wip,
                    commits=log_oneline(self.wt, st.run_start_commit), diffstat=diff_stat(self.wt, st.run_start_commit),
                    unsafe_problems=[],
                )
                path = self.rlog.write_report(filename, report)
                stage_all(self.wt, self._max_bytes())
                commit_staged(self.wt, f"[research-auto] {st.name}: 停止報告（{'正常停止' if kind == 'user' else '異常停止'}）")
            except GitError as e:
                self.log.error("停止処理のコミットに失敗しました: %s", e)
                kind = "abnormal"
                reason = f"{reason} / 停止処理のコミットに失敗: {e}"
                report = build_report(
                    **common, entries=self.rlog.entries(), kind=kind, reason=reason, wip_commit=wip,
                    commits=[], diffstat="", unsafe_problems=[f"停止処理のコミットに失敗しました: {e}"],
                )
                path = self.store.dir / filename
                path.write_text(report, encoding="utf-8")
        st.status = STOPPED if kind == "user" else FAILED
        st.stop_kind = kind
        st.stop_reason = reason
        st.current_task = None
        st.attention = None
        st.pid = None
        st.last_report_path = str(path)
        if kind != "user":
            st.last_error = reason
        self.save()
        self.store.clear_stop()
        self.store.clear_conclude()
        self.store.unconfirmed_note_path.unlink(missing_ok=True)
        self.log.info("止まりました（%s）。まとめ: %s", "正常停止" if kind == "user" else "異常停止", path)

    # --- Controller が落ちた後 ----------------------------------------------------

    def recover_after_crash(self) -> str:
        """落ちる前に実行していたタスクを確かめる。

        返す値:
          "none"         実行中のタスクはなかった
          "ingested"     タスクは終わっていたので、サイクルとして取り込んだ
          "concluded"    確定のターンが終わっていたので、取り込んだ（確定版をコミットしたか、失敗として記録した）
          "adopt"        タスクはまだ終わっていない（実行中、人の操作待ち、利用上限）。次のループで引き継いで待つ
          "unconfirmed"  状態を確かめられない。stop_unconfirmed にした
        """
        st = self.state
        task = st.current_task
        if not task:
            return "none"
        agent = self.agents[task["role"]]
        try:
            ts = agent.wait_turn(task["turn_id"], 1)
        except AgentError as e:
            ts = TurnState(TurnStatus.UNKNOWN, str(e))
        if ts.status in (TurnStatus.RUNNING, TurnStatus.NEEDS_HUMAN, TurnStatus.LIMITED):
            self.log.info(
                "Controller が落ちていた間のタスク（サイクル %s の %s）はまだ終わっていないので、引き継ぎます（%s）",
                task.get("cycle"), ROLE_JA.get(task["role"], task["role"]), ts.status.value,
            )
            return "adopt"
        if ts.status not in (TurnStatus.DONE, TurnStatus.FAILED):
            st.stop_kind = "abnormal"
            st.stop_reason = f"Controller が落ちていた間のタスクの状態を確かめられません（{ts.detail or ts.status.value}）"
            self._mark_unconfirmed()
            return "unconfirmed"
        if task.get("conclude"):
            reply = self._safe_reply(agent, task["turn_id"])
            st.current_task = None
            self._conclude_finish(task, "done" if ts.status == TurnStatus.DONE else "failed", reply)
            return "concluded"
        if task["role"] == "worker" and task.get("task"):
            reply = self._safe_reply(agent, task["turn_id"])
            cycle = int(task["cycle"])
            result = "done" if ts.status == TurnStatus.DONE else "failed"
            entry = {
                "type": "cycle",
                "cycle": cycle,
                "started_at": task.get("cycle_started_at") or task.get("started_at"),
                "task": task["task"],
                "evaluation_of_previous": task.get("evaluation_of_previous", ""),
                "result": result,
                "report": clip_tail(reply, 20000),
                "ended_at": now_iso(),
                "recovered": True,
            }
            if task.get("request_to_user"):
                entry["request_to_user"] = task["request_to_user"]
            restored = self._guard_files()
            if restored:
                entry["restored_files"] = restored
            entry["skipped_files"] = stage_all(self.wt, self._max_bytes())
            self.rlog.append(entry)
            stage_all(self.wt, self._max_bytes())
            sha = commit_staged(self.wt, f"[research-auto] {st.name} サイクル {cycle}: {clip(task['title'], 40)}（Controller の停止中に終わった作業）")
            st.cycle = max(st.cycle, cycle)
            final = self._safe_final(agent, task["turn_id"]) if result == "done" else ""
            st.last_report = clip_tail(report_for_manager(reply, final), 8000) or "（報告なし）"
            st.last_diff = change_summary(self.wt, sha) if sha else "（変更なし）"
            self.log.info("Controller が落ちていた間に終わったサイクル %d を取り込みました（%s）", cycle, RESULT_JA.get(result))
        st.current_task = None
        self.save()
        return "ingested"


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
