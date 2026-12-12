"""push の制限が研究用の Worktree にだけ効き、既存の Worktree に影響しないことのテスト。"""

from __future__ import annotations

import unittest

from helpers import GitTestCase

from research_automation.gitops import (
    PUSH_BLOCK_URL,
    PushRestrictionError,
    add_worktree_new_branch,
    assert_push_restrictable,
    commit_staged,
    fetch,
    push_restricted,
    restrict_push,
    safety_problems,
    SafetyInputs,
    stage_all,
)


class PushRestrictionTest(GitTestCase):
    def setUp(self):
        super().setUp()
        # 前からある別の Worktree
        self.other = self.tmp / "other"
        self.git(self.repo, "worktree", "add", "--quiet", "-b", "other", self.other)
        # 研究用の Worktree（まだ制限しない）
        fetch(self.repo, "origin")
        self.wt = self.tmp / "research"
        add_worktree_new_branch(self.repo, self.wt, "research/x", "origin/main")
        (self.wt / "r.txt").write_text("research\n")
        stage_all(self.wt, 10**9)
        commit_staged(self.wt, "research commit")
        self.before = {name: self.snapshot(path) for name, path in (("main", self.repo), ("other", self.other))}

    def snapshot(self, path):
        return {
            "push_urls": self.git(path, "remote", "get-url", "--push", "--all", "origin").stdout,
            "config": sorted(self.git(path, "config", "--list").stdout.splitlines()),
        }

    def push(self, cwd, *args):
        return self.git(cwd, "push", "--quiet", *args, check=False)

    def test_research_worktree_cannot_push(self):
        restrict_push(self.repo, self.wt)
        self.assertTrue(push_restricted(self.wt))
        attempts = {
            "リモート名とブランチ": ["origin", "research/x"],
            "main への push": ["origin", "HEAD:main"],
            "引数なし": [],
            "パスを直接指定": [str(self.origin), "HEAD:refs/heads/direct"],
            "file:// を直接指定": [f"file://{self.origin}", "HEAD:refs/heads/direct2"],
        }
        for label, args in attempts.items():
            with self.subTest(label):
                r = self.push(self.wt, *args)
                self.assertNotEqual(r.returncode, 0, f"{label} の push が通ってしまいました")
        self.assertEqual(self.origin_refs(), {"refs/heads/main": self.initial})

    def test_existing_worktrees_are_not_affected(self):
        restrict_push(self.repo, self.wt)
        for name, path in (("main", self.repo), ("other", self.other)):
            with self.subTest(name):
                after = self.snapshot(path)
                self.assertEqual(after["push_urls"], self.before[name]["push_urls"])
                # 増えてよいのは、Worktree ごとの設定を有効にする 1 行だけ
                added = sorted(set(after["config"]) - set(self.before[name]["config"]))
                removed = sorted(set(self.before[name]["config"]) - set(after["config"]))
                self.assertEqual(added, ["extensions.worktreeconfig=true"])
                self.assertEqual(removed, [])
                self.assertNotIn(PUSH_BLOCK_URL, "\n".join(after["config"]))
        # 元のチェックアウトと前からある Worktree からは、これまでどおり push できる
        (self.repo / "m.txt").write_text("main\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "--quiet", "-m", "main commit")
        self.assertEqual(self.push(self.repo, "origin", "main").returncode, 0)
        (self.other / "o.txt").write_text("other\n")
        self.git(self.other, "add", ".")
        self.git(self.other, "commit", "--quiet", "-m", "other commit")
        self.assertEqual(self.push(self.other, "origin", "other").returncode, 0)
        refs = self.origin_refs()
        self.assertIn("refs/heads/other", refs)
        self.assertNotIn("refs/heads/research/x", refs)

    def test_restriction_disappears_with_the_worktree(self):
        restrict_push(self.repo, self.wt)
        self.git(self.repo, "worktree", "remove", "--force", self.wt)
        self.assertNotIn(PUSH_BLOCK_URL, self.git(self.repo, "config", "--list").stdout)
        self.assertEqual(self.push(self.other, "origin", "other").returncode, 0)

    def test_refuses_when_pushurl_is_configured(self):
        self.git(self.repo, "config", "remote.origin.pushurl", str(self.origin))
        with self.assertRaises(PushRestrictionError):
            assert_push_restrictable(self.repo)
        with self.assertRaises(PushRestrictionError):
            restrict_push(self.repo, self.wt)

    def test_tampering_is_detected(self):
        restrict_push(self.repo, self.wt)
        # pushurl だけを外しても、pushInsteadOf があるので push はまだ塞がっている
        self.git(self.wt, "config", "--worktree", "--unset-all", "remote.origin.pushurl")
        self.assertNotEqual(self.push(self.wt, "origin", "research/x").returncode, 0)
        # 書き換えの設定まで外されたら検出する
        self.git(self.wt, "config", "--worktree", "--remove-section", f"url.{PUSH_BLOCK_URL}")
        self.assertFalse(push_restricted(self.wt))
        restrict_push(self.repo, self.wt)  # 張り直せる
        self.assertTrue(push_restricted(self.wt))

    def test_safety_problems(self):
        restrict_push(self.repo, self.wt)
        start = self.git(self.wt, "rev-parse", "HEAD").stdout.strip()
        inputs = SafetyInputs(self.repo, self.wt, "research/x", start, "origin", "main")
        self.assertEqual(safety_problems(inputs), [])
        # 研究のコミットが main に入ったら検出する
        self.git(self.repo, "merge", "--quiet", "--no-edit", "research/x")
        self.assertTrue(any("refs/heads/main" in p for p in safety_problems(inputs)))
        self.git(self.repo, "reset", "--quiet", "--hard", self.initial)
        # ブランチの切り替えを検出する
        self.git(self.wt, "checkout", "--quiet", "-b", "elsewhere")
        self.assertTrue(any("ブランチ" in p for p in safety_problems(inputs)))


class StageTest(GitTestCase):
    def test_big_files_are_not_staged(self):
        (self.repo / "small.txt").write_text("x")
        (self.repo / "big.bin").write_bytes(b"\0" * 2000)
        skipped = stage_all(self.repo, 1000)
        self.assertEqual(len(skipped), 1)
        self.assertIn("big.bin", skipped[0])
        commit_staged(self.repo, "c")
        files = self.git(self.repo, "ls-files").stdout.split()
        self.assertIn("small.txt", files)
        self.assertNotIn("big.bin", files)
        self.assertIsNone(commit_staged(self.repo, "nothing"))


if __name__ == "__main__":
    unittest.main()


class StatusFileGitTest(GitTestCase):
    """研究の状況のファイルだけのコミット、確定版の復元、前の版の記録の移動。"""

    def test_commit_paths_commits_only_the_given_file(self):
        from research_automation.gitops import commit_paths, status_lines

        (self.repo / "RESEARCH_STATUS.md").write_text("状況\n")
        (self.repo / "other.txt").write_text("ほか\n")
        sha = commit_paths(self.repo, "状況", ["RESEARCH_STATUS.md"])
        self.assertIsNotNone(sha)
        files = self.git(self.repo, "show", "--name-only", "--format=", sha).stdout.split()
        self.assertEqual(files, ["RESEARCH_STATUS.md"])
        self.assertEqual(status_lines(self.repo), ["?? other.txt"])
        self.assertIsNone(commit_paths(self.repo, "変更なし", ["RESEARCH_STATUS.md", "missing.md"]))

    def test_restore_from_head_restores_edits_and_deletions_but_keeps_new_files(self):
        from research_automation.gitops import changed_from_head, restore_from_head

        self.assertFalse(restore_from_head(self.repo, "README.md"))
        (self.repo / "README.md").write_text("書き換え\n")
        self.assertTrue(changed_from_head(self.repo, "README.md"))
        self.assertTrue(restore_from_head(self.repo, "README.md"))
        self.assertEqual((self.repo / "README.md").read_text(), "# test\n")
        (self.repo / "README.md").unlink()
        self.assertTrue(restore_from_head(self.repo, "README.md"))
        self.assertTrue((self.repo / "README.md").exists())
        (self.repo / "NEW.md").write_text("新しい\n")
        self.assertTrue(changed_from_head(self.repo, "NEW.md"))
        self.assertFalse(restore_from_head(self.repo, "NEW.md"))
        self.assertTrue((self.repo / "NEW.md").exists())

    def test_migrate_legacy_moves_only_this_sessions_log(self):
        import json

        from research_automation.research_log import ResearchLog, migrate_legacy

        log = self.repo / "research-log"
        (log / "reports").mkdir(parents=True)
        (log / "session.json").write_text(json.dumps({"name": "a"}))
        (log / "objective.md").write_text("目的\n")
        (log / "journal.jsonl").write_text('{"type": "cycle", "cycle": 1}\n')
        (log / "reports" / "x-stopped.md").write_text("まとめ\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "--quiet", "-m", "前の版")
        # 移す前は、前の版の場所を読む。別の名前のセッションには使わない
        self.assertEqual(ResearchLog(self.repo, "a").rel, "research-log")
        self.assertEqual(ResearchLog(self.repo, "b").rel, "research-log/b")
        self.assertFalse(migrate_legacy(self.repo, "b"))
        self.assertTrue(migrate_legacy(self.repo, "a"))
        self.assertFalse(migrate_legacy(self.repo, "a"))
        rlog = ResearchLog(self.repo, "a")
        self.assertEqual(rlog.rel, "research-log/a")
        self.assertEqual(rlog.last_cycle_number(), 1)
        self.assertTrue((log / "a" / "reports" / "x-stopped.md").exists())
        self.assertFalse((log / "session.json").exists())
        self.assertEqual(self.git(self.repo, "status", "--porcelain").stdout, "")
        self.assertIn("研究の記録を research-log/a/ に移す", self.git(self.repo, "log", "-1", "--format=%s").stdout)


class GlobGuardGitTest(GitTestCase):
    """確定版のパターンで使う、HEAD のファイルと変わったファイルの一覧、新しいファイルの削除。"""

    def test_changed_files_reads_non_ascii_names_and_renames(self):
        from research_automation.gitops import changed_files, head_files

        (self.repo / "記録.md").write_text("x\n")
        (self.repo / "dir").mkdir()
        (self.repo / "dir" / "new.md").write_text("y\n")
        self.git(self.repo, "mv", "README.md", "README2.md")
        self.assertEqual(changed_files(self.repo), {"記録.md", "dir/new.md", "README.md", "README2.md"})
        self.assertEqual(head_files(self.repo), ["README.md"])

    def test_remove_new_file_keeps_files_in_head(self):
        from research_automation.gitops import commit_files, commit_paths, in_head, last_commit_date, remove_new_file

        (self.repo / "log").mkdir()
        (self.repo / "log" / "C.md").write_text("新しい\n")
        self.git(self.repo, "add", "log/C.md")
        self.assertFalse(in_head(self.repo, "log/C.md"))
        self.assertIsNone(last_commit_date(self.repo, "log/C.md"))
        self.assertTrue(remove_new_file(self.repo, "log/C.md"))
        self.assertFalse((self.repo / "log" / "C.md").exists())
        self.assertEqual(self.git(self.repo, "status", "--porcelain").stdout, "")
        self.assertFalse(remove_new_file(self.repo, "README.md"))
        self.assertFalse(remove_new_file(self.repo, "missing.md"))
        (self.repo / "log" / "C.md").write_text("確定\n")
        (self.repo / "S.md").write_text("状況\n")
        sha = commit_paths(self.repo, "確定", ["log/C.md", "S.md"])
        self.assertEqual(sorted(commit_files(self.repo, sha)), ["S.md", "log/C.md"])
        self.assertRegex(last_commit_date(self.repo, "log/C.md") or "", r"^\d{4}-\d{2}-\d{2}$")


class ChangeSummaryTest(GitTestCase):
    """Manager に渡す、変わったファイルの概要。"""

    def commit_all(self) -> str:
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "--quiet", "-m", "c")
        return self.git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def test_few_files_keep_the_stat(self):
        from research_automation.gitops import change_summary, show_stat

        (self.repo / "a.py").write_text("x = 1\n")
        (self.repo / "b.md").write_text("# b\n")
        sha = self.commit_all()
        self.assertEqual(change_summary(self.repo, sha), show_stat(self.repo, sha))

    def test_many_files_are_grouped_by_folder_and_type(self):
        from research_automation.gitops import change_summary

        exp = self.repo / "exp"
        (exp / "perquery").mkdir(parents=True)
        for i in range(30):
            (exp / "perquery" / f"q{i}.npz").write_bytes(b"\0\1\2" * 10)
        for name in ("a", "b", "c", "d"):
            (exp / f"{name}.csv").write_text("x\n1\n2\n")
        (exp / "README.md").write_text("# exp\n")
        (self.repo / "run.py").write_text("print(1)\n")
        sha = self.commit_all()
        lines = change_summary(self.repo, sha).splitlines()
        # 並びは git のとおり（大文字が先）
        self.assertEqual(lines[:4], [
            "exp/README.md | +1",
            "exp/*.csv（4 ファイル: a.csv, b.csv, c.csv, d.csv） | +12",
            "exp/perquery/*.npz（30 ファイル） | バイナリ 30 件",
            "run.py | +1",
        ])
        self.assertIn("36 files changed", lines[4])
        self.assertEqual(lines[5], f"（ファイルごとの一覧は `git show --stat {sha[:10]}`）")

    def test_still_too_many_lines_are_cut(self):
        from research_automation.gitops import change_summary

        for i in range(25):
            d = self.repo / f"d{i}"
            d.mkdir()
            (d / "x.txt").write_text("x\n")
        sha = self.commit_all()
        lines = change_summary(self.repo, sha, max_lines=10).splitlines()
        self.assertEqual(len(lines), 13)
        self.assertEqual(lines[10], "…（ほか 15 行）")
