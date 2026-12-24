import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import relay


def run_git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


class RelayTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.relay_home = self.tmp / "relay_home"
        self.relay_home.mkdir()
        self._old_relay_home = os.environ.get("RELAY_HOME")
        os.environ["RELAY_HOME"] = str(self.relay_home)

    def tearDown(self) -> None:
        if self._old_relay_home is None:
            os.environ.pop("RELAY_HOME", None)
        else:
            os.environ["RELAY_HOME"] = self._old_relay_home
        self._tmp.cleanup()


class TestTask1ProjectsConfigRecords(RelayTestBase):
    def test_project_name_from_worktree_is_main_repo(self) -> None:
        repo = self.tmp / "my-app"
        repo.mkdir()
        run_git(repo, "init")
        run_git(repo, "config", "user.email", "test@example.com")
        run_git(repo, "config", "user.name", "Test")
        (repo / "a.txt").write_text("hi\n", encoding="utf-8")
        run_git(repo, "add", "a.txt")
        run_git(repo, "commit", "-m", "init")
        wt = self.tmp / "my-app-wt"
        run_git(repo, "worktree", "add", str(wt), "-b", "feat")

        name, root = relay.project(wt)
        self.assertEqual(name, "my-app")
        self.assertEqual(
            os.path.normcase(str(root.resolve())),
            os.path.normcase(str(repo.resolve())),
        )

    def test_home_repo_uses_folder_name(self) -> None:
        fake_home = self.tmp / "fakehome"
        fake_home.mkdir()
        run_git(fake_home, "init")
        sub = fake_home / "subproj"
        sub.mkdir()
        with mock.patch.object(Path, "home", return_value=fake_home):
            name, root = relay.project(sub)
        self.assertEqual(name, "subproj")
        self.assertEqual(
            os.path.normcase(str(root.resolve())),
            os.path.normcase(str(sub.resolve())),
        )

    def test_auto_on_refuses_home(self) -> None:
        fake_home = self.tmp / "fakehome"
        fake_home.mkdir()
        with mock.patch.object(Path, "home", return_value=fake_home):
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc_home = relay.main(["auto", "on", str(fake_home)])
                rc_parent = relay.main(["auto", "on", str(self.tmp)])
        self.assertNotEqual(rc_home, 0)
        self.assertNotEqual(rc_parent, 0)
        self.assertFalse(relay.enabled(fake_home))

    def test_damaged_config_means_off(self) -> None:
        proj = self.tmp / "proj"
        proj.mkdir()
        (self.relay_home / "config.json").write_text("{not valid json", encoding="utf-8")
        cfg = relay.load_config()
        self.assertEqual(cfg["claude_model"], relay.DEFAULT_CLAUDE_MODEL)
        self.assertEqual(cfg["threshold"], relay.DEFAULT_THRESHOLD)
        self.assertFalse(relay.enabled(proj))

    def test_take_back_keeps_record(self) -> None:
        proj = self.tmp / "proj"
        proj.mkdir()
        rec_path = relay.record_path(proj, "chat-123")
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(
            json.dumps(
                {
                    "from": "claude",
                    "to": "antigravity",
                    "folder": proj.resolve().as_posix(),
                    "at": "2026-12-22T00:00:00Z",
                    "owner": "antigravity",
                    "state": "open",
                    "stopped": False,
                }
            ),
            encoding="utf-8",
        )
        out = io.StringIO()
        with redirect_stdout(out):
            rc = relay.main(["take-back", "chat-123"])
        self.assertEqual(rc, 0)
        self.assertTrue(rec_path.exists())
        data = json.loads(rec_path.read_text(encoding="utf-8"))
        self.assertIsNone(data["owner"])
        self.assertEqual(data["from"], "claude")
        self.assertEqual(data["to"], "antigravity")


class TestTask2TranscriptBriefs(RelayTestBase):
    def test_claude_skips_tool_output_and_meta(self) -> None:
        tr = self.tmp / "claude.jsonl"
        lines = [
            {"type": "user", "isMeta": True, "message": {"role": "user", "content": "meta skill text"}},
            {"type": "user", "isSidechain": True, "message": {"role": "user", "content": "sidechain msg"}},
            {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": "compact summary"}},
            {
                "type": "user",
                "isMeta": False,
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "<system-reminder>\nnoise\n</system-reminder>\n"},
                        {"type": "text", "text": "Fix the login bug"},
                    ],
                },
            },
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-5-6",
                    "content": [
                        {"type": "thinking", "thinking": "secret thought"},
                        {"type": "tool_use", "id": "t1", "name": "Read", "input": {"path": "a.py"}},
                        {"type": "text", "text": "Checking a.py now."},
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "SECRET_TOOL_OUTPUT_123"}],
                },
            },
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "<synthetic>",
                    "content": [{"type": "text", "text": "You're out of usage credits."}],
                },
            },
            {"type": "user", "message": {"role": "user", "content": "Also add a unit test"}},
        ]
        tr.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

        users, replies = relay.claude_messages(tr)
        self.assertEqual(users, ["Fix the login bug", "Also add a unit test"])
        self.assertEqual(replies, ["Checking a.py now."])

    def test_agy_extracts_request(self) -> None:
        tr = self.tmp / "agy.jsonl"
        lines = [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nRefactor parser.py\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>",
            },
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "read_file"}],
            },
            {
                "source": "MODEL",
                "type": "GENERIC",
                "content": "TOOL_OUTPUT_SHOULD_NOT_APPEAR",
            },
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "I read parser.py and will split it.",
            },
            {
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "content": "background task finished",
            },
        ]
        tr.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

        users, replies = relay.agy_messages(tr)
        self.assertEqual(users, ["Refactor parser.py"])
        self.assertEqual(replies, ["I read parser.py and will split it."])

    def test_long_chat_keeps_newest(self) -> None:
        proj = self.tmp / "longproj"
        proj.mkdir()
        users = [f"user-msg-{i:02d} " + ("x" * 2500) for i in range(40)]
        replies = [f"reply-msg-{i:02d} " + ("y" * 2500) for i in range(10)]
        brief = relay.write_brief(proj, "antigravity", users, replies, self.tmp / "t.jsonl")
        text = brief.read_text(encoding="utf-8")

        # First 3 user messages kept (truncated), middle omitted, last 20 kept, newest uncut
        self.assertIn("user-msg-00", text)
        self.assertIn("user-msg-02", text)
        self.assertNotIn("user-msg-10", text)
        self.assertIn("user-msg-38", text)
        self.assertIn("## Unfinished request", text)
        self.assertIn("user-msg-39", text)
        # Only last 5 replies kept
        self.assertNotIn("reply-msg-04", text)
        self.assertIn("reply-msg-05", text)
        self.assertIn("reply-msg-09", text)
        # Earlier messages were cut at 2000 chars
        self.assertNotIn("x" * 2100, text.split("## Unfinished request")[0])

    def test_long_final_message_not_cut(self) -> None:
        proj = self.tmp / "finalproj"
        proj.mkdir()
        long_final = "FINAL_START " + ("Z" * 3500) + " FINAL_END"
        brief = relay.write_brief(proj, "claude", ["first msg", long_final], ["ok"], self.tmp / "t.jsonl")
        text = brief.read_text(encoding="utf-8")
        self.assertIn(long_final, text)

    def test_receiving_detected_with_spaces_and_preamble(self) -> None:
        spaced_dir = self.relay_home / "my spaced project"
        spaced_dir.mkdir(parents=True, exist_ok=True)
        brief = spaced_dir / "20261222-0219-build-thing.md"
        brief.write_text("# Brief\n", encoding="utf-8")

        preamble = (
            "You are an Orca worker.\n"
            "Task ID: task-99\n"
            "Dispatch ID: disp-42\n"
            "Instructions:\n"
            f"Read {brief.as_posix()} and follow it.\n"
            "When done call worker_done."
        )
        reply = relay.receiving_reply(preamble)
        self.assertIsNotNone(reply)
        self.assertEqual(
            os.path.normcase(str(reply.resolve())),
            os.path.normcase(str((spaced_dir / "20261222-0219-build-thing.reply.md").resolve())),
        )
        # Non-relay markdown file should not be detected
        self.assertIsNone(relay.receiving_reply("Read C:/some/other/README.md and follow it."))

    def test_brief_has_no_tool_output(self) -> None:
        proj = self.tmp / "notool"
        proj.mkdir()
        tr = self.tmp / "claude_tools.jsonl"
        lines = [
            {"type": "user", "message": {"role": "user", "content": "Run the tests"}},
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-5-6",
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest"}},
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "RAW_TOOL_STDOUT_SECRET"}],
                },
            },
            {"type": "user", "message": {"role": "user", "content": "Fix the failing test"}},
        ]
        tr.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
        users, replies = relay.claude_messages(tr)
        brief = relay.write_brief(proj, "antigravity", users, replies, tr)
        text = brief.read_text(encoding="utf-8")
        self.assertNotIn("RAW_TOOL_STDOUT_SECRET", text)
        self.assertIn("Fix the failing test", text)
        self.assertIn(tr.as_posix(), text)


