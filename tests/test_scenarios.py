"""Mock の Manager / Worker で、CLI とバックグラウンドのループを通しで動かすテスト。"""

from __future__ import annotations

import json
import os
import shutil
import signal
import unittest
from pathlib import Path

from helpers import ScenarioTestCase


class NormalOperationTest(ScenarioTestCase):
    def test_research_continues_until_stop_even_if_manager_suggests_ending(self):
        name = self.start(manager={"suggest_stop": True, "broken_json_once_cycles": [2]})
        self.wait_for(name, lambda i: i["cycle"] >= 4, what="4 サイクル")
        r = self.stop(name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        info = self.status(name)
        self.assertEqual(info["status"], "stopped")
        self.assertFalse(info["alive"])
        self.assertEqual(info["stop_kind"], "user")

        cycles = [e for e in self.journal(name) if e.get("type") == "cycle"]
        self.assertGreaterEqual(len(cycles), 4)
        self.assertTrue(all(c["result"] == "done" for c in cycles))
        self.assertTrue(all(c["manager_suggested_stop"] for c in cycles))  # 提案はあったが止めなかった

        subjects = self.subjects(name)
        self.assertTrue(subjects[0].endswith("研究開始"))
        self.assertTrue(subjects[-1].endswith("停止報告（正常停止）"))
        self.assertIn("サイクル 1: モックのタスク 1", subjects[1])
        report = self.git(self.repo, "show", f"research/{name}:{info['last_report_path'].split(name + '/', 1)[1]}").stdout
        self.assertIn("正常停止", report)
        self.assertIn("Manager は研究の終了を提案しましたが、続けました", report)

        self.assertEqual(self.git(self.worktree(name), "status", "--porcelain").stdout, "")
        self.assert_main_and_origin_untouched()

    def test_stop_during_worker_task_interrupts_and_commits_wip(self):
        name = self.start(worker={"duration_s": 30})
        self.wait_worker_running(name)
        r = self.stop(name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        info = self.status(name)
        self.assertEqual(info["status"], "stopped")
        subjects = self.subjects(name)
        self.assertIn("停止時点の作業（WIP）", subjects[-2])
        stop_event = [e for e in self.journal(name) if e.get("event") == "stop"][-1]
        self.assertEqual(stop_event["interrupted_task"]["role"], "worker")
        self.assertIn("停止指示を受けて", stop_event["partial_report"])
        report = (self.worktree(name) / info["last_report_path"].split(name + "/", 1)[1]).read_text()
        self.assertIn("中断した時点の作業は WIP としてコミットしました", report)
        self.assert_main_and_origin_untouched()


class UnconfirmedStopTest(ScenarioTestCase):
    def test_unconfirmed_stop_is_not_finalized_and_blocks_resume(self):
        name = self.start(worker={"duration_s": 4, "ignore_interrupt": True}, stop_grace_s=0.8)
        self.wait_worker_running(name)
        head_before = self.git(self.repo, "rev-parse", f"research/{name}").stdout.strip()

        r = self.stop(name)
        self.assertNotEqual(r.returncode, 0)
        info = self.status(name)
        self.assertEqual(info["status"], "stop_unconfirmed")
        self.assertIsNotNone(info["current_task"])
        self.assertIsNotNone(info["unconfirmed_note"])
        # 成果は確定しない: コミットもまとめも増えない
        self.assertEqual(self.git(self.repo, "rev-parse", f"research/{name}").stdout.strip(), head_before)
        self.assertFalse((self.worktree(name) / "research-log" / name / "reports").exists())

        r = self.cli("resume", name)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("finalize", r.stderr)
        r = self.cli("finalize", name)  # Worker はまだ動いている
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("まだ止まっていません", r.stderr)
        self.assertEqual(self.status(name)["status"], "stop_unconfirmed")

        self.wait_mock_workers_finished(name)
        r = self.cli("finalize", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        info = self.status(name)
        self.assertEqual(info["status"], "stopped")
        self.assertIsNone(info["unconfirmed_note"])
        self.assertIn("停止報告（正常停止）", self.subjects(name)[-1])

        # 後処理の後は再開できる
        r = self.cli("resume", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.wait_for(name, lambda i: i["status"] == "running" and i["alive"], what="再開")
        self.cli("stop", name)  # 長い Worker を無視させているので、確認は status で行う
        self.wait_for(name, lambda i: i["status"] in ("stopped", "stop_unconfirmed") and not i["alive"], timeout=30, what="停止")

    def test_timeout_with_unconfirmed_stop_is_abnormal_and_unconfirmed(self):
        name = self.start(worker={"duration_s": 5, "ignore_interrupt": True}, task_timeout_s=0.5, stop_grace_s=0.5)
        info = self.wait_for(name, lambda i: i["status"] == "stop_unconfirmed" and not i["alive"], what="停止を確認できない状態")
        self.assertEqual(info["stop_kind"], "abnormal")
        self.assertIn("上限時間", info["stop_reason"])


class AbnormalStopTest(ScenarioTestCase):
    def test_consecutive_worker_failures(self):
        name = self.start(worker={"fail_cycles": [1, 2, 3]})
        info = self.wait_for(name, lambda i: i["status"] == "failed" and not i["alive"], what="異常停止")
        self.assertIn("3 回続けて失敗", info["stop_reason"])
        self.assertIn("停止報告（異常停止）", self.subjects(name)[-1])
        self.assert_main_and_origin_untouched()

    def test_manager_json_broken_twice_counts_as_failure(self):
        name = self.start(manager={"broken_json_always_cycles": [1, 2, 3]})
        info = self.wait_for(name, lambda i: i["status"] == "failed" and not i["alive"], what="異常停止")
        cycles = [e for e in self.journal(name) if e.get("type") == "cycle"]
        self.assertEqual([c["result"] for c in cycles], ["manager_failed"] * 3)
        self.assertEqual(self.mock_turn_dirs(name), [])  # Worker には何も頼んでいない
        self.assertIn("3 回続けて失敗", info["stop_reason"])

    def test_branch_switch_stops_without_committing(self):
        name = self.start(worker={"switch_branch_cycles": [2]})
        info = self.wait_for(name, lambda i: i["status"] == "failed" and not i["alive"], what="異常停止")
        self.assertIn("ブランチ", info["stop_reason"])
        # まとめは研究ブランチの外に置き、研究ブランチにはサイクル 2 以降をコミットしない
        self.assertTrue(info["last_report_path"].startswith(str(self.home)))
        self.assertIn("Git の安全確認に引っかかりました", Path(info["last_report_path"]).read_text(encoding="utf-8"))
        self.assertTrue(self.subjects(name)[-1].endswith("サイクル 1: モックのタスク 1"))

    def test_research_commits_in_main_are_detected(self):
        name = self.start(worker={"merge_to_main_cycles": [2]})
        info = self.wait_for(name, lambda i: i["status"] == "failed" and not i["alive"], what="異常停止")
        self.assertIn("refs/heads/main に入っています", info["stop_reason"])

    def test_worker_cannot_push(self):
        name = self.start(worker={"push_attempt_cycles": [1]})
        self.wait_for(name, lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop(name).returncode, 0)
        attempts = json.loads((self.mock_turn_dirs(name)[0] / "push_attempts.json").read_text())
        for label, result in attempts.items():
            self.assertNotEqual(result["exit"], 0, label)
        self.assert_main_and_origin_untouched()


class LockAndRecoveryTest(ScenarioTestCase):
    def test_double_start_is_refused(self):
        name = self.start(worker={"duration_s": 30})
        self.wait_worker_running(name)
        r = self.cli("start", "--repo", self.repo, "--name", name, "--objective", self.tmp / "objective.md", "--config", self.tmp / "config.toml")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("すでにあります", r.stderr)
        r = self.cli("resume", name)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("動いています", r.stderr)
        r = self.cli("finalize", name)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.stop(name).returncode, 0)

    def test_crash_while_worker_runs_then_resume_adopts_the_task(self):
        name = self.start(worker={"duration_s": 3})
        info = self.wait_worker_running(name)
        crashed_cycle = info["current_task"]["cycle"]
        os.kill(info["loop_pid"], signal.SIGKILL)
        info = self.wait_for(name, lambda i: i["crashed"], what="落ちたことの検出")
        self.assertIn("落ちています", info["display_status"])

        # Worker がまだ動いているので、引き継いで待つ（新しい指示は送らない）
        r = self.cli("resume", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("引き継いで待ちます", r.stdout)
        self.wait_for(name, lambda i: i["cycle"] >= crashed_cycle + 1, what="再開後のサイクル")
        self.assertEqual(self.stop(name).returncode, 0)
        cycles = [e for e in self.journal(name) if e.get("type") == "cycle"]
        numbers = [e["cycle"] for e in cycles]
        self.assertEqual(numbers, sorted(set(numbers)))  # 番号が続いている
        adopted = [e for e in cycles if e.get("adopted")]
        self.assertEqual([e["cycle"] for e in adopted], [crashed_cycle])
        self.assertEqual(adopted[0]["result"], "done")
        self.assertIn("引き継いで", (self.home / "sessions" / name / "controller.log").read_text())

    def test_crash_then_finalize_and_resume(self):
        name = self.start(worker={"duration_s": 1.5})
        info = self.wait_worker_running(name)
        crashed_cycle = info["current_task"]["cycle"]
        os.kill(info["loop_pid"], signal.SIGKILL)
        self.wait_for(name, lambda i: i["crashed"], what="落ちたことの検出")
        self.wait_mock_workers_finished(name)
        r = self.cli("finalize", name)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)  # 落ちていたので異常停止として確定する
        self.assertEqual(self.status(name)["status"], "failed")

        r = self.cli("resume", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.wait_for(name, lambda i: i["cycle"] >= crashed_cycle + 1, what="再開後のサイクル")
        self.assertEqual(self.stop(name).returncode, 0)
        cycles = [e["cycle"] for e in self.journal(name) if e.get("type") == "cycle"]
        self.assertEqual(cycles, sorted(set(cycles)))  # 番号が続いている

    def test_crash_after_worker_finished_recovers_on_resume(self):
        name = self.start(worker={"duration_s": 1.5})
        info = self.wait_worker_running(name)
        crashed_cycle = info["current_task"]["cycle"]
        os.kill(info["loop_pid"], signal.SIGKILL)
        self.wait_mock_workers_finished(name)
        r = self.cli("resume", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.wait_for(name, lambda i: i["cycle"] >= crashed_cycle + 1, what="再開後のサイクル")
        self.assertEqual(self.stop(name).returncode, 0)
        recovered = [e for e in self.journal(name) if e.get("type") == "cycle" and e.get("recovered")]
        self.assertEqual([e["cycle"] for e in recovered], [crashed_cycle])
        self.assertEqual(recovered[0]["result"], "done")

    def test_resume_from_branch_without_local_state(self):
        name = self.start()
        self.wait_for(name, lambda i: i["cycle"] >= 2, what="2 サイクル")
        self.assertEqual(self.stop(name).returncode, 0)
        last = self.status(name)["cycle"]
        shutil.rmtree(self.home / "sessions" / name)
        r = self.cli("resume", "--repo", self.repo, "--branch", f"research/{name}", "--config", self.tmp / "config.toml")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("research-log/）から状態を作りました", r.stdout)
        self.wait_for(name, lambda i: i["cycle"] >= last + 1, what="再開後のサイクル")
        self.assertEqual(self.stop(name).returncode, 0)


class WaitingAndLimitsTest(ScenarioTestCase):
    def test_needs_human_waits_without_timing_out(self):
        name = self.start(worker={"needs_human_cycles": [1], "needs_human_s": 2.5, "duration_s": 0.1}, task_timeout_s=1.5)
        info = self.wait_for(name, lambda i: i.get("attention"), what="人の操作待ちの表示")
        self.assertIn("人の操作を待っています", info["attention"])
        self.wait_for(name, lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop(name).returncode, 0)
        first = [e for e in self.journal(name) if e.get("type") == "cycle"][0]
        self.assertEqual(first["result"], "done")

    def test_task_timeout_interrupts_and_continues(self):
        name = self.start(worker={"duration_s": 30}, task_timeout_s=1.0)
        self.wait_for(name, lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.cli("stop", name)
        self.wait_for(name, lambda i: i["status"] in ("stopped", "failed") and not i["alive"], what="停止")
        first = [e for e in self.journal(name) if e.get("type") == "cycle"][0]
        self.assertEqual(first["result"], "timeout")
        self.assertIn("停止指示を受けて", first["report"])

    def test_big_files_are_not_committed(self):
        name = self.start(worker={"big_file_cycles": [1], "big_file_mb": 2}, max_file_size_mb=1)
        self.wait_for(name, lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop(name).returncode, 0)
        first = [e for e in self.journal(name) if e.get("type") == "cycle"][0]
        self.assertTrue(any("big_001.bin" in f for f in first["skipped_files"]))
        files = self.git(self.repo, "ls-tree", "-r", "--name-only", f"research/{name}").stdout
        self.assertNotIn("big_001.bin", files)
        self.assertIn("mock_results/cycle_001.md", files)


class SetupAndDirectionTest(ScenarioTestCase):
    def ignore_data_dir(self) -> None:
        """元のチェックアウトに、git に入っていないデータ（data/）を置く。"""
        (self.repo / ".gitignore").write_text("data/\n")
        self.git(self.repo, "add", ".gitignore")
        self.git(self.repo, "commit", "--quiet", "-m", "data/ を無視する")
        self.git(self.repo, "push", "--quiet", "origin", "main")
        self.initial = self.git(self.repo, "rev-parse", "HEAD").stdout.strip()
        (self.repo / "data").mkdir()
        (self.repo / "data" / "input.txt").write_text("元のデータ\n")

    def test_setup_command_prepares_ignored_files(self):
        self.ignore_data_dir()
        setup = 'mkdir -p data && cp "$RA_SOURCE_REPO/data/input.txt" data/ && echo "$RA_SESSION $RA_WORKTREE" > data/env.txt'
        name = self.start(setup_command=setup)
        self.wait_for(name, lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop(name).returncode, 0)
        wt = self.worktree(name)
        self.assertEqual((wt / "data" / "input.txt").read_text(), "元のデータ\n")
        self.assertEqual((wt / "data" / "env.txt").read_text().strip(), f"{name} {wt}")
        files = self.git(self.repo, "ls-tree", "-r", "--name-only", f"research/{name}").stdout
        self.assertNotIn("data/", files)
        self.assert_main_and_origin_untouched()

    def test_failed_setup_removes_the_new_worktree_and_branch(self):
        config = self.write_config(setup_command="echo x > tracked.txt")
        objective = self.tmp / "objective.md"
        objective.write_text("# 目的\n準備の失敗\n")
        r = self.cli("start", "--repo", self.repo, "--name", "s1", "--objective", objective, "--config", config)
        self.assertEqual(r.returncode, 1)
        self.assertIn("git で管理するファイルを変えました", r.stderr)
        self.assertFalse(self.worktree("s1").exists())
        self.assertEqual(self.git(self.repo, "branch", "--list", "research/s1").stdout, "")
        for setup, message in (("exit 3", "exit 3"),):
            config = self.write_config(setup_command=setup)
            r = self.cli("start", "--repo", self.repo, "--name", "s1", "--objective", objective, "--config", config)
            self.assertEqual(r.returncode, 1)
            self.assertIn(message, r.stderr)
        # 片付いているので、同じ名前でやり直せる
        self.start("s1")
        self.assertEqual(self.stop("s1").returncode, 0)
        self.assert_main_and_origin_untouched()

    def test_manager_request_to_user_is_recorded_and_shown(self):
        tasks = [
            {"title": "API なしの実験 {cycle}", "instructions": "手元のモデルで試す", "request_to_user": "OpenAI の API を 100 回ほど使いたい（サイクル {cycle}）"},
            {"title": "次の実験 {cycle}", "instructions": "続ける"},
        ]
        name = self.start(manager={"tasks": tasks}, worker={"duration_s": 0.5})
        self.wait_for(name, lambda i: i["cycle"] >= 2, what="サイクル 2")
        shown = self.cli("status", name).stdout
        self.assertIn("利用者への相談: OpenAI の API を 100 回ほど使いたい（サイクル 1）", shown)
        self.assertEqual(self.stop(name).returncode, 0)
        cycles = {c["cycle"]: c for c in self.journal(name) if c.get("type") == "cycle"}
        self.assertEqual(cycles[1]["request_to_user"], "OpenAI の API を 100 回ほど使いたい（サイクル 1）")
        self.assertNotIn("request_to_user", cycles[2])
        info = self.status(name)
        report = (self.worktree(name) / info["last_report_path"].split(name + "/", 1)[1]).read_text()
        self.assertIn("Manager から利用者への相談: OpenAI の API を 100 回ほど使いたい（サイクル 1）", report)
        self.assert_main_and_origin_untouched()

    def test_direction_reaches_the_next_manager_decision(self):
        name = self.start(worker={"duration_s": 1.0})
        self.wait_worker_running(name)
        r = self.cli("direct", name, "評価に", "再現率も使う")
        self.assertEqual(r.returncode, 0, r.stderr)
        start_cycle = self.status(name)["cycle"]
        self.wait_for(name, lambda i: i["cycle"] >= start_cycle + 3, what="方針を伝えた後の 2 サイクル")
        self.assertEqual(self.status(name)["pending_directions"], 0)
        self.assertEqual(self.stop(name).returncode, 0)

        journal = self.journal(name)
        directions = [e for e in journal if e.get("event") == "direction"]
        self.assertEqual([(d["id"], d["text"]) for d in directions], [(1, "評価に 再現率も使う")])
        cycles = [e for e in journal if e.get("type") == "cycle"]
        reflected = [c["cycle"] for c in cycles if "利用者の方針を反映します: " in c["task"]["instructions"]]
        self.assertEqual(len(reflected), 1)  # 【新規】として伝えるのは 1 回だけ
        self.assertIn("再現率も使う", [c for c in cycles if c["cycle"] == reflected[0]][0]["task"]["instructions"])

        # 止まっている間の指示は、再開したときに伝える
        r = self.cli("direct", name, "データ A を優先する")
        self.assertIn("再開したときに伝えます", r.stdout)
        self.assertEqual(self.status(name)["pending_directions"], 1)


if __name__ == "__main__":
    unittest.main()


class DiskSpaceTest(ScenarioTestCase):
    def fake_free(self, gb: float) -> None:
        self.free_file.write_text(f"{gb}\n")

    def setUp(self) -> None:
        super().setUp()
        self.free_file = self.tmp / "free_gb"
        self.fake_free(100)
        self.env["RESEARCH_AUTOMATION_FAKE_FREE_GB_FILE"] = str(self.free_file)

    def test_start_refuses_when_disk_is_low(self):
        self.fake_free(5)
        config = self.write_config(min_free_gb=20, warn_free_gb=40)
        objective = self.tmp / "objective.md"
        objective.write_text("# 目的\n容量の確認\n")
        r = self.cli("start", "--repo", self.repo, "--name", "s1", "--objective", objective, "--config", config)
        self.assertEqual(r.returncode, 1)
        self.assertIn("空き容量が 5.0GB", r.stderr)
        self.assertFalse(self.worktree("s1").exists())
        self.assertEqual(self.git(self.repo, "branch", "--list", "research/s1").stdout, "")

    def test_low_disk_warns_then_stops_the_running_task(self):
        name = self.start(min_free_gb=20, warn_free_gb=40, worker={"duration_s": 1.0})
        self.wait_worker_running(name)
        self.assertIn("空き容量: 100.0GB（20GB を下回ると研究を止めます）", self.cli("status", name).stdout)
        first = (self.mock_turn_dirs(name)[0] / "prompt.md").read_text()
        self.assertIn("いまの空き容量は 100.0GB です。", first)
        self.assertNotIn("【注意】", first)

        # 警告の水準を下回ると、次からの指示に【注意】が付く
        self.fake_free(30)
        self.wait_for(name, lambda i: len(self.mock_turn_dirs(name)) >= 3, what="次のタスク")
        latest = (sorted(self.mock_turn_dirs(name), key=lambda d: d.stat().st_mtime)[-1] / "prompt.md").read_text()
        self.assertIn("【注意】空き容量が少なくなっています", latest)
        self.assertIn("片付けを促しています", self.cli("status", name).stdout)

        # 下限を下回ると、実行中のタスクを止めて異常停止する
        self.wait_worker_running(name)
        self.fake_free(10)
        info = self.wait_for(name, lambda i: i["status"] == "failed", what="異常停止")
        self.assertEqual(info["stop_kind"], "abnormal")
        self.assertIn("空き容量が 10.0GB になり、下限の 20GB を下回りました", info["stop_reason"])
        self.assertIsNone(info["current_task"])

        # 空くまでは再開しない。空いたら再開できる
        r = self.cli("resume", name)
        self.assertEqual(r.returncode, 1)
        self.assertIn("空き容量が 10.0GB", r.stderr)
        self.fake_free(100)
        r = self.cli("resume", name)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.wait_for(name, lambda i: i["status"] == "running", what="再開")
        self.assertEqual(self.stop(name).returncode, 0)
        self.assert_main_and_origin_untouched()


class GracefulStopTest(ScenarioTestCase):
    """キリのいいところで止める（stop --after-task）と、成果のまとめを書かせてから止める（stop --summary）。"""

    def interrupted_turns(self, name: str) -> list[Path]:
        return [d for d in self.mock_turn_dirs(name) if (d / "interrupt").exists()]

    def test_stop_after_task_lets_the_running_task_finish(self):
        name = self.start(worker={"duration_s": 2.5})
        cycle = self.wait_worker_running(name)["current_task"]["cycle"]
        r = self.cli("stop", name, "--after-task")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Stop を予約しました", r.stdout)
        self.assertIn(f"サイクル {cycle} の Worker", r.stdout)
        self.assertIn("Stop の予約: 今のサイクルが終わったら止めます", self.cli("status", name).stdout)
        info = self.wait_for(name, lambda i: i["status"] == "stopped", what="正常停止")
        self.assertEqual(info["cycle"], cycle)
        self.assertIn("今のタスクが終わってから", info["stop_reason"])
        cycles = [e for e in self.journal(name) if e.get("type") == "cycle"]
        self.assertEqual(cycles[-1]["cycle"], cycle)
        self.assertEqual(cycles[-1]["result"], "done")
        self.assertIn("作業が終わりました", cycles[-1]["report"])
        stop_event = [e for e in self.journal(name) if e.get("event") == "stop"][-1]
        self.assertNotIn("interrupted_task", stop_event)
        self.assertEqual(self.interrupted_turns(name), [])
        self.assertFalse(any("WIP" in s for s in self.subjects(name)))
        self.assert_main_and_origin_untouched()

    def test_plain_stop_turns_a_reservation_into_an_immediate_stop(self):
        name = self.start(worker={"duration_s": 30})
        self.wait_worker_running(name)
        self.assertEqual(self.cli("stop", name, "--summary").returncode, 0)
        r = self.stop(name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("前の予約を、すぐに止める指示に変えました", r.stdout)
        info = self.status(name)
        self.assertEqual(info["stop_reason"], "利用者の Stop 指示")
        stop_event = [e for e in self.journal(name) if e.get("event") == "stop"][-1]
        self.assertEqual(stop_event["interrupted_task"]["role"], "worker")
        self.assertIsNone(info["summary_path"])
        # 予約を後から出しても、すぐに止める指示は緩めない（止まった後なので何もしない）
        self.assertIn("すでに止まっています", self.cli("stop", name, "--after-task").stdout)

    def test_stop_with_summary_writes_the_summary_then_stops(self):
        name = self.start(worker={"duration_s": 2})
        cycle = self.wait_worker_running(name)["current_task"]["cycle"]
        r = self.cli("stop", name, "--summary")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("成果のまとめ", r.stdout)
        self.assertIn("成果のまとめを書かせてから止めます", self.cli("status", name).stdout)
        info = self.wait_for(name, lambda i: i["status"] == "stopped", timeout=40, what="まとめの後の正常停止")
        self.assertEqual(info["cycle"], cycle + 1)
        self.assertIn("成果のまとめを書いてから", info["stop_reason"])
        cycles = [e for e in self.journal(name) if e.get("type") == "cycle"]
        research, summary = cycles[-2], cycles[-1]
        self.assertEqual((research["cycle"], research["result"]), (cycle, "done"))
        self.assertEqual((summary["cycle"], summary["kind"], summary["result"]), (cycle + 1, "summary", "done"))
        rel = summary["summary_path"]
        self.assertRegex(rel, rf"^research-log/{name}/reports/\d{{8}}-\d{{6}}-summary\.md$")
        text = self.git(self.repo, "show", f"research/{name}:{rel}").stdout
        self.assertIn("ここまでの成果のまとめ", text)
        # Worker への指示は決まったまとめの指示で、Manager は通さない
        prompt = (self.mock_turn_dirs(name)[-1] / "prompt.md").read_text()
        self.assertIn("kind=summary", prompt)
        self.assertIn(f"まとめの置き場所: `{rel}`", prompt)
        # 再開したときに Manager が研究の続きを評価できるよう、直前の報告は研究のタスクのまま
        self.assertIn(f"サイクル {cycle} の作業が終わりました", info["last_report"])
        self.assertTrue(info["summary_path"].endswith(rel))
        self.assertIn("成果のまとめ（止める前に Worker が書いたもの）", self.cli("status", name).stdout)
        report = (self.worktree(name) / info["last_report_path"].split(name + "/", 1)[1]).read_text()
        self.assertIn(f"成果のまとめ（止める前に Worker が書いたもの）: `{info['summary_path']}`", report)
        self.assertEqual(self.interrupted_turns(name), [])
        # 再開すると、まとめの場所の表示は消え、研究が続く
        self.assertEqual(self.cli("resume", name).returncode, 0)
        info = self.wait_for(name, lambda i: i["status"] == "running" and i["cycle"] >= cycle + 2, what="再開後のサイクル")
        self.assertIsNone(info["summary_path"])
        self.assertEqual(self.stop(name).returncode, 0)
        self.assert_main_and_origin_untouched()


class DigestTest(ScenarioTestCase):
    """前回の報告の後に増えた進み（research-auto digest）。毎朝の定期報告に使う。"""

    def digest(self, *args: str):
        return self.cli("digest", *args)

    def test_reports_only_what_is_new_since_the_last_digest(self):
        name = self.start()
        self.wait_for(name, lambda i: i["cycle"] >= 2, what="サイクル 2")
        self.assertEqual(self.stop(name).returncode, 0)
        last = self.status(name)["cycle"]

        self.assertEqual(self.digest("--check").returncode, 0)
        peek = self.digest(name, "--peek")
        self.assertIn("初めての報告", peek.stdout)
        self.assertEqual(self.digest("--check").returncode, 0)  # --peek は記録しない

        first = self.digest()
        self.assertEqual(first.returncode, 0, first.stderr)
        text = first.stdout
        self.assertIn(f"# 研究 {name}（初めての報告）", text)
        self.assertIn(f"- 新しく終わったサイクル: 1〜{last}", text)
        self.assertIn("## サイクル 1「モックのタスク 1」: 完了", text)
        self.assertIn("### Worker の報告", text)
        self.assertIn("（モック）サイクル 1 の作業を確認しました。", text)  # 次のサイクルの Manager の評価
        self.assertIn("正常停止: 利用者の Stop 指示", text)

        # 新しい進みがなければ、何も出さない（定期報告の precheck は 1 を返して飛ばす）
        self.assertEqual(self.digest("--check").returncode, 1)
        self.assertEqual(self.digest().stdout.strip(), "前回の報告の後、新しい進みはありません")

        # 再開して進んだ分だけを出す。前回報告したサイクルへの Manager の評価も添える
        self.assertEqual(self.cli("resume", name).returncode, 0)
        self.wait_for(name, lambda i: i["cycle"] >= last + 1, what="再開後のサイクル")
        self.assertEqual(self.stop(name).returncode, 0)
        self.assertEqual(self.digest(name, "--check").returncode, 0)
        text = self.digest(name).stdout
        self.assertIn("前回の報告: ", text)
        self.assertNotIn("## サイクル 1「", text)
        self.assertIn(f"## サイクル {last + 1}「", text)
        self.assertIn(f"## 前回報告したサイクル {last} への Manager の評価", text)
        self.assertIn("再開", text)

    def test_an_alert_is_reported_once(self):
        name = self.start(worker={"duration_s": 30})
        info = self.wait_worker_running(name)
        self.digest(name)  # ここまでを報告済みにする
        self.assertEqual(self.digest(name, "--check").returncode, 1)
        os.kill(info["loop_pid"], signal.SIGKILL)
        self.wait_for(name, lambda i: i["crashed"], what="落ちたことの検出")
        self.assertEqual(self.digest(name, "--check").returncode, 0)
        self.assertIn("- 注意: Controller が落ちています", self.digest(name).stdout)
        # 同じ状態が続いているだけなら、次は報告しない
        self.assertEqual(self.digest(name, "--check").returncode, 1)
        self.wait_mock_workers_finished(name)


class StatusFileTest(ScenarioTestCase):
    """研究の状況のファイル（研究ごと。Manager が書く）と確定版のファイル（誰も書き換えない）。"""

    FROZEN = "# 確定版のまとめ\n\nフェーズ 1〜6 まで確定。\n"
    # main にマージ済みの、別の研究の確定版
    OTHER = "# 別の研究の確定版\n\n## 2. 結論\n\n- 別の研究の結論です。\n"

    def setUp(self) -> None:
        super().setUp()
        (self.repo / "RESEARCH_SUMMARY.md").write_text(self.FROZEN, encoding="utf-8")
        (self.repo / "research-log" / "other").mkdir(parents=True)
        (self.repo / "research-log" / "other" / "CONCLUSIONS.md").write_text(self.OTHER, encoding="utf-8")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "--quiet", "-m", "確定版")
        self.git(self.repo, "push", "--quiet", "origin", "main")
        self.initial = self.git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def show(self, name: str, path: str) -> str:
        return self.git(self.repo, "show", f"research/{name}:{path}").stdout

    def test_manager_writes_the_status_and_others_cannot_change_guarded_files(self):
        name = "t1"
        status_rel, own = f"research-log/{name}/STATUS.md", f"research-log/{name}/CONCLUSIONS.md"
        other = "research-log/other/CONCLUSIONS.md"
        self.start(
            name,
            manager={"write_status": True, "other_file_cycles": [2], "record_prompts": True},
            worker={
                "frozen_edit_cycles": [1],
                "status_edit_cycles": [2],
                # 別の研究の確定版を書き換え（サイクル 2）、この研究の確定版を勝手に作る（サイクル 3）
                "edit_files": [{"cycle": 2, "path": other}, {"cycle": 3, "path": own}],
            },
        )
        self.wait_for(name, lambda i: i["cycle"] >= 3, what="3 サイクル")
        self.assertEqual(self.stop(name).returncode, 0)

        # Manager の更新は、サイクルごとに別のコミットになる。研究の状況のファイルは研究ごとのフォルダにある
        subjects = self.subjects(name)
        for n in (1, 2, 3):
            self.assertIn(f"[research-auto] {name} サイクル {n}: 研究の状況を更新", subjects)
        status = self.show(name, status_rel)
        for n in (1, 2, 3):
            self.assertIn(f"- サイクル {n}: Manager（モック）が更新", status)
        self.assertFalse((self.worktree(name) / "RESEARCH_STATUS.md").exists())
        # Worker が書き換えた研究の状況と確定版は、元に戻ってからコミットされる
        self.assertNotIn("Worker（モック）", status)
        self.assertEqual(self.show(name, "RESEARCH_SUMMARY.md"), self.FROZEN)
        self.assertEqual(self.show(name, other), self.OTHER)
        # 確定の外で作られたこの研究の確定版は、消してからコミットする
        files = self.git(self.repo, "ls-tree", "-r", "--name-only", f"research/{name}").stdout.split()
        self.assertNotIn(own, files)
        self.assertFalse((self.worktree(name) / own).exists())
        cycles = {e["cycle"]: e for e in self.journal(name) if e.get("type") == "cycle"}
        self.assertEqual(cycles[1]["restored_files"], ["RESEARCH_SUMMARY.md"])
        self.assertEqual(cycles[2]["restored_files"], [other, status_rel])
        self.assertEqual(cycles[2]["manager_other_changes"], ["manager_note_2.md"])
        self.assertEqual(cycles[3]["restored_files"], [own])
        self.assertTrue(cycles[3]["status_updated"])

        # Manager には、研究の状況の中身と決まり、確定版の一覧（パスと日付だけ）が届く
        prompts = sorted((self.home / "sessions" / name / "manager_prompts").glob("002-decide-*.md"))
        manager_prompt = prompts[0].read_text()
        self.assertIn(f"## 研究の状況のファイル（`{status_rel}`）", manager_prompt)
        self.assertIn("- サイクル 1: Manager（モック）が更新", manager_prompt)
        self.assertIn("## 確定版の一覧", manager_prompt)
        self.assertIn("- `RESEARCH_SUMMARY.md`（最後のコミット ", manager_prompt)
        self.assertIn(f"- `{other}`（最後のコミット ", manager_prompt)
        self.assertNotIn("別の研究の結論です", manager_prompt)  # 中身は載せない
        self.assertNotIn("必ず読んでください", manager_prompt)  # この研究の確定版はまだない
        self.assertIn("1 行とパスだけを残してください", manager_prompt)
        # 長さの目安は、指示に入れる上限（既定 15,000 字）の 3 分の 2
        self.assertIn("長さは 10,000 字までを目安にしてください", manager_prompt)
        self.assertIn(f"`research-log/{name}/journal.jsonl`", manager_prompt)
        worker_prompt = (self.mock_turn_dirs(name)[0] / "prompt.md").read_text()
        self.assertIn(f"研究の状況のファイル（`{status_rel}`）は Manager が書くファイルです", worker_prompt)
        self.assertIn(f"確定版のファイル（`RESEARCH_SUMMARY.md`、`{other}`）は、確定した研究のまとめです", worker_prompt)
        self.assertIn(f"この研究の確定版（`{own}`）は、利用者に頼まれたときに Manager だけが書くファイルです。作らないでください", worker_prompt)

        info = self.status(name)
        self.assertTrue(info["status_path"].endswith(status_rel))
        self.assertIsNone(info["conclusions_path"])
        self.assertIn("研究の状況（Manager が毎サイクル更新）", self.cli("status", name).stdout)
        digest = self.cli("digest", name, "--peek").stdout
        self.assertIn("元に戻しました: RESEARCH_SUMMARY.md", digest)
        self.assertIn(f"元に戻しました: {other}, {status_rel}", digest)
        self.assertIn(f"元に戻しました: {own}", digest)
        self.assertIn("Manager が研究の状況のファイル以外を変えました: manager_note_2.md", digest)
        report = Path(info["last_report_path"]).read_text()
        self.assertIn("研究の状況（Manager が毎サイクル更新しているもの）", report)
        self.assert_main_and_origin_untouched()

    def test_resume_moves_a_legacy_log_into_its_own_folder(self):
        name = self.start()
        self.wait_for(name, lambda i: i["cycle"] >= 2, what="2 サイクル")
        self.assertEqual(self.stop(name).returncode, 0)
        before = len(self.journal(name))
        # 前の版の置き方（research-log/ の直下）に戻す
        wt = self.worktree(name)
        for item in ("objective.md", "session.json", "journal.jsonl", "reports"):
            self.git(wt, "mv", f"research-log/{name}/{item}", f"research-log/{item}")
        self.git(wt, "commit", "--quiet", "-m", "前の版の置き方")
        # 移す前でも、status は前の版の場所を読む
        self.assertTrue(self.status(name)["recent_cycles"])
        r = self.cli("resume", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"研究ごとのフォルダ（research-log/{name}/）に移しました", r.stdout)
        self.wait_for(name, lambda i: i["cycle"] >= 3, what="再開後のサイクル")
        self.assertEqual(self.stop(name).returncode, 0)
        self.assertIn(f"[research-auto] {name}: 研究の記録を research-log/{name}/ に移す", self.subjects(name))
        self.assertGreater(len(self.journal(name)), before)
        self.assertFalse((wt / "research-log" / "journal.jsonl").exists())
        self.assertEqual(self.git(wt, "status", "--porcelain").stdout, "")

    def test_resume_switches_a_session_of_the_previous_version_to_its_own_status_file(self):
        name = self.start(manager={"record_prompts": True})
        self.wait_for(name, lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop(name).returncode, 0)
        # 前の版で始めた研究にする: 一番上の RESEARCH_STATUS.md と、前の版の設定
        wt = self.worktree(name)
        (wt / "RESEARCH_STATUS.md").write_text("# 前の版の研究の状況\n", encoding="utf-8")
        self.git(wt, "add", ".")
        self.git(wt, "commit", "--quiet", "-m", "前の版の研究の状況")
        state_path = self.home / "sessions" / name / "state.json"
        state = json.loads(state_path.read_text())
        state["settings"].update(status_file="RESEARCH_STATUS.md", frozen_files=["RESEARCH_SUMMARY.md"])
        del state["settings"]["conclusions_file"]
        state_path.write_text(json.dumps(state, ensure_ascii=False))
        self.assertTrue(self.status(name)["status_path"].endswith("/RESEARCH_STATUS.md"))  # 切り替えるまでは前の場所

        r = self.cli("resume", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"研究ごとのファイル（research-log/{name}/STATUS.md）に切り替えました", r.stdout)
        last = self.status(name)["cycle"]
        self.wait_for(name, lambda i: i["cycle"] >= last + 1, what="再開後のサイクル")
        self.assertEqual(self.stop(name).returncode, 0)
        # 止める前に同じサイクルの指示があることがあるので、いちばん新しいものを読む
        found = (self.home / "sessions" / name / "manager_prompts").glob(f"{last + 1:03d}-decide-*.md")
        prompt = max(found, key=lambda x: x.stat().st_mtime_ns).read_text()
        self.assertIn(f"## 研究の状況のファイル（`research-log/{name}/STATUS.md`）", prompt)
        self.assertIn("一番上の `RESEARCH_STATUS.md` は、研究ごとにファイルを分ける前の", prompt)
        # 前の版の研究の状況のファイルは消さない
        self.assertEqual(self.show(name, "RESEARCH_STATUS.md"), "# 前の版の研究の状況\n")
        settings = json.loads(state_path.read_text())["settings"]
        self.assertEqual(settings["conclusions_file"], "research-log/{name}/CONCLUSIONS.md")

    def test_start_refuses_a_name_whose_log_is_already_merged(self):
        (self.repo / "research-log" / "t1").mkdir(parents=True)
        (self.repo / "research-log" / "t1" / "session.json").write_text('{"name": "t1"}\n')
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "--quiet", "-m", "マージ済みの研究")
        self.git(self.repo, "push", "--quiet", "origin", "main")
        config = self.write_config()
        objective = self.tmp / "objective.md"
        objective.write_text("目的\n", encoding="utf-8")
        r = self.cli("start", "--repo", self.repo, "--name", "t1", "--objective", objective, "--config", config)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("同じ名前の研究がマージされています", r.stderr)
        self.assertFalse(self.worktree("t1").exists())


class ConcludeTest(ScenarioTestCase):
    """ここまでを確定する（research-auto conclude、stop --conclude）。Manager がこの研究の確定版を書く。"""

    SUMMARY = "# 確定版のまとめ\n"

    def setUp(self) -> None:
        super().setUp()
        (self.repo / "RESEARCH_SUMMARY.md").write_text(self.SUMMARY, encoding="utf-8")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "--quiet", "-m", "確定版")
        self.git(self.repo, "push", "--quiet", "origin", "main")
        self.initial = self.git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def show(self, name: str, path: str, rev: str | None = None) -> str:
        return self.git(self.repo, "show", f"{rev or 'research/' + name}:{path}").stdout

    def files_of(self, sha: str) -> list[str]:
        return sorted(self.git(self.repo, "show", "--name-only", "--format=", sha).stdout.split())

    def concludes(self, name: str) -> list[dict]:
        return [e for e in self.journal(name) if e.get("type") == "conclude"]

    def manager_prompt(self, name: str, cycle: int, kind: str) -> str:
        found = list((self.home / "sessions" / name / "manager_prompts").glob(f"{cycle:03d}-{kind}-*.md"))
        self.assertTrue(found, f"サイクル {cycle} の {kind} の指示がありません")
        # 止める前に同じサイクルの指示があることがあるので、いちばん新しいものを読む
        return max(found, key=lambda x: x.stat().st_mtime_ns).read_text()

    def test_conclude_while_running_runs_after_the_cycle_and_the_research_continues(self):
        name = self.start(manager={"write_status": True, "record_prompts": True, "conclude_other_file": True}, worker={"duration_s": 1.5})
        conc, status_rel = f"research-log/{name}/CONCLUSIONS.md", f"research-log/{name}/STATUS.md"
        cycle = self.wait_worker_running(name)["current_task"]["cycle"]
        r = self.cli("conclude", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("確定を予約しました", r.stdout)
        self.assertIn(f"サイクル {cycle} の Worker", r.stdout)
        self.assertTrue(self.status(name)["conclude_requested"])
        self.assertIn("確定の予約: 今のサイクルが終わったら、Manager に確定版を書かせます（研究は続けます）", self.cli("status", name).stdout)
        r = self.cli("conclude", name)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("確定はすでに予約されています", r.stderr)

        info = self.wait_for(
            name, lambda i: (i.get("last_conclude") or {}).get("ok") and i["cycle"] >= cycle + 1, timeout=40, what="確定の後のサイクル"
        )
        self.assertEqual(info["status"], "running")
        self.assertFalse(info["conclude_requested"])
        self.assertEqual(info["last_conclude"]["cycle"], cycle)
        self.assertTrue(info["conclusions_path"].endswith(conc))
        self.assertIn("前回の確定: ", self.cli("status", name).stdout)
        self.assertEqual(self.stop(name).returncode, 0)

        # 確定は、今のサイクルのコミットの後、次の Manager の判断の前
        journal = self.journal(name)
        order = [(e["type"], e.get("cycle")) for e in journal if e.get("type") in ("cycle", "conclude")]
        i = order.index(("conclude", cycle))
        self.assertEqual((order[i - 1], order[i + 1]), (("cycle", cycle), ("cycle", cycle + 1)))
        entry = self.concludes(name)[0]
        self.assertTrue(entry["ok"])
        self.assertEqual(entry["via"], "reserved")
        self.assertEqual(sorted(entry["changed_files"]), sorted([conc, status_rel]))
        self.assertEqual(entry["restored_files"], ["RESEARCH_SUMMARY.md"])  # ほかの確定版は元に戻す
        self.assertEqual(entry["manager_other_changes"], ["manager_conclude_note.md"])  # 記録して、戻さない
        self.assertIn(f"サイクル {cycle} までを確定しました", entry["report"])
        # 確定のコミットには、確定版と研究の状況のファイルの 2 つだけが入る
        self.assertEqual(self.files_of(entry["commit"]), sorted([conc, status_rel]))
        subjects = self.subjects(name)
        self.assertIn(f"[research-auto] {name}: 確定（サイクル {cycle} まで）", subjects)
        self.assertIn(f"[research-auto] {name}: 確定の記録（サイクル {cycle} まで）", subjects)
        self.assertIn("## 9. 確定の記録", self.show(name, conc))
        self.assertIn(f"この研究は、サイクル {cycle} までを確定しました", self.show(name, status_rel, entry["commit"]))
        self.assertEqual(self.show(name, "RESEARCH_SUMMARY.md"), self.SUMMARY)
        files = self.git(self.repo, "ls-tree", "-r", "--name-only", f"research/{name}").stdout.split()
        self.assertIn("manager_conclude_note.md", files)  # 次のサイクルのコミットに入る

        # 確定の指示と、確定の後の Manager の指示
        conclude_prompt = self.manager_prompt(name, cycle, "conclude")
        self.assertIn(f"- この研究の確定版: `{conc}`", conclude_prompt)
        self.assertIn("1〜7 節の番号は、研究の状況のファイルの 1〜7 節と同じです", conclude_prompt)
        self.assertIn("- `RESEARCH_SUMMARY.md`（最後のコミット ", conclude_prompt)
        after = self.manager_prompt(name, cycle + 1, "decide")
        self.assertIn("## 確定版の一覧", after)
        self.assertIn(f"- `{conc}`（最後のコミット ", after)
        self.assertIn("次のタスクを決める前に、必ず読んでください", after)
        self.assertLess(after.index(f"- `{conc}`"), after.index("- `RESEARCH_SUMMARY.md`"))  # この研究の確定版を先に
        self.assertIn(f"サイクル {cycle} までを確定版（`{conc}`）にまとめました", after)  # これまでの経過

        digest = self.cli("digest", name, "--peek").stdout
        self.assertIn("## 確定", digest)
        self.assertIn(f"サイクル {cycle} までを確定しました（確定版: {conc}）", digest)
        self.assertIn("### Manager の報告（確定したこと）", digest)
        self.assertIn("- 前回の確定: ", digest)
        report = Path(self.status(name)["last_report_path"]).read_text()
        self.assertIn("## このランの確定", report)
        self.assertIn("- この研究の確定版（利用者に頼まれて Manager が書いたもの）: `", report)
        self.assertEqual(self.git(self.worktree(name), "status", "--porcelain").stdout, "")
        self.assert_main_and_origin_untouched()

    def test_stop_with_conclude_concludes_then_stops_and_resume_reads_the_confirmed_file(self):
        name = self.start(manager={"record_prompts": True}, worker={"duration_s": 1.5})
        conc = f"research-log/{name}/CONCLUSIONS.md"
        cycle = self.wait_worker_running(name)["current_task"]["cycle"]
        r = self.cli("stop", name, "--conclude", "--summary")
        self.assertEqual(r.returncode, 2)  # どちらか 1 つ
        r = self.cli("stop", name, "--conclude")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"Manager に確定版（{conc}）を書かせ", r.stdout)
        self.assertIn("Stop の予約: 今のサイクルが終わったら、Manager に確定版を書かせてから止めます", self.cli("status", name).stdout)
        r = self.cli("conclude", name)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("すでに予約されています", r.stderr)

        info = self.wait_for(name, lambda i: i["status"] == "stopped" and not i["alive"], timeout=40, what="確定の後の正常停止")
        self.assertEqual(info["cycle"], cycle)
        self.assertIn("確定版を書いてから", info["stop_reason"])
        self.assertEqual((info["last_conclude"]["ok"], info["last_conclude"]["cycle"]), (True, cycle))
        entry = self.concludes(name)[-1]
        self.assertEqual(entry["via"], "stop")
        subjects = self.subjects(name)
        self.assertLess(subjects.index(f"[research-auto] {name}: 確定（サイクル {cycle} まで）"), len(subjects) - 1)
        self.assertTrue(subjects[-1].endswith("停止報告（正常停止）"))
        stop_event = [e for e in self.journal(name) if e.get("event") == "stop"][-1]
        self.assertNotIn("interrupted_task", stop_event)
        report = Path(info["last_report_path"]).read_text()
        self.assertIn(f"この研究の確定版（利用者に頼まれて Manager が書いたもの）: `{info['conclusions_path']}`", report)

        # 確定の後も再開できる。次の Manager は、この研究の確定版を必ず読む
        r = self.cli("resume", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.wait_for(name, lambda i: i["cycle"] >= cycle + 1, what="再開後のサイクル")
        self.assertEqual(self.stop(name).returncode, 0)
        after = self.manager_prompt(name, cycle + 1, "decide")
        self.assertIn(f"- `{conc}`（最後のコミット ", after)
        self.assertIn("必ず読んでください", after)
        self.assert_main_and_origin_untouched()

    def test_conclude_on_a_stopped_session_runs_in_the_background_and_stays_stopped(self):
        name = self.start(manager={"record_prompts": True, "conclude_delay_s": 4.0})
        conc, status_rel = f"research-log/{name}/CONCLUSIONS.md", f"research-log/{name}/STATUS.md"
        self.wait_for(name, lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop(name).returncode, 0)
        cycle = self.status(name)["cycle"]

        r = self.cli("conclude", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("止まっているセッション", r.stdout)
        self.assertIn("確定の処理をバックグラウンドで起動しました", r.stdout)
        info = self.wait_for(name, lambda i: i.get("concluding") and i["alive"], what="確定の処理")
        self.assertEqual(info["status"], "stopped")
        self.assertIn("確定: Manager が確定版を書いています", self.cli("status", name).stdout)
        r = self.cli("conclude", name)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("確定の処理がもう動いています", r.stderr)
        self.assertNotEqual(self.cli("resume", name).returncode, 0)
        self.assertIn("確定の処理（Manager が確定版を書いています）が動いています", self.cli("stop", name).stdout)

        info = self.wait_for(name, lambda i: i.get("last_conclude") and not i["alive"], what="確定の処理の終わり")
        self.assertEqual(info["status"], "stopped")
        self.assertIsNone(info["concluding"])
        self.assertTrue(info["last_conclude"]["ok"], info["last_conclude"])
        entry = self.concludes(name)[-1]
        self.assertEqual((entry["via"], entry["cycle"]), ("stopped", cycle))
        self.assertEqual(self.files_of(entry["commit"]), sorted([conc, status_rel]))
        subjects = self.subjects(name)
        self.assertEqual(subjects[-2:], [f"[research-auto] {name}: 確定（サイクル {cycle} まで）", f"[research-auto] {name}: 確定の記録（サイクル {cycle} まで）"])
        self.assertEqual(self.git(self.worktree(name), "status", "--porcelain").stdout, "")
        self.assertIn(f"サイクル {cycle} までを確定しました", self.cli("digest", name, "--peek").stdout)

        # 確定の後に再開すると、次の Manager は確定版を必ず読む
        r = self.cli("resume", name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.wait_for(name, lambda i: i["cycle"] >= cycle + 1, what="再開後のサイクル")
        self.assertEqual(self.stop(name).returncode, 0)
        self.assertIn("必ず読んでください", self.manager_prompt(name, cycle + 1, "decide"))
        self.assert_main_and_origin_untouched()

    def test_a_conclusion_that_writes_nothing_is_recorded_as_a_failure_without_committing(self):
        name = self.start(manager={"conclude_noop": True})
        self.wait_for(name, lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop(name).returncode, 0)
        self.assertEqual(self.cli("conclude", name).returncode, 0)
        info = self.wait_for(name, lambda i: i.get("last_conclude") and not i["alive"], what="確定の処理の終わり")
        self.assertFalse(info["last_conclude"]["ok"])
        self.assertIn("書き換えられていません", info["last_conclude"]["detail"])
        entry = self.concludes(name)[-1]
        self.assertFalse(entry["ok"])
        self.assertNotIn("commit", entry)
        subjects = self.subjects(name)
        self.assertFalse(any("確定（サイクル" in x for x in subjects))
        self.assertIn("確定の記録", subjects[-1])  # 失敗の記録だけをコミットする
        self.assertIn("前回の確定: ", self.cli("status", name).stdout)
        self.assertIn("に失敗しました", self.cli("status", name).stdout)
        self.assertIn("までの確定に失敗しました", self.cli("digest", name, "--peek").stdout)

    def test_refusals_and_a_plain_stop_cancels_the_reservation(self):
        # 研究中の予約は、すぐに止める Stop で取り消す
        name = self.start("c1", worker={"duration_s": 30})
        self.wait_worker_running(name)
        self.assertEqual(self.cli("conclude", name).returncode, 0)
        r = self.stop(name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("確定の予約（確定版の作成）は取り消します", r.stdout)
        info = self.status(name)
        self.assertFalse(info["conclude_requested"])
        self.assertIsNone(info["last_conclude"])
        stop_event = [e for e in self.journal(name) if e.get("event") == "stop"][-1]
        self.assertTrue(stop_event["conclude_dropped"])
        self.assertIn("確定の予約がありましたが、すぐに止めたので確定していません", Path(info["last_report_path"]).read_text())

        # Controller が落ちているときは、先に resume
        name = self.start("c2", worker={"duration_s": 30})
        info = self.wait_worker_running(name)
        os.kill(info["loop_pid"], signal.SIGKILL)
        self.wait_for(name, lambda i: i["crashed"], what="落ちたことの検出")
        r = self.cli("conclude", name)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"`research-auto resume {name}` で再開してから", r.stderr)
        self.assertFalse(self.status(name)["conclude_requested"])

        # 停止を確認できていないときは、先に finalize
        name = self.start("c3", worker={"duration_s": 4, "ignore_interrupt": True}, stop_grace_s=0.8)
        self.wait_worker_running(name)
        self.assertNotEqual(self.stop(name).returncode, 0)
        self.assertEqual(self.status(name)["status"], "stop_unconfirmed")
        r = self.cli("conclude", name)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("finalize", r.stderr)
        self.wait_mock_workers_finished(name)
