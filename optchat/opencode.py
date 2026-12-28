"""OpenCode CLI runtime configuration and completed JSON event parsing."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

DEFAULT_MODEL = "opencode-go/deepseek-v4.1-flash"
AGENT = "optchat"


def command(binary: str = "opencode", model: str | None = None) -> list[str]:
    return [binary, "run", "--format", "json", "--agent", AGENT,
            "--model", model or DEFAULT_MODEL]


def environment(system: str, mcp: list[str] | None = None, internal: bool = False) -> dict:
    # Preserve caller runtime overrides and provider authentication. Inline
    # configuration avoids writing to either the project or global settings.
    config = json.loads(os.environ.get("OPENCODE_CONFIG_CONTENT", "{}"))
    agent = {"description": "OptChat fresh-turn agent", "mode": "primary", "prompt": system}
    if internal:
        agent["permission"] = {"*": "deny"}
        config["instructions"] = []
        config["mcp"] = {name: {"enabled": False} for name in config.get("mcp", {})}
    elif mcp:
        config.setdefault("mcp", {})["optchat"] = {"type": "local", "command": mcp, "enabled": True}
        agent["permission"] = {"optchat_*": "allow"}
    config.setdefault("agent", {})[AGENT] = agent
    config["share"] = "disabled"
    config["autoupdate"] = False
    return {**os.environ, "OPENCODE_CONFIG_CONTENT": json.dumps(config, ensure_ascii=False),
            "OPTCHAT_INTERNAL" if internal else "OPTCHAT_WRAPPER": "1"}


def completed(event: dict):
    """Yield (kind, text, stable key), excluding deltas and reasoning."""
    part = event.get("part", {})
    kind = event.get("type")
    if kind == "text" and part.get("time", {}).get("end"):
        if not part.get("id"):
            raise ValueError("OpenCode text part is missing its id")
        yield "talk", part.get("text", ""), f"talk:{part['id']}"
    elif kind == "tool_use" and part.get("state", {}).get("status") in {"completed", "error"}:
        identity = part.get("callID") or part.get("id")
        if not identity:
            raise ValueError("OpenCode tool part is missing its id")
        state = part["state"]
        yield "tool", f"{part.get('tool', 'tool')}: {json.dumps(state.get('input', {}), ensure_ascii=False)}", f"tool:{identity}"
        result = {key: state[key] for key in ("status", "output", "error", "metadata") if key in state}
        yield "echo", json.dumps(result, ensure_ascii=False), f"echo:{identity}"


PLUGIN_FILENAME = "index.js"
_PLUGIN_TEMPLATE_PATH = Path(__file__).with_name("opencode_plugin.js")


def hook_plugin_source(command: list[str]) -> str:
    """Return the append-only OpenCode plugin with the hook command embedded."""
    if not command:
        raise ValueError("OpenCode hook command cannot be empty")
    template = _PLUGIN_TEMPLATE_PATH.read_text(encoding="utf-8")
    return template.replace("__OPTCHAT_COMMAND__", json.dumps(command, ensure_ascii=False))


def write_hook_plugin(home, source: str) -> Path:
    """Materialize the plugin directory under ``home`` and return its path."""
    directory = Path(home) / "hooks" / "opencode"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / PLUGIN_FILENAME
    fd, temp = tempfile.mkstemp(prefix=".optchat-opencode-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return directory


def hook_config(home, command: list[str]) -> dict:
    """Write the OpenCode plugin and return the config fragment that loads it."""
    directory = write_hook_plugin(home, hook_plugin_source(command))
    return {"plugins": [str(directory)]}
