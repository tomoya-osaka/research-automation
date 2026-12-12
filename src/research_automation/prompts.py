"""Manager / Worker への指示の組み立てと、Manager の返答の解釈。

雛形は prompts/ の Markdown。{{name}} を置き換える。
文面の一部は利用者ごとに .env で変えられる（ENV_TEXTS）。
指示の先頭には機械が読む見出し（HTML コメント）を付ける。返答の取り出しと Mock が使う。
"""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .util import clip, clip_tail

PROMPT_DIR = Path(__file__).parent / "prompts"
HEADER_RE = re.compile(r"<!-- research-auto (?P<attrs>[^>]*?) -->")
FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)

RESULT_JA = {
    "done": "完了",
    "failed": "失敗",
    "timeout": "時間切れで中断",
    "manager_failed": "Manager の判断に失敗",
}


def new_turn_marker() -> str:
    return uuid.uuid4().hex[:16]


def header(session: str, cycle: int, role: str, kind: str, turn: str | None = None) -> str:
    return f"<!-- research-auto session={session} cycle={cycle} role={role} kind={kind} turn={turn or new_turn_marker()} -->"


def parse_header(text: str) -> dict[str, str]:
    m = HEADER_RE.search(text or "")
    if not m:
        return {}
    out = {}
    for part in m.group("attrs").split():
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
    return out


# 利用者ごとに .env で変える文面: 雛形の {{key}} -> (環境変数, 既定値)。
# 値が空で、雛形の行が「- {{key}}」だけのときは、その行ごと消す
ENV_TEXTS = {
    # まとめ（summary.md）を読む人
    "summary_readers": ("RA_SUMMARY_READERS", "利用者"),
    # Worker への指示の「空き容量」に足す 1 項目（Worktree の準備の仕方による注意など）
    "worker_data_note": ("RA_WORKER_DATA_NOTE", ""),
}


def render(template: str, **values: Any) -> str:
    text = (PROMPT_DIR / template).read_text(encoding="utf-8")
    for key, (var, default) in ENV_TEXTS.items():
        if key in values:
            continue
        value = os.environ.get(var) or default
        if not value:
            text = re.sub(r"^[ \t]*-[ \t]*\{\{" + key + r"\}\}[ \t]*\n", "", text, flags=re.MULTILINE)
        values = {**values, key: value}
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


# --- Manager の返答 -------------------------------------------------------------


class DecisionError(ValueError):
    pass


@dataclass
class Decision:
    evaluation: str
    title: str
    instructions: str
    success_criteria: str
    # Manager が研究の終了を提案していた（Controller は無視して続ける）
    suggested_stop: bool = False
    # 利用者に許可や判断を求めたいこと（API の使用など）。研究は止めずに、status とまとめに出す
    request_to_user: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def task(self) -> dict[str, str]:
        return {"title": self.title, "instructions": self.instructions, "success_criteria": self.success_criteria}


STOP_WORDS = {"stop", "finish", "finished", "end", "done", "complete", "completed", "terminate"}


def _candidates(reply: str) -> list[str]:
    blocks = FENCE_RE.findall(reply)
    out = list(reversed(blocks))  # 最後のブロックを優先
    out.append(reply)
    # コードブロックなしで JSON を書いた場合: 最後の { から読む
    for i in range(len(reply) - 1, -1, -1):
        if reply[i] == "{":
            out.append(reply[i:])
            break
    return out


def _load_obj(text: str) -> dict[str, Any] | None:
    text = text.strip()
    decoder = json.JSONDecoder()
    for start in [0] + [i for i, ch in enumerate(text) if ch == "{"]:
        try:
            obj, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "next_task" in obj:
            return obj
    return None


def _text(value: Any) -> str:
    """任意の欄を文字列にする。空、null、「なし」は空にする。"""
    if value is None or value is False:
        return ""
    if isinstance(value, (list, tuple)):
        value = "\n".join(str(v) for v in value if v)
    text = str(value).strip()
    return "" if text in ("なし", "特になし", "（なし）", "none", "None", "null", "-") else text


def parse_decision(reply: str) -> Decision:
    if not reply or not reply.strip():
        raise DecisionError("返答が空でした")
    data = None
    for cand in _candidates(reply):
        data = _load_obj(cand)
        if data is not None:
            break
    if data is None:
        raise DecisionError("next_task を含む JSON が見つかりませんでした")
    task = data.get("next_task")
    if not isinstance(task, dict):
        raise DecisionError("next_task がオブジェクトではありません")
    title = str(task.get("title") or "").strip()
    instructions = str(task.get("instructions") or "").strip()
    if not title or not instructions:
        raise DecisionError("next_task に title と instructions がありません")
    suggested_stop = False
    for key in ("action", "decision", "status"):
        value = data.get(key)
        if isinstance(value, str) and value.strip().lower() in STOP_WORDS:
            suggested_stop = True
    for key in ("stop", "finish", "finished", "done", "complete"):
        if data.get(key) is True:
            suggested_stop = True
    return Decision(
        evaluation=str(data.get("evaluation") or "").strip(),
        title=title,
        instructions=instructions,
        success_criteria=str(task.get("success_criteria") or "").strip(),
        suggested_stop=suggested_stop,
        request_to_user=_text(data.get("request_to_user")),
        raw=data,
    )


