"""研究ループを launchd のジョブとして起動する（macOS）。

Orca から起動したプロセスは、Orca のプロセスのまとまり（coalition。名前は com.stablyai.orca.terminal.*）に入る。
新しいセッション（setsid）にしても抜けられないので、Orca の Bot のチャットが片付けられると、
Bot から起動した研究ループも一緒に止められてしまう（実際の研究で起きた）。
launchd のジョブにすると、launchd の子として起動するので、起動した側の片付けに巻き込まれない。

ジョブは利用者の GUI のドメイン（gui/<uid>）に、ラベル com.research-automation.<セッション名> で置く。
終わったジョブは「動いていない」状態で残り、次の start / resume / finalize のときに外す。
`launchctl print` で、最後の終了コードや、強制終了されたときのシグナルが分かる。
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

LABEL_PREFIX = "com.research-automation."

# ジョブに渡す環境変数（Orca の端末やチャットに結びついた変数は渡さない）
_KEEP = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR", "PYTHONPATH", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "CODEX_HOME"}
_KEEP_PREFIXES = ("LC_", "RESEARCH_AUTOMATION_")


class LaunchdError(Exception):
    pass


def available() -> bool:
    return sys.platform == "darwin" and shutil.which("launchctl") is not None


def label(name: str) -> str:
    return LABEL_PREFIX + name


def domain() -> str:
    return f"gui/{os.getuid()}"


def target(name: str) -> str:
    return f"{domain()}/{label(name)}"


def job_env(env: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if k in _KEEP or k.startswith(_KEEP_PREFIXES)}


def plist_data(name: str, args: list[str], env: dict[str, str], cwd: Path, out: Path) -> dict:
    return {
        "Label": label(name),
        "ProgramArguments": args,
        "EnvironmentVariables": job_env(env),
        "WorkingDirectory": str(cwd),
        "StandardOutPath": str(out),
        "StandardErrorPath": str(out),
        "RunAtLoad": True,
        # 落ちても自動では起動し直さない（再開は利用者が resume で決める）
        "KeepAlive": False,
        # ループが終わっても、ループが起動したプロセス（caffeinate など）を launchd に止めさせない
        "AbandonProcessGroup": True,
    }


def write_plist(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "wb") as f:
        plistlib.dump(data, f)
    os.replace(tmp, path)


def bootout(name: str) -> None:
    """前のジョブが残っていれば外す（なければ何もしない）。"""
    subprocess.run(["launchctl", "bootout", target(name)], capture_output=True, text=True)


def bootstrap(plist: Path) -> None:
    p = subprocess.run(["launchctl", "bootstrap", domain(), str(plist)], capture_output=True, text=True)
    if p.returncode != 0:
        raise LaunchdError((p.stderr or p.stdout).strip() or f"exit {p.returncode}")


def last_exit(name: str) -> str | None:
    """ジョブの最後の終わり方（launchctl print の last exit code など）。ジョブがなければ None。"""
    if not available():
        return None
    p = subprocess.run(["launchctl", "print", target(name)], capture_output=True, text=True)
    if p.returncode != 0:
        return None
    picked = []
    for line in p.stdout.splitlines():
        line = line.strip()
        if line.startswith(("state =", "last exit code =", "last terminating signal =", "runs =")):
            picked.append(line)
    return "、".join(picked) or None
