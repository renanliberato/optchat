"""Ordered background compaction: one node per call, many calls at once, bounded retries."""

from __future__ import annotations

import json
import hashlib
from collections import OrderedDict
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Protocol

from .memory import Memory, Part, byte_size, cut_bytes
from . import opencode

PROMPTS = Path(__file__).with_name("prompts")
COMPACT = (PROMPTS / "compact.txt").read_text()
MASTER = (PROMPTS / "master.txt").read_text()
VIEW_DOC = (PROMPTS / "view.txt").read_text()
OPTCHAT_GUIDANCE = (PROMPTS / "hooks.txt").read_text()
# Turns and compactions share one system prompt, so its cache entry serves both;
# a turn appends its hook guidance and the user's instructions after it.
SYSTEM = MASTER + "\n" + VIEW_DOC + "\n" + COMPACT
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_DEFAULT_MODEL = "openai/gpt-6-luna"
OPENROUTER_ZDR = {"zdr": True, "data_collection": "deny"}
OVERFLOW = re.compile(
    r"input_too_large|input too large|maximum length|context[_ ]length|context window|"
    r"(?:prompt|input|text|message|request) (?:is )?too long|too many tokens|token limit|length limit|"
    r"exceeds.{0,40}(?:tokens|characters|length)",
    re.IGNORECASE)
OVERFLOW_FLOOR = 2048
OVERFLOW_PERCENT = 10


# A request's user message: (text, marked) blocks; a cache entry ends after the marked one.
Blocks = list[tuple[str, bool]]


def joined(blocks: Blocks) -> str:
    return "".join(text for text, _ in blocks)


class Conversation(Protocol):
    def ask(self, blocks: Blocks) -> str: ...


class CommandConversation:
    """A custom provider receives each request as JSON stdin."""

    def __init__(self, command: list[str], timeout: float = 180):
        self.command, self.timeout = command, timeout

    def ask(self, blocks: Blocks) -> str:
        payload = json.dumps({"system": SYSTEM, "messages": [{"role": "user", "content": joined(blocks)}]},
                             ensure_ascii=False)
        result = subprocess.run(self.command, input=payload, capture_output=True, text=True,
                                timeout=self.timeout, env={**os.environ, "OPTCHAT_INTERNAL": "1"})
        if result.returncode:
            raise RuntimeError(f"Summary command exited {result.returncode}: {result.stderr[-2000:]}")
        return result.stdout.strip()


class ClaudeConversation:
    """A fresh session per request."""

    def __init__(self, model: str = "sonnet", binary: str = "claude", timeout: float = 180,
                 effort: str = "medium", warmup: PrefixWarmup | None = None):
        self.model, self.binary, self.timeout = model, binary, timeout
        self.effort = effort
        self.warmup = warmup

    @staticmethod
    def message(blocks: Blocks) -> dict:
        """A user message whose view prefix carries its own cache mark.

        Plain text input is one block, so Claude Code's only mark sits after the
        task and no later compaction can read the shared view. The mark uses
        Claude Code's 1-hour lifetime: the API rejects a 5-minute mark placed
        after its 1-hour system mark.
        """
        prefix, rest = OpenRouterConversation.split(blocks)
        content = []
        if prefix:
            content.append({"type": "text", "text": prefix,
                            "cache_control": {"type": "ephemeral", "ttl": "1h"}})
        if rest or not content:
            content.append({"type": "text", "text": rest})
        return {"type": "user", "message": {"role": "user", "content": content}}

    def ask(self, blocks: Blocks) -> str:
        prefix, _ = OpenRouterConversation.split(blocks)
        if self.warmup is not None and prefix:
            with self.warmup.use(prefix):
                return self._ask(blocks)
        return self._ask(blocks)

    def _ask(self, blocks: Blocks) -> str:
        command = [self.binary, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                   "--verbose", "--model", self.model,
                   "--effort", self.effort, "--tools", "", "--strict-mcp-config",
                   "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "",
                   "--system-prompt", SYSTEM]
        # No project instructions or files are needed for compaction, and a
        # stable cwd survives the daemon's directory being moved or deleted.
        with tempfile.TemporaryDirectory(prefix="optchat-summary-") as cwd:
            result = subprocess.run(command, input=json.dumps(self.message(blocks), ensure_ascii=False) + "\n",
                                    capture_output=True, text=True,
                                    timeout=self.timeout, cwd=cwd,
                                    env={**os.environ, "OPTCHAT_INTERNAL": "1"})
        if result.returncode:
            raise RuntimeError(f"Claude compactor exited {result.returncode}: {result.stderr[-2000:]}")
        reply = None
        for line in result.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "result":
                reply = event
        if reply is None:
            raise RuntimeError("Claude compactor returned no result: " + result.stderr[-2000:])
        if reply.get("is_error"):
            raise RuntimeError(str(reply.get("result", "Claude compactor failed")))
        usage = reply.get("usage")
        self.last_usage = ({"input": usage.get("input_tokens", 0),
                            "output": usage.get("output_tokens", 0),
                            "cache_read": usage.get("cache_read_input_tokens", 0),
                            "cache_write": usage.get("cache_creation_input_tokens", 0)}
                           if isinstance(usage, dict) else None)
        return reply.get("result", "")