# --- Manager に渡す Worker の報告 ---------------------------------------------------

# Worker の最後のメッセージがこれより短ければ（「上のとおりです」など）、返答の全体を Manager に渡す
FINAL_REPORT_MIN_CHARS = 300


def report_for_manager(reply: str, final: str) -> str:
    """Manager に渡す Worker の報告。

    返答には、作業中に送った途中経過も入っている。報告の本体は最後のメッセージなので、それだけを渡す。
    最後のメッセージが分からないときと、短すぎるときは、返答の全体を渡す。journal には返答の全体を残す。
    """
    final = (final or "").strip()
    return final if len(final) >= FINAL_REPORT_MIN_CHARS else reply


# --- 経過のまとめ（Manager に渡す） ------------------------------------------------


def format_history(
    entries: list[dict[str, Any]],
    limit: int,
    journal: str = "research-log/journal.jsonl",
    latest_report_shown: bool = False,
) -> str:
    """journal の記録を、Manager が読む短い経過にする。

    Worker の報告は、次のサイクルの Manager の評価がその要点なので、評価のあるサイクルには載せない。
    評価のないサイクルにだけ、報告の終わり（結果を書くところ）を載せる。
    latest_report_shown なら、最後のタスクの報告は指示の別の節に全文があるので、それも載せない。
    """
    cycles = [e for e in entries if e.get("type") == "cycle"]
    if not cycles and not any(e.get("event") == "stop" for e in entries):
        return "（まだありません。最初のサイクルです）"
    evaluations: dict[int, str] = {}
    for c in cycles:
        if c.get("evaluation_of_previous"):
            evaluations[int(c["cycle"]) - 1] = c["evaluation_of_previous"]
    # 直前の Worker の報告（state.last_report）になっているタスク: 研究のタスク（まとめを除く）のうち最後
    tasks = [int(c["cycle"]) for c in cycles if c.get("task") and c.get("kind") != "summary"]
    latest = tasks[-1] if tasks and latest_report_shown else None
    shown = [e for e in entries if e.get("type") in ("cycle", "conclude") or e.get("event") in ("stop", "recovered")]
    lines: list[str] = []
    if len(shown) > limit:
        lines.append(f"（それより前に {len(shown) - limit} 件あります。詳しくは {journal}）")
        shown = shown[-limit:]
    for e in shown:
        if e.get("type") == "cycle":
            n = int(e["cycle"])
            title = (e.get("task") or {}).get("title") or "（タスクなし）"
            line = f"- サイクル {n}「{clip(title, 80)}」: {RESULT_JA.get(e.get('result'), e.get('result'))}"
            if n in evaluations:
                line += f"。評価: {clip(evaluations[n], 300)}"
            if e.get("request_to_user"):
                line += f"。利用者への相談: {clip(e['request_to_user'], 200)}"
            if e.get("report") and n not in evaluations and n != latest:
                line += f"。報告（終わりの部分）: {clip_tail(e['report'], 300)}"
            lines.append(line)
        elif e.get("event") == "stop":
            kind = "正常停止" if e.get("kind") == "user" else "異常停止"
            line = f"- ここで研究を止めました（{kind}: {clip(e.get('reason'), 120)}）"
            task = e.get("interrupted_task")
            if task:
                line += f"。中断したタスク: サイクル {task.get('cycle')}「{clip(task.get('title'), 80)}」"
            lines.append(line)
        elif e.get("type") == "conclude":
            if e.get("ok"):
                lines.append(f"- ここでサイクル {e.get('cycle')} までを確定版（`{e.get('conclusions_path')}`）にまとめました（利用者の指示）")
            else:
                lines.append(f"- サイクル {e.get('cycle')} までの確定に失敗しました（{clip(e.get('detail'), 120)}）")
        elif e.get("event") == "recovered":
            lines.append(f"- Controller が落ちていた間に終わったタスクを取り込みました: {clip_tail(e.get('report'), 300)}")
    return "\n".join(lines)


def format_directions(entries: list[dict[str, Any]], new_ids: set[int]) -> str:
    """journal に記録した利用者の方針の指示を、古い順に並べる。今回はじめて伝えるものに【新規】を付ける。"""
    items = [e for e in entries if e.get("event") == "direction"]
    if not items:
        return "（ありません）"
    lines = []
    for e in items:
        mark = "【新規】" if int(e.get("id", 0)) in new_ids else ""
        when = str(e.get("at", ""))[:16].replace("T", " ")
        lines.append(f"- {mark}{when}: {clip(e.get('text'), 2000)}")
    return "\n".join(lines)
