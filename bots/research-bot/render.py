#!/usr/bin/env python3
"""ResearchBot の指示（SOUL.md）と権限の設定（.claude/settings.json）を、.env の値から作る。

  python3 bots/research-bot/render.py --out <出力先のフォルダ>
  python3 bots/research-bot/render.py --diff <Bot のフォルダ>   # 書かずに、今あるファイルとの違いだけを出す

出力先には SOUL.md と .claude/settings.json を書く。Orca の Bot のフォルダ（~/.orca/bots/<名前>）を直接指定してもよい。
雛形（*.template.*）の ${NAME} を、.env（research_automation.envfile と同じ探し方）と環境変数の値に置き換える。
次の値は自動で作る:
  RA_TARGET_NAME         RA_TARGET_REPO のフォルダ名
  RA_HOME                research-auto の home（RESEARCH_AUTOMATION_HOME、既定 ~/.research-automation）
  RA_HOME_ABS            RA_HOME の絶対パス
  RA_WORKTREE_ROOT_ABS   RA_WORKTREE_ROOT の絶対パス
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))

from research_automation.envfile import load_env  # noqa: E402
from research_automation.util import UserError  # noqa: E402

FILES = {"SOUL.template.md": "SOUL.md", "claude-settings.template.json": ".claude/settings.json"}
VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def values() -> dict[str, str]:
    env = dict(os.environ)
    home = env.get("RESEARCH_AUTOMATION_HOME") or "~/.research-automation"
    env.setdefault("RA_HOME", home)
    env.setdefault("RA_HOME_ABS", str(Path(home).expanduser()))
    if env.get("RA_TARGET_REPO"):
        env.setdefault("RA_TARGET_NAME", Path(env["RA_TARGET_REPO"]).name)
    if env.get("RA_WORKTREE_ROOT"):
        env.setdefault("RA_WORKTREE_ROOT_ABS", str(Path(env["RA_WORKTREE_ROOT"]).expanduser()))
    return env


def render(text: str, env: dict[str, str], source: str) -> str:
    missing = sorted({m for m in VAR_RE.findall(text) if not env.get(m)})
    if missing:
        raise UserError(f"{source} に要る値が .env にありません: {', '.join(missing)}")
    return VAR_RE.sub(lambda m: env[m.group(1)], text)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--out", help="書き出すフォルダ")
    g.add_argument("--diff", help="比べるフォルダ（書かない）")
    args = p.parse_args()
    try:
        load_env()
        env = values()
        target = Path(args.out or args.diff).expanduser()
        changed = False
        for template, name in FILES.items():
            text = render((HERE / template).read_text(encoding="utf-8"), env, template)
            if name.endswith(".json"):
                json.loads(text)  # 置き換えた後も JSON として読めること
            dest = target / name
            if args.diff:
                old = dest.read_text(encoding="utf-8") if dest.exists() else ""
                diff = list(difflib.unified_diff(old.splitlines(True), text.splitlines(True), str(dest), f"{template}（.env から作ったもの）"))
                if diff:
                    changed = True
                    sys.stdout.writelines(diff)
                else:
                    print(f"同じです: {dest}")
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text, encoding="utf-8")
                print(f"書きました: {dest}")
        return 1 if changed else 0
    except (UserError, json.JSONDecodeError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
