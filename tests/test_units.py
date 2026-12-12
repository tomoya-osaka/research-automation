"""小さな部品の単体テスト。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401  （src を import できるようにする）

from research_automation.config import Settings, upgrade_stored
from research_automation.lock import LockHeld, SessionLock, lock_is_held
from research_automation.prompts import (
    DecisionError,
    format_directions,
    format_history,
    header,
    parse_decision,
    parse_header,
    render,
    report_for_manager,
)
from research_automation.state import SessionState, SessionStore, validate_name
from research_automation.util import UserError


class ParseDecisionTest(unittest.TestCase):
    def test_fenced_json(self):
        reply = '評価です。\n\n```json\n{"evaluation": "良い", "next_task": {"title": "T", "instructions": "I", "success_criteria": "S"}}\n```\n'
        d = parse_decision(reply)
        self.assertEqual((d.evaluation, d.title, d.instructions, d.success_criteria), ("良い", "T", "I", "S"))
        self.assertFalse(d.suggested_stop)

    def test_last_block_wins_and_text_around(self):
        reply = (
            '例: ```json\n{"next_task": {"title": "old", "instructions": "x"}}\n```\n'
            '本番:\n```json\n{"next_task": {"title": "new", "instructions": "y"}}\n```\n以上です。'
        )
        self.assertEqual(parse_decision(reply).title, "new")

    def test_json_without_fence(self):
        d = parse_decision('次はこれです {"evaluation": "", "next_task": {"title": "T", "instructions": "I"}} よろしく')
        self.assertEqual(d.title, "T")

    def test_stop_suggestion_is_flagged(self):
        d = parse_decision('```json\n{"action": "stop", "next_task": {"title": "T", "instructions": "I"}}\n```')
        self.assertTrue(d.suggested_stop)

    def test_request_to_user(self):
        base = '{"evaluation": "", "next_task": {"title": "T", "instructions": "I"}%s}'
        self.assertEqual(parse_decision(base % "").request_to_user, "")
        for empty in ('""', '"なし"', "null", '"  "'):
            self.assertEqual(parse_decision(base % (', "request_to_user": ' + empty)).request_to_user, "", empty)
        d = parse_decision(base % ', "request_to_user": " OpenAI の API を 100 回使いたい "')
        self.assertEqual(d.request_to_user, "OpenAI の API を 100 回使いたい")

    def test_invalid(self):
        for reply in ["", "JSON はありません", '```json\n{"next_task": {"title": ""}}\n```', '{"evaluation": "x"}']:
            with self.assertRaises(DecisionError, msg=reply):
                parse_decision(reply)


class DiskSpaceUnitTest(unittest.TestCase):
    def test_disk_text(self):
        from research_automation.util import disk_text
        ok = disk_text(72.04, 20, 40)
        self.assertIn("いまの空き容量は 72.0GB です。", ok)
        self.assertIn("20GB を下回ると", ok)
        self.assertNotIn("【注意】", ok)
        self.assertTrue(disk_text(35, 20, 40).startswith("【注意】"))
        self.assertIn("取得できませんでした", disk_text(None, 20, 40))

    def test_fake_free_space_file(self):
        from research_automation.util import FAKE_FREE_GB_ENV, free_gb
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "free"
            f.write_text("12.5\n")
            with mock.patch.dict(os.environ, {FAKE_FREE_GB_ENV: str(f)}):
                self.assertEqual(free_gb(d), 12.5)
        with mock.patch.dict(os.environ, {FAKE_FREE_GB_ENV: ""}):
            self.assertGreater(free_gb(Path.home()) or 0, 0)

    def test_settings_validation(self):
        base = {"manager": {"backend": "mock"}, "worker": {"backend": "mock"}}
        Settings.from_dict({**base, "min_free_gb": 20, "warn_free_gb": 40})
        Settings.from_dict({**base, "min_free_gb": 0, "warn_free_gb": 0})
        for bad in ({"min_free_gb": 40, "warn_free_gb": 20}, {"min_free_gb": -1}, {"usage_limit_retry_s": 0}, {"usage_limit_grace_s": -1}):
            with self.assertRaises(UserError, msg=bad):
                Settings.from_dict({**base, **bad})

    def test_status_and_frozen_file_settings(self):
        base = {"manager": {"backend": "mock"}, "worker": {"backend": "mock"}}
        s = Settings.from_dict(base)
        self.assertEqual(
            (s.status_file, s.conclusions_file, s.frozen_files),
            ("research-log/{name}/STATUS.md", "research-log/{name}/CONCLUSIONS.md", ["RESEARCH_SUMMARY.md", "research-log/*/CONCLUSIONS.md"]),
        )
        # {name} はセッション名に置き換える
        self.assertEqual((s.status_path("t1"), s.conclusions_path("t1")), ("research-log/t1/STATUS.md", "research-log/t1/CONCLUSIONS.md"))
        # {name} のない決まったパス（前の版の設定）も、そのまま使える
        fixed = Settings.from_dict({**base, "status_file": "RESEARCH_STATUS.md", "frozen_files": ["RESEARCH_SUMMARY.md"]})
        self.assertEqual(fixed.status_path("t1"), "RESEARCH_STATUS.md")
        empty = Settings.from_dict({**base, "status_file": "", "conclusions_file": "", "frozen_files": []})
        self.assertEqual((empty.status_path("t1"), empty.conclusions_path("t1")), ("", ""))
        Settings.from_dict({**base, "status_file": "docs/STATUS.md", "frozen_files": ["docs/A.md", "B.md", "notes/*.md"]})
        Settings.from_dict({**base, "status_file": "research-log/{name}/notes/STATUS.md", "conclusions_file": "docs/{name}-CONCLUSIONS.md"})
        Settings.from_dict({**base, "frozen_files": ["RESEARCH_STATUS.md"]})  # 研究ごとに分ける前の状況のファイルは、確定版にしてよい
        for bad in (
            {"status_file": "/abs/STATUS.md"},
            {"status_file": "../STATUS.md"},
            {"status_file": "research-log/STATUS.md"},  # 研究ごとのフォルダの外
            {"status_file": "research-log/other/STATUS.md"},
            {"status_file": "research-log/{name}/journal.jsonl"},  # research-auto の記録
            {"conclusions_file": "research-log/{name}/reports/C.md"},
            {"conclusions_file": "research-log/{name}/STATUS.md"},  # 研究の状況のファイルと同じ
            {"frozen_files": "RESEARCH_SUMMARY.md"},
            {"frozen_files": ["/abs/*.md"]},
            {"frozen_files": ["research-log/*"]},  # journal.jsonl などに当たる
            {"frozen_files": ["research-log/*/STATUS.md"]},  # 研究の状況のファイルに当たる
            {"status_file": "docs/S.md", "frozen_files": ["docs/S.md"]},
            {"status_max_chars": 10},
        ):
            with self.assertRaises(UserError, msg=bad):
                Settings.from_dict({**base, **bad})

    def test_settings_saved_by_the_previous_version_switch_to_per_research_files(self):
        old = Settings.from_dict({"manager": {"backend": "mock"}, "worker": {"backend": "mock"}}).to_dict()
        old.update(status_file="RESEARCH_STATUS.md", frozen_files=["RESEARCH_SUMMARY.md"])
        del old["conclusions_file"]
        data, switched = upgrade_stored(old)
        self.assertTrue(switched)
        s = Settings.from_dict(data)
        self.assertEqual(s.status_path("a"), "research-log/a/STATUS.md")
        self.assertEqual(s.conclusions_path("a"), "research-log/a/CONCLUSIONS.md")
        self.assertEqual(s.frozen_files, ["RESEARCH_SUMMARY.md", "research-log/*/CONCLUSIONS.md"])
        self.assertEqual(old["status_file"], "RESEARCH_STATUS.md")  # 元の辞書は変えない
        # 利用者が変えていた値はそのまま
        data, switched = upgrade_stored({**old, "status_file": "docs/S.md", "frozen_files": ["X.md"]})
        self.assertFalse(switched)
        self.assertEqual((data["status_file"], data["frozen_files"]), ("docs/S.md", ["X.md"]))
        self.assertEqual(data["conclusions_file"], "research-log/{name}/CONCLUSIONS.md")
        # 今の版で保存した設定は変えない
        new = Settings.from_dict(data).to_dict()
        self.assertEqual(upgrade_stored(new), (new, False))


class PromptTest(unittest.TestCase):
    def test_api_rule_in_prompts(self):
        worker = render("worker.md", instructions="I")
        self.assertIn("外部の API", worker)
        self.assertIn("利用者が許可したと書かれている場合だけ", worker)
        manager = render("manager.md")
        self.assertIn("利用者が許可した範囲でだけ", manager)
        self.assertIn('"request_to_user"', manager)
        self.assertIn('"request_to_user"', render("manager_retry.md"))

    def test_history_shows_request_to_user(self):
        entries = [{"type": "cycle", "cycle": 1, "task": {"title": "T"}, "result": "done", "request_to_user": "API を使いたい"}]
        self.assertIn("利用者への相談: API を使いたい", format_history(entries, 10))

    def test_header_roundtrip(self):
        h = header("s1", 3, "worker", "task", "abc")
        self.assertEqual(parse_header("前置き\n" + h + "\n本文"), {"session": "s1", "cycle": "3", "role": "worker", "kind": "task", "turn": "abc"})

    def test_templates_have_no_leftover_placeholders(self):
        values = dict(
            header="H", cycle=1, task_timeout="1 時間", objective="O", worktree="/w", branch="b", history="h", last_report="r",
            last_diff="d", title="t", max_file_mb="50", instructions="i", success_criteria="s", error="e", directions="x",
            disk="D", research_started="2026-12-05 10:00", summary_path="research-log/s/reports/x-summary.md",
            edit_rule="e", log_dir="research-log/s", status_section="\n## s\n", file_rules="- f", reading_extra="",
            name="s", now="2026-12-12 10:00", conclusions_path="research-log/s/CONCLUSIONS.md", conclusions_name="CONCLUSIONS.md",
            conclusions_state="まだありません", status_path="research-log/s/STATUS.md", others="（ありません）",
        )
        for name in ("manager.md", "manager_retry.md", "worker.md", "stop.md", "continue.md", "summary.md", "conclude.md"):
            self.assertNotIn("{{", render(name, **values), name)

    def test_conclude_prompt_keeps_the_section_numbers_of_the_status_file(self):
        text = render("conclude.md", conclusions_path="research-log/s/CONCLUSIONS.md", conclusions_name="CONCLUSIONS.md", name="s", cycle=7)
        sections = [
            "1. 研究目的（要約）", "2. 結論", "3. 主張と根拠", "4. 確かめられたこと", "5. 否定されたこと、条件つきになったこと",
            "6. 決めたこと", "7. 残った問い", "8. 成果物の場所", "9. 確定の記録",
        ]
        positions = [text.index(x) for x in sections]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("1〜7 節の番号は、研究の状況のファイルの 1〜7 節と同じです", text)
        self.assertIn("この研究は、サイクル 7 までを確定しました。結論・主張・根拠は `research-log/s/CONCLUSIONS.md` にあります。", text)
        self.assertIn("（なし。続けるときは CONCLUSIONS.md の「残った問い」から）", text)
        self.assertIn("JSON は要りません", text)

    def test_history_shows_conclusions(self):
        entries = [
            {"type": "cycle", "cycle": 1, "task": {"title": "A"}, "result": "done"},
            {"type": "conclude", "cycle": 1, "ok": True, "conclusions_path": "research-log/s/CONCLUSIONS.md"},
            {"type": "conclude", "cycle": 1, "ok": False, "detail": "確定版のファイルが書き換えられていません"},
        ]
        text = format_history(entries, 10)
        self.assertIn("サイクル 1 までを確定版（`research-log/s/CONCLUSIONS.md`）にまとめました", text)
        self.assertIn("サイクル 1 までの確定に失敗しました（確定版のファイルが書き換えられていません）", text)

    def test_history_maps_evaluation_to_previous_cycle(self):
        entries = [
            {"type": "cycle", "cycle": 1, "task": {"title": "A"}, "result": "done", "report": "r1"},
            {"type": "cycle", "cycle": 2, "task": {"title": "B"}, "result": "failed", "evaluation_of_previous": "A は良い"},
            {"type": "event", "event": "stop", "kind": "user", "reason": "Stop", "interrupted_task": {"cycle": 3, "title": "C"}},
        ]
        text = format_history(entries, 10)
        self.assertIn("サイクル 1「A」: 完了。評価: A は良い", text)
        self.assertIn("サイクル 2「B」: 失敗", text)
        self.assertIn("中断したタスク: サイクル 3「C」", text)

    def test_history_shows_reports_only_where_no_evaluation_covers_them(self):
        long_report = "途中経過です。" * 60 + "結果: 再現率 0.8"
        entries = [
            {"type": "cycle", "cycle": 1, "task": {"title": "A"}, "result": "done", "report": "A の報告"},
            {"type": "cycle", "cycle": 2, "task": {"title": "B"}, "result": "done", "report": long_report, "evaluation_of_previous": "A は良い"},
            # Manager の判断に失敗したので、B の評価はない
            {"type": "cycle", "cycle": 3, "task": None, "result": "manager_failed"},
            {"type": "cycle", "cycle": 4, "task": {"title": "D"}, "result": "done", "report": "D の報告"},
            {"type": "cycle", "cycle": 5, "kind": "summary", "task": {"title": "まとめ"}, "result": "done", "report": "まとめの報告"},
        ]
        text = format_history(entries, 10, latest_report_shown=True)
        # 評価のあるサイクルには報告を載せない
        self.assertIn("サイクル 1「A」: 完了。評価: A は良い\n", text)
        self.assertNotIn("A の報告", text)
        # 評価のないサイクルには、報告の終わり（結果を書くところ）を載せる
        self.assertIn("サイクル 2「B」: 完了。報告（終わりの部分）: （前半の", text)
        self.assertIn("結果: 再現率 0.8", text)
        # 最後のタスクの報告は、指示の別の節に全文があるので載せない（まとめのタスクは数えない）
        self.assertNotIn("D の報告", text)
        self.assertIn("まとめの報告", text)
        # 別の節に報告がない指示（まとめ、確定）では載せる
        self.assertIn("D の報告", format_history(entries, 10))

    def test_manager_gets_only_the_final_message_of_the_worker(self):
        final = "結果のまとめです。" * 40
        self.assertEqual(report_for_manager("作業を始めます\n\n" + final, final), final)
        # 最後のメッセージが短いとき（「上のとおりです」など）と、分からないときは、返答の全体
        self.assertEqual(report_for_manager("結果は…\n\n上のとおりです", "上のとおりです"), "結果は…\n\n上のとおりです")
        self.assertEqual(report_for_manager("返答の全体", ""), "返答の全体")


    def test_directions_mark_only_new_ones(self):
        self.assertEqual(format_directions([], set()), "（ありません）")
        entries = [
            {"type": "cycle", "cycle": 1},
            {"type": "event", "event": "direction", "id": 1, "at": "2026-12-05T21:00:00+09:00", "text": "再現率も見る"},
            {"type": "event", "event": "direction", "id": 2, "at": "2026-12-05T22:00:00+09:00", "text": "データ A を優先"},
        ]
        text = format_directions(entries, {2})
        self.assertIn("- 2026-12-05 21:00: 再現率も見る", text)
        self.assertIn("- 【新規】2026-12-05 22:00: データ A を優先", text)
        self.assertNotIn("方針", format_history(entries, 10))  # 経過には混ぜない


class MockManagerTest(unittest.TestCase):
    def test_given_tasks_are_used_in_order_and_the_last_repeats(self):
        from research_automation.agents import AgentContext
        from research_automation.agents.mock import MockManager

        tasks = [{"title": "短い {cycle}", "instructions": "ファイルを書く"}, {"title": "長い", "instructions": "sleep する"}]
        m = MockManager("manager", {"backend": "mock", "tasks": tasks}, AgentContext("s", Path("."), Path("."), Path("."), "b"))
        titles = []
        for cycle in (1, 2, 3):
            turn = m.start_turn(header("s", cycle, "manager", "decide"))
            titles.append(parse_decision(m.read_reply(turn)).title)
        self.assertEqual(titles, ["短い 1", "長い", "長い"])


class StateAndLockTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_state_roundtrip_is_atomic(self):
        store = SessionStore(self.dir, "s1")
        st = SessionState(name="s1", repo_path="/r", branch="research/s1", worktree_path="/w", base_ref="origin/main",
                          base_commit="a" * 40, start_commit="b" * 40, created_at="now")
        store.save(st)
        self.assertEqual(store.load().branch, "research/s1")
        self.assertEqual([p.name for p in store.dir.iterdir()], ["state.json"])  # 一時ファイルが残らない

    def test_directions_are_appended_with_numbers(self):
        store = SessionStore(self.dir, "s1")
        self.assertEqual(store.directions(), [])
        self.assertEqual(store.add_direction("一つ目"), 1)
        self.assertEqual(store.add_direction("二つ目"), 2)
        with open(store.directions_path, "a", encoding="utf-8") as f:
            f.write('{"id": 3, "te')  # 書きかけの行は読み飛ばす
        self.assertEqual([d["text"] for d in store.directions()], ["一つ目", "二つ目"])

    def test_stop_modes_never_soften_an_immediate_stop(self):
        store = SessionStore(self.dir, "s1")
        store.dir.mkdir(parents=True)
        self.assertIsNone(store.stop_mode())
        self.assertEqual(store.request_stop(mode="after_task"), "after_task")
        self.assertEqual(store.stop_mode(), "after_task")
        self.assertEqual(store.request_stop(mode="summary"), "summary")
        self.assertEqual(store.stop_mode(), "summary")
        self.assertEqual(store.request_stop(), "now")
        # すぐに止める指示は、後から予約に戻さない
        self.assertEqual(store.request_stop(mode="after_task"), "now")
        self.assertEqual(store.stop_mode(), "now")
        # 種類のない古い形の指示や、読めない指示は、すぐに止める
        store.stop_path.write_text('{"requested_at": "x", "by": "cli"}')
        self.assertEqual(store.stop_mode(), "now")
        store.stop_path.write_text("{broken")
        self.assertEqual(store.stop_mode(), "now")
        store.clear_stop()
        self.assertIsNone(store.stop_mode())
        self.assertEqual(store.request_stop(mode="conclude"), "conclude")
        self.assertEqual(store.request_stop(), "now")
        store.clear_stop()

    def test_conclude_request_is_cleared_only_when_it_is_the_same_request(self):
        store = SessionStore(self.dir, "s1")
        self.assertFalse(store.conclude_requested())
        self.assertIsNone(store.conclude_token())
        first = store.request_conclude()
        self.assertTrue(store.conclude_requested())
        self.assertEqual(store.conclude_token(), first)
        # 確定の途中で出た新しい予約は、前の予約の印では外さない
        store.conclude_path.write_text('{"requested_at": "later"}')
        store.clear_conclude(first)
        self.assertTrue(store.conclude_requested())
        store.clear_conclude("later")
        self.assertFalse(store.conclude_requested())
        store.request_conclude()
        store.clear_conclude()
        self.assertFalse(store.conclude_requested())

    def test_lock(self):
        path = self.dir / "lock"
        a = SessionLock(path)
        a.acquire()
        self.assertTrue(lock_is_held(path))
        with self.assertRaises(LockHeld):
            SessionLock(path).acquire(attempts=2)
        a.release()
        self.assertFalse(lock_is_held(path))
        b = SessionLock(path)
        b.acquire()
        b.release()

    def test_names_and_settings(self):
        for bad in ["", "../x", "a/b", "-x", "x" * 65]:
            with self.assertRaises(UserError, msg=bad):
                validate_name(bad)
        with self.assertRaises(UserError):
            Settings.from_dict({"unknown_key": 1})
        with self.assertRaises(UserError):
            Settings.from_dict({"worker": {"backend": "openai"}})
        with self.assertRaises(UserError):
            Settings.from_dict({"worker": {"backend": "orca"}})  # Bot の名前がない
        self.assertEqual(Settings.from_dict({"worker": {"backend": "orca", "bot": "W"}}).worker["bot"], "W")
        self.assertEqual(Settings.from_dict({"worker": {"backend": "orca", "launch": "codex"}}).worker["launch"], "codex")
        with self.assertRaises(UserError):
            Settings.from_dict({"worker": {"backend": "orca", "bot": "W", "launch": "codex"}})  # どちらか 1 つ
        with self.assertRaises(UserError):
            Settings.from_dict({"worker": {"backend": "orca", "launch": "codex", "effort": "high"}})  # effort には model が要る


if __name__ == "__main__":
    unittest.main()


class EnvFileTest(unittest.TestCase):
    """利用者ごとの値（.env）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ra-env-"))
        keep = {k: v for k, v in os.environ.items() if not k.startswith("RA_")}
        patcher = mock.patch.dict(os.environ, keep, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_env(self, text: str) -> Path:
        p = self.tmp / ".env"
        p.write_text(text, encoding="utf-8")
        return p

    def test_parse(self):
        from research_automation.envfile import parse

        values = parse(
            "# 注釈\n\nRA_A=a\nexport RA_B = b  # 注釈\nRA_C=\"空白 # も含む\"\nRA_D='x'\nRA_E=\n"
        )
        self.assertEqual(values, {"RA_A": "a", "RA_B": "b", "RA_C": "空白 # も含む", "RA_D": "x", "RA_E": ""})
        with self.assertRaises(UserError):
            parse("これは読めない\n")

    def test_load_env_does_not_override_environment(self):
        from research_automation.envfile import ENV_FILE_VAR, load_env

        path = self.write_env("RA_A=from-file\nRA_B=from-file\n")
        os.environ.update({ENV_FILE_VAR: str(path), "RA_B": "from-env"})
        self.assertEqual(load_env(), path)
        self.assertEqual((os.environ["RA_A"], os.environ["RA_B"]), ("from-file", "from-env"))

    def test_load_env_can_be_disabled_and_missing_file_is_an_error(self):
        from research_automation.envfile import ENV_FILE_VAR, load_env

        os.environ[ENV_FILE_VAR] = ""
        self.assertIsNone(load_env())
        os.environ[ENV_FILE_VAR] = str(self.tmp / "none.env")
        with self.assertRaises(UserError):
            load_env()

    def test_config_expands_variables(self):
        from research_automation.config import expand_env, load_settings

        os.environ.update({"RA_MANAGER_MODEL": "m1", "RA_MANAGER_EFFORT": ""})
        self.assertEqual(expand_env({"a": ["${RA_MANAGER_MODEL}/x"], "b": 1}), {"a": ["m1/x"], "b": 1})
        cfg = self.tmp / "config.toml"
        cfg.write_text('[manager]\nbackend = "orca"\nlaunch = "claude"\nmodel = "${RA_MANAGER_MODEL}"\neffort = "${RA_MANAGER_EFFORT}"\n')
        self.assertEqual(load_settings(cfg).manager, {"backend": "orca", "launch": "claude", "model": "m1", "effort": ""})
        cfg.write_text('setup_command = "${RA_NOT_DEFINED}"\n')
        with self.assertRaises(UserError):
            load_settings(cfg)

    def test_worktree_root_default_comes_from_env(self):
        self.assertEqual(Settings().worktree_root, "~/research-worktrees")
        os.environ["RA_WORKTREE_ROOT"] = "~/elsewhere"
        self.assertEqual(Settings().worktree_root, "~/elsewhere")

    def test_prompt_texts_from_env(self):
        worker = render("worker.md")
        self.assertNotIn("{{worker_data_note}}", worker)
        self.assertNotIn("\n- \n", worker)
        self.assertIn("利用者が読む文書です。", render("summary.md"))
        os.environ.update({"RA_WORKER_DATA_NOTE": "データは複製です。", "RA_SUMMARY_READERS": "利用者と共同研究者"})
        self.assertIn("\n- データは複製です。\n", render("worker.md"))
        self.assertIn("利用者と共同研究者が読む文書です。", render("summary.md"))
