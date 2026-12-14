import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from optchat.backfill import claude_records, prepare, prepare_claude, rollout_records


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.home = self.root / "memory"
        (self.home / "main").mkdir(parents=True)
        self.database = self.root / "state.sqlite"
        with sqlite3.connect(self.database) as db:
            db.execute("create table threads (id text, rollout_path text, archived integer, created_at integer)")

    def transcript(self, id, payloads, archived=0):
        path = self.root / (id + ".jsonl")
        path.write_text("\n".join(json.dumps({"type": "response_item", "timestamp": "2020-01-01T00:00:00Z",
                                              "payload": p}) for p in payloads))
        with sqlite3.connect(self.database) as db:
            db.execute("insert into threads values (?,?,?,0)", (id, str(path), archived))
        return path

    def message(self, id, text, role="user"):
        return {"type": "message", "id": id, "role": role,
                "content": [{"type": "input_text", "text": text}]}

    def test_native_conversion_excludes_internal_context_and_reasoning(self):
        path = self.transcript("a", [self.message("s", "instructions", "system"),
            self.message("e", "<environment_context>internal</environment_context>"),
            {"type": "reasoning", "text": "private"}, self.message("u", "hello"),
            self.message("a", "answer", "assistant"),
            {"type": "custom_tool_call", "id": "c", "name": "exec", "call_id": "x", "input": "code"},
            {"type": "custom_tool_call_output", "id": "o", "call_id": "x",
             "output": [{"type": "input_text", "text": "result"}]}])
        records = list(rollout_records(path))
        self.assertEqual([r["kind"] for r in records], ["user", "talk", "tool", "echo"])
        self.assertEqual(records[-1]["text"], "result")
        self.assertEqual(records[0]["date"], "2020-01-01T00:00:00Z")

    def test_fork_dedup_hook_overlap_and_rerun(self):
        shared = self.message("shared", "same inherited prompt")
        self.transcript("a", [shared, self.message("a", "already captured", "assistant"),
            {"type": "function_call", "id": "call", "name": "run", "arguments": "{}", "call_id": "x"}])
        self.transcript("b", [shared, self.message("b", "new")])
        log = self.home / "main" / "log.jsonl"
        log.write_text(json.dumps({"kind": "talk", "text": "already captured",
                                  "event_key": "hook:codex:a:turn:talk:hash"}) + "\n" +
                       json.dumps({"kind": "tool", "text": "run: {}", "event_key": "hook:codex:a:tool:x"}) + "\n")
        manifest = [{"id": id, "title": id, "status": "idle"} for id in ("a", "b")]
        pending, report = prepare(manifest, self.database, self.home)
        self.assertEqual([r["text"] for r in pending if r["kind"] == "user"], ["same inherited prompt", "new"])
        self.assertEqual(sum(r["duplicate"] for r in report), 3)
        with log.open("a") as f:
            for record in pending:
                f.write(json.dumps(record) + "\n")
        self.assertEqual(prepare(manifest, self.database, self.home)[0], [])

    def test_running_refused_and_archived_skipped(self):
        self.transcript("a", [self.message("a", "archive")], archived=1)
        manifest = [{"id": "a", "title": "a", "status": "idle"}]
        records, report = prepare(manifest, self.database, self.home)
        self.assertEqual(records, [])
        self.assertEqual(report[0]["skipped"], "archived")
        manifest[0]["status"] = "active"
        with self.assertRaises(ValueError):
            prepare(manifest, self.database, self.home)


class ClaudeBackfillTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.home = self.root / "memory"
        (self.home / "main").mkdir(parents=True)
        self.sessions = self.root / "sessions" / "acct" / "org"
        self.projects = self.root / "projects" / "-proj"
        self.sessions.mkdir(parents=True)
        self.projects.mkdir(parents=True)

    def transcript(self, local, cli, records):
        (self.sessions / f"{local}.json").write_text(json.dumps({"sessionId": local, "cliSessionId": cli}))
        path = self.projects / f"{cli}.jsonl"
        path.write_text("\n".join(json.dumps({"timestamp": "2020-01-01T00:00:00Z", "uuid": f"{cli}-{n}", **r})
                                  for n, r in enumerate(records)))
        return path

    def run_prepare(self, manifest):
        return prepare_claude(manifest, self.home, self.root / "sessions", self.root / "projects")

    def sample(self):
        return [
            {"type": "user", "message": {"content": "hello <system-reminder>x</system-reminder>"}},
            {"type": "user", "isMeta": True, "message": {"content": "injected"}},
            {"type": "user", "message": {"content": "<system-reminder>only</system-reminder>"}},
            {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "private"}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "answer"}]}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1",
                "is_error": True, "content": [{"type": "text", "text": "boom"}]}]}},
            {"type": "user", "isCompactSummary": True, "message": {"content": "summary"}},
            {"type": "user", "message": {"content": [{"type": "image", "source": {"data": "AAAA"}}]}},
            {"type": "attachment"},
        ]

    def test_conversion_keeps_dialogue_and_tools_only(self):
        records = list(claude_records(self.transcript("local_a", "cli-a", self.sample())))
        self.assertEqual([(r["kind"], r["text"]) for r in records], [
            ("user", "hello"), ("talk", "answer"), ("tool", 'Bash: {"command": "ls"}'),
            ("echo", "[error] boom"), ("user", "[Non-text content: image]")])

    def test_header_hook_dedup_missing_and_rerun(self):
        self.transcript("local_a", "cli-a", self.sample())
        self.transcript("local_b", "cli-b", [
            {"type": "user", "message": {"content": "hello"}}])
        log = self.home / "main" / "log.jsonl"
        log.write_text("\n".join(json.dumps(r) for r in [
            {"kind": "user", "text": "hello", "event_key": None},
            {"kind": "tool", "text": "Bash: {}", "event_key": "hook:claude:cli-a:tool:t1"},
            {"kind": "echo", "text": "x", "event_key": "hook:claude:cli-a:echo:t1"}]) + "\n")
        manifest = [{"sessionId": s, "title": s, "project": "p"} for s in ("local_a", "local_b", "local_c")]
        pending, report = self.run_prepare(manifest)
        # a: hooked, so "hello" and the tool pair are duplicates. b: not hooked, so its "hello" is kept.
        self.assertEqual([r["kind"] for r in pending], ["note", "talk", "user", "note", "user"])
        self.assertIn("local_a", pending[0]["text"])
        self.assertEqual([s["duplicate"] for s in report[:2]], [3, 0])
        self.assertEqual(report[2]["skipped"], "no transcript")
        with log.open("a") as f:
            for record in pending:
                f.write(json.dumps(record) + "\n")
        self.assertEqual(self.run_prepare(manifest)[0], [])


if __name__ == "__main__":
    unittest.main()
