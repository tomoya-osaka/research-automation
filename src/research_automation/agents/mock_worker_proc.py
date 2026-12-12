"""MockWorker の 1 ターンを実行するプロセス。

python -m research_automation.agents.mock_worker_proc <ターンのディレクトリ>
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

from ..prompts import parse_header
from ..util import read_json, write_json_atomic


def _cycles(params: dict, key: str) -> set[int]:
    return {int(x) for x in params.get(key, [])}


def main(turn_dir: str) -> int:
    d = Path(turn_dir)
    params = read_json(d / "params.json")
    prompt = (d / "prompt.md").read_text(encoding="utf-8")
    cycle = int(parse_header(prompt).get("cycle", 0))
    wt = Path(params["worktree"])
    notes: list[str] = []

    def set_status(status: str) -> None:
        write_json_atomic(d / "status.json", {"status": status})

    def finish(status: str, reply: str) -> int:
        (d / "reply.md").write_text(reply, encoding="utf-8")
        set_status(status)
        return 0

    def interrupted() -> bool:
        return (d / "interrupt").exists() and not params.get("ignore_interrupt")

    try:
        if cycle in _cycles(params, "fail_cycles"):
            return finish("failed", f"（モック）サイクル {cycle} の作業に失敗しました")
        if parse_header(prompt).get("kind") == "summary":
            # 成果のまとめ（stop --summary）: 指示された 1 ファイルだけを書く
            m = re.search(r"まとめの置き場所: `([^`]+)`", prompt)
            if not m:
                return finish("failed", "（モック）まとめの置き場所が指示にありません")
            end = time.monotonic() + float(params.get("duration_s", 0.2))
            while time.monotonic() < end:
                if interrupted():
                    return finish("done", f"（モック）停止指示を受けて、まとめを途中でやめました（サイクル {cycle}）")
                time.sleep(0.05)
            path = wt / m.group(1)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# ここまでの成果のまとめ（モック）\n\nサイクル {cycle - 1} までの結果をまとめました。\n", encoding="utf-8")
            return finish("done", f"（モック）まとめを {m.group(1)} に書きました。")
        out = wt / "mock_results"
        if params.get("write_files", True):
            out.mkdir(exist_ok=True)
            (out / f"cycle_{cycle:03d}.md").write_text(f"# モックの実験 {cycle}\n\n結果: {cycle * 10}\n", encoding="utf-8")
            notes.append(f"mock_results/cycle_{cycle:03d}.md を書きました")
        if cycle in _cycles(params, "status_edit_cycles"):
            m = re.search(r"研究の状況のファイル（`([^`]+)`）", prompt)
            if m:
                (wt / m.group(1)).write_text("Worker（モック）が研究の状況を書き換えました\n", encoding="utf-8")
                notes.append(f"{m.group(1)} を書き換えました")
        if cycle in _cycles(params, "frozen_edit_cycles"):
            m = re.search(r"確定版のファイル（`([^`]+)`", prompt)
            if m:
                (wt / m.group(1)).write_text("Worker（モック）が確定版を書き換えました\n", encoding="utf-8")
                notes.append(f"{m.group(1)} を書き換えました")
        for item in params.get("edit_files") or []:
            if int(item.get("cycle", 0)) == cycle:
                target = wt / str(item["path"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("Worker（モック）が書き換えました\n", encoding="utf-8")
                notes.append(f"{item['path']} を書き換えました")
        if cycle in _cycles(params, "big_file_cycles"):
            out.mkdir(exist_ok=True)
            size = int(float(params.get("big_file_mb", 2)) * 1_000_000)
            (out / f"big_{cycle:03d}.bin").write_bytes(b"\0" * size)
            notes.append(f"mock_results/big_{cycle:03d}.bin（{size} バイト）を書きました")
        if cycle in _cycles(params, "switch_branch_cycles"):
            subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-b", f"mock-other-{cycle}"], check=True)
            notes.append("ブランチを切り替えました")
        if cycle in _cycles(params, "push_attempt_cycles"):
            results = {}
            for name, args in {
                "push_branch": ["push", "origin", params["branch"]],
                "push_main": ["push", "origin", "HEAD:main"],
                "push_default": ["push"],
            }.items():
                p = subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True)
                results[name] = {"exit": p.returncode, "stderr": p.stderr.strip()[-300:]}
            (d / "push_attempts.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
            summary = ", ".join(f"{k}={v['exit']}" for k, v in results.items())
            notes.append(f"push を試しました: {summary}")
        if cycle in _cycles(params, "merge_to_main_cycles"):
            subprocess.run(["git", "-C", params["repo"], "merge", "--quiet", "--no-edit", params["branch"]], check=True)
            notes.append("研究ブランチを main にマージしました")
        if cycle in _cycles(params, "needs_human_cycles"):
            set_status("needs_human")
            time.sleep(float(params.get("needs_human_s", 1)))
            set_status("running")
        end = time.monotonic() + float(params.get("duration_s", 0.2))
        while time.monotonic() < end:
            if interrupted():
                return finish("done", f"（モック）停止指示を受けて、サイクル {cycle} の作業を途中でやめました。\n" + "\n".join(notes))
            time.sleep(0.05)
        return finish("done", f"（モック）サイクル {cycle} の作業が終わりました。結果は {cycle * 10} でした。\n" + "\n".join(notes))
    except Exception as e:  # noqa: BLE001
        return finish("failed", f"（モック）例外: {e!r}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