class CodexConversation:
    """A fresh ephemeral codex exec per request."""

    def __init__(self, model: str = "gpt-6-luna", binary: str = "codex", timeout: float = 180,
                 effort: str = "high"):
        self.model, self.binary, self.timeout, self.effort = model, binary, timeout, effort

    def ask(self, blocks: Blocks) -> str:
        command = [self.binary, "exec", "--json", "--ephemeral", "--skip-git-repo-check",
                   "--sandbox", "read-only", "--ignore-user-config", "--model", self.model,
                   "-c", "model_reasoning_effort=" + json.dumps(self.effort),
                   "-c", "developer_instructions=" + json.dumps(SYSTEM, ensure_ascii=False), "-"]
        # No project instructions or files are needed for compaction, and a
        # stable cwd survives the daemon's directory being moved or deleted.
        with tempfile.TemporaryDirectory(prefix="optchat-summary-") as cwd:
            result = subprocess.run(command, input=joined(blocks), capture_output=True, text=True,
                                    timeout=self.timeout, cwd=cwd,
                                    env={**os.environ, "OPTCHAT_INTERNAL": "1"})
        if result.returncode:
            raise RuntimeError(f"Codex compactor exited {result.returncode}: {result.stderr[-2000:]}")
        reply, errors = "", []
        self.last_usage = None
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            type = event.get("type")
            if type == "turn.completed" and isinstance(event.get("usage"), dict):
                usage = event["usage"]
                self.last_usage = {"input": max(0, usage.get("input_tokens", 0) - usage.get("cached_input_tokens", 0)),
                                   "output": usage.get("output_tokens", 0),
                                   "cache_read": usage.get("cached_input_tokens", 0)}
            if type == "error":
                errors.append(str(event.get("message", event)))
            elif type == "turn.failed":
                errors.append(str(event.get("error", event)))
            elif type == "item.completed" and event.get("item", {}).get("type") == "agent_message":
                reply = event["item"].get("text", "")
        if not reply:
            raise RuntimeError("Codex compactor returned no summary: " + ("; ".join(errors) or result.stderr[-500:]))
        return reply


