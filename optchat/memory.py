"""The durable log, binary summary tree, and incremental view."""

from __future__ import annotations

import fcntl
import html
import json
import os
import tempfile
import threading
import warnings
from dataclasses import asdict, dataclass
from datetime import datetime
from fractions import Fraction
from pathlib import Path

KINDS = {"user", "talk", "tool", "echo", "note"}
PLACEHOLDER = "(not summarized yet: zoom it)"
CAP = 30_000
# A compaction's view comes in blocks of this many lines; the last whole one
# ends the prefix marked for the provider's cache.
BLOCK = 4


def byte_size(text: str) -> int:
    return len(text.encode("utf-8"))


def cut_bytes(text: str, limit: int) -> str:
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def cap_result(text: str, limit: int = CAP) -> str:
    if len(text) <= limit:
        return text
    # Count the marker in the cap; retain both ends, including trailing errors.
    omitted = len(text) - limit
    while True:
        marker = f"\n[OptChat: {omitted} characters omitted]\n"
        keep = max(0, limit - len(marker))
        new_omitted = len(text) - keep
        if new_omitted == omitted:
            break
        omitted = new_omitted
    head = (keep + 1) // 2
    tail = keep // 2
    return text[:head] + marker + (text[-tail:] if tail else "")


@dataclass(frozen=True, order=True)
class Part:
    l: int
    i: int

    @property
    def n(self) -> int:
        return 1 << self.l

    @property
    def start(self) -> int:
        return self.i * self.n

    @property
    def end(self) -> int:
        return self.start + self.n


@dataclass(frozen=True)
class Message:
    i: int
    kind: str
    text: str
    size: int
    date: str
    event_key: str | None = None

    @property
    def source(self) -> str:
        return f"{self.kind}: {self.text}"


@dataclass(frozen=True)
class Node:
    l: int
    i: int
    text: str
    size: int