class TestTask3StartWaitNotify(RelayTestBase):
    def test_launch_opens_orca_when_closed(self) -> None:
        proj = self.tmp / "app"
        proj.mkdir()
        brief = self.relay_home / "app" / "20261222-0200-test.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("# Brief\n", encoding="utf-8")

        calls: list[list[str]] = []

        real_run = subprocess.run

        def fake_run(cmd, **kwargs):
            if cmd[0] == "git":
                return real_run(cmd, **kwargs)
            calls.append(list(cmd))
            if "status" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"ok": True, "result": {"app": {"running": False}, "runtime": {"reachable": False}}}), stderr=""
                )
            if "open" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")
            if "launch" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with mock.patch.object(relay, "find_orca", return_value="fake-orca"), mock.patch.object(
            subprocess, "run", side_effect=fake_run
        ):
            ok = relay.launch("antigravity", proj, brief)

        self.assertTrue(ok)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][:2], ["fake-orca", "status"])
        self.assertEqual(calls[1][:2], ["fake-orca", "open"])
        self.assertEqual(calls[2][:3], ["fake-orca", "agent", "launch"])
        self.assertIn("--surface", calls[2])
        self.assertIn("chat", calls[2])
        self.assertIn("--focus", calls[2])
        self.assertIn("--json", calls[2])
        self.assertNotIn("--model", calls[2])

    def test_claude_launch_names_model(self) -> None:
        proj = self.tmp / "app"
        proj.mkdir()
        brief = self.relay_home / "app" / "20261222-0200-test.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("# Brief\n", encoding="utf-8")

        calls: list[list[str]] = []

        real_run = subprocess.run

        def fake_run(cmd, **kwargs):
            if cmd[0] == "git":
                return real_run(cmd, **kwargs)
            calls.append(list(cmd))
            if "status" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"ok": True, "result": {"app": {"running": True}, "runtime": {"reachable": True}}}), stderr=""
                )
            if "launch" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with mock.patch.object(relay, "find_orca", return_value="fake-orca"), mock.patch.object(
            subprocess, "run", side_effect=fake_run
        ):
            ok = relay.launch("claude", proj, brief)

        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        launch_cmd = calls[1]
        self.assertIn("--model", launch_cmd)
        idx = launch_cmd.index("--model")
        self.assertEqual(launch_cmd[idx + 1], relay.DEFAULT_CLAUDE_MODEL)

    def test_wait_accepts_bom_and_bold(self) -> None:
        cases = [
            ("\ufeffStatus: done\n", True),
            ("\ufeff- Status: partly done\n", True),
            ("\ufeff- **Status:** blocked\n", True),
            ("## Status\ndone\n", True),
            ("No status yet\n", False),
        ]
        for i, (content, expected) in enumerate(cases):
            rep = self.tmp / f"reply-{i}.reply.md"
            rep.write_text(content, encoding="utf-8")
            self.assertEqual(relay.has_status_line(rep), expected, f"case {i}: {content!r}")

        rep_ok = self.tmp / "codex.reply.md"
        rep_ok.write_text("\ufeff- **Status:** done\n- findings: none\n", encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = relay.main(["wait", str(rep_ok), "--minutes", "0.01"])
        self.assertEqual(rc, 0)
        self.assertIn("Status:", out.getvalue())


class TestTask4ClaudeHooks(RelayTestBase):
    def _enable_project(self, proj: Path) -> None:
        cfg = relay.load_config()
        _, root = relay.project(proj)
        cfg["projects"].append(root.resolve().as_posix())
        relay.save_config(cfg)

    def _run_hook(self, hook_name: str, payload: dict) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out):
            rc = relay.main(["hook", hook_name])
        return rc, out.getvalue().strip()

    def _make_claude_transcript(self, path: Path, first_user: str = "Build widget") -> Path:
        lines = [
            {"type": "user", "message": {"role": "user", "content": first_user}},
        ]
        path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
        return path

    def test_off_project_does_nothing(self) -> None:
        proj = self.tmp / "offproj"
        proj.mkdir()
        tr = self._make_claude_transcript(self.tmp / "t.jsonl")
        payload = {
            "session_id": "sess-off",
            "transcript_path": str(tr),
            "cwd": str(proj),
            "model": "claude-fable-5-2",
            "error": "rate_limit",
        }
        with mock.patch.object(relay, "agy_quota", return_value=0.9), mock.patch.object(
            relay, "launch", return_value=True
        ) as m_launch:
            rc, out = self._run_hook("claude-limit", payload)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {})
        m_launch.assert_not_called()
        self.assertFalse(relay.record_path(proj, "sess-off").exists())

    def test_switches_once(self) -> None:
        proj = self.tmp / "onproj"
        proj.mkdir()
        self._enable_project(proj)
        tr = self._make_claude_transcript(self.tmp / "t.jsonl", "Finish parser")
        payload = {
            "session_id": "sess-1",
            "transcript_path": str(tr),
            "cwd": str(proj),
            "model": "claude-fable-5-2",
            "error": "rate_limit",
        }
        with mock.patch.object(relay, "agy_quota", return_value=0.8), mock.patch.object(
            relay, "launch", return_value=True
        ) as m_launch:
            rc1, _ = self._run_hook("claude-limit", payload)
            rc2, _ = self._run_hook("claude-limit", payload)

        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        self.assertEqual(m_launch.call_count, 1)
        rec = json.loads(relay.record_path(proj, "sess-1").read_text(encoding="utf-8"))
        self.assertEqual(rec["from"], "claude")
        self.assertEqual(rec["to"], "antigravity")
        self.assertEqual(rec["owner"], "antigravity")
        self.assertEqual(rec["state"], "open")

    def test_receiving_chat_writes_blocked(self) -> None:
        proj = self.tmp / "recvproj"
        proj.mkdir()
        self._enable_project(proj)
        brief = self.relay_home / "recvproj" / "20261222-0200-task.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("# Task\n", encoding="utf-8")
        reply = brief.with_name("20261222-0200-task.reply.md")
        tr = self._make_claude_transcript(
            self.tmp / "t.jsonl", f"Read {brief.as_posix()} and follow it."
        )
        payload = {
            "session_id": "sess-recv",
            "transcript_path": str(tr),
            "cwd": str(proj),
            "model": "claude-sonnet-5-6",
            "error": "rate_limit",
            "last_assistant_message": "Rate limit reached.",
        }
        with mock.patch.object(relay, "agy_quota", return_value=0.9), mock.patch.object(
            relay, "launch", return_value=True
        ) as m_launch:
            rc, _ = self._run_hook("claude-limit", payload)

        self.assertEqual(rc, 0)
        m_launch.assert_not_called()
        self.assertTrue(reply.exists())
        text = reply.read_text(encoding="utf-8")
        self.assertIn("Status: blocked", text)
        self.assertIn("Rate limit reached.", text)

    def test_low_or_failed_quota_does_not_switch(self) -> None:
        proj = self.tmp / "lowq"
        proj.mkdir()
        self._enable_project(proj)
        tr = self._make_claude_transcript(self.tmp / "t.jsonl")
        payload = {
            "session_id": "sess-q",
            "transcript_path": str(tr),
            "cwd": str(proj),
            "model": "claude-fable-5-2",
            "error": "rate_limit",
        }
        for q in (0.04, 0.05, None):
            with mock.patch.object(relay, "agy_quota", return_value=q), mock.patch.object(
                relay, "launch", return_value=True
            ) as m_launch:
                rc, _ = self._run_hook("claude-limit", payload)
            self.assertEqual(rc, 0)
            m_launch.assert_not_called()
            self.assertFalse(relay.record_path(proj, "sess-q").exists())

    def test_launch_failure_removes_record(self) -> None:
        proj = self.tmp / "failproj"
        proj.mkdir()
        self._enable_project(proj)
        tr = self._make_claude_transcript(self.tmp / "t.jsonl")
        payload = {
            "session_id": "sess-fail",
            "transcript_path": str(tr),
            "cwd": str(proj),
            "model": "claude-fable-5-2",
            "error": "billing_error",
        }
        with mock.patch.object(relay, "agy_quota", return_value=0.9), mock.patch.object(
            relay, "launch", return_value=False
        ), mock.patch.object(relay, "notify") as m_notify:
            rc, _ = self._run_hook("claude-limit", payload)
        self.assertEqual(rc, 0)
        self.assertFalse(relay.record_path(proj, "sess-fail").exists())
        m_notify.assert_called_once()

    def test_handoff_model_failure_marks_claude_out(self) -> None:
        proj = self.tmp / "outproj"
        proj.mkdir()
        tr = self._make_claude_transcript(self.tmp / "t.jsonl")

        # Fable failure should NOT mark Claude out
        payload_fable = {
            "session_id": "sess-fable",
            "transcript_path": str(tr),
            "cwd": str(proj),
            "model": "claude-fable-5-2",
            "error": "rate_limit",
        }
        self._run_hook("claude-limit", payload_fable)
        self.assertFalse(relay.claude_is_out())

        # Configured handoff model failure SHOULD mark Claude out
        payload_sonnet = dict(payload_fable, model=relay.DEFAULT_CLAUDE_MODEL)
        self._run_hook("claude-limit", payload_sonnet)
        self.assertTrue(relay.claude_is_out())

    def test_old_chat_is_warned(self) -> None:
        proj = self.tmp / "warnproj"
        proj.mkdir()
        rec_path = relay.record_path(proj, "sess-old")
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(
            json.dumps(
                {
                    "from": "claude",
                    "to": "antigravity",
                    "folder": proj.resolve().as_posix(),
                    "at": "2026-12-22T01:00:00Z",
                    "owner": "antigravity",
                    "state": "open",
                    "stopped": False,
                }
            ),
            encoding="utf-8",
        )
        rc, out = self._run_hook(
            "claude-prompt",
            {"session_id": "sess-old", "cwd": str(proj), "prompt": "keep going"},
        )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        ctx = data["hookSpecificOutput"]["additionalContext"]
        self.assertIn("antigravity", ctx)
        self.assertIn("2026-12-22T01:00:00Z", ctx)
        self.assertIn("take-back sess-old", ctx)

        # After take-back, no warning
        with redirect_stdout(io.StringIO()):
            relay.main(["take-back", "sess-old"])
        rc2, out2 = self._run_hook(
            "claude-prompt",
            {"session_id": "sess-old", "cwd": str(proj), "prompt": "keep going"},
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(out2), {})