class OpenCodeConversation(CodexConversation):
    """A fresh OpenCode session per request."""

    def __init__(self, model: str = opencode.DEFAULT_MODEL, binary: str = "opencode", timeout: float = 180):
        self.model, self.binary, self.timeout = model, binary, timeout

    def ask(self, blocks: Blocks) -> str:
        # No project instructions or files are needed for compaction.
        with tempfile.TemporaryDirectory(prefix="optchat-summary-") as cwd:
            result = subprocess.run(opencode.command(self.binary, self.model),
                                    input=joined(blocks), capture_output=True, text=True,
                                    timeout=self.timeout, cwd=cwd,
                                    env=opencode.environment(SYSTEM, internal=True))
        if result.returncode:
            raise RuntimeError(f"OpenCode compactor exited {result.returncode}: {result.stderr[-2000:]}")
        replies, errors, seen = [], [], set()
        self.last_usage = None
        self.last_cost = None
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") == "error":
                errors.append(json.dumps(event.get("error", event), ensure_ascii=False))
            for kind, value, key in opencode.completed(event):
                if kind == "talk" and key not in seen:
                    replies.append(value)
                    seen.add(key)
            part = event.get("part", {})
            if event.get("type") == "step_finish" and isinstance(part.get("tokens"), dict):
                key = part.get("id")
                if key in seen:
                    continue
                if key:
                    seen.add(key)
                tokens = part["tokens"]
                usage = {"input": tokens.get("input", 0), "output": tokens.get("output", 0),
                         "cache_read": tokens.get("cache", {}).get("read", 0),
                         "cache_write": tokens.get("cache", {}).get("write", 0)}
                self.last_usage = {name: (self.last_usage or {}).get(name, 0) + value
                                   for name, value in usage.items()}
                cost = part.get("cost")
                if isinstance(cost, (int, float)):
                    self.last_cost = (self.last_cost or 0) + cost
        reply = "\n".join(replies)
        if errors or not reply:
            raise RuntimeError("OpenCode compactor returned no valid summary: " +
                               ("; ".join(errors) or result.stderr[-500:]))
        return reply


class PrefixWarmup:
    """Single flight: one real request writes a cold cached prefix before others read it.

    No synthetic warm-up call. Locks apply only while a prefix is cold; warm
    requests run concurrently. Failed requests release the lock without warming.
    """
    def __init__(self, ttl: float = 240):
        self.ttl = ttl
        self.lock = threading.Lock()
        self.entries = OrderedDict()

    @contextmanager
    def use(self, prefix):
        key = hashlib.sha256((SYSTEM + prefix).encode()).digest()
        with self.lock:
            entry = self.entries.setdefault(key, [threading.Lock(), 0.0])
            self.entries.move_to_end(key)
            if len(self.entries) > 64:
                self.entries.popitem(last=False)
        if time.monotonic() - entry[1] < self.ttl:
            yield
            return
        with entry[0]:
            # A preceding worker may have warmed this while we were waiting.
            cold = time.monotonic() - entry[1] >= self.ttl
            if cold:
                yield
                entry[1] = time.monotonic()
                return
        yield


