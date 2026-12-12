"""コマンド: start / stop / status / resume / finalize / direct / digest / conclude。

research-auto start    --repo <path> --name <名前> --objective <file> [--config <toml>] [--foreground]
research-auto stop     <名前> [--after-task | --summary | --conclude] [--wait] [--timeout <秒>]
research-auto status   [<名前>] [--json]
research-auto resume   <名前> | --repo <path> --branch research/<名前>  [--config <toml>] [--foreground]
research-auto finalize <名前> [--confirmed]
research-auto direct   <名前> <方針> | --file <file>
research-auto digest   [<名前>] [--check | --peek]
research-auto conclude <名前>
"""

from __future__ import annotations

import argparse
import faulthandler
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

from . import __version__, launchd
from .digest import DIGEST_FILE, build_digest
from .agents import AgentContext, AgentError, TurnStatus, create_agent
from .agents.orca import launch_in_worktree, session_exists
from .config import Settings, for_session, home_dir, load_settings, upgrade_stored
from .envfile import load_env
from .controller import Controller
from .gitops import (
    GitError,
    add_worktree_existing,
    add_worktree_new_branch,
    assert_push_restrictable,
    commit_count,
    commit_staged,
    current_branch,
    fetch,
    first_commit_adding,
    head,
    ref_exists,
    remotes,
    repo_toplevel,
    restrict_push,
    rev_parse,
    show_file,
    stage_all,
    status_lines,
    worktree_for_branch,
)
from .lock import LockHeld, SessionLock, lock_is_held, read_lock_pid
from .logging_setup import setup_logging
from .prompts import RESULT_JA
from .research_log import LOG_DIR, ResearchLog, log_rel, migrate_legacy
from .state import (
    ACTIVE,
    FAILED,
    FINISHED,
    STARTING,
    STATUS_JA,
    STOP_AFTER_TASK,
    STOP_CONCLUDE,
    STOP_NOW,
    STOP_SUMMARY,
    STOP_UNCONFIRMED,
    STOPPED,
    STOPPING,
    SessionState,
    SessionStore,
    list_sessions,
)
from .util import UserError, child_env, clip, elapsed_since, free_gb, now_iso, read_json, write_json_atomic

ROLE_JA = {"manager": "Manager", "worker": "Worker"}


# --- 共通 ---------------------------------------------------------------------


def make_controller(store: SessionStore, state: SessionState, settings: Settings, log) -> Controller:
    ctx = AgentContext(state.name, store.dir, Path(state.worktree_path), Path(state.repo_path), state.branch)

    def cfg(role: str) -> dict[str, Any]:
        base: dict[str, Any] = {"retries": settings.agent_retries, "retry_backoff_s": settings.agent_retry_backoff_s}
        base.update(getattr(settings, role))
        if base.get("launch") and state.agent_sessions.get(role):
            base["session"] = state.agent_sessions[role]
        return base

    manager = create_agent("manager", cfg("manager"), ctx)
    worker = create_agent("worker", cfg("worker"), ctx)
    return Controller(store, state, settings, manager, worker, log)


