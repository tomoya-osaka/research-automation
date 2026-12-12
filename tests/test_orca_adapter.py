"""Orca との接続（偽の orca コマンドで確かめる）。"""

from __future__ import annotations

import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

from helpers import ScenarioTestCase, sh, toml_dump

from research_automation.agents import AgentContext, AgentError, TurnStatus
from research_automation.agents.orca import OrcaChatAgent
from research_automation.prompts import header

FAKE = Path(__file__).resolve().parent / "fake_orca.py"


class FakeOrcaMixin:
    def setup_fake(self, **state):
        self.state_path = self.tmp / "fake_orca_state.json"
        base = {"bots": {"Research Manager": "sess-m", "Research Worker": "sess-w"}, "turn_waits": 1}
        base.update(state)
        self.state_path.write_text(json.dumps(base))
        self.orca_bin = self.tmp / "orca"
        self.orca_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
        self.orca_bin.chmod(self.orca_bin.stat().st_mode | stat.S_IEXEC)
        self.env["FAKE_ORCA_STATE"] = str(self.state_path)
        patcher = mock.patch.dict(os.environ, {"FAKE_ORCA_STATE": str(self.state_path)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_state(self) -> dict:
        return json.loads(self.state_path.read_text())

    def update_fake(self, **values):
        s = self.fake_state()
        s.update(values)
        self.state_path.write_text(json.dumps(s))


class OrcaAdapterTest(FakeOrcaMixin, ScenarioTestCase):
    def setUp(self):
        super().setUp()
        self.setup_fake()
        ctx = AgentContext("s1", self.tmp / "sess", self.repo, self.repo, "research/s1")
        self.agent = OrcaChatAgent("worker", {"backend": "orca", "bot": "Research Worker", "orca_bin": str(self.orca_bin), "retry_backoff_s": 0}, ctx)

    def prompt(self, kind="task"):
        return header("s1", 1, "worker", kind) + "\n作業してください"

    def test_send_wait_read(self):
        turn = self.agent.start_turn(self.prompt())
        self.assertTrue(turn.startswith("orca_session_id:sess-w|"))
        self.assertEqual(self.agent.wait_turn(turn, 1).status, TurnStatus.RUNNING)
        self.assertEqual(self.agent.wait_turn(turn, 1).status, TurnStatus.DONE)
        self.assertEqual(self.agent.read_reply(turn), "fake の作業が終わりました（サイクル 1）")
        calls = self.fake_state()["calls"]
        self.assertEqual(calls[0], ["bot", "chats", "--bot", "Research Worker", "--json"])
        self.assertEqual(calls[1][:3], ["agent", "send", "orca_session_id:sess-w"])
        self.assertEqual(calls[2][:2], ["agent", "wait"])

    def test_reply_order_like_real_orca(self):
        """実際の Orca の順（指示、返答、停止指示、停止への返答、次の指示）で、返答の範囲を正しく切り出す。"""
        task = header("s1", 2, "worker", "task", "t-task")
        stop = header("s1", 2, "worker", "stop", "t-stop")
        nxt = header("s1", 3, "worker", "task", "t-next")
        s = self.fake_state()
        s.setdefault("sessions", {})["sess-w"] = {"state": "done", "messages": [
            {"kind": "message", "role": "user", "text": task + "\n作業"},
            {"kind": "message", "role": "assistant", "text": "sleep 600 を実行します"},
            {"kind": "tool", "name": "shell"},
            {"kind": "message", "role": "user", "text": stop + "\n止めて"},
            {"kind": "message", "role": "assistant", "text": "Ctrl+C で止めました"},
            {"kind": "message", "role": "user", "text": nxt + "\n次"},
            {"kind": "message", "role": "assistant", "text": "次の作業"},
        ]}
        self.state_path.write_text(json.dumps(s))
        self.assertEqual(self.agent.read_reply("orca_session_id:sess-w|r|t-task"), "sleep 600 を実行します\n\n【停止指示への返答】\nCtrl+C で止めました")
        self.assertEqual(self.agent.read_reply("orca_session_id:sess-w|r|t-next"), "次の作業")
        # 最後のメッセージには、停止指示への返答を含めない
        self.assertEqual(self.agent.read_final("orca_session_id:sess-w|r|t-task"), "sleep 600 を実行します")

    def test_blocked_means_needs_human(self):
        turn = self.agent.start_turn(self.prompt())
        self.update_fake(blocked=True)
        self.assertEqual(self.agent.wait_turn(turn, 1).status, TurnStatus.NEEDS_HUMAN)

    def test_interrupt_uses_now_and_stop_is_confirmed(self):
        self.update_fake(turn_waits=100)
        turn = self.agent.start_turn(self.prompt())
        self.assertEqual(self.agent.wait_turn(turn, 1).status, TurnStatus.RUNNING)
        self.agent.interrupt(turn, self.prompt("stop") + "\n止めてください")
        send = self.fake_state()["calls"][-1]
        self.assertEqual(send[:3], ["agent", "send", "orca_session_id:sess-w"])
        self.assertIn("--now", send)
        self.assertEqual(self.agent.wait_turn(turn, 1).status, TurnStatus.DONE)
        # 停止指示で止めたタスクの返答には、停止指示への返答も付く
        reply = self.agent.read_reply(turn)
        self.assertIn("【停止指示への返答】", reply)
        self.assertIn("STOPPED", reply)

    def test_ignored_stop_stays_running(self):
        self.update_fake(turn_waits=100, ignore_stop=True)
        turn = self.agent.start_turn(self.prompt())
        self.agent.interrupt(turn, self.prompt("stop"))
        self.assertEqual(self.agent.wait_turn(turn, 1).status, TurnStatus.RUNNING)

    def test_errors(self):
        ctx = self.agent.ctx
        unknown = OrcaChatAgent("worker", {"backend": "orca", "bot": "Nobody", "orca_bin": str(self.orca_bin), "retry_backoff_s": 0}, ctx)
        with self.assertRaises(AgentError):
            unknown.start_turn(self.prompt())
        self.update_fake(nonjson=True)
        before = len(self.fake_state()["calls"])
        with self.assertRaises(AgentError):
            self.agent.wait_turn("orca_session_id:sess-w|req|m", 1)
        self.assertEqual(len(self.fake_state()["calls"]) - before, 3)  # 読み取りは 3 回まで試す
        missing = OrcaChatAgent("worker", {"backend": "orca", "bot": "x", "orca_bin": str(self.tmp / "no-such-orca")}, ctx)
        with self.assertRaises(AgentError):
            missing.start_turn(self.prompt())


class OrcaSessionTest(FakeOrcaMixin, ScenarioTestCase):
    def test_full_session_through_fake_orca(self):
        self.setup_fake()
        config = self.write_config()
        text = config.read_text().split("\n[manager]")[0]
        tables = {
            "manager": {"backend": "orca", "bot": "Research Manager", "orca_bin": str(self.orca_bin)},
            "worker": {"backend": "orca", "bot": "Research Worker", "orca_bin": str(self.orca_bin)},
        }
        config.write_text(text + toml_dump({}, tables))
        objective = self.tmp / "objective.md"
        objective.write_text("# 目的\n偽の orca で通しで確かめる\n")
        r = self.cli("start", "--repo", self.repo, "--name", "o1", "--objective", objective, "--config", config)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.wait_for("o1", lambda i: i["cycle"] >= 2, what="2 サイクル")
        self.assertEqual(self.stop("o1").returncode, 0)
        cycles = [e for e in self.journal("o1") if e.get("type") == "cycle"]
        self.assertEqual(cycles[0]["task"]["title"], "fake タスク 1")
        self.assertEqual(cycles[0]["report"], "fake の作業が終わりました（サイクル 1）")
        self.assertEqual(cycles[1]["evaluation_of_previous"], "サイクル 1 を確認しました")
        self.assert_main_and_origin_untouched()


class LaunchedWorkerTest(FakeOrcaMixin, ScenarioTestCase):
    """Worker を Bot ではなく、研究用 Worktree で起動したエージェントにする（設定の launch）。"""

    def start_launched(self, name: str, manager: dict | None = None) -> subprocess.CompletedProcess:
        config = self.write_config()
        text = config.read_text().split("\n[manager]")[0]
        tables = {
            "manager": {"backend": "orca", "orca_bin": str(self.orca_bin), **(manager or {"bot": "Research Manager"})},
            "worker": {"backend": "orca", "launch": "codex", "model": "gpt-x", "effort": "high", "orca_bin": str(self.orca_bin)},
        }
        config.write_text(text + toml_dump({}, tables))
        objective = self.tmp / "objective.md"
        objective.write_text("# 目的\nWorktree で起動した Worker で確かめる\n")
        return self.cli("start", "--repo", self.repo, "--name", name, "--objective", objective, "--config", config)

    def test_worker_is_launched_in_the_research_worktree_and_reused_on_resume(self):
        self.setup_fake()
        r = self.start_launched("w1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.wait_for("w1", lambda i: i["cycle"] >= 2, what="2 サイクル")
        self.assertEqual(self.stop("w1").returncode, 0)

        wt = self.worktree("w1")
        launched = self.fake_state()["launched"]
        self.assertEqual(len(launched), 1)
        args = launched[0]["args"]
        for flag, value in (("--agent", "codex"), ("--worktree", f"id:repo-fake::{wt}"), ("--surface", "chat"), ("--model", "gpt-x"), ("--effort", "high")):
            self.assertEqual(args[args.index(flag) + 1], value)
        self.assertEqual(self.fake_state()["names"]["launched-1"], "research-auto w1 Worker")
        info = self.status("w1")
        self.assertEqual(info["agent_sessions"], {"worker": "orca_session_id:launched-1"})
        cycles = [e for e in self.journal("w1") if e.get("type") == "cycle"]
        self.assertEqual(cycles[0]["report"], "fake の作業が終わりました（サイクル 1）")
        sent = [c for c in self.fake_state()["calls"] if c[:3] == ["agent", "send", "orca_session_id:launched-1"]]
        self.assertGreaterEqual(len(sent), 2)

        # 再開: 前のチャットが残っていれば使い続ける
        r = self.cli("resume", "w1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("前回のチャットを使います", r.stdout)
        self.wait_for("w1", lambda i: i["cycle"] >= 3, what="再開後のサイクル")
        self.assertEqual(self.stop("w1").returncode, 0)
        self.assertEqual(len(self.fake_state()["launched"]), 1)

        # チャットがなくなっていたら起動し直す
        s = self.fake_state()
        del s["sessions"]["launched-1"]
        self.state_path.write_text(json.dumps(s))
        r = self.cli("resume", "w1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.wait_for("w1", lambda i: i["cycle"] >= 4, what="起動し直した後のサイクル")
        self.assertEqual(self.stop("w1").returncode, 0)
        self.assertEqual(self.status("w1")["agent_sessions"], {"worker": "orca_session_id:launched-2"})
        self.assert_main_and_origin_untouched()

    def test_manager_and_worker_are_both_launched_in_the_worktree(self):
        self.setup_fake()
        r = self.start_launched("w3", manager={"launch": "claude", "model": "claude-opus-5-5", "effort": "high"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.wait_for("w3", lambda i: i["cycle"] >= 2, what="2 サイクル")
        self.assertEqual(self.stop("w3").returncode, 0)
        launched = self.fake_state()["launched"]
        self.assertEqual([a["args"][a["args"].index("--agent") + 1] for a in launched], ["claude", "codex"])
        manager_args = launched[0]["args"]
        self.assertEqual(manager_args[manager_args.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(self.fake_state()["names"], {"launched-1": "research-auto w3 Manager", "launched-2": "research-auto w3 Worker"})
        self.assertEqual(
            self.status("w3")["agent_sessions"], {"manager": "orca_session_id:launched-1", "worker": "orca_session_id:launched-2"}
        )
        cycles = [e for e in self.journal("w3") if e.get("type") == "cycle"]
        self.assertEqual(cycles[1]["task"]["title"], "fake タスク 2")
        self.assertEqual(cycles[1]["evaluation_of_previous"], "サイクル 1 を確認しました")
        self.assert_main_and_origin_untouched()

    def test_start_fails_cleanly_when_the_agent_cannot_open_as_a_chat(self):
        self.setup_fake(launch_kind="terminal")
        r = self.start_launched("w2")
        self.assertEqual(r.returncode, 1)
        self.assertIn("チャットとして起動できませんでした", r.stderr)
        self.assertFalse(self.worktree("w2").exists())
        self.assertEqual(self.git(self.repo, "branch", "--list", "research/w2").stdout, "")
        self.assertEqual(self.cli("status").stdout.strip(), "セッションはありません")
        self.assert_main_and_origin_untouched()


AUTO_CONTINUE = "Continue where you left off. Retry with the same models you were using, including for subagents."


class OrcaUsageLimitAdapterTest(FakeOrcaMixin, ScenarioTestCase):
    """利用上限で止まったターン（Orca は outcome failure を返し、上限が戻ると自動で続ける）。"""

    def setUp(self):
        super().setUp()
        self.codex_home = self.tmp / "codex"
        self.setup_fake(codex_home=str(self.codex_home), limit_reset_s=0.5)
        # Worker のチャットを Codex のチャットとして作り、Codex の記録を始める
        s = self.fake_state()
        s["sessions"] = {"sess-w": {"messages": [], "state": "done", "codex": True}}
        self.state_path.write_text(json.dumps(s))
        d = self.codex_home / "sessions" / "2026" / "12" / "06"
        d.mkdir(parents=True)
        (d / "rollout-sess-w.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(self.repo)}}) + "\n")
        ctx = AgentContext("s1", self.tmp / "sess", self.repo, self.repo, "research/s1")
        base = {"backend": "orca", "bot": "Research Worker", "orca_bin": str(self.orca_bin), "retry_backoff_s": 0}
        self.agent = OrcaChatAgent("worker", {**base, "usage_log": "codex", "codex_home": str(self.codex_home)}, ctx)
        self.plain = OrcaChatAgent("worker", base, ctx)  # Codex の記録を見ない（Claude など）

    def prompt(self, kind="task"):
        return header("s1", 1, "worker", kind) + "\n作業してください"

    def run_until(self, agent, turn, want, tries=20):
        ts = None
        for _ in range(tries):
            ts = agent.wait_turn(turn, 1)
            if ts.status == want:
                return ts
            time.sleep(0.1)
        self.fail(f"{want} になりませんでした（最後は {ts}）")

    def test_limit_then_orca_auto_continue_is_done_with_the_whole_report(self):
        self.update_fake(limit_turns=1, auto_continue=True)
        turn = self.agent.start_turn(self.prompt())
        self.assertEqual(self.agent.wait_turn(turn, 1).status, TurnStatus.RUNNING)
        ts = self.agent.wait_turn(turn, 1)
        self.assertEqual(ts.status, TurnStatus.LIMITED)
        self.assertIsNotNone(ts.resets_at)
        time.sleep(0.6)
        self.run_until(self.agent, turn, TurnStatus.DONE)
        reply = self.agent.read_reply(turn)
        self.assertEqual(reply, "途中経過: 半分まで進みました（サイクル 1）\n\n続きの作業が終わりました（サイクル 1）")
        messages = self.fake_state()["sessions"]["sess-w"]["messages"]
        self.assertIn(AUTO_CONTINUE, [m["text"] for m in messages])

    def test_continue_turn_keeps_the_start_of_the_reply(self):
        self.update_fake(limit_turns=1)
        turn = self.agent.start_turn(self.prompt())
        self.run_until(self.agent, turn, TurnStatus.LIMITED)
        new = self.agent.continue_turn(turn, self.prompt("continue") + "\n続けてください")
        self.assertEqual(new.split("|")[0], turn.split("|")[0])
        self.assertEqual(new.split("|")[2], turn.split("|")[2])
        self.assertNotEqual(new.split("|")[1], turn.split("|")[1])
        self.run_until(self.agent, new, TurnStatus.DONE)
        self.assertEqual(self.agent.read_reply(new), "途中経過: 半分まで進みました（サイクル 1）\n\n続きの作業が終わりました（サイクル 1）")

    def test_without_the_codex_record_a_limited_turn_is_a_failure(self):
        self.update_fake(limit_turns=1)
        turn = self.plain.start_turn(self.prompt())
        ts = self.run_until(self.plain, turn, TurnStatus.FAILED)
        self.assertIn("outcome=failure", ts.detail)

    def test_reply_includes_messages_after_a_foreign_user_message(self):
        task = header("s1", 2, "worker", "task", "t-task")
        s = self.fake_state()
        s["sessions"]["sess-w"]["messages"] = [
            {"kind": "message", "role": "user", "text": task + "\n作業"},
            {"kind": "message", "role": "assistant", "text": "途中"},
            {"kind": "message", "role": "user", "text": AUTO_CONTINUE},
            {"kind": "message", "role": "assistant", "text": "続き"},
            {"kind": "message", "role": "assistant", "text": "報告"},
        ]
        self.state_path.write_text(json.dumps(s))
        self.assertEqual(self.agent.read_reply("orca_session_id:sess-w|r|t-task"), "途中\n\n続き\n\n報告")
        self.assertEqual(self.agent.read_final("orca_session_id:sess-w|r|t-task"), "報告")
        # 自分の指示が取得した範囲より前にあるときは、範囲のすべてを使う（自動再開のメッセージで切らない）
        self.assertEqual(self.agent.read_reply("orca_session_id:sess-w|r|t-gone"), "途中\n\n続き\n\n報告")


class UsageLimitScenarioTest(FakeOrcaMixin, ScenarioTestCase):
    """Worktree で起動した Codex の Worker が利用上限に当たったときの、研究ループの動き。"""

    def start_codex(self, name: str, fake: dict, **over) -> subprocess.CompletedProcess:
        self.codex_home = self.tmp / "codex"
        self.setup_fake(codex_home=str(self.codex_home), **fake)
        config = self.write_config(**over)
        text = config.read_text().split("\n[manager]")[0]
        tables = {
            "manager": {"backend": "orca", "bot": "Research Manager", "orca_bin": str(self.orca_bin)},
            "worker": {"backend": "orca", "launch": "codex", "orca_bin": str(self.orca_bin), "codex_home": str(self.codex_home)},
        }
        config.write_text(text + toml_dump({}, tables))
        objective = self.tmp / "objective.md"
        objective.write_text("# 目的\n利用上限の扱いを確かめる\n")
        r = self.cli("start", "--repo", self.repo, "--name", name, "--objective", objective, "--config", config)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def log_text(self, name: str) -> str:
        return (self.home / "sessions" / name / "controller.log").read_text()

    def sent_kinds(self) -> list[str]:
        kinds = []
        for c in self.fake_state()["calls"]:
            if c[:2] == ["agent", "send"]:
                m = re.search(r"kind=(\w+)", c[3])
                kinds.append(m.group(1) if m else "")
        return kinds

    def wait_limited(self, name: str) -> dict:
        return self.wait_for(name, lambda i: bool((i.get("current_task") or {}).get("usage_limit")), what="利用上限での待機")

    def first_cycle(self, name: str) -> dict:
        return [e for e in self.journal(name) if e.get("type") == "cycle"][0]

    def test_waits_for_orca_auto_continue_and_records_done(self):
        self.start_codex("u1", {"limit_turns": 1, "limit_reset_s": 1.0, "auto_continue": True}, usage_limit_grace_s=30)
        info = self.wait_limited("u1")
        self.assertEqual(info["current_task"]["role"], "worker")
        text = self.cli("status", "u1").stdout
        self.assertIn("利用上限", text)
        self.wait_for("u1", lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop("u1").returncode, 0)
        c = self.first_cycle("u1")
        self.assertEqual(c["result"], "done")
        self.assertIn("途中経過: 半分まで進みました（サイクル 1）", c["report"])
        self.assertIn("続きの作業が終わりました（サイクル 1）", c["report"])
        self.assertNotIn("continue", self.sent_kinds())  # Orca が続けたので、research-auto は続きを指示していない
        log = self.log_text("u1")
        self.assertIn("利用上限に達しました", log)
        self.assertIn("利用上限から戻り", log)
        self.assert_main_and_origin_untouched()

    def test_sends_continue_when_orca_does_not(self):
        self.start_codex("u2", {"limit_turns": 1, "limit_reset_s": 0.5, "auto_continue": False}, usage_limit_grace_s=0.3)
        self.wait_for("u2", lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop("u2").returncode, 0)
        c = self.first_cycle("u2")
        self.assertEqual(c["result"], "done")
        self.assertIn("続きの作業が終わりました（サイクル 1）", c["report"])
        self.assertEqual(self.sent_kinds().count("continue"), 1)
        self.assertIn("続きを指示しました", self.log_text("u2"))

    def test_gives_up_after_the_max_wait(self):
        self.start_codex("u3", {"limit_turns": 1, "limit_reset_s": 100}, usage_limit_max_wait_s=1.0)
        info = self.wait_for("u3", lambda i: i["status"] in ("failed", "stopped", "stop_unconfirmed"), what="異常停止")
        self.assertEqual(info["status"], "failed")
        self.assertIn("利用上限", info["stop_reason"])

    def test_stop_while_limited_is_a_normal_stop(self):
        self.start_codex("u4", {"limit_turns": 1, "limit_reset_s": 100})
        self.wait_limited("u4")
        r = self.stop("u4")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.status("u4")["status"], "stopped")
        self.assertIn("stop", self.sent_kinds())

    def test_crash_while_limited_then_resume_adopts_the_task(self):
        self.start_codex("u5", {"limit_turns": 1, "limit_reset_s": 1.5, "auto_continue": True, "turn_waits": 4}, usage_limit_grace_s=30)
        info = self.wait_limited("u5")
        os.kill(info["loop_pid"], signal.SIGKILL)
        self.wait_for("u5", lambda i: i["crashed"], what="落ちたことの検出")
        time.sleep(1.6)
        r = self.cli("resume", "u5")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("引き継いで待ちます", r.stdout)
        self.wait_for("u5", lambda i: i["cycle"] >= 2, what="再開後のサイクル")
        self.assertEqual(self.stop("u5").returncode, 0)
        c = self.first_cycle("u5")
        self.assertTrue(c.get("adopted"))
        self.assertEqual(c["result"], "done")
        self.assertIn("続きの作業が終わりました（サイクル 1）", c["report"])

    def test_crash_while_limited_and_continued_meanwhile_is_ingested_as_done(self):
        """実際に起きたことと同じ: Controller が落ちている間に、上限、Orca の自動再開、完了まで進んだ。"""
        self.start_codex("u6", {"limit_turns": 1, "limit_reset_s": 0.5, "auto_continue": True}, usage_limit_grace_s=30)
        info = self.wait_limited("u6")
        os.kill(info["loop_pid"], signal.SIGKILL)
        self.wait_for("u6", lambda i: i["crashed"], what="落ちたことの検出")
        time.sleep(0.6)
        worker = info["agent_sessions"]["worker"]
        for _ in range(5):  # Orca の自動再開を進める
            sh(self.orca_bin, "agent", "show", worker, "--json", env=self.env, check=False)
        self.assertEqual(self.fake_state()["sessions"][worker.split(":", 1)[1]]["state"], "done")
        r = self.cli("resume", "u6")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("取り込みました", r.stdout)
        self.wait_for("u6", lambda i: i["cycle"] >= 2, what="再開後のサイクル")
        self.assertEqual(self.stop("u6").returncode, 0)
        c = self.first_cycle("u6")
        self.assertTrue(c.get("recovered"))
        self.assertEqual(c["result"], "done")
        self.assertIn("途中経過: 半分まで進みました（サイクル 1）", c["report"])
        self.assertIn("続きの作業が終わりました（サイクル 1）", c["report"])


class ClaudeManagerLimitTest(FakeOrcaMixin, ScenarioTestCase):
    """Worktree で起動した Claude の Manager が利用上限に当たったとき（Claude Code の記録で調べる）。"""

    def start_claude(self, name: str, fake: dict, **over) -> None:
        self.claude_home = self.tmp / "claude"
        self.setup_fake(claude_home=str(self.claude_home), limit_role="manager", limit_turns=1, **fake)
        config = self.write_config(**over)
        text = config.read_text().split("\n[manager]")[0]
        tables = {
            "manager": {"backend": "orca", "launch": "claude", "orca_bin": str(self.orca_bin), "claude_home": str(self.claude_home)},
            "worker": {"backend": "mock", "duration_s": 0.2},
        }
        config.write_text(text + toml_dump({}, tables))
        objective = self.tmp / "objective.md"
        objective.write_text("# 目的\nManager の利用上限の扱いを確かめる\n")
        r = self.cli("start", "--repo", self.repo, "--name", name, "--objective", objective, "--config", config)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def log_text(self, name: str) -> str:
        return (self.home / "sessions" / name / "controller.log").read_text()

    def sent_kinds(self) -> list[str]:
        return [m.group(1) for c in self.fake_state()["calls"] if c[:2] == ["agent", "send"] for m in [re.search(r"kind=(\w+)", c[3])] if m]

    def first_cycle(self, name: str) -> dict:
        return [e for e in self.journal(name) if e.get("type") == "cycle"][0]

    def test_manager_limit_waits_for_orca_auto_continue(self):
        self.start_claude("c1", {"limit_reset_s": 1.0, "auto_continue": True}, usage_limit_grace_s=30)
        info = self.wait_for("c1", lambda i: bool((i.get("current_task") or {}).get("usage_limit")), what="利用上限での待機")
        self.assertEqual(info["current_task"]["role"], "manager")
        self.assertIsNotNone(info["current_task"]["usage_limit"]["resets_at"])
        self.wait_for("c1", lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop("c1").returncode, 0)
        c = self.first_cycle("c1")
        self.assertEqual(c["result"], "done")
        self.assertEqual(c["task"]["title"], "fake タスク 1")
        self.assertNotIn("continue", self.sent_kinds())
        self.assertIn("Manager が AI の利用上限に達しました", self.log_text("c1"))
        self.assertEqual(self.status("c1")["consecutive_failures"], 0)

    def test_limit_inside_a_running_turn_is_not_counted_against_the_time_limit(self):
        """Claude Code がターンを終えずに上限が戻るのを待つ場合。Manager の上限時間より長く待っても失敗にしない。"""
        self.start_claude("c2", {"limit_reset_s": 3.0, "limit_keeps_working": True}, manager_timeout_s=1.5, usage_limit_grace_s=30)
        info = self.wait_for("c2", lambda i: bool((i.get("current_task") or {}).get("usage_limit")), what="利用上限での待機")
        self.assertEqual(info["current_task"]["role"], "manager")
        self.wait_for("c2", lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop("c2").returncode, 0)
        self.assertEqual(self.first_cycle("c2")["result"], "done")
        self.assertNotIn("上限時間", self.log_text("c2"))

    def test_unknown_reset_time_retries_with_a_continue(self):
        self.start_claude("c3", {"limit_reset_s": 0.5, "limit_no_reset": True}, usage_limit_retry_s=1.5)
        info = self.wait_for("c3", lambda i: bool((i.get("current_task") or {}).get("usage_limit")), what="利用上限での待機")
        self.assertIsNone(info["current_task"]["usage_limit"]["resets_at"])
        self.assertIn("戻る見込み: 不明", self.cli("status", "c3").stdout)
        self.wait_for("c3", lambda i: i["cycle"] >= 1, what="サイクル 1")
        self.assertEqual(self.stop("c3").returncode, 0)
        self.assertIn("continue", self.sent_kinds())
        self.assertEqual(self.first_cycle("c3")["result"], "done")