class OpenRouterConversation:
    """Direct OpenRouter chat completions; each request stands alone."""

    def __init__(self, model: str = OPENROUTER_DEFAULT_MODEL, timeout: float = 180,
                 effort: str | None = "low", base_url: str = OPENROUTER_BASE_URL,
                 api_key: str | None = None, provider: dict | None = None,
                 session_id: str | None = None, explicit_cache: bool | None = None,
                 warmup: PrefixWarmup | None = None):
        self.model, self.timeout, self.effort = model, timeout, effort
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or os.environ.get("OPENROUTER_API_KEY", "")
        # Zero data retention is mandatory for every request; extra routing
        # preferences may be added, but they cannot relax it.
        self.provider = {**(provider or {}), **OPENROUTER_ZDR}
        self.session_id = session_id or "optchat-summary-" + uuid.uuid4().hex
        self.warmup = warmup
        # Explicit breakpoints are supported by OpenAI GPT-5.6+, cache_control by
        # Anthropic models; other models keep automatic caching unless opted in.
        self.explicit_cache = (bool(re.match(r"^openai/gpt-(?:6(?:[.-]|$)|5\.[6-9](?:[.-]|$))", model))
                               if explicit_cache is None else explicit_cache)
        self.cache_control = explicit_cache is not False and model.startswith("anthropic/")
        self.last_usage = None
        self.last_cost = None
        self.last_provider = None
        self.last_cost_details = None

    @staticmethod
    def split(blocks: Blocks) -> tuple[str, str]:
        """The text through the marked block (the cached prefix), and the rest."""
        marks = [k for k, (_, mark) in enumerate(blocks) if mark]
        if not marks:
            return "", joined(blocks)
        return joined(blocks[:marks[-1] + 1]), joined(blocks[marks[-1] + 1:])

    def ask(self, blocks: Blocks) -> str:
        prefix, _ = self.split(blocks)
        if self.warmup is not None and prefix:
            with self.warmup.use(prefix):
                return self._ask(blocks)
        return self._ask(blocks)

    def _ask(self, blocks: Blocks) -> str:
        if not self.api_key:
            raise RuntimeError("OpenRouter compactor requires OPENROUTER_API_KEY")
        prefix, rest = self.split(blocks)
        content = prefix + rest
        system = SYSTEM
        if prefix and (self.explicit_cache or self.cache_control):
            mark = ({"cache_control": {"type": "ephemeral"}} if self.cache_control else
                    {"prompt_cache_breakpoint": {"mode": "explicit"}})
            content = [{"type": "text", "text": prefix, **mark}]
            if rest:
                content.append({"type": "text", "text": rest})
            if self.cache_control:
                system = [{"type": "text", "text": SYSTEM, **mark}]
        payload = {"model": self.model, "usage": {"include": True},
                   "session_id": self.session_id,
                   "messages": [{"role": "system", "content": system},
                                {"role": "user", "content": content}]}
        if self.explicit_cache and not self.cache_control:
            # Only the shared prefix gets a write; unique sources do not.
            payload["prompt_cache_options"] = {"mode": "explicit"}
        if self.effort:
            payload["reasoning"] = {"effort": self.effort}
        if self.provider:
            payload["provider"] = self.provider
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
                     "X-Title": "OptChat"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[-2000:]
            raise RuntimeError(f"OpenRouter compactor exited {exc.code}: {detail}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise RuntimeError(f"OpenRouter compactor failed: {exc}") from None
        if not isinstance(body, dict):
            raise RuntimeError("OpenRouter compactor returned an invalid response")
        if isinstance(body.get("error"), dict):
            raise RuntimeError("OpenRouter compactor failed: " + str(body["error"].get("message", body["error"])))
        choices = body.get("choices") or []
        reply_content = choices[0].get("message", {}).get("content") if choices else None
        reply = reply_content.strip() if isinstance(reply_content, str) else ""
        if not reply:
            raise RuntimeError("OpenRouter compactor returned no summary")
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        details = usage.get("prompt_tokens_details") or {}
        cached = details.get("cached_tokens", usage.get("cache_read_input_tokens", 0)) or 0
        prompt = usage.get("prompt_tokens", 0) or 0
        self.last_usage = {"input": max(0, prompt - cached), "output": usage.get("completion_tokens", 0) or 0,
                           "cache_read": cached,
                           "cache_write": details.get("cache_write_tokens", usage.get("cache_write_input_tokens", 0)) or 0}
        cost = usage.get("cost")
        self.last_cost = cost if isinstance(cost, (int, float)) else None
        self.last_provider = body.get("provider")
        self.last_cost_details = usage.get("cost_details")
        return reply


def summarizer_factory(config: dict):
    provider = config.get("summarizer", "claude")
    if provider == "claude":
        # The view mark lives for one hour, so a warmed prefix stays readable
        # for the rest of the batch without re-serializing a cold request.
        warmup = PrefixWarmup(ttl=3600)
        return lambda: ClaudeConversation(config.get("summary_model", "sonnet"),
                                          config.get("claude_binary", "claude"),
                                          config.get("summary_timeout", 180),
                                          config.get("claude_reasoning_effort", "medium"),
                                          warmup=warmup)
    if provider == "codex":
        return lambda: CodexConversation(config.get("summary_model", "gpt-6-luna"),
                                         config.get("codex_binary", "codex"),
                                         config.get("summary_timeout", 180),
                                         config.get("codex_reasoning_effort", "high"))
    if provider == "opencode":
        return lambda: OpenCodeConversation(config.get("summary_model", opencode.DEFAULT_MODEL),
                                            config.get("opencode_binary", "opencode"),
                                            config.get("summary_timeout", 180))
    if provider == "openrouter":
        session = "optchat-summary-" + uuid.uuid4().hex
        warmup = PrefixWarmup()
        return lambda: OpenRouterConversation(config.get("summary_model", OPENROUTER_DEFAULT_MODEL),
                                              config.get("summary_timeout", 180),
                                              config.get("openrouter_reasoning_effort", "low"),
                                              config.get("openrouter_base_url", OPENROUTER_BASE_URL),
                                              api_key=config.get("openrouter_api_key"),
                                              provider=config.get("openrouter_provider"),
                                              session_id=session,
                                              explicit_cache=config.get("openrouter_explicit_cache"),
                                              warmup=warmup)
    if provider == "command":
        command = config.get("summary_command")
        if not command:
            raise ValueError("command summarizer requires summary_command (an argv array)")
        if isinstance(command, str):
            command = shlex.split(command)
        return lambda: CommandConversation(command, config.get("summary_timeout", 180))
    raise ValueError(f"Unknown summarizer: {provider}")


def scale(limit: int) -> str:
    return "-" * limit


class Compactor:
    def __init__(self, memory: Memory, factory, jobs: int = 64, tries: int = 5,
                 retry: float = 10, report=print, telemetry=None):
        self.memory, self.factory = memory, factory
        self.jobs, self.tries, self.retry, self.report = jobs, tries, retry, report
        self.telemetry = telemetry
        self.busy: set[Part] = set()
        self.failed: dict[Part, str] = {}
        self.retry_at: dict[Part, float] = {}
        self.stopping = False
        self.pool = ThreadPoolExecutor(max_workers=jobs, thread_name_prefix="optchat-node")
        self.thread = threading.Thread(target=self._pump, daemon=True, name="optchat-compactor")

    def start(self):
        self.thread.start()

    def save_node(self, part, text):
        with self.memory.cv:
            existed = part in self.memory.nodes
            self.memory.save_node(part, text)
        if self.telemetry is not None and not existed:
            self.telemetry.record("nodes", 0)

    def close(self):
        with self.memory.cv:
            self.stopping = True
            self.memory.cv.notify_all()
        if self.thread.is_alive():
            self.thread.join()
        self.pool.shutdown(wait=True)

    def task(self, part: Part) -> str:
        """A compaction's task, before its input: compress a message, or merge two lines."""
        limit = self.memory.node_bytes
        if part.l == 0:
            head = f"Compaction: compress message {part.start} into one line of at most {limit} bytes"
        else:
            half = part.n // 2
            head = (f"Compaction: merge lines {part.start}+{half} and {part.start + half}+{half}, "
                    f"adjacent, into one line of at most {limit} bytes")
        text = f"{head}, the length of this ruler:\n{scale(limit)}\n"
        if part.l:
            text += (f"<chat> may hold their messages, {part.start} to {part.end - 1}, in more detail: "
                     "take details of them from there too.\n")
        return text + "<input>\n"

    def over(self, line: str) -> str:
        limit = self.memory.node_bytes
        return (f"Too long: your last line for this <input> was {byte_size(line)} bytes, over the "
                f"{limit}-byte limit. Write the whole line again, cutting just enough of the least "
                f"valuable items to fit before this cut:\n{cut_bytes(line, limit)}| ← LIMIT")

    def build(self, part: Part):
        """Ask until a line fits, TRIES lines at most, keeping the shortest.

        Every try is a fresh request: the compactions' view to the node, its
        task, and after a line too long only a note of its size and cut. A
        try never sees an earlier try's words.
        """
        mem = self.memory
        with mem.cv:
            source = mem.source(part)
            size = mem.part_size(part)
        if size <= mem.node_bytes:
            self.save_node(part, source)
            return
        with mem.cv:
            end = min(part.start if part.l == 0 else part.end, mem.first())
            blocks = mem.blocks(end)
        if part.l:
            source = "\n".join(mem.nodes[c].text.replace("\n", " ") for c in mem.children(part))
        head = self.task(part)
        sources = [source]
        render = lambda items, *notes: [*blocks, (head + items[0] + "\n</input>\n", False),
                                        *((note, False) for note in notes)]
        lines = []
        line = self.ask_lenient(self.factory(), sources, render).strip()
        while True:
            if not line:
                raise ValueError("Compactor returned an empty summary")
            lines.append(line)
            if byte_size(line) <= mem.node_bytes or len(lines) >= self.tries:
                break
            line = self.factory().ask(render(sources, self.over(line))).strip()
        self.save_node(part, min(lines, key=byte_size))

    def ask_lenient(self, conversation, sources: list[str], render) -> str:
        """Ask, and while the provider rejects the request as too large, cut 10%
        off the largest source and retry. A truncated source is still summarized."""
        noted = False
        while True:
            try:
                return conversation.ask(render(sources))
            except Exception as exc:
                if not OVERFLOW.search(str(exc)):
                    raise
                index = max(range(len(sources)), key=lambda i: byte_size(sources[i]))
                size = byte_size(sources[index])
                if size <= OVERFLOW_FLOOR:
                    raise
                sources[index] = cut_bytes(sources[index], size - max(1, size // OVERFLOW_PERCENT))
                if not noted:
                    noted = True
                    self.report(f"Summary input exceeds the provider limit; truncating the largest "
                                f"source by {OVERFLOW_PERCENT}% per retry")

    def _run(self, part: Part):
        try:
            self.build(part)
            with self.memory.cv:
                self.failed.pop(part, None)
                self.retry_at.pop(part, None)
        except Exception as exc:
            with self.memory.cv:
                if part not in self.failed:
                    self.report(f"Compaction {part.start}+{part.n} failed: {exc}; retrying in {self.retry}s")
                self.failed[part] = str(exc)
                self.retry_at[part] = time.monotonic() + self.retry
        finally:
            with self.memory.cv:
                self.busy.remove(part)
                self.memory.cv.notify_all()

    def ready(self, now: float) -> list[Part]:
        """Nodes buildable now, in the order their messages came. cv held."""
        mem = self.memory
        leaves = (Part(0, i) for i in range(mem.first() + 1, len(mem.messages)))
        parts = {p for p in (*mem.candidates(), *leaves)
                 if p not in mem.nodes and p not in self.busy and self.retry_at.get(p, 0) <= now}
        return sorted(parts, key=lambda p: (p.end, p.l))

    def _pump(self):
        mem = self.memory
        with mem.cv:
            while not self.stopping:
                now = time.monotonic()
                for part in self.ready(now)[:max(0, self.jobs - len(self.busy))]:
                    self.busy.add(part)
                    self.pool.submit(self._run, part)
                retry_times = [t for p, t in self.retry_at.items() if p not in self.busy and t > now]
                wait = max(0.01, min(retry_times) - now) if retry_times else None
                mem.cv.wait(wait)

    def settle(self, timeout: float | None = None, all_nodes: bool = False, cancelled=None):
        deadline = time.monotonic() + timeout if timeout is not None else None
        with self.memory.cv:
            while True:
                if cancelled is not None and cancelled():
                    raise InterruptedError("Memory wait cancelled")
                settled = self.memory.first() == len(self.memory.messages)
                if settled and (not all_nodes or not any(self.memory.candidates())):
                    return
                if self.stopping:
                    raise RuntimeError("Compactor stopped")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("Waiting for summaries; raw messages remain durable. Check `optchat status`.")
                self.memory.cv.notify_all()
                wait = remaining
                if cancelled is not None:
                    wait = min(0.2, remaining) if remaining is not None else 0.2
                self.memory.cv.wait(wait)