class TestTask5AgyHook(RelayTestBase):
    def _enable_project(self, proj: Path) -> None:
        cfg = relay.load_config()
        _, root = relay.project(proj)
        cfg["projects"].append(root.resolve().as_posix())
        relay.save_config(cfg)

    def _run_agy(self, payload: dict) -> tuple[int, dict]:
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out):
            rc = relay.main(["hook", "agy"])
        return rc, json.loads(out.getvalue().strip())

    def _make_agy_transcript(self, path: Path, first_user: str = "Fix bug") -> Path:
        lines = [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": f"<USER_REQUEST>\n{first_user}\n</USER_REQUEST>",
            }
        ]
        path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
        return path

    def test_agy_receiving_error_writes_blocked(self) -> None:
        proj = self.tmp / "agyrecv"
        proj.mkdir()
        brief = self.relay_home / "agyrecv" / "20261222-0200-task.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("# Task\n", encoding="utf-8")
        reply = brief.with_name("20261222-0200-task.reply.md")
        tr = self._make_agy_transcript(
            self.tmp / "agy.jsonl", f"Read {brief.as_posix()} and follow it."
        )

        # TERMINAL_CUSTOM_HOOK is ignored
        rc_ign, out_ign = self._run_agy(
            {
                "hookEventName": "Stop",
                "conversationId": "conv-1",
                "cwd": str(proj),
                "transcriptPath": str(tr),
                "terminationReason": "TERMINAL_CUSTOM_HOOK",
                "error": "hook stopped",
            }
        )
        self.assertEqual(rc_ign, 0)
        self.assertEqual(out_ign, {"decision": ""})
        self.assertFalse(reply.exists())

        # ERROR writes Status: blocked
        rc_err, out_err = self._run_agy(
            {
                "hookEventName": "Stop",
                "conversationId": "conv-1",
                "cwd": str(proj),
                "transcriptPath": str(tr),
                "terminationReason": "ERROR",
                "error": "Quota exceeded",
            }
        )
        self.assertEqual(rc_err, 0)
        self.assertEqual(out_err, {"decision": ""})
        self.assertTrue(reply.exists())
        text = reply.read_text(encoding="utf-8")
        self.assertIn("Status: blocked", text)
        self.assertIn("Quota exceeded", text)

    def test_agy_below_threshold_switches_and_stops(self) -> None:
        proj = self.tmp / "agyswitch"
        proj.mkdir()
        self._enable_project(proj)
        tr = self._make_agy_transcript(self.tmp / "agy.jsonl", "Implement feature X")
        payload = {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "conv-low",
            "workspacePaths": ["C:/Users/me/AppData/Roaming/orca/chat-scratch/abc", str(proj)],
            "cwd": "C:/Users/me/AppData/Roaming/orca/chat-scratch/abc",
            "transcriptPath": str(tr),
            "lastUserInput": "Implement feature X",
        }
        with mock.patch.object(relay, "agy_quota", return_value=0.02), mock.patch.object(
            relay, "launch", return_value=True
        ) as m_launch:
            rc, out = self._run_agy(payload)

        self.assertEqual(rc, 0)
        m_launch.assert_called_once()
        self.assertEqual(m_launch.call_args[0][0], "claude")
        self.assertEqual(out.get("terminationBehavior"), "terminate")
        self.assertTrue(out.get("injectSteps"))
        rec = json.loads(relay.record_path(proj, "conv-low").read_text(encoding="utf-8"))
        self.assertEqual(rec["from"], "antigravity")
        self.assertEqual(rec["to"], "claude")
        self.assertEqual(rec["owner"], "claude")
        self.assertEqual(rec["state"], "open")
        self.assertTrue(rec["stopped"])

    def test_agy_usage_cached(self) -> None:
        usage_json = json.dumps(
            {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9},
                                    {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.42},
                                ],
                            }
                        ]
                    },
                },
            }
        )
        fake_proc = subprocess.CompletedProcess(["agy", "usage", "--json"], 0, stdout=usage_json, stderr="")
        with mock.patch.object(relay, "find_agy", return_value="agy"), mock.patch.object(
            subprocess, "run", return_value=fake_proc
        ) as m_run:
            q1 = relay.agy_quota(use_cache=True)
            q2 = relay.agy_quota(use_cache=True)
            q3 = relay.agy_quota(use_cache=False)

        self.assertAlmostEqual(q1, 0.42)
        self.assertAlmostEqual(q2, 0.42)
        self.assertAlmostEqual(q3, 0.42)
        # Cached second call did not run subprocess; live third call did
        self.assertEqual(m_run.call_count, 2)

    def test_agy_claude_out_does_not_switch(self) -> None:
        proj = self.tmp / "agyclaudeout"
        proj.mkdir()
        self._enable_project(proj)
        relay.mark_claude_out(relay.DEFAULT_CLAUDE_MODEL)
        tr = self._make_agy_transcript(self.tmp / "agy.jsonl")
        payload = {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "conv-co",
            "cwd": str(proj),
            "transcriptPath": str(tr),
        }
        with mock.patch.object(relay, "agy_quota", return_value=0.01) as m_q, mock.patch.object(
            relay, "launch", return_value=True
        ) as m_launch:
            rc, out = self._run_agy(payload)

        self.assertEqual(rc, 0)
        self.assertEqual(out, {})
        m_q.assert_not_called()
        m_launch.assert_not_called()

    def test_agy_old_chat_warned_not_stopped(self) -> None:
        proj = self.tmp / "agyold"
        proj.mkdir()
        rec_path = relay.record_path(proj, "conv-old")
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(
            json.dumps(
                {
                    "from": "antigravity",
                    "to": "claude",
                    "folder": proj.resolve().as_posix(),
                    "at": "2026-12-22T01:00:00Z",
                    "owner": "claude",
                    "state": "open",
                    "stopped": True,
                }
            ),
            encoding="utf-8",
        )
        rc, out = self._run_agy(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-old",
                "cwd": str(proj),
            }
        )
        self.assertEqual(rc, 0)
        self.assertNotEqual(out.get("terminationBehavior"), "terminate")
        steps = out.get("injectSteps") or []
        self.assertEqual(len(steps), 1)
        sys_msg = steps[0]["systemMessage"]["systemMessage"]
        self.assertIn("claude", sys_msg)
        self.assertIn("take-back conv-old", sys_msg)

    def test_agy_partway_timeout_stops_next_call(self) -> None:
        proj = self.tmp / "agystale"
        proj.mkdir()
        rec_path = relay.record_path(proj, "conv-stale")
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(
            json.dumps(
                {
                    "from": "antigravity",
                    "to": "claude",
                    "folder": proj.resolve().as_posix(),
                    "at": "2020-01-01T00:00:00Z",
                    "owner": "claude",
                    "state": "opening",
                    "stopped": False,
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(relay, "launch", return_value=True) as m_launch:
            rc, out = self._run_agy(
                {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 1,
                    "conversationId": "conv-stale",
                    "cwd": str(proj),
                }
            )
        self.assertEqual(rc, 0)
        m_launch.assert_not_called()
        self.assertEqual(out.get("terminationBehavior"), "terminate")
        err_msg = out["injectSteps"][0]["errorMessage"]["userMessage"]
        self.assertIn("Orca", err_msg)
        self.assertIn("take-back conv-stale", err_msg)
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        self.assertTrue(rec["stopped"])

    def test_agy_opening_record_treated_as_owned_immediately(self) -> None:
        proj = self.tmp / "agyfresh"
        proj.mkdir()
        rec_path = relay.record_path(proj, "conv-fresh")
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(
            json.dumps(
                {
                    "from": "antigravity",
                    "to": "claude",
                    "folder": proj.resolve().as_posix(),
                    "at": relay._now_iso(),
                    "owner": "claude",
                    "state": "opening",
                    "stopped": False,
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(relay, "launch", return_value=True) as m_launch:
            rc0, out0 = self._run_agy(
                {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 0,
                    "conversationId": "conv-fresh",
                    "cwd": str(proj),
                }
            )
            rc1, out1 = self._run_agy(
                {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 1,
                    "conversationId": "conv-fresh",
                    "cwd": str(proj),
                }
            )
        self.assertEqual(rc0, 0)
        self.assertEqual(rc1, 0)
        # invocationNum 0 warns without stopping; invocationNum 1 stops immediately.
        self.assertNotEqual(out0.get("terminationBehavior"), "terminate")
        self.assertIn("Orca", out0["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(out1.get("terminationBehavior"), "terminate")
        self.assertIn("Orca", out1["injectSteps"][0]["errorMessage"]["userMessage"])
        m_launch.assert_not_called()

        # Claude prompt hook also warns immediately on a fresh opening record.
        out_c = io.StringIO()
        with mock.patch(
            "sys.stdin", io.StringIO(json.dumps({"session_id": "conv-fresh", "cwd": str(proj)}))
        ), redirect_stdout(out_c):
            rc_c = relay.main(["hook", "claude-prompt"])
        self.assertEqual(rc_c, 0)
        self.assertIn("Orca", json.loads(out_c.getvalue())["hookSpecificOutput"]["additionalContext"])

    def test_agy_quota_failures_return_none(self) -> None:
        with mock.patch.object(relay, "find_agy", return_value="agy"):
            with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("agy", 20)):
                self.assertIsNone(relay.agy_quota(use_cache=False))
            with mock.patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess(["agy"], 1, stdout="", stderr="err")
            ):
                self.assertIsNone(relay.agy_quota(use_cache=False))
            with mock.patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess(["agy"], 0, stdout="{bad", stderr="")
            ):
                self.assertIsNone(relay.agy_quota(use_cache=False))
            with mock.patch.object(
                subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["agy"], 0, stdout='{"status":"ERROR"}', stderr=""),
            ):
                self.assertIsNone(relay.agy_quota(use_cache=False))

    def test_damaged_record_does_not_block_hooks(self) -> None:
        proj = self.tmp / "dmg"
        proj.mkdir()
        rec_path = relay.record_path(proj, "bad-rec")
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text("{broken json", encoding="utf-8")

        out_c = io.StringIO()
        with mock.patch(
            "sys.stdin", io.StringIO(json.dumps({"session_id": "bad-rec", "cwd": str(proj)}))
        ), redirect_stdout(out_c):
            rc_c = relay.main(["hook", "claude-prompt"])
        self.assertEqual(rc_c, 0)
        self.assertEqual(json.loads(out_c.getvalue()), {})

        rc_a, out_a = self._run_agy(
            {"hookEventName": "PreInvocation", "invocationNum": 1, "conversationId": "bad-rec", "cwd": str(proj)}
        )
        self.assertEqual(rc_a, 0)
        self.assertEqual(out_a, {})

    def test_spaced_project_brief_and_receiving(self) -> None:
        proj = self.tmp / "my spaced repo"
        proj.mkdir()
        brief = relay.write_brief(proj, "claude", ["Do the thing"], ["Working"], self.tmp / "t.jsonl")
        self.assertTrue(brief.exists())
        reply = relay.receiving_reply(f"Read {brief.as_posix()} and follow it.")
        self.assertEqual(
            os.path.normcase(str(reply.resolve())),
            os.path.normcase(str(relay.reply_for_brief(brief).resolve())),
        )


class TestReviewFixes(RelayTestBase):
    def _enable_project(self, proj: Path) -> None:
        cfg = relay.load_config()
        _, root = relay.project(proj)
        cfg["projects"].append(root.resolve().as_posix())
        relay.save_config(cfg)

    def _run_hook_bytes(self, hook_name: str, payload: dict) -> tuple[int, dict]:
        raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # Simulate Windows cp1252 TextIOWrapper over UTF-8 stdin bytes.
        fake_stdin = io.TextIOWrapper(io.BytesIO(raw_bytes), encoding="cp1252", errors="surrogateescape")
        out = io.StringIO()
        with mock.patch("sys.stdin", fake_stdin), redirect_stdout(out):
            rc = relay.main(["hook", hook_name])
        return rc, json.loads(out.getvalue().strip())

    def test_utf8_stdin_curly_quotes_no_mojibake_or_duplication(self) -> None:
        proj = self.tmp / "curlyproj"
        proj.mkdir()
        self._enable_project(proj)
        curly_msg = "Say \u201chello\u201d and don\u2019t fail"
        tr = self.tmp / "agy.jsonl"
        tr.write_text(
            json.dumps(
                {
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": f"<USER_REQUEST>\n{curly_msg}\n</USER_REQUEST>",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        payload = {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "conv-curly",
            "cwd": str(proj),
            "transcriptPath": str(tr),
            "lastUserInput": curly_msg,
        }
        with mock.patch.object(relay, "agy_quota", return_value=0.01), mock.patch.object(
            relay, "launch", return_value=True
        ) as m_launch:
            rc, out = self._run_hook_bytes("agy", payload)

        self.assertEqual(rc, 0)
        self.assertEqual(out.get("terminationBehavior"), "terminate")
        m_launch.assert_called_once()
        brief_path = Path(m_launch.call_args[0][2])
        text = brief_path.read_text(encoding="utf-8")
        self.assertIn(curly_msg, text)
        # Should appear once under Unfinished request, NOT duplicated in Earlier user messages.
        self.assertEqual(text.count(curly_msg), 1)

    def test_claude_filters_noise_and_keeps_queued_human_and_commands(self) -> None:
        tr = self.tmp / "claude_noise.jsonl"
        lines = [
            {"type": "user", "message": {"role": "user", "content": "Initial real ask"}},
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": "<local-command-caveat>caveat text</local-command-caveat>",
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": "<local-command-stdout>git output</local-command-stdout>",
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": "[Request interrupted by user for tool use]",
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": "<command-message>relay</command-message>\n<command-name>/relay</command-name>\n<command-args>agy review auth.py</command-args>",
                },
            },
            {
                "type": "attachment",
                "attachment": {
                    "type": "queued_command",
                    "origin": {"kind": "system"},
                    "prompt": "system queued noise",
                },
            },
            {
                "type": "attachment",
                "attachment": {
                    "type": "queued_command",
                    "origin": {"kind": "human"},
                    "prompt": "Mid-turn human follow-up",
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": "<task-notification><task-id>bg-1</task-id><summary>done</summary></task-notification>",
                },
            },
        ]
        tr.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

        users, _ = relay.claude_messages(tr)
        self.assertEqual(
            users,
            [
                "Initial real ask",
                "/relay agy review auth.py",
                "Mid-turn human follow-up",
            ],
        )

    def test_skill_md_uses_home_not_tilde_for_relay_py(self) -> None:
        skill = (Path(__file__).resolve().parent / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("~/.agents/skills/relay/relay.py", skill)
        self.assertIn('"$HOME/.agents/skills/relay/relay.py"', skill)

    def test_handoff_line_is_not_read_as_a_brief(self) -> None:
        skill = (Path(__file__).resolve().parent / "SKILL.md").read_text(encoding="utf-8")
        line = next(ln.strip() for ln in skill.splitlines() if ln.strip().startswith("Read <absolute handoff path>"))
        path = (relay.relay_home() / "demo" / "handoffs" / "20261224-0900-x.md").as_posix()
        self.assertIsNone(relay.receiving_reply(line.replace("<absolute handoff path>", path)))

    def test_record_found_after_cd_to_other_folder(self) -> None:
        proj_a = self.tmp / "folder-a"
        proj_b = self.tmp / "folder-b"
        proj_a.mkdir()
        proj_b.mkdir()
        self._enable_project(proj_a)
        self._enable_project(proj_b)

        rec_path = relay.record_path(proj_a, "sess-cd")
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(
            json.dumps(
                {
                    "from": "claude",
                    "to": "antigravity",
                    "folder": proj_a.resolve().as_posix(),
                    "at": "2026-12-22T01:00:00Z",
                    "owner": "antigravity",
                    "state": "open",
                    "stopped": False,
                }
            ),
            encoding="utf-8",
        )

        # Prompt hook from folder-b still finds record under folder-a and warns
        rc_p, out_p = self._run_hook_bytes("claude-prompt", {"session_id": "sess-cd", "cwd": str(proj_b)})
        self.assertEqual(rc_p, 0)
        self.assertIn("antigravity", out_p["hookSpecificOutput"]["additionalContext"])

        # Limit hook from folder-b must NOT switch a second time
        tr = self.tmp / "t.jsonl"
        tr.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")
        with mock.patch.object(relay, "agy_quota", return_value=0.9), mock.patch.object(
            relay, "launch", return_value=True
        ) as m_launch:
            rc_l, _ = self._run_hook_bytes(
                "claude-limit",
                {
                    "session_id": "sess-cd",
                    "cwd": str(proj_b),
                    "transcript_path": str(tr),
                    "model": "claude-fable-5-2",
                    "error": "rate_limit",
                },
            )
        self.assertEqual(rc_l, 0)
        m_launch.assert_not_called()

    def test_subfolder_in_worktree_launches_at_worktree_toplevel(self) -> None:
        repo = self.tmp / "main-repo"
        repo.mkdir()
        run_git(repo, "init")
        run_git(repo, "config", "user.email", "test@example.com")
        run_git(repo, "config", "user.name", "Test")
        (repo / "a.txt").write_text("hi\n", encoding="utf-8")
        run_git(repo, "add", "a.txt")
        run_git(repo, "commit", "-m", "init")

        wt = self.tmp / "wt-branch"
        run_git(repo, "worktree", "add", str(wt), "-b", "feat")
        sub = wt / "nested" / "dir"
        sub.mkdir(parents=True)

        ws = relay.workspace_folder(sub)
        self.assertEqual(
            os.path.normcase(str(ws.resolve())),
            os.path.normcase(str(wt.resolve())),
        )

        brief = self.relay_home / "main-repo" / "20261222-0200-sub.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("# Brief\n", encoding="utf-8")
        captured: list[list[str]] = []

        real_run_text = relay._run_text

        def fake_run(cmd, timeout):
            if cmd[0] == "git":
                return real_run_text(cmd, timeout)
            captured.append(list(cmd))
            if "status" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"ok": True, "result": {"app": {"running": True}, "runtime": {"reachable": True}}}), stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")

        with mock.patch.object(relay, "find_orca", return_value="fake-orca"), mock.patch.object(
            relay, "_run_text", side_effect=fake_run
        ):
            ok = relay.launch("antigravity", sub, brief)

        self.assertTrue(ok)
        launch_cmd = captured[-1]
        wt_arg = launch_cmd[launch_cmd.index("--worktree") + 1]
        self.assertEqual(
            os.path.normcase(wt_arg),
            os.path.normcase(f"path:{wt.resolve().as_posix()}"),
        )

    def test_nongit_subfolder_uses_enabled_parent_and_claude_project_dir(self) -> None:
        parent = self.tmp / "nongit-root"
        sub = parent / "deep" / "sub"
        sub.mkdir(parents=True)
        cfg = relay.load_config()
        cfg["projects"].append(parent.resolve().as_posix())
        relay.save_config(cfg)

        self.assertTrue(relay.enabled(sub))
        self.assertEqual(
            os.path.normcase(str(relay.workspace_folder(sub).resolve())),
            os.path.normcase(str(parent.resolve())),
        )

        # Even if Claude cd'd outside parent, CLAUDE_PROJECT_DIR points to enabled parent
        other = self.tmp / "elsewhere"
        other.mkdir()
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(parent)}):
            picked = relay._claude_folder({"cwd": str(other)})
        self.assertEqual(
            os.path.normcase(str(Path(picked).resolve())),
            os.path.normcase(str(parent.resolve())),
        )

    def test_agy_subagent_never_switches_and_stops_when_root_owned(self) -> None:
        proj = self.tmp / "subagentproj"
        proj.mkdir()
        self._enable_project(proj)

        sub_payload = {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "child-conv",
            "rootConversationId": "root-conv",
            "cwd": str(proj),
            "lastUserInput": "",
        }
        with mock.patch.object(relay, "agy_quota", return_value=0.01), mock.patch.object(
            relay, "launch", return_value=True
        ) as m_launch:
            rc, out = self._run_hook_bytes("agy", sub_payload)
        self.assertEqual(rc, 0)
        self.assertEqual(out, {})
        m_launch.assert_not_called()
        self.assertIsNone(relay.find_record("child-conv"))

        # Now root is owned -> subagent MUST be stopped
        rec_path = relay.record_path(proj, "root-conv")
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(
            json.dumps(
                {
                    "from": "antigravity",
                    "to": "claude",
                    "folder": proj.resolve().as_posix(),
                    "at": relay._now_iso(),
                    "owner": "claude",
                    "state": "opening",
                    "stopped": False,
                }
            ),
            encoding="utf-8",
        )
        rc2, out2 = self._run_hook_bytes("agy", sub_payload)
        self.assertEqual(rc2, 0)
        self.assertEqual(out2.get("terminationBehavior"), "terminate")

    def test_launch_timeout_keeps_opening_record(self) -> None:
        proj = self.tmp / "timeoutproj"
        proj.mkdir()
        self._enable_project(proj)
        tr = self.tmp / "t.jsonl"
        tr.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")

        def fake_run(cmd, timeout):
            if "status" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"ok": True, "result": {"app": {"running": True}, "runtime": {"reachable": True}}}), stderr=""
                )
            if "launch" in cmd:
                raise subprocess.TimeoutExpired(cmd, timeout)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(relay, "find_orca", return_value="fake-orca"), mock.patch.object(
            relay, "_run_text", side_effect=fake_run
        ), mock.patch.object(relay, "notify") as m_notify:
            ok = relay.switch("claude", "sess-to", proj, tr)

        self.assertFalse(ok)
        m_notify.assert_called_once()
        rec_path = relay.find_record("sess-to")
        self.assertIsNotNone(rec_path)
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        self.assertEqual(rec["state"], "opening")

    def test_final_record_write_failure_keeps_opening_record(self) -> None:
        proj = self.tmp / "writefailproj"
        proj.mkdir()
        self._enable_project(proj)
        tr = self.tmp / "t.jsonl"
        tr.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")

        with mock.patch.object(relay, "launch", return_value=True), mock.patch.object(
            relay, "_atomic_write_json", side_effect=OSError("disk full")
        ):
            ok = relay.switch("claude", "sess-wf", proj, tr)

        self.assertTrue(ok)
        rec_path = relay.find_record("sess-wf")
        self.assertIsNotNone(rec_path)
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        self.assertEqual(rec["state"], "opening")

    def test_take_back_command_is_runnable_in_powershell(self) -> None:
        # A leading quoted path is a parse error in PowerShell, so the command must start bare.
        self.assertTrue(relay._take_back_command("abc").startswith('python "'))

    def test_hook_timeouts_under_90s(self) -> None:
        total = (
            relay.AGY_USAGE_TIMEOUT
            + (relay.GIT_OTHER_MAX_CALLS * relay.GIT_TIMEOUT)
            + relay.GIT_BASELINE_BUDGET
            + relay.ORCA_STATUS_TIMEOUT
            + relay.ORCA_OPEN_TIMEOUT
            + relay.ORCA_LAUNCH_TIMEOUT
            + relay.NOTIFY_TIMEOUT
        )
        self.assertLess(total, 90)

    def test_notify_uses_constant_script_and_env_var_safe_on_typographic_quotes(self) -> None:
        payload = "Don\u2019t \u2018run\u201a \u201b); Start-Process calc; (' <x> & \"y\""
        with mock.patch.object(relay.sys, "platform", "win32"), mock.patch.object(
            subprocess, "run", return_value=subprocess.CompletedProcess(["powershell.exe"], 0)
        ) as m_run:
            ok = relay.notify(payload)

        self.assertTrue(ok)
        m_run.assert_called_once()
        cmd = m_run.call_args[0][0]
        kwargs = m_run.call_args[1]
        script = cmd[cmd.index("-Command") + 1]
        self.assertEqual(script, relay._TOAST_PS_SCRIPT)
        self.assertNotIn("Start-Process", script)
        self.assertNotIn("\u2019", script)
        self.assertIn("$env:RELAY_NOTIFY_TEXT", script)
        self.assertIn("SecurityElement]::Escape", script)
        self.assertEqual(kwargs["env"]["RELAY_NOTIFY_TEXT"], payload)

        # On Windows, also run the real PowerShell XML build (without showing a toast) to prove
        # typographic quotes U+2018..U+201B and XML/code characters neither break parsing nor run code.
        if os.name == "nt":
            # Without this, PowerShell writes stdout in the OEM codepage and mangles the typographic quotes.
            check_script = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + relay._TOAST_PS_SCRIPT.replace(
                "$notifier.Show($toast)", "Write-Output $xml.GetXml()"
            )
            env = os.environ.copy()
            env["RELAY_NOTIFY_TEXT"] = "A\u2018B\u2019C\u201aD\u201bE'); Write-Output PWNED_EXEC; (' <tag>&\"q\""
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", check_script],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(out_lines), 1)
            self.assertTrue(out_lines[0].startswith("<toast>"))
            self.assertIn("A\u2018B\u2019C\u201aD\u201bE", out_lines[0])
            self.assertIn("&lt;tag&gt;&amp;", out_lines[0])

    def test_failed_agy_usage_cached_5_minutes(self) -> None:
        with mock.patch.object(relay, "find_agy", return_value="agy"), mock.patch.object(
            relay, "_run_text", side_effect=subprocess.TimeoutExpired("agy", 15)
        ) as m_run:
            self.assertIsNone(relay.agy_quota(use_cache=True))
            self.assertIsNone(relay.agy_quota(use_cache=True))
        self.assertEqual(m_run.call_count, 1)

    def test_definite_launch_failure_cached_5_minutes_in_agy(self) -> None:
        proj = self.tmp / "failcool"
        proj.mkdir()
        self._enable_project(proj)
        tr = self.tmp / "agy.jsonl"
        tr.write_text(
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nwork\n</USER_REQUEST>"}) + "\n",
            encoding="utf-8",
        )
        payload = {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "conv-cool",
            "cwd": str(proj),
            "transcriptPath": str(tr),
        }
        with mock.patch.object(relay, "agy_quota", return_value=0.01) as m_q, mock.patch.object(
            relay, "launch", return_value=False
        ) as m_launch, mock.patch.object(relay, "notify"):
            rc1, out1 = self._run_hook_bytes("agy", payload)
            rc2, out2 = self._run_hook_bytes("agy", payload)

        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        self.assertEqual(out1, {})
        self.assertEqual(out2, {})
        self.assertEqual(m_launch.call_count, 1)
        self.assertEqual(m_q.call_count, 1)

    def test_blocked_reply_skipped_when_brief_gone(self) -> None:
        brief = self.relay_home / "goneproj" / "20261222-0200-task.md"
        reply = brief.with_name("20261222-0200-task.reply.md")
        self.assertFalse(brief.exists())
        wrote = relay.write_blocked_reply(reply, "rate limit")
        self.assertFalse(wrote)
        self.assertFalse(reply.exists())

    def test_no_globals_checks_in_relay_py(self) -> None:
        src = (Path(__file__).resolve().parent / "relay.py").read_text(encoding="utf-8")
        self.assertNotIn("in globals()", src)