class Memory:
    """One process owns a chat; threads share this object through a condition."""

    def __init__(self, home: Path, node_bytes: int = 512, view_bytes: int = 128_000,
                 seen_bytes: int = 32_000):
        if node_bytes < 64 or view_bytes < node_bytes or seen_bytes < node_bytes:
            raise ValueError("Require node_bytes >= 64 and view_bytes, seen_bytes >= node_bytes")
        self.home = Path(home).resolve()
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock_file = (self.home / "writer.lock").open("a+")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_file.close()
            raise RuntimeError(f"Another writer owns {self.home}") from None
        self.node_bytes, self.view_bytes, self.seen_bytes = node_bytes, view_bytes, seen_bytes
        self.cv = threading.Condition(threading.RLock())
        self.messages: list[Message] = []
        self.nodes: dict[Part, Node] = {}
        self.keys: dict[str, int] = {}
        self.view: list[Part] = []
        self.view_compacting = False
        # The compactions' own view: built lines only, up to the first message
        # not summarized, merged like the main view but under seen_bytes.
        self.seen: list[Part] = []
        self.seen_compacting = False
        self._view_snapshot = None
        self.closed = False
        try:
            self._load()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        with self.cv:
            self.closed = True
            self.cv.notify_all()
        self._lock_file.close()  # OS releases the lock even after a crash.

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _records(self, directory: str):
        folder = self.home / directory
        folder.mkdir(exist_ok=True, mode=0o700)
        for path in sorted(folder.glob("*.jsonl")):
            data = path.read_bytes()
            for number, line in enumerate(data.splitlines(), 1):
                try:
                    yield json.loads(line)
                except (ValueError, UnicodeError):
                    warnings.warn(f"Skipping torn/invalid JSON: {path}:{number}")
            if data and not data.endswith(b"\n"):
                self._write(path, b"\n")

    def _load(self) -> None:
        records = sorted(self._records("main"), key=lambda r: r["i"])
        for record in records:
            message = Message(**record)
            if message.i != len(self.messages):
                raise ValueError("Log has duplicate or missing message IDs; refusing to renumber history")
            if message.kind not in KINDS or message.size != byte_size(message.source):
                raise ValueError(f"Invalid message record {message.i}")
            self.messages.append(message)
            if message.event_key:
                self.keys[message.event_key] = message.i
        for record in self._records("tree"):
            node = Node(**record)
            part = Part(node.l, node.i)
            if node.l < 0 or node.i < 0 or part.end > len(self.messages):
                raise ValueError(f"Invalid tree node {part}")
            if not node.text.strip() or node.size != byte_size(node.text):
                raise ValueError(f"Invalid summary size {part}")
            if part in self.nodes:
                raise ValueError(f"Duplicate summary {part}")
            self.nodes[part] = node
        for part in self.nodes:
            if part.l and any(child not in self.nodes for child in self.children(part)):
                raise ValueError(f"Summary has missing children: {part}")
        self._load_view()

    def _load_view(self) -> None:
        path = self.home / "view.json"
        end = 0
        if path.exists():
            try:
                saved = json.loads(path.read_text())
                end = saved["end"]
                if (saved["version"] not in (1, 2) or type(end) is not int or
                        not 0 <= end <= len(self.messages) or type(saved["compacting"]) is not bool):
                    raise ValueError("Invalid view metadata")
                cursor = 0
                for level, index in saved["parts"]:
                    if (type(level) is not int or type(index) is not int or
                            not 0 <= level <= end.bit_length() or index < 0):
                        raise ValueError("Invalid view part")
                    part = Part(level, index)
                    if (part.start != cursor or part.end > end or
                            (part.l and part not in self.nodes)):
                        raise ValueError("Invalid view coverage or missing summary")
                    self.view.append(part)
                    cursor = part.end
                if cursor != end:
                    raise ValueError("Incomplete view coverage")
                self.view_compacting = saved["compacting"]
                if saved["version"] == 2:
                    self._load_seen(saved["seen"], saved["seen_compacting"], end)
            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                raise ValueError(f"Invalid saved view {path}: {exc}") from exc
        # A crash may leave durable log entries beyond the atomic snapshot.
        # Only replay that tail. Without a snapshot, migrate legacy logs once.
        size, stalled = self.view_size(), False
        for i in range(end, len(self.messages)):
            part = Part(0, i)
            if not self.view:
                size -= 1  # Empty render has one otherwise-unused blank line.
            self.view.append(part)
            size += self._view_line_size(part)
            if not stalled:
                size, reached = self._fit(size, i + 1)
                stalled = not reached
        if stalled:
            # No nodes are saved during load. Avoid repeatedly scanning a
            # blocked prefix; newly replayed suffixes may now have parents.
            self._fit(size, len(self.messages))
        self._reach_seen()
        self._save_view()

    def _load_seen(self, parts, compacting, end: int) -> None:
        """Version 1 checkpoints have no compactions' view: it is rebuilt."""
        if type(compacting) is not bool:
            raise ValueError("Invalid seen metadata")
        cursor = 0
        for level, index in parts:
            if type(level) is not int or type(index) is not int or level < 0 or index < 0:
                raise ValueError("Invalid seen part")
            part = Part(level, index)
            if part.start != cursor or part.end > end or part not in self.nodes:
                raise ValueError("Invalid seen coverage or missing summary")
            self.seen.append(part)
            cursor = part.end
        self.seen_compacting = compacting

    def _save_view(self) -> None:
        """Atomic checkpoint; the append-only log and tree remain authoritative."""
        state = (tuple(self.view), len(self.messages), self.view_compacting,
                 tuple(self.seen), self.seen_compacting)
        if state == self._view_snapshot:
            return
        saved = {"version": 2, "end": len(self.messages), "compacting": self.view_compacting,
                 "parts": [[p.l, p.i] for p in self.view],
                 "seen": [[p.l, p.i] for p in self.seen], "seen_compacting": self.seen_compacting}
        fd, name = tempfile.mkstemp(prefix=".view-", suffix=".tmp", dir=self.home)
        path = Path(name)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(saved, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(path, self.home / "view.json")
            directory_fd = os.open(self.home, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            self._view_snapshot = state
        finally:
            path.unlink(missing_ok=True)

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        existed = path.exists()
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            if os.write(fd, data) != len(data):
                raise OSError("Short append; restart to recover the torn line")
            os.fsync(fd)
        finally:
            os.close(fd)
        if not existed:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)

    def _save(self, directory: str, record: dict) -> None:
        day = datetime.now().astimezone().date().isoformat()
        data = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        self._write(self.home / directory / f"{day}.jsonl", data)

    def append(self, kind: str, text: str, event_key: str | None = None,
               date: str | None = None) -> Message:
        if kind not in KINDS or not isinstance(text, str):
            raise ValueError("Invalid message kind or text")
        with self.cv:
            if event_key and event_key in self.keys:
                return self.messages[self.keys[event_key]]
            if kind == "echo":
                text = cap_result(text)
            message = Message(len(self.messages), kind, text, byte_size(f"{kind}: {text}"),
                              date or datetime.now().astimezone().isoformat(), event_key)
            self._save("main", asdict(message))
            self.messages.append(message)
            if event_key:
                self.keys[event_key] = message.i
            self.view.append(Part(0, message.i))
            self.fit()
            self.cv.notify_all()
            return message

    @staticmethod
    def children(part: Part) -> tuple[Part, Part]:
        return Part(part.l - 1, 2 * part.i), Part(part.l - 1, 2 * part.i + 1)

    def text(self, part: Part) -> str:
        node = self.nodes.get(part)
        return node.text if node else PLACEHOLDER

    def view_size(self) -> int:
        return byte_size(self.render(False))

    def line(self, part: Part) -> str:
        return f"{part.start}+{part.n}|{self.text(part).replace(chr(10), ' ')}"

    def _view_line_size(self, part: Part) -> int:
        return byte_size(self.line(part)) + 1

    @property
    def view_low_bytes(self) -> int:
        return max(self.node_bytes, self.view_bytes // 2)

    def fit(self, total: int | None = None) -> None:
        """Grow at the end; after overflow, merge to half the high watermark."""
        total = len(self.messages) if total is None else total
        self._fit(self.view_size(), total)
        self._reach_seen()
        self._save_view()

    def _fit(self, size: int, total: int) -> tuple[int, bool]:
        size, self.view_compacting, reached = self._shrink(
            self.view, size, self.view_bytes, self.view_compacting, total)
        return size, reached

    def _shrink(self, parts: list[Part], size: int, high: int, compacting: bool, total: int):
        """Past `high`, merge to half; a batch blocked by missing parents goes on later."""
        if size > high:
            compacting = True
        if not compacting:
            return size, False, True
        size, reached = self._coarsen(parts, size, max(self.node_bytes, high // 2), total,
                                      self._view_line_size)
        return size, not reached, reached

    def _reach_seen(self) -> None:
        """Extend the compactions' view to the first message not summarized.

        It changes only at its end between batches, so every compaction reads
        the same prefix from the provider's cache. Caller holds cv or is loading.
        """
        end = self.first()
        cursor = self.seen[-1].end if self.seen else 0
        if cursor >= end and not self.seen_compacting:
            return
        size = sum(self._view_line_size(p) for p in self.seen)
        # A batch blocked by missing parents goes on as they are built.
        size, self.seen_compacting, _ = self._shrink(
            self.seen, size, self.seen_bytes, self.seen_compacting, cursor)
        for i in range(cursor, end):
            self.seen.append(Part(0, i))
            size += self._view_line_size(Part(0, i))
            size, self.seen_compacting, _ = self._shrink(
                self.seen, size, self.seen_bytes, self.seen_compacting, i + 1)

    def _coarsen(self, parts: list[Part], size: int, budget: int, total: int, line_size):
        """Merge built sibling pairs, preserving coverage and older prefixes."""
        while size > budget:
            candidates = []
            for index, (a, b) in enumerate(zip(parts, parts[1:])):
                parent = Part(a.l + 1, a.i // 2)
                if a.l == b.l and a.i % 2 == 0 and b.i == a.i + 1 and parent in self.nodes:
                    due = Fraction(total - (b.end - 1), a.n)
                    candidates.append((due, -index, parent))
            if not candidates:
                return size, False
            _, negative_index, parent = max(candidates)
            index = -negative_index
            a, b = parts[index:index + 2]
            size += line_size(parent) - line_size(a) - line_size(b)
            parts[index:index + 2] = [parent]
        return size, True

    def save_node(self, part: Part, text: str) -> None:
        if not text.strip():
            raise ValueError("Empty summary")
        with self.cv:
            if part in self.nodes:
                return
            if part.l and any(child not in self.nodes for child in self.children(part)):
                raise ValueError("A parent needs exactly two built children")
            node = Node(part.l, part.i, text, byte_size(text))
            self._save("tree", asdict(node))
            self.nodes[part] = node
            self.fit()
            self.cv.notify_all()

    def first(self) -> int:
        return next((p.start for p in self.view if p not in self.nodes), len(self.messages))

    def ready(self, part: Part) -> bool:
        return (part.i < len(self.messages) if part.l == 0 else
                all(c in self.nodes for c in self.children(part)))

    def candidates(self):
        first = self.first()
        for l in range(len(self.messages).bit_length()):
            for i in range(len(self.messages) // (1 << l)):
                part = Part(l, i)
                end = i if l == 0 else part.end
                if part not in self.nodes and end <= first and self.ready(part):
                    yield part

    def source(self, part: Part) -> str:
        if part.l == 0:
            return self.messages[part.i].source
        return "\n".join(self.nodes[c].text for c in self.children(part))

    def part_size(self, part: Part) -> int:
        if part.l == 0:
            return self.messages[part.i].size
        return sum(self.nodes[c].size for c in self.children(part)) + 1

    def blocks(self, end: int) -> list[tuple[str, bool]]:
        """The compactions' view before message `end`, as (text, marked) blocks.

        Lines come BLOCK at a time; one is marked for the cache: the last whole
        block, else the opening tag. A line crossing `end` is left out, so no
        summary sees messages after its own. Caller holds cv.
        """
        lines = [self.line(p) + "\n" for p in self.seen if p.end <= end and p in self.nodes]
        whole = len(lines) // BLOCK
        blocks = [("<chat>\n", whole == 0)]
        for k in range(whole):
            blocks.append(("".join(lines[k * BLOCK:(k + 1) * BLOCK]), k == whole - 1))
        blocks.append(("".join(lines[whole * BLOCK:]) + "</chat>\n", False))
        return blocks

    def render(self, require_settled: bool = True) -> str:
        with self.cv:
            if require_settled and self.first() != len(self.messages):
                raise RuntimeError("History is not summarized yet")
            return "<chat>\n" + "\n".join(self.line(p) for p in self.view) + "\n</chat>"

    def zoom(self, id: int, n: int) -> str:
        with self.cv:
            if (type(id) is not int or type(n) is not int or id < 0 or n < 1 or
                    n & (n - 1) or id % n or id + n > len(self.messages)):
                raise ValueError(f"No line {id}+{n}.")
            if n == 1:
                return f"{id}+0|{self.messages[id].source}"
            parent = Part(n.bit_length() - 1, id // n)
            children = self.children(parent)
            if any(c not in self.nodes for c in children):
                raise ValueError(f"No built line {id}+{n}.")
            return "\n".join(self.line(p) for p in children)

    def date(self, id: int) -> str:
        with self.cv:
            if type(id) is not int or not 0 <= id < len(self.messages):
                raise ValueError(f"No message {id}.")
            return datetime.fromisoformat(self.messages[id].date).astimezone().isoformat()

    def export_html(self) -> str:
        with self.cv:
            sections = ["<!doctype html><meta charset='utf-8'><title>OptChat memory</title>",
                        "<style>body{font:16px system-ui;max-width:1100px;margin:40px auto;padding:20px}"
                        "pre{white-space:pre-wrap;overflow-wrap:anywhere}article{border-top:1px solid #ccc}"
                        "small{color:#666}</style><h1>OptChat memory</h1><h2>Current view</h2><pre>",
                        html.escape(self.render(False)), "</pre><h2>ROOT</h2>"]
            for message in self.messages:
                sections.append(f"<article id='message-{message.i}'><h3>{message.i} · {message.kind}</h3>"
                                f"<small>{html.escape(message.date)} · {message.size} bytes</small>"
                                f"<pre>{html.escape(message.text)}</pre></article>")
            for l in sorted({p.l for p in self.nodes}):
                sections.append(f"<h2>Tree level {l}</h2>")
                for p in sorted((p for p in self.nodes if p.l == l), key=lambda p: p.i):
                    node = self.nodes[p]
                    dates = f"{self.messages[p.start].date} — {self.messages[p.end - 1].date}"
                    sections.append(f"<article><h3>{p.start}+{p.n}</h3><small>{html.escape(dates)}"
                                    f" · {node.size} bytes</small><pre>{html.escape(node.text)}</pre></article>")
            return "\n".join(sections)
