"""前回の報告の後に増えた研究の進み（research-auto digest）。ResearchBot の毎朝の定期報告に使う。

<home>/sessions/<名前>/digest.json に、どこまで報告したか（journal の行数）と、
報告した「注意が要る状態」（Controller が落ちている、停止を確認できていない、人の操作待ち、異常停止）を覚えておく。

新しい進みとして数えるもの:
  - 前回の報告の後に終わったサイクル
  - 前回の報告の後の確定（research-auto conclude、stop --conclude。失敗も含む）
  - 研究の開始、停止、再開、落ちた後の取り込み
  - 前回の報告と違う「注意が要る状態」（同じ状態が続いているだけなら、2 回目からは数えない）
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .prompts import RESULT_JA
from .util import clip, clip_tail, fmt_duration, now_iso

DIGEST_FILE = "digest.json"
EVENTS = ("start", "stop", "resume", "recovered")
ROLE_JA = {"manager": "Manager", "worker": "Worker"}


@dataclass
class Digest:
    name: str
    text: str
    has_new: bool
    mark: dict[str, Any]


def _hm(iso: str | None) -> str:
    return str(iso or "")[:16].replace("T", " ")


def _took(start: str | None, end: str | None) -> str:
    try:
        return fmt_duration((datetime.fromisoformat(str(end)) - datetime.fromisoformat(str(start))).total_seconds())
    except (TypeError, ValueError):
        return ""


def _quote(text: str) -> list[str]:
    return ["> " + line if line else ">" for line in text.strip().splitlines()] or [">"]


def alert_of(info: dict[str, Any]) -> str | None:
    """利用者に知らせたい、注意が要る状態。なければ None。"""
    if info.get("crashed"):
        return "Controller が落ちています（resume か finalize が要ります）"
    status = info.get("status")
    if status == "stop_unconfirmed":
        return "停止を確認できていません（finalize が要ります）"
    if info.get("attention"):
        return f"人の操作待ち: {info['attention']}"
    if status == "failed":
        return f"異常停止: {info.get('stop_reason') or '理由なし'}"
    return None


def conclude_lines(info: dict[str, Any]) -> list[str]:
    """確定の予約、確定の途中、前回の確定（status、digest で使う）。"""
    lines = []
    concluding = info.get("concluding")
    if concluding and info.get("alive"):
        lines.append(f"- 確定: Manager が確定版を書いています（サイクル {concluding.get('cycle')} まで）")
    elif info.get("conclude_interrupted"):
        lines.append("- 確定: 確定の処理が途中で終わりました（もう一度 conclude を実行するか、resume してください）")
    if info.get("stop_mode") == "conclude" and not concluding:
        lines.append("- 確定の予約: 今のサイクルが終わったら、Manager に確定版を書かせてから止めます")
    elif info.get("conclude_requested") and not concluding:
        lines.append("- 確定の予約: 今のサイクルが終わったら、Manager に確定版を書かせます（研究は続けます）")
    last = info.get("last_conclude") or {}
    if last:
        when = _hm(last.get("at"))
        if last.get("ok"):
            lines.append(f"- 前回の確定: {when}、サイクル {last.get('cycle')} まで（{last.get('path')}）")
        else:
            lines.append(f"- 前回の確定: {when} に失敗（{clip(last.get('detail'), 200)}）")
    if info.get("conclusions_path"):
        lines.append(f"- この研究の確定版（利用者に頼まれて Manager が書いたもの）: {info['conclusions_path']}")
    return lines


def build_digest(name: str, info: dict[str, Any], entries: list[dict[str, Any]], mark: dict[str, Any] | None) -> Digest:
    mark = mark or {}
    seen = max(0, min(int(mark.get("lines", 0)), len(entries)))
    old, new = entries[:seen], entries[seen:]
    new_cycles = [e for e in new if e.get("type") == "cycle"]
    new_events = [e for e in new if e.get("type") == "event" and e.get("event") in EVENTS]
    new_concludes = [e for e in new if e.get("type") == "conclude"]
    alert = alert_of(info)
    alert_new = bool(alert) and alert != mark.get("alert")
    has_new = bool(new_cycles or new_events or new_concludes or alert_new)

    evaluations = {
        int(e["cycle"]) - 1: e["evaluation_of_previous"]
        for e in entries
        if e.get("type") == "cycle" and e.get("evaluation_of_previous")
    }
    old_cycles = [e for e in old if e.get("type") == "cycle"]
    last_reported = int(old_cycles[-1]["cycle"]) if old_cycles else None

    since = f"前回の報告: {_hm(mark.get('at'))}" if mark.get("at") else "初めての報告"
    lines = [f"# 研究 {name}（{since}）", ""]
    status = info.get("display_status") or info.get("status")
    task = info.get("current_task")
    if task and info.get("alive"):
        status += (
            f"（実行中: サイクル {task.get('cycle')} の {ROLE_JA.get(task.get('role'), task.get('role'))}"
            f"「{clip(task.get('title'), 60)}」）"
        )
    lines.append(f"- 状態: {status}")
    limit = (task or {}).get("usage_limit")
    if limit and info.get("alive"):
        lines.append(f"- 利用上限で待っています（戻る見込み: {_hm(limit.get('resets_at')) or '不明'}）")
    if alert_new:
        lines.append(f"- 注意: {alert}")
    if new_cycles:
        a, b = new_cycles[0]["cycle"], new_cycles[-1]["cycle"]
        span = f"{a}" if a == b else f"{a}〜{b}"
        lines.append(f"- 新しく終わったサイクル: {span}（{len(new_cycles)} 件、通算 {info.get('cycle')}）")
    else:
        lines.append("- 新しく終わったサイクル: なし")
    if info.get("status_path"):
        updated = [c for c in new_cycles if c.get("status_updated")]
        note = f"（新しいサイクルのうち {len(updated)} 件で更新）" if new_cycles else ""
        lines.append(f"- 研究の状況（Manager が毎サイクル更新）: {info['status_path']}{note}")
    if info.get("summary_path"):
        lines.append(f"- 成果のまとめ（止める前に Worker が書いたもの）: {info['summary_path']}")
    lines += conclude_lines(info)
    if info.get("last_report_path") and info.get("status") in ("stopped", "failed"):
        lines.append(f"- 停止時のまとめ: {info['last_report_path']}")
    lines.append("")

    if last_reported is not None and last_reported in evaluations and new_cycles:
        lines += [f"## 前回報告したサイクル {last_reported} への Manager の評価", ""] + _quote(clip(evaluations[last_reported], 1500)) + [""]

    for c in new_cycles:
        n = int(c["cycle"])
        t = c.get("task") or {}
        took = _took(c.get("started_at"), c.get("ended_at"))
        head = f"## サイクル {n}「{t.get('title') or '（タスクなし）'}」: {RESULT_JA.get(c.get('result'), c.get('result'))}"
        head += f"（{_hm(c.get('ended_at'))} に終了" + (f"、{took}" if took else "") + "）"
        lines += [head, ""]
        if c.get("kind") == "summary":
            lines += ["止める前に、ここまでの成果のまとめを書いたサイクルです。" + (f"まとめ: `{c['summary_path']}`" if c.get("summary_path") else ""), ""]
        elif t.get("instructions"):
            lines += ["### 指示（Manager が出したもの）", ""] + _quote(clip(t["instructions"], 600)) + [""]
        if c.get("detail"):
            lines += [f"- 詳細: {clip(c['detail'], 300)}", ""]
        if c.get("restored_files"):
            lines += [f"- 注意: 書き換えてはいけないファイルが書き換えられていたので、元に戻しました: {', '.join(c['restored_files'])}", ""]
        if c.get("manager_other_changes"):
            lines += [f"- 注意: Manager が研究の状況のファイル以外を変えました: {clip(', '.join(c['manager_other_changes']), 300)}", ""]
        if c.get("report"):
            lines += ["### Worker の報告", ""] + _quote(clip_tail(c["report"], 3000)) + [""]
        if n in evaluations:
            lines += ["### Manager の評価（次のサイクルの Manager による）", ""] + _quote(clip(evaluations[n], 1500)) + [""]
        if c.get("request_to_user"):
            lines += ["### 利用者への相談（Manager から）", ""] + _quote(clip(c["request_to_user"], 800)) + [""]

    if new_concludes:
        lines += ["## 確定", ""]
        for c in new_concludes:
            when = _hm(c.get("ended_at") or c.get("time"))
            if c.get("ok"):
                lines.append(f"- {when} サイクル {c.get('cycle')} までを確定しました（確定版: {c.get('conclusions_path')}）")
            else:
                lines.append(f"- {when} サイクル {c.get('cycle')} までの確定に失敗しました: {clip(c.get('detail'), 300)}")
            if c.get("restored_files"):
                lines.append(f"- 注意: 書き換えてはいけないファイルが書き換えられていたので、元に戻しました: {', '.join(c['restored_files'])}")
            if c.get("manager_other_changes"):
                lines.append(f"- 注意: Manager が確定版と研究の状況のファイル以外を変えました: {clip(', '.join(c['manager_other_changes']), 300)}")
            if c.get("report"):
                lines += ["", "### Manager の報告（確定したこと）", ""] + _quote(clip_tail(c["report"], 2000)) + [""]
        lines.append("")

    if new_events:
        lines += ["## 開始・停止・再開", ""]
        for e in new_events:
            kind = e.get("event")
            if kind == "stop":
                what = "正常停止" if e.get("kind") == "user" else "異常停止"
                lines.append(f"- {_hm(e.get('time'))} {what}: {clip(e.get('reason'), 200)}")
                if e.get("conclude_dropped"):
                    lines.append("  - 確定の予約がありましたが、すぐに止めたので確定していません")
            elif kind == "resume":
                lines.append(f"- {_hm(e.get('time'))} 再開")
            elif kind == "start":
                lines.append(f"- {_hm(e.get('time'))} 研究を開始")
            else:
                lines.append(f"- {_hm(e.get('time'))} Controller が落ちていた間に終わったタスクを取り込み")
        lines.append("")

    new_mark = {"lines": len(entries), "alert": alert, "at": now_iso()}
    return Digest(name, "\n".join(lines).rstrip() + "\n", has_new, new_mark)
