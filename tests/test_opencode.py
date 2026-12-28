"""OpenCode protocol checks with offline CLI fixtures."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from optchat import opencode
from optchat.adapters import Events, agent_command, hook, hook_config, run_turn
from optchat.cli import execute, parser
from optchat.compactor import SYSTEM, OpenCodeConversation, summarizer_factory
from test_adapters import LocalClient
from optchat.memory import Memory


def text_event(text="summary", identity="reply"):
    return {"type": "text", "part": {"id": identity, "text": text, "time": {"start": 1, "end": 2}}}


class OpenCodeTests(unittest.TestCase):
    def test_cli_defaults_and_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            args = parser().parse_args(["--home", directory, "init", "--summarizer", "opencode"])
            with patch("builtins.print"):
                execute(args)
            config = json.loads((Path(directory) / "config.json").read_text())
            self.assertEqual(config["summary_model"], opencode.DEFAULT_MODEL)
        args = parser().parse_args(["run", "--agent", "opencode", "--model", "provider/other", "hi"])
        self.assertEqual(args.model, "provider/other")
        conversation = summarizer_factory({"summarizer": "opencode"})()
        self.assertIsInstance(conversation, OpenCodeConversation)
        self.assertEqual(conversation.model, opencode.DEFAULT_MODEL)
        custom = summarizer_factory({"summarizer": "opencode", "summary_model": "p/m",
                                     "opencode_binary": "/bin/custom", "summary_timeout": 12})()
        self.assertEqual((custom.model, custom.binary, custom.timeout), ("p/m", "/bin/custom", 12))
        command = agent_command("opencode", Path("/tmp/memory"), "system")
        self.assertEqual(command, opencode.command())
        self.assertNotIn("--continue", command)
        with self.assertRaises(ValueError):
            agent_command("opencode", Path("/tmp/memory"), "system", sandbox="read-only")

    def test_inline_config_preserves_provider_overrides_and_denies_summary_tools(self):
        previous = {"provider": {"custom": {"name": "custom"}}, "mcp": {"other": {"enabled": True}}}
        with patch.dict(os.environ, {"OPENCODE_CONFIG_CONTENT": json.dumps(previous)}):
            env = opencode.environment("Olá\n👋", ["python", "mcp"])
            config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(config["provider"], previous["provider"])
            self.assertEqual(config["agent"]["optchat"]["prompt"], "Olá\n👋")
            self.assertEqual(config["mcp"]["optchat"]["command"], ["python", "mcp"])
            self.assertEqual(config["share"], "disabled")
            summary = json.loads(opencode.environment(SYSTEM, internal=True)["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(summary["agent"]["optchat"]["permission"], {"*": "deny"})
            self.assertFalse(summary["mcp"]["other"]["enabled"])
            self.assertEqual(json.loads(os.environ["OPENCODE_CONFIG_CONTENT"]), previous)

    def test_wrapper_captures_completed_events_once_and_excludes_reasoning(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            memory = Memory(home)
            client = LocalClient(memory)
            client.home = home
            binary = home / "fake-opencode"
            capture = home / "capture.json"
            tool = {"type": "tool_use", "part": {"id": "part", "callID": "call", "tool": "bash",
                    "state": {"status": "completed", "input": {"command": "pwd"}, "output": "here"}}}
            events = [{"type": "reasoning", "part": {"text": "SECRET"}},
                      {"type": "text", "part": {"id": "reply", "text": "partial", "time": {"start": 1}}},
                      tool, tool, text_event("OpenCode finished"), text_event("OpenCode finished")]
            binary.write_text("#!/usr/bin/env python3\nimport json, os, sys\nfrom pathlib import Path\n"
                f"Path({str(capture)!r}).write_text(json.dumps({{'argv': sys.argv, 'prompt': sys.stdin.read(), 'config': json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])}}))\n"
                f"for event in {events!r}: print(json.dumps(event), flush=True)\n")
            binary.chmod(0o700)
            try:
                shown = []
                memory.append("note", "prior decision")
                run_turn(client, "opencode", "new request", binary=str(binary), cwd=directory, show=shown.append)
                self.assertEqual(shown, ["OpenCode finished"])
                self.assertEqual([m.kind for m in memory.messages], ["note", "user", "tool", "echo", "talk"])
                self.assertNotIn("SECRET", " ".join(m.text for m in memory.messages))
                captured = json.loads(capture.read_text())
                self.assertIn("0+1|(not summarized yet: zoom it)", captured["prompt"])
                self.assertTrue(captured["prompt"].endswith("new request"))
                self.assertEqual(captured["config"]["mcp"]["optchat"]["command"][-1], "mcp")
                recorder = Events(client, "opencode", "error")
                recorder.consume({"type": "error", "error": {"data": {"message": "quota"}}})
                self.assertIn("quota", recorder.error)
            finally:
                memory.close()

    def test_summary_requests_alone_usage_dedupe_and_errors(self):
        step = {"type": "step_finish", "part": {"id": "step", "cost": 0.0005, "tokens": {
            "input": 10, "output": 3, "cache": {"read": 20, "write": 4}}}}
        events = [text_event("kept", "a"), text_event("kept", "a"), text_event("facts", "b"), step, step]
        result = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")
        with patch("optchat.compactor.subprocess.run", return_value=result) as run:
            conversation = OpenCodeConversation()
            self.assertEqual(conversation.ask([("compress", False)]), "kept\nfacts")
            self.assertEqual(conversation.ask([("shorter", False)]), "kept\nfacts")
            call = run.call_args
            self.assertEqual(call.kwargs["input"], "shorter")
            self.assertEqual(conversation.last_usage, {"input": 10, "output": 3, "cache_read": 20, "cache_write": 4})
            self.assertEqual(conversation.last_cost, 0.0005)
            self.assertEqual(call.kwargs["env"]["OPTCHAT_INTERNAL"], "1")
            self.assertFalse(Path(call.kwargs["cwd"]).exists())
        for returncode, events in [(0, []), (0, [{"type": "error", "error": "quota"}]), (1, [])]:
            result = subprocess.CompletedProcess([], returncode, "\n".join(map(json.dumps, events)), "failure")
            with patch("optchat.compactor.subprocess.run", return_value=result):
                conversation = OpenCodeConversation()
                with self.assertRaises(RuntimeError):
                    conversation.ask([("compress", False)])

    def test_append_only_plugin_config_embeds_command_and_never_injects(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with self.assertRaises(ValueError):
                hook_config("opencode", home)
            fragment = hook_config("opencode", home, append_only=True)
            self.assertEqual(list(fragment), ["plugins"])
            plugin_dir = Path(fragment["plugins"][0])
            self.assertEqual(plugin_dir, home / "hooks" / "opencode")
            plugin = plugin_dir / "index.js"
            source = plugin.read_text()
            self.assertEqual(plugin.stat().st_mode & 0o777, 0o600)
            self.assertIn('id: "optchat-capture"', source)
            self.assertIn('"--agent", "opencode"', source)
            self.assertIn('"--append-only"', source)
            self.assertIn("detached: true", source)
            self.assertIn('ctx.tool.hook("execute.before"', source)
            self.assertIn('ctx.tool.hook("execute.after"', source)
            self.assertIn("OPTCHAT_WRAPPER", source)
            self.assertIn("ctx.session.get", source)
            self.assertNotIn("ctx.session.hook(", source)
            self.assertNotIn("hookEventName", source)

    def test_hooks_command_prints_opencode_plugin_config(self):
        with tempfile.TemporaryDirectory() as directory:
            args = parser().parse_args(["--home", directory, "hooks", "opencode", "--append-only"])
            with patch("builtins.print") as printed:
                execute(args)
            fragment = json.loads(printed.call_args.args[0])
            self.assertEqual(fragment, {"plugins": [str(Path(directory).resolve() / "hooks" / "opencode")]})
            hook_args = parser().parse_args(["hook", "--agent", "opencode", "--append-only"])
            self.assertTrue(hook_args.append_only)

    def test_opencode_append_only_hook_captures_and_dedupes(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            memory = Memory(home)
            client = LocalClient(memory)
            try:
                with self.assertRaises(ValueError):
                    hook(client, "opencode", {"hook_event_name": "SessionStart"})
                prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "s",
                          "turn_id": "inbox1", "prompt": "hello"}
                self.assertEqual(hook(client, "opencode", prompt, append_only=True), {})
                self.assertEqual(hook(client, "opencode", prompt, append_only=True), {})
                self.assertEqual(hook(client, "opencode", {**prompt, "turn_id": "inbox2"}, append_only=True), {})
                pre = {"hook_event_name": "PreToolUse", "session_id": "s", "tool_use_id": "call1",
                       "tool_name": "shell", "tool_input": {"command": "pwd"}}
                post = {"hook_event_name": "PostToolUse", "session_id": "s", "tool_use_id": "call1",
                        "tool_name": "shell", "tool_input": {"command": "pwd"}, "tool_response": {"output": "/tmp"}}
                self.assertEqual(hook(client, "opencode", pre, append_only=True), {})
                self.assertEqual(hook(client, "opencode", post, append_only=True), {})
                self.assertEqual(hook(client, "opencode", post, append_only=True), {})
                failed = {"hook_event_name": "PostToolUseFailure", "session_id": "s", "tool_use_id": "call2",
                          "tool_name": "read", "tool_input": {"path": "/missing"}, "error": {"message": "denied"}}
                self.assertEqual(hook(client, "opencode", failed, append_only=True), {})
                stop = {"hook_event_name": "Stop", "session_id": "s", "turn_id": "msg:0",
                        "last_assistant_message": "done"}
                self.assertEqual(hook(client, "opencode", stop, append_only=True), {})
                self.assertEqual(hook(client, "opencode", stop, append_only=True), {})
                self.assertEqual([message.kind for message in memory.messages],
                                 ["user", "user", "tool", "echo", "tool", "echo", "talk"])
                self.assertIn("denied", memory.messages[5].text)
                self.assertEqual(memory.messages[-1].text, "done")
                self.assertTrue(all(method == "append" for method, _ in client.calls))
                with patch.dict(os.environ, {"OPTCHAT_WRAPPER": "1"}):
                    self.assertEqual(hook(client, "opencode", prompt, append_only=True), {})
                with patch.dict(os.environ, {"OPTCHAT_INTERNAL": "1"}):
                    self.assertEqual(hook(client, "opencode", prompt, append_only=True), {})
            finally:
                memory.close()
