# SPDX-License-Identifier: MIT
"""Opening other AI tools with the loaded model.

Each tool gets the model for one session, through its own flags or environment: nothing here edits a tool's
configuration, so opened any other way it works as before. Nothing here touches GTK.
"""

import json
import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Where these tools' installers put them; a desktop session's PATH often lacks some.
EXTRA_PATHS = ("~/.local/bin", "~/.opencode/bin", "~/.npm-global/bin", "~/.bun/bin", "~/.cargo/bin", "/usr/local/bin")
# What a coding agent sends before the first message is typed: about 15,000 tokens for Claude Code and Codex.
AGENT_CONTEXT = 32768


@dataclass(frozen=True)
class App:
    id: str
    name: str
    command: str
    site: str
    about: str

    def path(self):
        return find_command(self.command)


APPS = (
    App("claude", "Claude Code", "claude", "https://code.claude.com", "Anthropic's coding agent"),
    App("codex", "Codex", "codex", "https://developers.openai.com/codex", "OpenAI's coding agent"),
    App("opencode", "OpenCode", "opencode", "https://opencode.ai", "Open-source coding agent"),
    App("qwen", "Qwen Code", "qwen", "https://github.com/QwenLM/qwen-code", "Alibaba's coding agent"),
)


@dataclass(frozen=True)
class Server:
    """The running server, as another program reaches it."""
    port: int
    model: str
    context: int
    api_key: str = ""

    @property
    def root(self):
        return f"http://127.0.0.1:{self.port}"

    def key(self, app):
        # Without a key of its own the server takes any, and files the usage under this name.
        return self.api_key or f"inferssd-{app}"


def find_command(name):
    path = os.pathsep.join([os.environ.get("PATH", "")] + [os.path.expanduser(p) for p in EXTRA_PATHS])
    return shutil.which(name, path=path)


def session(app, server):
    """(environment, arguments) that start APP on SERVER's model. An environment value of None unsets it."""
    context = server.context
    output = max(1024, min(8192, context // 4))
    if app.id == "claude":
        env = {
            "ANTHROPIC_BASE_URL": server.root,
            "ANTHROPIC_AUTH_TOKEN": server.key("claude-code"),
            "ANTHROPIC_MODEL": server.model,
            **{f"ANTHROPIC_DEFAULT_{tier}_MODEL": server.model for tier in ("HAIKU", "SONNET", "OPUS", "FABLE")},
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(context),
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(output),
            "API_TIMEOUT_MS": "3600000",  # a long prompt can take minutes to read before the answer starts
            "API_FORCE_IDLE_TIMEOUT": "0",
        }
        # As --settings, which outranks the `env` in the user's own settings file; the shell's does not.
        return {"ANTHROPIC_API_KEY": None}, ["--settings", json.dumps({"env": env})]
    if app.id == "codex":
        provider = (f'{{name="InferSSD Studio",base_url="{server.root}/v1",wire_api="responses",'
                    'env_key="INFERSSD_API_KEY",stream_idle_timeout_ms=3600000}')
        return {"INFERSSD_API_KEY": server.key("codex")}, [
            "-c", 'model_provider="inferssd"', "-c", f"model_providers.inferssd={provider}",
            "-c", f"model={json.dumps(server.model)}", "-c", f"model_context_window={context}"]
    if app.id == "opencode":
        model = f"inferssd/{server.model}"
        config = {"model": model, "small_model": model, "provider": {"inferssd": {
            "npm": "@ai-sdk/openai-compatible", "name": "InferSSD Studio",
            "options": {"baseURL": f"{server.root}/v1", "apiKey": server.key("opencode")},
            "models": {server.model: {"name": server.model, "limit": {"context": context, "output": output}}}}}}
        # Its background service, if one runs, was started without this environment.
        return {"OPENCODE_CONFIG_CONTENT": json.dumps(config)}, ["--standalone"]
    if app.id == "qwen":
        return {"OPENAI_API_KEY": server.key("qwen-code"), "OPENAI_BASE_URL": f"{server.root}/v1",
                "OPENAI_MODEL": server.model}, ["--auth-type", "openai", "--model", server.model]
    raise ValueError(f"unknown app {app.id}")


def shell_command(app, server):
    """The session as one line for a terminal."""
    env, arguments = session(app, server)
    unset = [part for name, value in env.items() if value is None for part in ("-u", name)]
    words = [f"{name}={value}" for name, value in env.items() if value is not None]
    prefix = ["env", *unset, *words] if env else []
    return shlex.join([*prefix, app.command, *arguments])


def write_script(path, folder, command, finish=""):
    """A script that runs COMMAND in FOLDER. Private to the user, for it can hold the server's API key."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = f"#!/bin/sh\ncd {shlex.quote(str(folder))} || exit 1\n{command}\n{finish}"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
    with os.fdopen(descriptor, "w") as f:
        os.fchmod(f.fileno(), 0o700)
        f.write(text)
    return path


def terminal_argv(script):
    """The command that runs SCRIPT in a new terminal window, or None without a terminal."""
    for name, flags in (("xdg-terminal-exec", []), ("ptyxis", ["--"]), ("gnome-terminal", ["--"]), ("kgx", ["--"]),
                        ("konsole", ["-e"]), ("xterm", ["-e"])):
        if path := shutil.which(name):
            return [path, *flags, str(script)]
    return None


def open_terminal(script):
    argv = terminal_argv(script)
    if not argv:
        raise OSError("no terminal app was found")
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def open_app(app, server, folder, scripts):
    """Start APP on SERVER's model in a terminal, working in FOLDER."""
    path = app.path()
    if not path:
        raise OSError(f"{app.name} is not installed")
    env, arguments = session(app, server)
    lines = [f"unset {name}" if value is None else f"export {name}={shlex.quote(value)}"
             for name, value in env.items()]
    # On an error the terminal would close before it can be read.
    finish = 'status=$?\n[ $status -eq 0 ] || { printf "\\nExited with code %s. Press Enter to close. " $status; read -r _; }\n'
    lines.append(shlex.join([path, *arguments]))
    open_terminal(write_script(Path(scripts) / f"{app.id}.sh", folder, "\n".join(lines), finish))
