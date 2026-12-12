"""停止時のまとめ（Markdown）。AI を使わず、記録から機械的に組み立てる。"""

from __future__ import annotations

from typing import Any

from .prompts import RESULT_JA
from .state import SessionState
from .util import clip

KIND_JA = {"user": "正常停止（利用者の Stop 指示）", "abnormal": "異常停止"}


def _quote(text: str) -> list[str]:
    return ["> " + line if line else ">" for line in text.splitlines()] or [">"]


def build_report(
    *,
    state: SessionState,
    objective: str,
    entries: list[dict[str, Any]],
    kind: str,
    reason: str,
    interrupted: dict[str, Any] | None,
    wip_commit: str | None,
    commits: list[str],
    diffstat: str,
    unsafe_problems: list[str],
    generated_at: str,
    summary_path: str | None = None,
    status_path: str | None = None,
    conclusions_path: str | None = None,
    conclude_dropped: bool = False,
) -> str:
    run_cycles = [e for e in entries if e.get("type") == "cycle" and int(e.get("cycle", 0)) > state.run_start_cycle]
    # このランの確定（最後の開始か再開より後の記録）
    starts = [i for i, e in enumerate(entries) if e.get("event") in ("start", "resume")]
    run_concludes = [e for e in entries[(starts[-1] if starts else 0):] if e.get("type") == "conclude"]
    evaluations = {
        int(e["cycle"]) - 1: e["evaluation_of_previous"]
        for e in entries
        if e.get("type") == "cycle" and e.get("evaluation_of_previous")
    }
    lines = [f"# 研究の停止報告: {state.name}", ""]
    lines += [
        f"- 停止の種類: {KIND_JA.get(kind, kind)}",
        f"- 理由: {reason}",
        f"- このランの期間: {state.run_started_at} 〜 {generated_at}",
        f"- ブランチ: `{state.branch}`（起点 `{state.base_ref}` = `{state.base_commit[:10]}`）",
        f"- Worktree: `{state.worktree_path}`",
    ]
    if run_cycles:
        lines.append(f"- このランのサイクル: {run_cycles[0]['cycle']}〜{run_cycles[-1]['cycle']}（{len(run_cycles)} 件、通算 {state.cycle}）")
    else:
        lines.append(f"- このランで終わったサイクル: なし（通算 {state.cycle}）")
    lines.append(f"- このランで増えたコミット: {len(commits)} 件")
    if summary_path:
        lines.append(f"- 成果のまとめ（止める前に Worker が書いたもの）: `{summary_path}`")
    if status_path:
        lines.append(f"- 研究の状況（Manager が毎サイクル更新しているもの）: `{status_path}`")
    if conclusions_path:
        last = state.last_conclude or {}
        when = f"（前回の確定: {str(last.get('at'))[:16].replace('T', ' ')}、サイクル {last.get('cycle')} まで）" if last.get("ok") else ""
        lines.append(f"- この研究の確定版（利用者に頼まれて Manager が書いたもの）: `{conclusions_path}`{when}")
    if conclude_dropped:
        lines.append("- 確定の予約がありましたが、すぐに止めたので確定していません（`research-auto conclude` で、止まったまま確定できます）")
    lines += ["", "このブランチは push も main へのマージもしていません。採用するかどうかは利用者が判断してください。", ""]

    if unsafe_problems:
        lines += ["## Git の安全確認に引っかかりました", "", "成果のコミットはしていません。このまとめは研究ブランチの外に保存しています。", ""]
        lines += [f"- {p}" for p in unsafe_problems] + [""]

    lines += ["## 研究目的", "", clip(objective.strip(), 3000) or "（なし）", ""]

    lines += ["## このランのサイクル", ""]
    if not run_cycles:
        lines += ["（このランで終わったサイクルはありません）", ""]
    for c in run_cycles:
        n = int(c["cycle"])
        task = c.get("task") or {}
        lines += [f"### サイクル {n}: {task.get('title') or '（タスクなし）'}", ""]
        lines.append(f"- 結果: {RESULT_JA.get(c.get('result'), c.get('result'))}")
        if c.get("detail"):
            lines.append(f"- 詳細: {clip(c['detail'], 500)}")
        if c.get("manager_suggested_stop"):
            lines.append("- Manager は研究の終了を提案しましたが、続けました")
        if c.get("request_to_user"):
            lines.append(f"- Manager から利用者への相談: {clip(c['request_to_user'], 800)}")
        if c.get("skipped_files"):
            lines.append(f"- コミットしなかった大きなファイル: {', '.join(c['skipped_files'])}")
        if c.get("commit"):
            lines.append(f"- コミット: `{c['commit'][:10]}`")
        lines.append("")
        if task.get("instructions"):
            lines += ["**指示**", ""] + _quote(clip(task["instructions"], 800)) + [""]
        if c.get("report"):
            lines += ["**Worker の報告**", ""] + _quote(clip(c["report"], 2000)) + [""]
        if n in evaluations:
            lines += ["**評価（次のサイクルの Manager による）**", ""] + _quote(clip(evaluations[n], 1000)) + [""]

    if run_concludes:
        lines += ["## このランの確定", ""]
        for c in run_concludes:
            when = str(c.get("ended_at") or c.get("time") or "")[:16].replace("T", " ")
            if c.get("ok"):
                lines.append(f"- {when}: サイクル {c.get('cycle')} までを確定しました（`{c.get('conclusions_path')}`、コミット `{str(c.get('commit'))[:10]}`）")
            else:
                lines.append(f"- {when}: サイクル {c.get('cycle')} までの確定に失敗しました（{clip(c.get('detail'), 300)}）")
            if c.get("restored_files"):
                lines.append(f"  - 書き換えてはいけないファイルを元に戻しました: {', '.join(c['restored_files'])}")
            if c.get("manager_other_changes"):
                lines.append(f"  - Manager が確定版と研究の状況のファイル以外を変えました: {clip(', '.join(c['manager_other_changes']), 300)}")
        lines.append("")

    lines += ["## 中断したタスク", ""]
    if interrupted:
        lines.append(f"- サイクル {interrupted.get('cycle')} の {interrupted.get('role')}「{interrupted.get('title')}」（開始 {interrupted.get('started_at')}）")
        if interrupted.get("request_to_user"):
            lines.append(f"- Manager から利用者への相談: {clip(interrupted['request_to_user'], 800)}")
        if wip_commit:
            lines.append(f"- 中断した時点の作業は WIP としてコミットしました: `{wip_commit[:10]}`")
        if interrupted.get("partial_report"):
            lines += ["", "**中断時の報告**", ""] + _quote(clip(interrupted["partial_report"], 2000))
        lines.append("")
    else:
        lines += ["（なし）", ""]

    lines += ["## 変更したファイル（このラン）", "", "```", diffstat or "（変更なし）", "```", ""]
    lines += ["## コミット（このラン）", ""]
    lines += [f"- {c}" for c in commits] if commits else ["（なし）"]
    lines += [
        "",
        "## 採用するときの例",
        "",
        "```bash",
        f"git -C {state.repo_path} log --oneline {state.base_commit[:10]}..{state.branch}",
        f"git -C {state.repo_path} diff {state.base_commit[:10]}...{state.branch}",
        f"git -C {state.repo_path} merge --no-ff {state.branch}   # 採用する場合だけ、ご自身で",
        "```",
        "",
    ]
    return "\n".join(lines)