def start_caffeinate(settings: Settings) -> subprocess.Popen | None:
    if not settings.caffeinate or sys.platform != "darwin" or not shutil.which("caffeinate"):
        return None
    # このプロセスが生きている間だけスリープを防ぐ（-w）。Start / Resume ごとに張り直す
    return subprocess.Popen(
        ["caffeinate", "-ims", "-w", str(os.getpid())],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def run_loop(store: SessionStore, lock: SessionLock, to_stderr: bool) -> int:
    log = setup_logging(store.log_path, to_stderr)
    # Python ごと落ちたときの記録を標準エラー（バックグラウンドでは controller.out）に残す
    faulthandler.enable()
    state = store.load()
    settings = Settings.from_dict(state.settings)
    caff = start_caffeinate(settings)
    try:
        ctrl = make_controller(store, state, settings, log)
        ctrl.install_signal_handlers()
        ctrl.run()
    except Exception as e:  # noqa: BLE001  エージェントを作れなかったときなど
        log.exception("研究ループを始められませんでした")
        state.status = "failed"
        state.stop_kind = "abnormal"
        state.stop_reason = state.last_error = f"研究ループを始められませんでした: {e}"
        store.save(state)
        return 1
    finally:
        if caff is not None:
            caff.terminate()
        lock.release()
    final = store.load().status
    log.info("研究ループを終えます（%s）", STATUS_JA.get(final, final))
    return 0 if final == STOPPED else 1


def run_conclude_job(store: SessionStore, lock: SessionLock, to_stderr: bool) -> int:
    """止まっているセッションの確定だけをする（research-auto conclude が起動するジョブ）。セッションは止まったまま。"""
    log = setup_logging(store.log_path, to_stderr)
    faulthandler.enable()
    state = store.load()
    settings = Settings.from_dict(state.settings)
    caff = start_caffeinate(settings)
    ok = False
    try:
        ctrl = make_controller(store, state, settings, log)
        ctrl.install_signal_handlers()
        ok = ctrl.run_conclude_only()
    except Exception as e:  # noqa: BLE001  エージェントを作れなかったときなど
        log.exception("確定の処理を始められませんでした")
        token = (state.concluding or {}).get("requested_at")
        state.concluding = None
        state.last_conclude = {
            "at": now_iso(), "cycle": state.cycle, "ok": False, "detail": f"確定の処理を始められませんでした: {e}", "requested_at": token,
        }
        store.save(state)
    finally:
        if caff is not None:
            caff.terminate()
        lock.release()
    log.info("確定の処理を終えます（%s）", "確定しました" if ok else "確定できませんでした")
    return 0 if ok else 1


def use_launchd(settings: Settings) -> bool:
    if settings.launcher == "process":
        return False
    if settings.launcher == "launchd" and not launchd.available():
        raise UserError("launcher = \"launchd\" ですが、launchctl が使えません（macOS でだけ使えます）")
    return launchd.available()


# バックグラウンドで起動する内部のコマンド: (呼び名, やり直すときのコマンド)
JOBS = {"_loop": ("研究ループ", "resume"), "_conclude": ("確定の処理", "conclude")}


def launch(
    store: SessionStore,
    lock: SessionLock,
    foreground: bool,
    settings: Settings,
    job: str = "_loop",
    finished: Callable[[], bool] | None = None,
) -> int:
    """研究ループ（_loop）か確定の処理（_conclude）を起動する。finished は、短いジョブがもう終わったかを調べる関数。"""
    label, retry = JOBS[job]
    if foreground:
        print("前面で実行します。Ctrl-C で Stop と同じように止まります。")
        return run_loop(store, lock, to_stderr=True)
    if use_launchd(settings):
        try:
            return launch_launchd(store, lock, job, finished)
        except launchd.LaunchdError as e:
            if settings.launcher == "launchd":
                raise UserError(f"launchd で{label}を起動できませんでした: {e}。`research-auto {retry} {store.name}` でやり直してください") from e
            print(f"launchd で起動できなかったので、子プロセスとして起動します（{e}）", file=sys.stderr)
            lock.acquire()
    return launch_process(store, lock, job)


def _print_hints(store: SessionStore, job: str) -> None:
    print(f"  状況の確認: research-auto status {store.name}")
    if job == "_loop":
        print(f"  停止:       research-auto stop {store.name}")
    print(f"  ログ:       {store.log_path}")


def launch_launchd(store: SessionStore, lock: SessionLock, job: str = "_loop", finished: Callable[[], bool] | None = None) -> int:
    """研究ループ（か確定の処理）を launchd のジョブとして起動する。ジョブは自分でロックを取る。"""
    label = JOBS[job][0]
    launchd.bootout(store.name)
    plist = store.dir / "launchd.plist"
    args = [sys.executable, "-m", "research_automation", job, store.name]
    launchd.write_plist(plist, launchd.plist_data(store.name, args, child_env(), store.dir, store.out_path))
    # ロックをジョブに渡せないので、ここで外し、ジョブが取り直す
    lock.release()
    launchd.bootstrap(plist)
    deadline = time.monotonic() + 30
    pid = None
    done = False
    while time.monotonic() < deadline:
        held_pid = read_lock_pid(store.lock_path)
        if lock_is_held(store.lock_path) and held_pid and held_pid != os.getpid():
            pid = held_pid
            break
        if finished is not None and finished():
            done = True  # 短いジョブが、ロックを確かめる前に終わった
            break
        time.sleep(0.2)
    if pid is None and not done:
        tail = store.out_path.read_text(encoding="utf-8", errors="replace")[-1500:] if store.out_path.exists() else ""
        raise UserError(
            f"launchd で起動した{label}が、30 秒たってもロックを取りませんでした。"
            f"`research-auto status {store.name}` とログ（{store.log_path}）を確かめてください" + (f"\n{tail}" if tail.strip() else "")
        )
    started = f"PID {pid}" if pid else "もう終わりました"
    print(f"{label}を launchd で起動しました（{started}、ジョブ {launchd.label(store.name)}）。")
    _print_hints(store, job)
    return 0


def launch_process(store: SessionStore, lock: SessionLock, job: str = "_loop") -> int:
    """研究ループ（か確定の処理）を子プロセスとして起動し、ロックの記述子を渡す。"""
    fd = lock.hand_over()
    with open(store.out_path, "ab") as out:
        proc = subprocess.Popen(
            [sys.executable, "-m", "research_automation", job, store.name, "--lock-fd", str(fd)],
            pass_fds=(fd,),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=child_env(),
            cwd=str(store.dir),
        )
    # ロックは子プロセスが持ち続ける。親は記述子を閉じるだけ
    lock.close_without_unlock()
    print(f"{JOBS[job][0]}をバックグラウンドで起動しました（PID {proc.pid}）。")
    _print_hints(store, job)
    return 0


def ensure_worktree(repo: Path, state: SessionState) -> tuple[Path, bool]:
    """研究ブランチの Worktree を返す。なければ作り直す（2 つ目の値が True）。"""
    found = worktree_for_branch(repo, state.branch)
    if found:
        state.worktree_path = str(found)
        return found, False
    wt = Path(state.worktree_path)
    if wt.exists():
        raise UserError(f"{wt} はありますが、{state.branch} の Worktree になっていません。状態を確かめてから再開してください")
    if not ref_exists(repo, f"refs/heads/{state.branch}"):
        raise UserError(f"ブランチ {state.branch} がありません")
    wt.parent.mkdir(parents=True, exist_ok=True)
    add_worktree_existing(repo, wt, state.branch)
    return wt, True


def run_setup(settings: Settings, repo: Path, wt: Path, name: str) -> None:
    """設定の setup_command を研究用 Worktree の中で実行する。git で管理するファイルを変えたら失敗にする。"""
    if not settings.setup_command.strip():
        return
    print(f"Worktree を準備しています: {settings.setup_command}")
    env = {**os.environ, "RA_SOURCE_REPO": str(repo), "RA_WORKTREE": str(wt), "RA_SESSION": name}
    try:
        p = subprocess.run(settings.setup_command, shell=True, cwd=wt, env=env, timeout=settings.setup_timeout_s, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as e:
        raise UserError(f"準備のコマンドが {settings.setup_timeout_s:g} 秒で終わりませんでした") from e
    if p.returncode != 0:
        raise UserError(f"準備のコマンドが失敗しました（exit {p.returncode}）")
    changed = status_lines(wt)
    if changed:
        raise UserError(
            "準備のコマンドが git で管理するファイルを変えました。.gitignore で無視されるファイルだけを作るようにしてください: "
            + ", ".join(clip(x, 80) for x in changed[:5])
        )


def prepare_launched_agents(state: SessionState, settings: Settings, roles: tuple[str, ...] = ("manager", "worker")) -> None:
    """設定に launch があるエージェントを研究用 Worktree で起動する。前のチャットが残っていれば使い続ける。"""
    for role in roles:
        cfg = getattr(settings, role)
        if cfg.get("backend") != "orca" or not cfg.get("launch"):
            state.agent_sessions.pop(role, None)
            continue
        old = state.agent_sessions.get(role)
        if old and session_exists(cfg, old):
            print(f"{ROLE_JA[role]} は前回のチャットを使います（{old}）")
            continue
        print(f"{ROLE_JA[role]} のエージェント（{cfg['launch']}）を研究用 Worktree で起動しています…")
        sid = launch_in_worktree(cfg, Path(state.worktree_path), f"research-auto {state.name} {ROLE_JA[role]}")
        state.agent_sessions[role] = sid
        print(f"  チャット: {sid}")


def remove_started(repo: Path, wt: Path, branch: str) -> None:
    """Start の途中で失敗したとき、作ったばかりの Worktree とブランチを消す。"""
    for args in (["worktree", "remove", "--force", str(wt)], ["branch", "-D", branch]):
        p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
        if p.returncode != 0:
            print(f"  片付けに失敗しました: git {' '.join(args)}: {p.stderr.strip()}", file=sys.stderr)


# --- start --------------------------------------------------------------------


def check_free_space(settings: Settings, path: Path) -> None:
    """空き容量が下限を下回っていたら、研究を始めない。"""
    if not settings.min_free_gb:
        return
    free = free_gb(path)
    if free is not None and free < settings.min_free_gb:
        raise UserError(f"空き容量が {free:.1f}GB で、下限の {settings.min_free_gb:g}GB を下回っています。容量を空けてからやり直してください")


def cmd_start(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    store = SessionStore(home_dir(), args.name)
    if store.exists():
        raise UserError(f"セッション「{store.name}」はすでにあります。再開するときは resume を使ってください")
    objective_path = Path(args.objective).expanduser()
    if not objective_path.is_file():
        raise UserError(f"研究目的のファイルがありません: {objective_path}")
    objective = objective_path.read_text(encoding="utf-8")
    if not objective.strip():
        raise UserError("研究目的のファイルが空です")
    repo = repo_toplevel(args.repo)
    if settings.remote not in remotes(repo):
        raise UserError(f"リモート「{settings.remote}」がありません: {repo}")
    assert_push_restrictable(repo)
    check_free_space(settings, repo)
    branch = f"research/{store.name}"
    wt = Path(settings.worktree_root).expanduser() / repo.name / store.name

    lock = SessionLock(store.lock_path)
    try:
        lock.acquire()
    except LockHeld as e:
        raise UserError(f"セッション「{store.name}」は別のプロセスが準備しています（{e}）") from e
    setup_logging(store.log_path)
    created_worktree = False
    try:
        print(f"{settings.remote} から最新の状態を取得しています…")
        fetch(repo, settings.remote)
        base_commit = rev_parse(repo, settings.base_ref)
        if ref_exists(repo, f"refs/heads/{branch}") or ref_exists(repo, f"refs/remotes/{settings.remote}/{branch}"):
            raise UserError(f"ブランチ {branch} はすでにあります。続きをするときは resume --repo {repo} --branch {branch} を使ってください")
        if wt.exists():
            raise UserError(f"Worktree の場所がすでにあります: {wt}")
        wt.parent.mkdir(parents=True, exist_ok=True)
        add_worktree_new_branch(repo, wt, branch, settings.base_ref)
        created_worktree = True
        if (wt / log_rel(store.name) / "session.json").exists():
            raise UserError(
                f"{settings.base_ref} にもう {log_rel(store.name)}/ があります（同じ名前の研究がマージされています）。別の名前にしてください"
            )
        restrict_push(repo, wt)
        run_setup(settings, repo, wt, store.name)
        created = now_iso()
        rlog = ResearchLog(wt, store.name)
        rlog.init(
            objective,
            {
                "name": store.name,
                "repo_path": str(repo),
                "branch": branch,
                "base_ref": settings.base_ref,
                "base_commit": base_commit,
                "created_at": created,
                "tool": f"research-automation {__version__}",
            },
        )
        rlog.append({"type": "event", "event": "start", "base_ref": settings.base_ref, "base_commit": base_commit})
        stage_all(wt, int(settings.max_file_size_mb * 1_000_000))
        start_commit = commit_staged(wt, f"[research-auto] {store.name}: 研究開始")
        assert start_commit
        state = SessionState(
            name=store.name,
            repo_path=str(repo),
            branch=branch,
            worktree_path=str(wt),
            base_ref=settings.base_ref,
            base_commit=base_commit,
            start_commit=start_commit,
            created_at=created,
            status=STARTING,
            run_started_at=created,
            run_start_commit=start_commit,
            run_start_cycle=0,
            settings=settings.to_dict(),
        )
        prepare_launched_agents(state, settings)
        store.clear_stop()
        store.save(state)
    except BaseException:
        lock.release()
        if created_worktree:
            print("準備の途中で失敗したので、作った Worktree とブランチを消します", file=sys.stderr)
            remove_started(repo, wt, branch)
        raise
    print(f"研究を始めます: ブランチ {branch}（{settings.base_ref} = {base_commit[:10]} から）")
    print(f"  Worktree: {wt}")
    return launch(store, lock, args.foreground, settings)


# --- stop ---------------------------------------------------------------------


def describe_task(task: dict[str, Any] | None) -> str:
    if not task:
        return "なし"
    return (
        f"サイクル {task.get('cycle')} の {ROLE_JA.get(task.get('role', ''), task.get('role'))}「{clip(task.get('title'), 60)}」"
        f"（開始から {elapsed_since(task.get('started_at'))}）"
    )


def conclude_settings(state: SessionState) -> Settings:
    """確定に使う設定（前の版で保存した設定は、今の版の既定に合わせて読む）。確定を使えない設定なら断る。"""
    settings = Settings.from_dict(upgrade_stored(state.settings)[0])
    if not settings.conclusions_file or not settings.status_file:
        raise UserError("設定の conclusions_file か status_file が空なので、確定版を書けません")
    return settings


def check_loop_supports_conclude(state: SessionState) -> None:
    """動いている研究ループが、確定に対応した版で起動したものか。前の版のループは確定の指示を知らない。"""
    if "conclusions_file" not in (state.settings or {}):
        raise UserError(
            "この研究ループは、確定に対応する前の版で起動しています。"
            f"`research-auto stop {state.name} --after-task` で止めてから `research-auto conclude {state.name}` を実行するか、"
            "止めて resume した後に確定してください"
        )


def cmd_stop(args: argparse.Namespace) -> int:
    store = SessionStore(home_dir(), args.name)
    state = store.load()
    if state.status in FINISHED:
        print(f"セッション「{store.name}」はすでに止まっています（{STATUS_JA[state.status]}）")
        if state.concluding and lock_is_held(store.lock_path):
            print("  いまは確定の処理（Manager が確定版を書いています）が動いています。終わるとそのまま止まります。")
        if args.conclude:
            print(f"  止まったまま確定するときは `research-auto conclude {store.name}` を実行してください")
        return 0
    if not lock_is_held(store.lock_path):
        raise UserError(
            f"研究ループのプロセスがありません（落ちています）。`research-auto resume {store.name}` で再開するか、"
            f"`research-auto finalize {store.name}` で後処理をしてください"
        )
    if args.conclude:
        conclude_settings(state)
        check_loop_supports_conclude(state)
    mode = STOP_CONCLUDE if args.conclude else STOP_SUMMARY if args.summary else STOP_AFTER_TASK if args.after_task else STOP_NOW
    before = store.stop_mode()
    effective = store.request_stop(mode=mode)
    task = state.current_task or {}
    reserved = store.conclude_requested() and not state.concluding
    if effective != mode:
        print("すでに、すぐに止める指示が出ています。そのまま止めます。")
    elif mode == STOP_NOW:
        changed = "（前の予約を、すぐに止める指示に変えました）" if before in (STOP_AFTER_TASK, STOP_SUMMARY, STOP_CONCLUDE) else ""
        print(f"Stop を指示しました{changed}。新しいタスクは始めず、実行中のタスクに停止の指示を送り、止まったことを確かめてから成果をまとめます。")
        if task.get("conclude"):
            print(f"  Manager が書いている途中の確定版は元に戻し、確定しません。止まった後に `research-auto conclude {store.name}` で、止めたまま確定できます。")
        elif reserved:
            print(f"  確定の予約（確定版の作成）は取り消します。止まった後に `research-auto conclude {store.name}` で、止めたまま確定できます。")
    else:
        if mode == STOP_AFTER_TASK:
            print("Stop を予約しました。実行中のタスクには割り込まず、今のサイクルが終わってから止めます。")
        elif mode == STOP_SUMMARY:
            print(
                "Stop を予約しました。実行中のタスクには割り込まず、今のサイクルが終わったら、"
                f"Worker にここまでの成果のまとめ（{log_rel(store.name)}/reports/ の *-summary.md）を書かせてから止めます。"
            )
        else:
            conc = Settings.from_dict(state.settings).conclusions_path(store.name)
            print(
                "Stop を予約しました。実行中のタスクには割り込まず、今のサイクルが終わったら、"
                f"Manager に確定版（{conc}）を書かせ、確定版と研究の状況のファイルを研究ブランチにコミットしてから止めます。"
            )
        if mode != STOP_CONCLUDE and (reserved or task.get("conclude")):
            print("  確定の予約があるので、確定版を書いてから止めます。")
        print(f"  実行中のタスク: {describe_task(task)}")
        if task.get("conclude"):
            print("  Manager が確定版を書いている途中です。書き終えてから止めます。")
        else:
            print("  Manager が次のタスクを決めている途中なら、そのタスクを Worker が終えるまで待ちます。")
        print(f"  すぐに止めたくなったら `research-auto stop {store.name}` を実行してください")
    if not args.wait:
        print(f"進み具合は `research-auto status {store.name}` で確かめられます")
        return 0
    deadline = time.monotonic() + args.timeout if args.timeout else None
    while True:
        state = store.load()
        held = lock_is_held(store.lock_path)
        if state.status in FINISHED and not held:
            break
        if not held and state.status not in FINISHED:
            print("研究ループのプロセスが途中で終わりました。status で確かめてください", file=sys.stderr)
            return 1
        if deadline is not None and time.monotonic() > deadline:
            print("待つのをやめました（停止の処理は続いています）", file=sys.stderr)
            return 1
        time.sleep(0.3)
    print_info(session_info(store))
    return 0 if state.status == STOPPED else 1


# --- status -------------------------------------------------------------------


def session_info(store: SessionStore) -> dict[str, Any]:
    st = store.load()
    alive = lock_is_held(store.lock_path)
    crashed = st.status in ACTIVE and not alive
    info: dict[str, Any] = asdict(st)
    cfg = info.pop("settings", None) or {}
    info.update(
        alive=alive,
        loop_pid=read_lock_pid(store.lock_path) if alive else None,
        crashed=crashed,
        display_status="Controller が落ちています（resume か finalize を実行してください）" if crashed else STATUS_JA.get(st.status, st.status),
        stop_requested=store.stop_requested(),
        stop_mode=store.stop_mode(),
        log_path=str(store.log_path),
        unconfirmed_note=str(store.unconfirmed_note_path) if store.unconfirmed_note_path.exists() else None,
        pending_directions=sum(1 for d in store.directions() if int(d.get("id", 0)) > st.directions_seen),
        exit_info=launchd.last_exit(st.name) if crashed else None,
    )
    repo, wt = Path(st.repo_path), Path(st.worktree_path)
    try:
        info["commits_since_start"] = commit_count(repo, st.start_commit, f"refs/heads/{st.branch}")
    except GitError:
        info["commits_since_start"] = None
    info["free_gb"] = free_gb(wt if wt.exists() else repo)
    info["min_free_gb"] = float(cfg.get("min_free_gb", Settings.min_free_gb))
    info["warn_free_gb"] = float(cfg.get("warn_free_gb", Settings.warn_free_gb))
    try:
        info["uncommitted_changes"] = len(status_lines(wt)) if wt.exists() else None
    except GitError:
        info["uncommitted_changes"] = None
    rlog = ResearchLog(wt, st.name)
    cycles = rlog.cycles() if wt.exists() else []
    info["log_dir"] = str(rlog.dir)
    status_file = for_session(str(cfg.get("status_file", Settings.status_file) or ""), st.name)
    info["status_path"] = str(wt / status_file) if status_file and (wt / status_file).is_file() else None
    # 前の版で保存した設定（conclusions_file がない）は、resume か conclude で切り替えるまで確定版を持たない
    conclusions_file = for_session(str(cfg.get("conclusions_file") or ""), st.name)
    info["conclusions_path"] = str(wt / conclusions_file) if conclusions_file and (wt / conclusions_file).is_file() else None
    info["conclude_requested"] = store.conclude_requested()
    # 止まっているセッションの確定の処理が、終わりの記録を残さずに終わった
    info["conclude_interrupted"] = bool(st.concluding) and not alive and st.status in (STOPPED, FAILED)
    info["recent_cycles"] = [
        {
            "cycle": c.get("cycle"),
            "title": (c.get("task") or {}).get("title"),
            "result": c.get("result"),
            "request_to_user": c.get("request_to_user", ""),
        }
        for c in cycles[-3:]
    ]
    return info


def conclude_status_lines(info: dict[str, Any]) -> list[str]:
    """status に出す、確定の予約、確定の途中、前回の確定。"""
    lines = []
    concluding = info.get("concluding")
    if concluding and info.get("alive"):
        since = elapsed_since(concluding.get("started_at") or concluding.get("requested_at"))
        lines.append(
            f"  確定: Manager が確定版を書いています（サイクル {concluding.get('cycle')} まで" + (f"、開始から {since}" if since else "") + "）。"
            "書き終えたら、確定版と研究の状況のファイルだけを研究ブランチにコミットします"
        )
    elif info.get("conclude_interrupted"):
        lines.append(f"  確定: 確定の処理が途中で終わりました。もう一度 `research-auto conclude {info['name']}` を実行するか、resume してください")
    if info.get("conclude_requested") and not concluding:
        lines.append("  確定の予約: 今のサイクルが終わったら、Manager に確定版を書かせます（研究は続けます）")
    last = info.get("last_conclude") or {}
    if last:
        when = str(last.get("at") or "")[:16].replace("T", " ")
        if last.get("ok"):
            commit = f"、コミット {str(last.get('commit'))[:10]}" if last.get("commit") else ""
            lines.append(f"  前回の確定: {when}、サイクル {last.get('cycle')} まで（{last.get('path')}{commit}）")
        else:
            lines.append(f"  前回の確定: {when} に失敗しました（{clip(last.get('detail'), 300)}）")
    return lines


def print_info(info: dict[str, Any]) -> None:
    status = info["display_status"]
    if info["alive"] and info.get("loop_pid"):
        status += f"（PID {info['loop_pid']}）"
    lines = [f"セッション: {info['name']}", f"  状態: {status}"]
    task = info.get("current_task")
    cyc = f"  サイクル: 通算 {info['cycle']}"
    if task:
        label = "止まったことを確認できていないタスク" if info["status"] == STOP_UNCONFIRMED or info["crashed"] else "実行中"
        cyc += (
            f"（{label}: サイクル {task.get('cycle')} の {ROLE_JA.get(task.get('role'), task.get('role'))}"
            f"「{clip(task.get('title'), 60)}」、開始から {elapsed_since(task.get('started_at'))}）"
        )
    lines.append(cyc)
    if info.get("attention"):
        lines.append(f"  注意: {info['attention']}")
    limit = (task or {}).get("usage_limit")
    if limit:
        role = ROLE_JA.get(task.get("role"), task.get("role"))
        resets = str(limit.get("resets_at") or "")[:16].replace("T", " ") or "不明"
        lines.append(
            f"  利用上限: {role} が AI の利用上限に達して待っています（{str(limit.get('since'))[:16].replace('T', ' ')} から。"
            f"戻る見込み: {resets}）。上限が戻ると続きが始まります（Orca の自動再開か、research-auto の指示）"
        )
    if info.get("exit_info"):
        lines.append(f"  落ちたときの記録（launchd）: {info['exit_info']}")
    if task and task.get("request_to_user"):
        lines.append(f"  Manager から利用者への相談（サイクル {task.get('cycle')}）: {clip(task['request_to_user'], 500)}")
    mode = info.get("stop_mode")
    if mode == STOP_AFTER_TASK:
        lines.append("  Stop の予約: 今のサイクルが終わったら止めます（実行中のタスクには割り込みません）")
    elif mode == STOP_SUMMARY:
        if task and task.get("summary"):
            lines.append("  Stop の予約: Worker が成果のまとめを書いています。書き終えたら止めます")
        else:
            lines.append("  Stop の予約: 今のサイクルが終わったら、Worker に成果のまとめを書かせてから止めます")
    elif mode == STOP_CONCLUDE:
        if info.get("concluding"):
            lines.append("  Stop の予約: Manager が確定版を書いています。書き終えたら止めます")
        else:
            lines.append("  Stop の予約: 今のサイクルが終わったら、Manager に確定版を書かせてから止めます")
    elif info.get("stop_requested"):
        lines.append("  Stop の指示: 受け付け済み（停止の処理を待っています）")
    lines += conclude_status_lines(info)
    if info.get("pending_directions"):
        lines.append(f"  方針の指示: まだ Manager に伝えていないものが {info['pending_directions']} 件（次のタスクを決めるときに伝えます）")
    if info.get("stop_reason") and info["status"] in FINISHED:
        lines.append(f"  停止の理由: {info['stop_reason']}")
    if info.get("last_error"):
        lines.append(f"  エラー: {info['last_error']}")
    branch = f"  ブランチ: {info['branch']}"
    extra = []
    if info.get("commits_since_start") is not None:
        extra.append(f"研究開始から {info['commits_since_start']} コミット")
    if info.get("uncommitted_changes"):
        extra.append(f"コミットしていない変更 {info['uncommitted_changes']} 件")
    if extra:
        branch += f"（{'、'.join(extra)}）"
    lines += [branch, f"  Worktree: {info['worktree_path']}"]
    free = info.get("free_gb")
    if free is not None:
        disk = f"  空き容量: {free:.1f}GB"
        if info.get("min_free_gb"):
            disk += f"（{info['min_free_gb']:g}GB を下回ると研究を止めます）"
        if info.get("warn_free_gb") and free < info["warn_free_gb"]:
            disk += f"。{info['warn_free_gb']:g}GB を下回ったので、Manager と Worker に片付けを促しています"
        lines.append(disk)
    for role, sid in (info.get("agent_sessions") or {}).items():
        lines.append(f"  {ROLE_JA.get(role, role)} のチャット（Worktree で起動）: {sid}")
    if info.get("status_path"):
        lines.append(f"  研究の状況（Manager が毎サイクル更新）: {info['status_path']}")
    if info.get("conclusions_path"):
        lines.append(f"  この研究の確定版（利用者に頼まれて Manager が書いたもの）: {info['conclusions_path']}")
    if info.get("last_report_path"):
        lines.append(f"  停止時のまとめ: {info['last_report_path']}")
    if info.get("summary_path"):
        lines.append(f"  成果のまとめ（止める前に Worker が書いたもの）: {info['summary_path']}")
    if info.get("unconfirmed_note"):
        lines.append(f"  停止を確認できていない件の記録: {info['unconfirmed_note']}")
    if info.get("recent_cycles"):
        lines.append("  直近のサイクル:")
        for c in info["recent_cycles"]:
            lines.append(f"    - {c['cycle']}「{clip(c['title'] or '（タスクなし）', 60)}」: {RESULT_JA.get(c['result'], c['result'])}")
            if c.get("request_to_user"):
                lines.append(f"      利用者への相談: {clip(c['request_to_user'], 500)}")
    lines.append(f"  ログ: {info['log_path']}")
    print("\n".join(lines))


def cmd_status(args: argparse.Namespace) -> int:
    home = home_dir()
    names = [args.name] if args.name else list_sessions(home)
    if not names:
        print("セッションはありません")
        return 0
    infos = [session_info(SessionStore(home, n)) for n in names]
    if args.json:
        print(json.dumps(infos[0] if args.name else infos, ensure_ascii=False, indent=2))
        return 0
    for i, info in enumerate(infos):
        if i:
            print()
        print_info(info)
    return 0


# --- digest -------------------------------------------------------------------


def cmd_digest(args: argparse.Namespace) -> int:
    """前回の報告の後に増えた研究の進みを出す（毎朝の定期報告用）。"""
    home = home_dir()
    names = [args.name] if args.name else list_sessions(home)
    texts: list[str] = []
    any_new = False
    for name in names:
        store = SessionStore(home, name)
        if not store.exists():
            if args.name:
                raise UserError(f"セッション「{name}」の記録がありません")
            continue
        info = session_info(store)
        wt = Path(info["worktree_path"])
        entries = ResearchLog(wt, name).entries() if wt.exists() else []
        path = store.dir / DIGEST_FILE
        try:
            mark = read_json(path) if path.exists() else None
        except (OSError, ValueError):
            mark = None
        d = build_digest(name, info, entries, mark)
        any_new = any_new or d.has_new
        if args.check:
            continue
        if d.has_new:
            texts.append(d.text)
        changed = mark is None or {k: mark.get(k) for k in ("lines", "alert")} != {k: d.mark[k] for k in ("lines", "alert")}
        if not args.peek and (d.has_new or changed):
            write_json_atomic(path, d.mark)
    if args.check:
        return 0 if any_new else 1
    print("\n\n".join(texts) if texts else "前回の報告の後、新しい進みはありません")
    return 0


# --- resume -------------------------------------------------------------------


def rebuild_state(name: str, repo: Path, branch: str, settings: Settings) -> SessionState:
    """手元に記録がないとき、研究ブランチの research-log/ から状態を作る。"""
    if not ref_exists(repo, f"refs/heads/{branch}"):
        raise UserError(f"ブランチ {branch} がありません")
    # 今の版は research-log/<名前>/、前の版は research-log/ の直下に記録がある
    log_dir = log_rel(name)
    meta_text = show_file(repo, branch, f"{log_dir}/session.json")
    if meta_text is None:
        log_dir = LOG_DIR
        meta_text = show_file(repo, branch, f"{log_dir}/session.json")
    if meta_text is None:
        raise UserError(f"{branch} に {log_rel(name)}/session.json がありません。research-auto で作った研究ブランチではないようです")
    meta = json.loads(meta_text)
    # 研究開始のコミット（記録を移した版でも、移す前の場所を最初に追加したコミット）
    start_commit = first_commit_adding(repo, branch, f"{LOG_DIR}/session.json") or first_commit_adding(
        repo, branch, f"{log_rel(name)}/session.json"
    )
    journal = show_file(repo, branch, f"{log_dir}/journal.jsonl") or ""
    last_cycle = 0
    for line in journal.splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("type") == "cycle":
            last_cycle = max(last_cycle, int(e.get("cycle", 0)))
    wt = worktree_for_branch(repo, branch) or Path(settings.worktree_root).expanduser() / repo.name / name
    return SessionState(
        name=name,
        repo_path=str(repo),
        branch=branch,
        worktree_path=str(wt),
        base_ref=meta.get("base_ref", settings.base_ref),
        base_commit=meta["base_commit"],
        start_commit=start_commit or meta["base_commit"],
        created_at=meta.get("created_at", now_iso()),
        status=STOPPED,
        cycle=last_cycle,
        settings=settings.to_dict(),
    )


def cmd_resume(args: argparse.Namespace) -> int:
    name = args.name
    if not name and args.branch:
        name = args.branch.split("/", 1)[1] if args.branch.startswith("research/") else args.branch.replace("/", "-")
    if not name:
        raise UserError("セッション名か --branch を指定してください")
    store = SessionStore(home_dir(), name)
    lock = SessionLock(store.lock_path)
    try:
        lock.acquire()
    except LockHeld as e:
        raise UserError(f"セッション「{name}」は動いています。二重には起動できません（{e}）") from e
    log = setup_logging(store.log_path)
    switched = False
    try:
        override = load_settings(args.config) if args.config else None
        if store.exists():
            state = store.load()
            if args.repo and repo_toplevel(args.repo).resolve() != Path(state.repo_path).resolve():
                raise UserError(f"セッション「{name}」のリポジトリは {state.repo_path} です")
            if args.branch and args.branch != state.branch:
                raise UserError(f"セッション「{name}」のブランチは {state.branch} です")
            if override:
                settings = override
            else:
                # 前の版で保存した設定は、研究ごとの状況のファイルと確定版に切り替える
                stored, switched = upgrade_stored(state.settings)
                settings = Settings.from_dict(stored)
        else:
            if not (args.repo and args.branch):
                raise UserError("手元にこのセッションの記録がありません。--repo と --branch を指定すると、研究ブランチから再開できます")
            settings = override or load_settings(None)
            state = rebuild_state(name, repo_toplevel(args.repo), args.branch, settings)
            print("手元に記録がないので、研究ブランチの研究の記録（research-log/）から状態を作りました")
        if state.status == STOP_UNCONFIRMED:
            raise UserError(
                "前回の停止で、タスクが止まったことを確認できていません（成果は未確定です）。"
                f"止まったことを確かめてから `research-auto finalize {name}` を実行してください。詳細: {store.unconfirmed_note_path}"
            )
        repo = Path(state.repo_path)
        check_free_space(settings, repo)
        wt, recreated = ensure_worktree(repo, state)
        if current_branch(wt) != state.branch:
            raise UserError(f"Worktree {wt} のブランチが {state.branch} ではありません。直してから再開してください")
        restrict_push(repo, wt)
        if recreated:
            print(f"Worktree がなかったので作り直しました: {wt}")
            run_setup(settings, repo, wt, name)
        if migrate_legacy(wt, name):
            print(f"研究の記録を、研究ごとのフォルダ（{log_rel(name)}/）に移しました")
        if switched:
            print(
                f"研究の状況のファイルを、研究ごとのファイル（{settings.status_path(name)}）に切り替えました。"
                "Manager が記録から作り直します。前の RESEARCH_STATUS.md は消さずに残します"
            )
        state.settings = settings.to_dict()
        if state.status in (STOPPED, FAILED):
            settle_stale_conclude(store, state, settings, log)
        adopted = False
        if state.status in ACTIVE:
            print("前回は Controller が落ちていました。実行中だったタスクを確かめます…")
            ctrl = make_controller(store, state, settings, log)
            outcome = ctrl.recover_after_crash()
            if outcome == "unconfirmed":
                raise UserError(
                    "Controller が落ちていた間のタスクの状態を確かめられません。成果は確定せず、再開もしません。"
                    f"止まったことを確かめてから `research-auto finalize {name}` を実行してください。詳細: {store.unconfirmed_note_path}"
                )
            if outcome == "ingested":
                print(f"  落ちていた間に終わったタスクを、サイクル {state.cycle} として取り込みました")
            if outcome == "concluded":
                ok = (state.last_conclude or {}).get("ok")
                print(f"  落ちていた間に終わった確定を取り込みました（{'確定版をコミットしました' if ok else '確定できませんでした'}）")
            if outcome == "adopt":
                adopted = True
                task = state.current_task or {}
                print(f"  サイクル {task.get('cycle')} の {ROLE_JA.get(task.get('role'), task.get('role'))} はまだ終わっていないので、引き継いで待ちます")
        prepare_launched_agents(state, settings)
        rlog = ResearchLog(wt, name)
        state.cycle = max(state.cycle, rlog.last_cycle_number())
        state.status = STARTING
        state.run_started_at = now_iso()
        state.run_start_commit = head(wt)
        state.run_start_cycle = state.cycle
        state.consecutive_failures = 0
        if not adopted:
            state.current_task = None
        state.attention = None
        state.last_error = None
        state.stop_kind = None
        state.stop_reason = None
        task = state.current_task or {}
        # 引き継ぐのが確定のターンなら、確定の途中であることを status に出す
        state.concluding = (
            {"requested_at": task.get("token"), "cycle": task.get("cycle"), "via": task.get("via")} if adopted and task.get("conclude") else None
        )
        rlog.append({"type": "event", "event": "resume", "head": state.run_start_commit})
        store.clear_stop()
        store.save(state)
    except BaseException:
        lock.release()
        raise
    print(f"セッション「{name}」をサイクル {state.cycle + 1} から再開します（Worktree: {state.worktree_path}）")
    return launch(store, lock, args.foreground, settings)


# --- finalize -----------------------------------------------------------------


def cmd_finalize(args: argparse.Namespace) -> int:
    store = SessionStore(home_dir(), args.name)
    lock = SessionLock(store.lock_path)
    try:
        lock.acquire()
    except LockHeld as e:
        raise UserError(f"セッション「{args.name}」は動いています。止めるときは stop を使ってください（{e}）") from e
    log = setup_logging(store.log_path)
    try:
        state = store.load()
        crashed = state.status in ACTIVE
        if state.status != STOP_UNCONFIRMED and not crashed:
            raise UserError(
                "finalize は、停止を確認できていないセッションか、Controller が落ちたセッションに使います"
                f"（いまの状態: {STATUS_JA.get(state.status, state.status)}）"
            )
        settings = Settings.from_dict(state.settings)
        ctrl = make_controller(store, state, settings, log)
        task = state.current_task
        if task and not args.confirmed:
            agent = ctrl.agents[task["role"]]
            try:
                ts = agent.wait_turn(task["turn_id"], 1)
            except AgentError as e:
                raise UserError(
                    f"タスクの状態を確かめられません（{e}）。ご自身で止まったことを確かめたら --confirmed を付けて実行してください"
                ) from e
            if ts.status == TurnStatus.LIMITED:
                print("タスクは AI の利用上限で止まっています。上限が戻ると Orca が自動で続きを始めることがあるので、Orca でチャットを確かめてください")
            elif ts.status not in (TurnStatus.DONE, TurnStatus.FAILED):
                raise UserError(
                    f"タスクはまだ止まっていません（{ts.status.value}）。成果は確定しません。止まってからもう一度実行してください"
                )
        if task and args.confirmed:
            log.info("利用者が止まったことを確かめたとして、後処理をします")
        if crashed and not state.stop_kind:
            state.stop_kind = "abnormal"
            state.stop_reason = "Controller が落ちていました"
        ctrl.finalize()
        if launchd.available():
            launchd.bootout(store.name)
    finally:
        lock.release()
    print_info(session_info(store))
    return 0 if store.load().status == STOPPED else 1


# --- direct -------------------------------------------------------------------


def cmd_direct(args: argparse.Namespace) -> int:
    store = SessionStore(home_dir(), args.name)
    state = store.load()
    if args.file:
        text = Path(args.file).expanduser().read_text(encoding="utf-8")
    else:
        text = " ".join(args.text)
    text = text.strip()
    if not text:
        raise UserError("方針の指示が空です")
    number = store.add_direction(text)
    print(f"方針の指示 {number} を受け付けました。Manager が次のタスクを決めるときに伝えます。")
    if state.status in FINISHED or not lock_is_held(store.lock_path):
        print("  いまは研究が止まっているので、再開したときに伝えます。")
    return 0


# --- conclude -----------------------------------------------------------------


def settle_stale_conclude(store: SessionStore, state: SessionState, settings: Settings, log) -> None:
    """止まっているセッションで、前の確定の処理が終わりの記録を残さずに終わっていたら片付ける。

    確定の Manager のターンが終わっていれば、その返答を取り込む（確定版をコミットするか、失敗として記録する）。
    まだ動いていれば断る。
    """
    task = state.current_task
    if task and task.get("conclude"):
        ctrl = make_controller(store, state, settings, log)
        try:
            ts = ctrl.agents["manager"].wait_turn(task["turn_id"], 1)
        except AgentError as e:
            raise UserError(
                f"前回の確定の Manager のターンの状態を確かめられません（{e}）。Orca でチャットを確かめてから、もう一度実行してください"
            ) from e
        if ts.status not in (TurnStatus.DONE, TurnStatus.FAILED):
            raise UserError(
                f"前回の確定の Manager のターンがまだ終わっていません（{ts.status.value}）。"
                "Orca でチャットを確かめ、終わってからもう一度実行してください"
            )
        reply = ctrl._safe_reply(ctrl.agents["manager"], task["turn_id"])
        state.current_task = None
        ok = ctrl._conclude_finish(task, "done" if ts.status == TurnStatus.DONE else "failed", reply)
        print(f"前回の確定の処理が途中で終わっていたので、終わっていた Manager の返答を取り込みました（{'確定しました' if ok else '確定できませんでした'}）")
    state.concluding = None
    if (state.last_error or "").startswith("確定の Manager のターン"):
        state.last_error = None  # 片付けたので、前の確定の処理のエラーは消す
    store.save(state)


def reserve_conclude(store: SessionStore, state: SessionState, settings: Settings) -> int:
    """研究ループが動いているとき: 今のサイクルの後に確定版を書かせる予約をする（研究は続ける）。"""
    check_loop_supports_conclude(state)
    mode = store.stop_mode()
    task = state.current_task or {}
    if state.status == STOPPING or mode == STOP_NOW:
        raise UserError(
            f"停止の処理中です。止まってから `research-auto conclude {store.name}` を実行すると、止めたまま確定できます"
        )
    if task.get("conclude") or state.concluding:
        raise UserError("いま Manager が確定版を書いています。終わってから、もう一度実行してください")
    if store.conclude_requested() or mode == STOP_CONCLUDE:
        raise UserError("確定はすでに予約されています（今のサイクルが終わったら、Manager が確定版を書きます）")
    store.request_conclude()
    print(
        "確定を予約しました。実行中のタスクには割り込まず、今のサイクルが終わってコミットした後、次のタスクを決める前に、"
        f"Manager に確定版（{settings.conclusions_path(store.name)}）を書かせます。"
    )
    print("  書き終えたら、確定版と研究の状況のファイルだけを研究ブランチにコミットし、研究を続けます（main には入れません）。")
    print(f"  実行中のタスク: {describe_task(task)}")
    if mode in (STOP_AFTER_TASK, STOP_SUMMARY):
        print("  Stop の予約もあるので、確定版を書いた後に止めます。")
    print(f"  進み具合は `research-auto status {store.name}` で確かめられます")
    return 0


def start_conclude(store: SessionStore) -> int:
    """止まっているセッション: 確定だけをするジョブを起動する（セッションは止まったまま）。"""
    name = store.name
    lock = SessionLock(store.lock_path)
    try:
        lock.acquire()
    except LockHeld as e:
        if store.load().concluding:
            raise UserError(f"確定の処理がもう動いています。終わるまでお待ちください（{e}）") from e
        raise UserError(f"セッション「{name}」は、別の処理（resume や finalize など）が動いています（{e}）") from e
    log = setup_logging(store.log_path)
    try:
        state = store.load()
        if state.status not in (STOPPED, FAILED):
            raise UserError(f"セッションの状態が変わりました（{STATUS_JA.get(state.status, state.status)}）。status を確かめてから、もう一度実行してください")
        stored, switched = upgrade_stored(state.settings)
        settings = conclude_settings(state)
        wt = Path(state.worktree_path)
        if not wt.exists():
            raise UserError(f"Worktree（{wt}）がありません。先に `research-auto resume {name}` で作り直してください")
        if current_branch(wt) != state.branch:
            raise UserError(f"Worktree {wt} のブランチが {state.branch} ではありません。直してから実行してください")
        check_free_space(settings, Path(state.repo_path))
        if migrate_legacy(wt, name):
            print(f"研究の記録を、研究ごとのフォルダ（{log_rel(name)}/）に移しました")
        if switched:
            print(f"研究の状況のファイルを、研究ごとのファイル（{settings.status_path(name)}）に切り替えました。前の RESEARCH_STATUS.md は消さずに残します")
        state.settings = settings.to_dict()
        settle_stale_conclude(store, state, settings, log)
        state.cycle = max(state.cycle, ResearchLog(wt, name).last_cycle_number())
        if state.cycle < 1:
            raise UserError("まだ終わったサイクルがないので、確定するものがありません")
        prepare_launched_agents(state, settings, roles=("manager",))
        store.clear_conclude()
        token = now_iso()
        state.concluding = {"requested_at": token, "cycle": state.cycle, "via": "stopped"}
        store.save(state)
    except BaseException:
        lock.release()
        raise
    print(
        f"止まっているセッション「{name}」の確定版を、Manager に書かせます（サイクル {state.cycle} まで、{settings.conclusions_path(name)}）。"
    )
    print("  書き終えたら、確定版と研究の状況のファイルだけを研究ブランチにコミットします。セッションは止まったままです（main には入れません）。")

    def finished() -> bool:
        try:
            return (store.load().last_conclude or {}).get("requested_at") == token
        except (OSError, ValueError, UserError):
            return False

    try:
        return launch(store, lock, False, settings, job="_conclude", finished=finished)
    except BaseException:
        # 起動できなかった: 確定の途中の印を外す（ジョブがもう動いていれば、そのまま）
        if not lock_is_held(store.lock_path):
            st = store.load()
            if (st.concluding or {}).get("requested_at") == token:
                st.concluding = None
                store.save(st)
        raise


def cmd_conclude(args: argparse.Namespace) -> int:
    """ここまでの成果を確定する（Manager にこの研究の確定版を書かせ、研究ブランチにコミットする）。"""
    store = SessionStore(home_dir(), args.name)
    state = store.load()
    settings = conclude_settings(state)
    if state.status == STOP_UNCONFIRMED:
        raise UserError(
            "前回の停止で、タスクが止まったことを確認できていません（成果は未確定です）。"
            f"止まったことを確かめて `research-auto finalize {store.name}` を実行してから、確定してください"
        )
    if state.status in ACTIVE:
        if not lock_is_held(store.lock_path):
            raise UserError(
                f"研究ループのプロセスがありません（Controller が落ちています）。先に `research-auto resume {store.name}` で再開してから、確定してください"
            )
        return reserve_conclude(store, state, settings)
    return start_conclude(store)


# --- 内部: バックグラウンドのループ ------------------------------------------------


def cmd_loop(args: argparse.Namespace) -> int:
    store = SessionStore(home_dir(), args.name)
    if args.lock_fd is None:
        # launchd から起動された: ロックを自分で取る
        lock = SessionLock(store.lock_path)
        try:
            lock.acquire(attempts=50)
        except LockHeld as e:
            print(f"研究ループを始められません: {e}", file=sys.stderr)
            return 1
    else:
        lock = SessionLock(store.lock_path, fd=args.lock_fd)
        lock.write_pid(os.getpid())
    if args.command == "_conclude":
        return run_conclude_job(store, lock, to_stderr=False)
    return run_loop(store, lock, to_stderr=False)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="research-auto", description="Manager と Worker の AI に研究を回させる制御プログラム")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True, metavar="{start,stop,status,resume,finalize,direct,digest,conclude}")

    s = sub.add_parser("start", help="最新の origin/main から研究ブランチと Worktree を作って研究を始める")
    s.add_argument("--repo", required=True, help="研究対象のリポジトリ")
    s.add_argument("--name", required=True, help="セッション名（ブランチは research/<名前>）")
    s.add_argument("--objective", required=True, help="研究目的を書いた Markdown")
    s.add_argument("--config", help="設定ファイル（TOML）")
    s.add_argument("--foreground", action="store_true", help="バックグラウンドにせず前面で実行する")
    s.set_defaults(func=cmd_start)

    s = sub.add_parser("stop", help="新しいタスクを止め、実行中のタスクを止めて成果をまとめる")
    s.add_argument("name")
    when = s.add_mutually_exclusive_group()
    when.add_argument("--after-task", action="store_true", help="実行中のタスクには割り込まず、今のサイクルが終わってから止める")
    when.add_argument("--summary", action="store_true", help="今のサイクルが終わったら、Worker に成果のまとめを書かせてから止める")
    when.add_argument("--conclude", action="store_true", help="今のサイクルが終わったら、Manager に確定版を書かせてコミットしてから止める")
    s.add_argument("--wait", action="store_true", help="止まるまで待つ")
    s.add_argument("--timeout", type=float, default=0, help="--wait で待つ最長の秒数（0 は無制限）")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("status", help="研究の状況を表示する")
    s.add_argument("name", nargs="?")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("resume", help="既存の研究ブランチから研究を再開する")
    s.add_argument("name", nargs="?")
    s.add_argument("--repo")
    s.add_argument("--branch")
    s.add_argument("--config", help="設定ファイル（TOML）。省略すると前回の設定を使う")
    s.add_argument("--foreground", action="store_true")
    s.set_defaults(func=cmd_resume)

    s = sub.add_parser("finalize", help="停止を確認できなかったセッションの後処理（止まったことを確かめてから成果を確定する）")
    s.add_argument("name")
    s.add_argument("--confirmed", action="store_true", help="自分で止まったことを確かめた")
    s.set_defaults(func=cmd_finalize)

    s = sub.add_parser("direct", help="研究の途中で方針を伝える（次に Manager がタスクを決めるときに渡す）")
    s.add_argument("name")
    s.add_argument("text", nargs="*", help="方針（文章）")
    s.add_argument("--file", help="方針を書いたファイル")
    s.set_defaults(func=cmd_direct)

    s = sub.add_parser("digest", help="前回の報告の後に増えた研究の進み（終わったサイクル、分かったこと、停止など）を出す")
    s.add_argument("name", nargs="?", help="セッション名（省くとすべて）")
    s.add_argument("--check", action="store_true", help="新しい進みがあるかだけを終了コードで返す（あれば 0、なければ 1）。記録はしない")
    s.add_argument("--peek", action="store_true", help="出すだけで、どこまで報告したかを記録しない")
    s.set_defaults(func=cmd_digest)

    s = sub.add_parser(
        "conclude",
        help="ここまでの成果を確定する（Manager に研究ごとの確定版を書かせ、研究ブランチにコミットする。研究中なら今のサイクルの後に書かせて続ける）",
    )
    s.add_argument("name")
    s.set_defaults(func=cmd_conclude)

    for job in ("_loop", "_conclude"):  # start / resume / conclude が起動する内部用のコマンド
        s = sub.add_parser(job)
        s.add_argument("name")
        s.add_argument("--lock-fd", type=int, help="起動したコマンドから渡されたロックの記述子（launchd から起動したときはなし）")
        s.set_defaults(func=cmd_loop)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        load_env()
        return int(args.func(args) or 0)
    except (UserError, GitError, AgentError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("中断しました", file=sys.stderr)
        return 130