class TestReviewFixesRound2(RelayTestBase):
    def _enable_project(self, proj: Path) -> None:
        cfg = relay.load_config()
        _, root = relay.project(proj)
        cfg["projects"].append(root.resolve().as_posix())
        relay.save_config(cfg)

    def _run_hook(self, hook_name: str, payload: dict) -> tuple[int, dict]:
        raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        fake_stdin = io.TextIOWrapper(io.BytesIO(raw_bytes), encoding="utf-8")
        out = io.StringIO()
        with mock.patch("sys.stdin", fake_stdin), redirect_stdout(out):
            rc = relay.main(["hook", hook_name])
        return rc, json.loads(out.getvalue().strip())

    def test_agy_uncertain_launch_terminates_with_check_orca_notice(self) -> None:
        proj = self.tmp / "uncertainproj"
        proj.mkdir()
        self._enable_project(proj)
        tr = self.tmp / "agy.jsonl"
        tr.write_text(
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nDo work\n</USER_REQUEST>"}) + "\n",
            encoding="utf-8",
        )

        real_run_text = relay._run_text

        def fake_run(cmd, timeout):
            if cmd[0] == "git":
                return real_run_text(cmd, timeout)
            if "status" in cmd:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "result": {"app": {"running": True}, "runtime": {"reachable": True}}}),
                    stderr="",
                )
            if "launch" in cmd:
                raise subprocess.TimeoutExpired(cmd, timeout)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        payload = {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "conv-uncertain",
            "cwd": str(proj),
            "transcriptPath": str(tr),
            "lastUserInput": "Do work",
        }
        with mock.patch.object(relay, "find_orca", return_value="fake-orca"), mock.patch.object(
            relay, "agy_quota", return_value=0.01
        ), mock.patch.object(relay, "_run_text", side_effect=fake_run), mock.patch.object(relay, "notify"):
            rc, out = self._run_hook("agy", payload)

        self.assertEqual(rc, 0)
        self.assertEqual(out.get("terminationBehavior"), "terminate")
        msg = out["injectSteps"][0]["errorMessage"]["userMessage"]
        self.assertIn("Check Orca", msg)
        self.assertIn("take-back conv-uncertain", msg)
        rec_path = relay.find_record("conv-uncertain")
        self.assertIsNotNone(rec_path)
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        self.assertEqual(rec["owner"], "claude")
        self.assertEqual(rec["state"], "opening")
        self.assertTrue(rec["stopped"])

    def test_workspace_baseline_failed_or_timed_out_status_says_unavailable(self) -> None:
        repo = self.tmp / "statusfail"
        repo.mkdir()
        run_git(repo, "init")
        run_git(repo, "config", "user.email", "test@example.com")
        run_git(repo, "config", "user.name", "Test")
        (repo / "a.txt").write_text("hi\n", encoding="utf-8")
        run_git(repo, "add", "a.txt")
        run_git(repo, "commit", "-m", "init")

        real_run_text = relay._run_text

        def fail_status(cmd, timeout):
            if "status" in cmd:
                return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: lock")
            return real_run_text(cmd, timeout)

        with mock.patch.object(relay, "_run_text", side_effect=fail_status):
            text_fail = relay._workspace_baseline(repo)
        self.assertIn("unavailable", text_fail)
        self.assertNotIn(": clean", text_fail)

        def timeout_status(cmd, timeout):
            if "status" in cmd:
                raise subprocess.TimeoutExpired(cmd, timeout)
            return real_run_text(cmd, timeout)

        with mock.patch.object(relay, "_run_text", side_effect=timeout_status):
            text_to = relay._workspace_baseline(repo)
        self.assertIn("unavailable", text_to)
        self.assertNotIn(": clean", text_to)

    def test_receiving_detected_with_apostrophe_in_project_path(self) -> None:
        app_dir = self.relay_home / "Ayrton's app"
        app_dir.mkdir(parents=True, exist_ok=True)
        brief = app_dir / "20261222-0441-fix.md"
        brief.write_text("# Brief\n", encoding="utf-8")
        expected = app_dir / "20261222-0441-fix.reply.md"

        for prompt in (
            f"Read {brief.as_posix()} and follow it.",
            f'Read "{brief.as_posix()}" and follow it.',
            f"Read `{brief.as_posix()}` and follow it.",
        ):
            reply = relay.receiving_reply(prompt)
            self.assertIsNotNone(reply, prompt)
            self.assertEqual(
                os.path.normcase(str(reply.resolve())),
                os.path.normcase(str(expected.resolve())),
            )

        # Ensure a receiving agy chat with apostrophe in path does NOT switch again.
        proj = self.tmp / "Ayrton's app"
        proj.mkdir()
        self._enable_project(proj)
        tr = self.tmp / "agy_apos.jsonl"
        tr.write_text(
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "content": f"<USER_REQUEST>\nRead {brief.as_posix()} and follow it.\n</USER_REQUEST>",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(relay, "agy_quota", return_value=0.01), mock.patch.object(
            relay, "launch", return_value=True
        ) as m_launch:
            rc, out = self._run_hook(
                "agy",
                {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 0,
                    "conversationId": "conv-apos",
                    "cwd": str(proj),
                    "transcriptPath": str(tr),
                },
            )
        self.assertEqual(rc, 0)
        self.assertEqual(out, {})
        m_launch.assert_not_called()

    def test_side_sessions_event_skipped_in_claude_and_agy(self) -> None:
        tr_c = self.tmp / "claude_side.jsonl"
        lines_c = [
            {"type": "user", "message": {"role": "user", "content": "Real task"}},
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": "<side-sessions-event>{\"kind\":\"opened\"}</side-sessions-event>",
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": "<side-sessions-event type=\"update\">child done</side-sessions-event>",
                },
            },
        ]
        tr_c.write_text("\n".join(json.dumps(x) for x in lines_c) + "\n", encoding="utf-8")
        users_c, _ = relay.claude_messages(tr_c)
        self.assertEqual(users_c, ["Real task"])

        tr_a = self.tmp / "agy_side.jsonl"
        lines_a = [
            {"type": "USER_INPUT", "content": "<USER_REQUEST>\nReal agy task\n</USER_REQUEST>"},
            {
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\n<side-sessions-event>bg event</side-sessions-event>\n</USER_REQUEST>",
            },
        ]
        tr_a.write_text("\n".join(json.dumps(x) for x in lines_a) + "\n", encoding="utf-8")
        users_a, _ = relay.agy_messages(tr_a)
        self.assertEqual(users_a, ["Real agy task"])

        # switch() also skips side-sessions-event if passed as extra_user_text
        proj = self.tmp / "sideproj"
        proj.mkdir()
        with mock.patch.object(relay, "launch", return_value=True) as m_launch:
            ok = relay.switch(
                "antigravity",
                "conv-side",
                proj,
                tr_a,
                extra_user_text="<side-sessions-event>ignored</side-sessions-event>",
            )
        self.assertTrue(ok)
        brief_text = Path(m_launch.call_args[0][2]).read_text(encoding="utf-8")
        self.assertNotIn("side-sessions-event", brief_text)
        self.assertIn("Real agy task", brief_text)

    def test_brief_rules_warn_request_may_already_be_finished(self) -> None:
        proj = self.tmp / "donecheck"
        proj.mkdir()
        brief = relay.write_brief(proj, "claude", ["Fix tests"], ["All tests pass."], self.tmp / "t.jsonl")
        text = brief.read_text(encoding="utf-8")
        rules_section = text.split("## Rules", 1)[1].split("## Reply", 1)[0].lower()
        self.assertIn("last replies", rules_section)
        self.assertIn("workspace", rules_section)
        self.assertIn("already be finished", rules_section)

    def test_switch_except_after_launch_attempt_does_not_say_task_stayed(self) -> None:
        proj = self.tmp / "exceptproj"
        proj.mkdir()
        tr = self.tmp / "t.jsonl"
        tr.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")

        # Exception after launch_attempted -> record kept, notice must NOT say "Task stayed in"
        with mock.patch.object(relay, "launch", side_effect=RuntimeError("unexpected crash")), mock.patch.object(
            relay, "notify"
        ) as m_notify:
            ok = relay.switch("claude", "sess-exc-kept", proj, tr)

        self.assertFalse(ok)
        self.assertIsNotNone(relay.find_record("sess-exc-kept"))
        m_notify.assert_called_once()
        msg_kept = m_notify.call_args[0][0]
        self.assertNotIn("Task stayed in", msg_kept)
        self.assertIn("Check Orca", msg_kept)

        # Exception before launch_attempted -> record removed, notice says "Task stayed in"
        with mock.patch.object(relay, "write_brief", side_effect=RuntimeError("disk err")), mock.patch.object(
            relay, "notify"
        ) as m_notify2:
            ok2 = relay.switch("claude", "sess-exc-del", proj, tr)

        self.assertFalse(ok2)
        self.assertIsNone(relay.find_record("sess-exc-del"))
        m_notify2.assert_called_once()
        self.assertIn("Task stayed in claude", m_notify2.call_args[0][0])

    def test_hook_git_calls_and_baseline_budget_bounded(self) -> None:
        # Part A: worst-case non-baseline git calls during claude-limit stay within GIT_OTHER_MAX_CALLS
        repo = self.tmp / "budget-repo"
        repo.mkdir()
        run_git(repo, "init")
        run_git(repo, "config", "user.email", "test@example.com")
        run_git(repo, "config", "user.name", "Test")
        (repo / "a.txt").write_text("hi\n", encoding="utf-8")
        run_git(repo, "add", "a.txt")
        run_git(repo, "commit", "-m", "init")
        wt = self.tmp / "budget-wt"
        run_git(repo, "worktree", "add", str(wt), "-b", "feat")
        other_repo = self.tmp / "other-repo"
        other_repo.mkdir()
        run_git(other_repo, "init")
        self._enable_project(repo)

        tr = self.tmp / "t.jsonl"
        tr.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")

        other_git_calls = 0
        in_baseline = False
        real_run_text = relay._run_text
        real_baseline = relay._workspace_baseline

        def counting_baseline(folder):
            nonlocal in_baseline
            in_baseline = True
            try:
                return real_baseline(folder)
            finally:
                in_baseline = False

        def counting_run_text(cmd, timeout):
            nonlocal other_git_calls
            if cmd[0] == "git" and not in_baseline:
                other_git_calls += 1
                return real_run_text(cmd, timeout)
            if cmd[0] == "git":
                return real_run_text(cmd, timeout)
            if "status" in cmd:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "result": {"app": {"running": True}, "runtime": {"reachable": True}}}),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")

        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(wt)}), mock.patch.object(
            relay, "find_orca", return_value="fake-orca"
        ), mock.patch.object(relay, "agy_quota", return_value=0.9), mock.patch.object(
            relay, "_workspace_baseline", side_effect=counting_baseline
        ), mock.patch.object(relay, "_run_text", side_effect=counting_run_text):
            rc, _ = self._run_hook(
                "claude-limit",
                {
                    "session_id": "sess-git-budget",
                    "cwd": str(other_repo),
                    "transcript_path": str(tr),
                    "model": "claude-fable-5-2",
                    "error": "rate_limit",
                },
            )
        self.assertEqual(rc, 0)
        self.assertLessEqual(other_git_calls, relay.GIT_OTHER_MAX_CALLS)

        # Part B: _workspace_baseline caps ALL its git calls (including rev-parse/status) within GIT_BASELINE_BUDGET
        now = [100.0]
        seen_timeouts: list[float] = []

        def fake_monotonic() -> float:
            return now[0]

        def slow_git(cmd, timeout):
            seen_timeouts.append(timeout)
            now[0] += 2.5
            if "--git-common-dir" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=str((repo / ".git").resolve()) + "\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="main\n", stderr="")

        with mock.patch.object(relay.time, "monotonic", side_effect=fake_monotonic), mock.patch.object(
            relay, "_run_text", side_effect=slow_git
        ):
            base = relay._workspace_baseline(repo)

        # Budget is 6.0 s; after 3 calls (0 -> 2.5 -> 5.0 -> 7.5), status must be skipped, not run!
        self.assertEqual(len(seen_timeouts), 3)
        self.assertLessEqual(seen_timeouts[-1], 1.0 + 1e-6)
        self.assertIn("unavailable", base)
        self.assertNotIn(": clean", base)


if __name__ == "__main__":
    unittest.main()
