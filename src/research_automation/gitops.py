"""Git の操作。

このモジュールは push と merge をする関数を持たない。研究用の Worktree では、
その Worktree の設定（config.worktree）でだけ push 先を無効な URL に書き換える。
元のチェックアウトやほかの Worktree の設定には触れない。
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

# push 先をこの URL に書き換える。git はこの形式を扱えないので push が必ず失敗する
PUSH_BLOCK_URL = "push-disabled-by-research-automation://blocked"
# リモート名を使わずに URL を直接指定した push も塞ぐための接頭辞
PUSH_BLOCK_PREFIXES = ["https://", "http://", "ssh://", "git://", "file://", "git@", "/"]


class GitError(RuntimeError):
    pass


class PushRestrictionError(GitError):
    pass


def _run(cwd: Path | str, args: tuple[str, ...]) -> subprocess.CompletedProcess:
    # --no-optional-locks: status などの読み取りで index.lock を取らない（並行するコミットを邪魔しない）。
    # 別のプロセス（利用者のエディタや AI）が index.lock を持っているときは、少し待ってやり直す。
    for attempt in range(6):
        p = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), *args], capture_output=True, text=True)
        if p.returncode == 0 or "index.lock" not in p.stderr or attempt == 5:
            return p
        time.sleep(0.2 * (attempt + 1))
    return p


def git(cwd: Path | str, *args: str, check: bool = True, strip: bool = True) -> str:
    p = _run(cwd, args)
    if check and p.returncode != 0:
        detail = (p.stderr or p.stdout).strip()
        raise GitError(f"git {' '.join(args)} が失敗しました（exit {p.returncode}）: {detail}")
    return p.stdout.strip() if strip else p.stdout


def git_ok(cwd: Path | str, *args: str) -> bool:
    return _run(cwd, args).returncode == 0


# --- リポジトリと参照 -------------------------------------------------------


def repo_toplevel(path: Path | str) -> Path:
    path = Path(path).expanduser()
    if not path.exists():
        raise GitError(f"ディレクトリがありません: {path}")
    return Path(git(path, "rev-parse", "--show-toplevel"))


def fetch(repo: Path, remote: str) -> None:
    git(repo, "fetch", "--quiet", remote)


def ref_exists(repo: Path, ref: str) -> bool:
    return git_ok(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")


def rev_parse(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")


def head(wt: Path) -> str:
    return rev_parse(wt, "HEAD")


def current_branch(wt: Path) -> str | None:
    out = subprocess.run(["git", "-C", str(wt), "symbolic-ref", "--quiet", "--short", "HEAD"], capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else None


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    p = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, descendant], capture_output=True, text=True)
    if p.returncode in (0, 1):
        return p.returncode == 0
    raise GitError(f"git merge-base --is-ancestor が失敗しました: {p.stderr.strip()}")


def commit_count(repo: Path, base: str, tip: str) -> int:
    return int(git(repo, "rev-list", "--count", f"{base}..{tip}"))


def log_oneline(repo: Path, base: str, tip: str = "HEAD") -> list[str]:
    out = git(repo, "log", "--reverse", "--format=%h %s", f"{base}..{tip}")
    return [line for line in out.splitlines() if line]


def diff_stat(repo: Path, base: str, tip: str = "HEAD") -> str:
    return git(repo, "diff", "--stat", f"{base}..{tip}")


def show_stat(repo: Path, commit: str) -> str:
    return git(repo, "show", "--stat", "--format=", commit)


# 変更の概要（Manager に渡す）の行数の上限。超えたら、同じフォルダの同じ種類のファイルを 1 行にまとめる
CHANGE_SUMMARY_LINES = 20
# 1 行にまとめるファイルの数の下限と、まとめた行にファイル名を並べる数の上限
_GROUP_MIN = 3
_GROUP_NAMES = 5


def change_summary(repo: Path, commit: str, max_lines: int = CHANGE_SUMMARY_LINES) -> str:
    """コミットで変わったファイルの概要（Manager に渡す）。

    max_lines 行までなら git show --stat のまま。多ければ、同じフォルダの同じ拡張子のファイル（3 つ以上）を
    1 行にまとめ、それでも多ければ max_lines 行で切る。
    """
    stat = show_stat(repo, commit)
    lines = stat.splitlines()
    # 最後の行は「N files changed, ...」
    if len(lines) <= max_lines + 1:
        return stat
    raw = git(repo, "show", "--numstat", "--no-renames", "-z", "--format=", commit, strip=False)
    groups: dict[tuple[str, str], list[tuple[str, int | None, int | None]]] = {}
    for rec in raw.split("\0"):
        parts = rec.lstrip("\n").split("\t", 2)
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        p = PurePosixPath(path)
        item = (path, None if added == "-" else int(added), None if deleted == "-" else int(deleted))
        groups.setdefault((str(p.parent), p.suffix.lower()), []).append(item)
    out: list[str] = []
    for (parent, ext), items in groups.items():
        if len(items) < _GROUP_MIN:
            out += [f"{path} | {_line_counts([(path, a, d)])}" for path, a, d in items]
            continue
        prefix = "" if parent == "." else parent + "/"
        names = f": {', '.join(PurePosixPath(x[0]).name for x in items)}" if len(items) <= _GROUP_NAMES else ""
        out.append(f"{prefix}*{ext}（{len(items)} ファイル{names}） | {_line_counts(items)}")
    if len(out) > max_lines:
        out = out[:max_lines] + [f"…（ほか {len(out) - max_lines} 行）"]
    out.append(lines[-1].strip())
    out.append(f"（ファイルごとの一覧は `git show --stat {commit[:10]}`）")
    return "\n".join(out)


def _line_counts(items: list[tuple[str, int | None, int | None]]) -> str:
    """足した行と消した行の数（「+604 -2」）。バイナリのファイルは数えずに件数を添える。"""
    text = [(a or 0, d or 0) for _, a, d in items if a is not None and d is not None]
    binary = len(items) - len(text)
    parts = []
    if text:
        added, deleted = sum(a for a, _ in text), sum(d for _, d in text)
        parts.append(" ".join(x for x in (f"+{added}" if added else "", f"-{deleted}" if deleted else "") if x) or "+0")
    if binary:
        parts.append("バイナリ" if binary == len(items) == 1 else f"バイナリ {binary} 件")
    return "、".join(parts)


# --- Worktree ---------------------------------------------------------------


def add_worktree_new_branch(repo: Path, path: Path, branch: str, start_point: str) -> None:
    # --no-track: 研究ブランチを origin/main に追従させない（pull で main を取り込まないため）
    git(repo, "worktree", "add", "--quiet", "--no-track", "-b", branch, str(path), start_point)


def add_worktree_existing(repo: Path, path: Path, branch: str) -> None:
    git(repo, "worktree", "add", "--quiet", str(path), branch)


def worktree_for_branch(repo: Path, branch: str) -> Path | None:
    out = git(repo, "worktree", "list", "--porcelain")
    path: str | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}" and path:
            return Path(path)
    return None


def first_commit_adding(repo: Path, branch: str, path: str) -> str | None:
    """branch の履歴で path を最初に追加したコミット。"""
    out = git(repo, "log", "--reverse", "--format=%H", "--diff-filter=A", branch, "--", path, check=False)
    return out.splitlines()[0] if out else None


def show_file(repo: Path, branch: str, path: str) -> str | None:
    p = subprocess.run(["git", "-C", str(repo), "show", f"{branch}:{path}"], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else None


def status_lines(wt: Path) -> list[str]:
    out = git(wt, "status", "--porcelain", "--untracked-files=all", strip=False)
    return [line for line in out.splitlines() if line]


def has_changes(wt: Path) -> bool:
    return bool(status_lines(wt))


def changed_files(wt: Path) -> set[str]:
    """HEAD から変わったファイル（ステージ済み、まだの変更、追っていない新しいファイル）。名前の変更は前後の両方。

    -z で読むので、日本語などのパスも引用符やエスケープなしで返す。
    """
    out = git(wt, "status", "--porcelain", "-z", "--untracked-files=all", strip=False)
    items = out.split("\0")
    paths: set[str] = set()
    i = 0
    while i < len(items):
        item = items[i]
        i += 1
        if len(item) < 4:
            continue
        paths.add(item[3:])
        if item[0] in "RC" and i < len(items):
            paths.add(items[i])  # 名前を変える前のパス
            i += 1
    return paths


def head_files(wt: Path) -> list[str]:
    """HEAD にあるファイルの一覧。"""
    out = git(wt, "ls-tree", "-r", "-z", "--name-only", "HEAD", strip=False)
    return [p for p in out.split("\0") if p]


def in_head(wt: Path, path: str) -> bool:
    return git_ok(wt, "cat-file", "-e", f"HEAD:{path}")


def last_commit_date(wt: Path, path: str) -> str | None:
    """path を最後に変えたコミットの日付（YYYY-MM-DD）。コミットされていなければ None。"""
    out = git(wt, "log", "-1", "--format=%cs", "--", path, check=False)
    return out or None


def commit_files(wt: Path, commit: str) -> list[str]:
    """コミットで変わったファイルの一覧。"""
    out = git(wt, "show", "--name-only", "-z", "--format=", commit, strip=False)
    return [p.strip("\n") for p in out.split("\0") if p.strip("\n")]


# --- コミット -----------------------------------------------------------------


def stage_all(wt: Path, max_file_bytes: int) -> list[str]:
    """変更をすべてステージし、大きすぎるファイルは外す。外したファイルの一覧を返す。"""
    git(wt, "add", "-A")
    names = git(wt, "diff", "--cached", "--name-only", "-z", "--diff-filter=AM", strip=False)
    skipped: list[str] = []
    for name in names.split("\0"):
        if not name:
            continue
        p = wt / name
        if p.is_file() and p.stat().st_size > max_file_bytes:
            git(wt, "reset", "--quiet", "--", name)
            skipped.append(f"{name}（{p.stat().st_size / 1e6:.1f}MB）")
    return skipped


def commit_staged(wt: Path, message: str) -> str | None:
    """ステージ済みの変更があればコミットして SHA を返す。なければ None。"""
    if git_ok(wt, "diff", "--cached", "--quiet"):
        return None
    git(wt, "commit", "--quiet", "-m", message)
    return head(wt)


def _known(wt: Path, path: str) -> bool:
    """path が Worktree にあるか、git が追っているか（index か HEAD にある。消された、移されたものを含む）。"""
    return (
        (wt / path).exists()
        or git_ok(wt, "ls-files", "--error-unmatch", "--", path)
        or git_ok(wt, "cat-file", "-e", f"HEAD:{path}")
    )


def commit_paths(wt: Path, message: str, paths: list[str]) -> str | None:
    """paths の変更だけをコミットして SHA を返す（ほかの変更は含めない）。変更がなければ None。"""
    known = [p for p in paths if _known(wt, p)]
    if not known:
        return None
    # git add は、Worktree にも index にもないパス（移した元など）を受け付けないので外す
    addable = [p for p in known if (wt / p).exists() or git_ok(wt, "ls-files", "--error-unmatch", "--", p)]
    if addable:
        git(wt, "add", "-A", "--", *addable)
    if git_ok(wt, "diff", "--cached", "--quiet", "--", *known):
        return None
    git(wt, "commit", "--quiet", "-m", message, "--only", "--", *known)
    return head(wt)


def changed_from_head(wt: Path, path: str) -> bool:
    """path が HEAD と違うか（ステージ済みの変更、まだの変更、追っていない新しいファイルを含む）。"""
    if not git_ok(wt, "cat-file", "-e", f"HEAD:{path}"):
        return (wt / path).exists()
    return not git_ok(wt, "diff", "--quiet", "HEAD", "--", path)


def restore_from_head(wt: Path, path: str) -> bool:
    """HEAD にある path が書き換えられていたら、HEAD の中身に戻す。戻したら True。

    HEAD にないファイル（新しく作られたもの）は消さずにそのままにする。
    """
    if not git_ok(wt, "cat-file", "-e", f"HEAD:{path}"):
        return False
    if git_ok(wt, "diff", "--quiet", "HEAD", "--", path):
        return False
    git(wt, "checkout", "HEAD", "--", path)
    return True


def remove_new_file(wt: Path, path: str) -> bool:
    """HEAD にないファイルが作られていたら消す（index に入っていれば外す）。消したら True。"""
    if in_head(wt, path):
        return False
    target = wt / path
    if not target.is_file() and not target.is_symlink():
        return False
    git(wt, "rm", "--cached", "--quiet", "--ignore-unmatch", "--", path, check=False)
    target.unlink()
    return True


def move_path(wt: Path, src: str, dst: str) -> None:
    """Worktree の中でファイルかフォルダを移す（git が追っていれば git mv で）。"""
    (wt / dst).parent.mkdir(parents=True, exist_ok=True)
    if not git_ok(wt, "mv", "--", src, dst):
        (wt / src).rename(wt / dst)


def porcelain_path(line: str) -> str:
    """git status --porcelain の 1 行から、パスを取り出す（名前の変更は新しいパス）。"""
    path = line[3:]
    if " -> " in path:
        path = path.split(" -> ", 1)[1]
    if path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    return path


# --- push の制限 --------------------------------------------------------------


def remotes(repo: Path) -> list[str]:
    return git(repo, "remote").split()


def enable_worktree_config(repo: Path) -> None:
    """Worktree ごとの設定（config.worktree）を有効にする。既存の Worktree の挙動は変わらない。"""
    if git(repo, "config", "--local", "--get", "extensions.worktreeConfig", check=False).lower() != "true":
        git(repo, "config", "--local", "extensions.worktreeConfig", "true")


def clear_push_restriction(wt: Path) -> None:
    for r in remotes(wt):
        git(wt, "config", "--worktree", "--unset-all", f"remote.{r}.pushurl", check=False)
    git(wt, "config", "--worktree", "--remove-section", f"url.{PUSH_BLOCK_URL}", check=False)


def assert_push_restrictable(repo: Path) -> None:
    """Worktree を作る前に、push を塞げるリポジトリかを確かめる。"""
    for r in remotes(repo):
        # 元の設定に pushurl があると、Worktree 側の pushurl は「追加」になり制限が効かない
        existing = git(repo, "config", "--get-all", f"remote.{r}.pushurl", check=False)
        if existing:
            raise PushRestrictionError(
                f"リモート「{r}」に pushurl が設定されているため、研究用 Worktree の push を確実に塞げません"
                f"（{existing.splitlines()[0]}）。pushurl を外すか、別のリポジトリで試してください"
            )
    if git(repo, "config", "--local", "--get", "core.worktree", check=False):
        raise PushRestrictionError("core.worktree が設定されたリポジトリには対応していません")


def restrict_push(repo: Path, wt: Path) -> None:
    """研究用の Worktree でだけ push を失敗させる。"""
    assert_push_restrictable(repo)
    names = remotes(repo)
    enable_worktree_config(repo)
    clear_push_restriction(wt)
    key = f"url.{PUSH_BLOCK_URL}.pushInsteadOf"
    for r in names:
        git(wt, "config", "--worktree", f"remote.{r}.pushurl", PUSH_BLOCK_URL)
        for url in git(repo, "remote", "get-url", "--all", r).splitlines():
            git(wt, "config", "--worktree", "--add", key, url)
    for prefix in PUSH_BLOCK_PREFIXES:
        git(wt, "config", "--worktree", "--add", key, prefix)
    if not push_restricted(wt):
        raise PushRestrictionError("研究用 Worktree の push の制限を確認できませんでした")


def push_restricted(wt: Path) -> bool:
    """研究用の Worktree で、どのリモートへの push も無効な URL に向いているか。"""
    if git(wt, "config", "--get", "extensions.worktreeConfig", check=False).lower() != "true":
        return False
    for r in remotes(wt):
        urls = git(wt, "remote", "get-url", "--push", "--all", r, check=False).splitlines()
        if not urls or any(not u.startswith(PUSH_BLOCK_URL) for u in urls):
            return False
    prefixes = git(wt, "config", "--worktree", "--get-all", f"url.{PUSH_BLOCK_URL}.pushInsteadOf", check=False).splitlines()
    return all(p in prefixes for p in PUSH_BLOCK_PREFIXES)


@dataclass
class SafetyInputs:
    repo: Path
    wt: Path
    branch: str
    start_commit: str
    remote: str
    base_branch: str


def safety_problems(s: SafetyInputs) -> list[str]:
    """研究を続けてよいかの確認。問題の説明の一覧を返す（空なら問題なし）。"""
    problems: list[str] = []
    try:
        if not s.wt.exists():
            return [f"Worktree がありません: {s.wt}"]
        br = current_branch(s.wt)
        if br != s.branch:
            problems.append(f"Worktree のブランチが {s.branch} ではなく {br or '（ブランチなし）'} になっています")
        if ref_exists(s.repo, f"refs/heads/{s.branch}") and not is_ancestor(s.repo, s.start_commit, f"refs/heads/{s.branch}"):
            problems.append(f"{s.branch} が研究開始時のコミットから続いていません（巻き戻しや付け替えの可能性）")
        if not push_restricted(s.wt):
            problems.append("研究用 Worktree の push の制限が外れています")
        for ref in (f"refs/heads/{s.base_branch}", f"refs/remotes/{s.remote}/{s.base_branch}"):
            if ref_exists(s.repo, ref) and is_ancestor(s.repo, s.start_commit, ref):
                problems.append(f"研究ブランチのコミットが {ref} に入っています")
    except GitError as e:
        problems.append(f"Git の状態を確認できません: {e}")
    return problems
