"""テスト用の偽の orca コマンド。

実際の Orca 1.4.290 の JSON の形（2026-12-05 に確認）をまねる。状態は環境変数 FAKE_ORCA_STATE の JSON に置く。

状態の設定:
  bots          {"Bot の名前": "セッション ID"}
  turn_waits    ターンが終わるまでに timed_out を返す wait の回数（既定 1）
  ignore_stop   true なら --now の停止指示でターンが終わらない
  blocked       true なら agent show が blocked を返す
  nonjson       true なら JSON でない出力をする
  launch_kind   agent launch の結果の種類（既定 "structured"。"terminal" ならチャットで起動できなかった扱い）
  codex_home    指定すると、--agent codex で起動したチャットについて、Codex の記録（sessions/**/rollout-*.jsonl）を書く
  limit_turns   Worker のタスクのうち、利用上限で止まるものの数（先頭から。既定 0）。止まったターンは
                途中経過だけを返し、wait は outcome failure を返す。Codex の記録には usage_limit_exceeded を書く
  limit_reset_s 利用上限で止まってから、上限が戻るまでの秒数（既定 1）
  auto_continue true なら、上限が戻った後の最初の呼び出しで、Orca と同じ自動再開のメッセージを送って続ける
  claude_home   指定すると、--agent claude で起動したチャットについて、Claude Code の記録
                （projects/<作業フォルダ>/<セッション>.jsonl）を書く。利用上限は error rate_limit の行で表す
  limit_role    利用上限で止まるターンの役割。"worker"（タスク。既定）か "manager"（次のタスクの決定）
  limit_no_reset true なら、Claude Code の記録に戻る時刻（apiErrorParams）を書かない
  limit_keeps_working true なら、利用上限のターンを終えずに待ち（Claude Code の待ち方）、上限が戻ったら同じターンで続ける
agent launch で起動したチャットは sessions に "launched-<番号>" で作り、launched に記録する。
停止指示（--now）や、待つ回数が 0 になったターンは、次の wait / show で終わる。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid

STATE = os.environ["FAKE_ORCA_STATE"]
HEADER = re.compile(r"<!-- research-auto (?P<a>[^>]*?) -->")
AUTO_CONTINUE = "Continue where you left off. Retry with the same models you were using, including for subagents."


def load() -> dict:
    with open(STATE, encoding="utf-8") as f:
        return json.load(f)


def save(s: dict) -> None:
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False)
    os.replace(tmp, STATE)


def out(result: dict, code: int = 0) -> None:
    print(json.dumps({"id": "fake", "ok": True, "result": result}, ensure_ascii=False))
    sys.exit(code)


def err(code: str, message: str) -> None:
    print(json.dumps({"id": "fake", "ok": False, "error": {"code": code, "message": message}}, ensure_ascii=False))
    sys.exit(1)


def attrs(text: str) -> dict:
    m = HEADER.search(text)
    return dict(p.split("=", 1) for p in m.group("a").split() if "=" in p) if m else {}


def reply_for(text: str) -> str:
    a = attrs(text)
    cycle = int(a.get("cycle", 0))
    if a.get("kind") == "stop":
        return "STOPPED"
    if a.get("kind") == "continue" and a.get("role") != "manager":
        return f"続きの作業が終わりました（サイクル {cycle}）"
    if a.get("role") == "manager":
        data = {
            "evaluation": f"サイクル {cycle - 1} を確認しました",
            "next_task": {"title": f"fake タスク {cycle}", "instructions": "fake の実験をする", "success_criteria": "終わること"},
        }
        return "評価と次のタスクです。\n```json\n" + json.dumps(data, ensure_ascii=False) + "\n```"
    return f"fake の作業が終わりました（サイクル {cycle}）"


def rollout(s: dict, sid: str, row_type: str, payload: dict) -> None:
    """Codex の記録に 1 行足す（codex_home があり、Codex で起動したチャットのとき）。"""
    sess = s["sessions"].get(sid) or {}
    if not s.get("codex_home") or not sess.get("codex"):
        return
    d = os.path.join(s["codex_home"], "sessions", "2026", "12", "06")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"rollout-{sid}.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"timestamp": "2026-12-06T00:00:00Z", "type": row_type, "payload": payload}, ensure_ascii=False) + "\n")


def transcript(s: dict, sid: str, row: dict) -> None:
    """Claude Code の記録に 1 行足す（claude_home があり、Claude で起動したチャットのとき）。"""
    sess = s["sessions"].get(sid) or {}
    if not s.get("claude_home") or not sess.get("claude"):
        return
    d = os.path.join(s["claude_home"], "projects", re.sub(r"[^A-Za-z0-9]", "-", sess["cwd"]))
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{sid}.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def claude_reply(s: dict, sid: str, text: str) -> None:
    transcript(s, sid, {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})


def claude_limit(s: dict, sid: str, resets: float) -> None:
    row = {
        "type": "assistant", "isApiErrorMessage": True, "error": "rate_limit", "apiError": "usage_limit_reached",
        "message": {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": "You've hit your limit · resets 3pm"}]},
    }
    if not s.get("limit_no_reset"):
        row["apiErrorParams"] = {"rate_limit_info": {"status": "rejected", "resetsAt": int(resets) + 1, "rateLimitType": "five_hour"}}
    transcript(s, sid, row)


def begin_turn(s: dict, sid: str, text: str) -> None:
    rollout(s, sid, "response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]})
    rollout(s, sid, "event_msg", {"type": "task_started"})
    transcript(s, sid, {"type": "user", "message": {"role": "user", "content": text}, "entrypoint": "orca"})


def settle(s: dict, sid: str) -> None:
    """待つ回数が 0 になったターンを終わらせ、返答を足す。利用上限で止めるターンは途中経過だけを返す。"""
    sess = s["sessions"][sid]
    for r in s["requests"].values():
        if r["sid"] == sid and not r["done"] and r.get("auto") and r["remaining"] > 0:
            # 自動再開のターンは誰も wait しないので、呼び出しのたびに進める
            r["remaining"] -= 1
            continue
        if r["sid"] == sid and not r["done"] and r["remaining"] <= 0:
            r["done"] = True
            a = attrs(r["text"])
            if r.get("limit"):
                r["outcome"] = "failure"
                cycle = int(a.get("cycle", 0))
                sess["messages"].append({"kind": "message", "role": "assistant", "text": f"途中経過: 半分まで進みました（サイクル {cycle}）"})
                resets = time.time() + float(s.get("limit_reset_s", 1))
                sess["limit_pending"] = {"resets_at": resets, "cycle": cycle, "text": r["text"]}
                claude_limit(s, sid, resets)
                rollout(s, sid, "event_msg", {"type": "token_count", "rate_limits": {"limit_id": "codex", "primary": {"used_percent": 100.0, "window_minutes": 300, "resets_at": resets}}})
                rollout(s, sid, "event_msg", {"type": "task_complete", "last_agent_message": None, "error": {"message": "You've hit your usage limit.", "codex_error_info": "usage_limit_exceeded"}})
                continue
            if r.get("auto"):
                orig = attrs(r.get("orig_text") or "")
                text = reply_for(r["orig_text"]) if orig.get("role") == "manager" else f"続きの作業が終わりました（サイクル {r['cycle']}）"
            else:
                text = reply_for(r["text"])
            sess["messages"].append({"kind": "message", "role": "assistant", "text": text})
            claude_reply(s, sid, text)
            rollout(s, sid, "event_msg", {"type": "token_count", "rate_limits": {"limit_id": "codex", "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": time.time() + 3600}}})
            rollout(s, sid, "event_msg", {"type": "task_complete", "last_agent_message": text})
    if all(r["done"] for r in s["requests"].values() if r["sid"] == sid):
        sess["state"] = "done"


def auto_continue(s: dict) -> None:
    """上限が戻ったチャットに、Orca と同じ自動再開のメッセージを送る（auto_continue が true のとき）。"""
    if not s.get("auto_continue"):
        return
    for sid, sess in s["sessions"].items():
        pending = sess.get("limit_pending")
        if not pending or time.time() < pending["resets_at"]:
            continue
        sess.pop("limit_pending")
        sess["messages"].append({"kind": "message", "role": "user", "text": AUTO_CONTINUE})
        req = str(uuid.uuid4())
        s["requests"][req] = {
            "sid": sid, "text": AUTO_CONTINUE, "done": False, "remaining": int(s.get("turn_waits", 1)), "auto": True,
            "cycle": pending["cycle"], "orig_text": pending.get("text", ""),
        }
        sess["state"] = "working"
        begin_turn(s, sid, AUTO_CONTINUE)


def main(argv: list[str]) -> None:
    s = load()
    s.setdefault("calls", []).append(argv)
    s.setdefault("sessions", {})
    s.setdefault("requests", {})
    auto_continue(s)
    save(s)
    if s.get("nonjson"):
        print("this is not json")
        sys.exit(1)
    args = [a for a in argv if a != "--json"]
    if args[:2] == ["bot", "chats"]:
        name = args[args.index("--bot") + 1]
        sid = s.get("bots", {}).get(name)
        if not sid:
            err("bot_not_found", f"no bot named {name}")
        out({"bot": name, "chats": [{"id": sid, "title": "Home", "home": True, "closed": False}]})
    if args[:2] == ["agent", "send"]:
        sid = args[2].removeprefix("orca_session_id:")
        text = args[3]
        now = "--now" in args
        sess = s["sessions"].setdefault(sid, {"messages": [], "state": "done"})
        sess["messages"].append({"kind": "message", "role": "user", "text": text})
        if now and not s.get("ignore_stop"):
            for r in s["requests"].values():
                if r["sid"] == sid and not r["done"]:
                    r["remaining"] = 0
        req = str(uuid.uuid4())
        s["requests"][req] = {"sid": sid, "text": text, "done": False, "remaining": 0 if now else int(s.get("turn_waits", 1))}
        a = attrs(text)
        limited_kind = "decide" if s.get("limit_role") == "manager" else "task"
        if a.get("role") == s.get("limit_role", "worker") and a.get("kind") == limited_kind and int(s.get("limit_turns", 0)) > 0:
            s["limit_turns"] = int(s["limit_turns"]) - 1
            s["requests"][req]["limit"] = True
        sess.pop("limit_pending", None) if now else None
        sess["state"] = "working"
        begin_turn(s, sid, text)
        save(s)
        out({"status": "accepted", "receipt": {"v": 1, "kind": "chat", "orcaSessionId": sid, "requestId": req}})
    if args[:2] == ["agent", "wait"]:
        req = args[2]
        r = s["requests"].get(req)
        if r is None:
            err("not_found", "unknown request")
        if not r["done"] and r.get("limit") and s.get("limit_keeps_working"):
            # Claude Code の待ち方: ターンを終えずに上限が戻るのを待ち、戻ったら同じターンで続ける
            if "resume_at" not in r:
                r["resume_at"] = time.time() + float(s.get("limit_reset_s", 1))
                claude_limit(s, r["sid"], r["resume_at"])
            if time.time() < r["resume_at"]:
                save(s)
                out({"requestId": req, "status": "timed_out", "stage": "turn_running"}, code=2)
            r["limit"] = False
            r["remaining"] = 0
        if not r["done"] and r["remaining"] > 0:
            r["remaining"] -= 1
            save(s)
            out({"requestId": req, "status": "timed_out", "stage": "turn_running"}, code=2)
        settle(s, r["sid"])
        save(s)
        out({"requestId": req, "orcaSessionId": r["sid"], "status": "done", "turn": "own", "outcome": r.get("outcome", "success")})
    if args[:2] == ["worktree", "show"]:
        sel = args[args.index("--worktree") + 1]
        path = sel.removeprefix("path:")
        if not sel.startswith("path:") or not os.path.isdir(path):
            err("selector_not_found", f"no worktree for {sel}")
        out({"worktree": {"id": f"repo-fake::{path}", "path": path, "isMainWorktree": False}})
    if args[:2] == ["agent", "launch"]:
        if s.get("launch_kind", "structured") != "structured":
            out({"outcome": {"kind": "terminal", "handle": "term-1"}, "receipt": {"detail": "fell back to a terminal"}})
        launched = s.setdefault("launched", [])
        sid = f"launched-{len(launched) + 1}"
        launched.append({"sid": sid, "args": args})
        agent = args[args.index("--agent") + 1]
        cwd = args[args.index("--worktree") + 1].split("::", 1)[-1]
        s["sessions"][sid] = {"messages": [], "state": "done", "codex": agent == "codex", "claude": agent.startswith("claude"), "cwd": cwd}
        rollout(s, sid, "session_meta", {"cwd": cwd, "originator": "orca_desktop"})
        save(s)
        out({"outcome": {"kind": "structured", "sessionId": sid}, "receipt": {"detail": "Started a structured chat session"}})
    if args[:2] == ["chat", "rename"]:
        sid = args[args.index("--session") + 1]
        s.setdefault("names", {})[sid] = args[args.index("--name") + 1]
        save(s)
        out({"name": s["names"][sid], "applied": True})
    if args[:2] == ["agent", "show"]:
        sid = args[2].removeprefix("orca_session_id:")
        if sid not in s["sessions"]:
            err("not_found", f"no session {sid}")
        settle(s, sid)
        save(s)
        state = "blocked" if s.get("blocked") else s["sessions"][sid]["state"]
        out({"orcaSessionId": sid, "kind": "chat", "places": [{"orcaSessionId": sid, "kind": "chat", "agent": "fake", "state": state}]})
    if args[:2] == ["agent", "read"]:
        sid = args[2].removeprefix("orca_session_id:")
        limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 20
        sess = s["sessions"][sid]
        out({"orcaSessionId": sid, "kind": "chat", "entries": sess["messages"][-limit:], "state": sess["state"]})
    err("unknown_command", " ".join(args))


if __name__ == "__main__":
    main(sys.argv[1:])
