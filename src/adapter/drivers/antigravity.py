"""Antigravity driver: where Antigravity puts plugin data and settings, and how its SessionStart hook delivers pages.

Measured on Antigravity CLI 1.5.9 (PLAN section 12):

- ``hooks.json`` at the plugin root runs ``py adapter/hook.py || python3 adapter/hook.py || python adapter/hook.py``
  once per new conversation (``sh -c`` on macOS/Linux, ``cmd /c`` on Windows, in the plugin directory). One process
  prints every page, each one a ``systemMessage`` step of ``{"injectSteps": [...]}``; Antigravity cuts a single system
  message at 48 KiB of UTF-8 (wrapper included), so a page is at most ``page_limit`` UTF-16 units (UTF-8 never
  takes more than 3 bytes per unit) and the driver checks its byte length again before printing it.
- Hooks get ``PLUGIN_ROOT`` and ``PLUGIN_DATA``, but not the user's settings: the MCP server's ``variables``
  (the workspace) reach only the MCP server, which writes the bridge file the hook reads (``options_reach_hooks``
  is False). Installed hooks read the current setting from the host's config. Workspace plugins wait briefly for
  the MCP server to refresh the bridge.
- Compaction replaces the pages with a summary and fires no hook (``reinjects_on_compact`` is False): the engine
  text keeps "call manifest() again after compaction", and ``rules/AGENTS.md`` repeats it.
- The agent's ``run_command`` has the plugin's ``bin/`` on its PATH, but neither ``PLUGIN_ROOT`` nor
  ``PLUGIN_DATA``; it has ``ANTIGRAVITY_APP_DATA_DIR``, whose ``plugin_data/<plugin folder>`` is the same data
  directory, so the CLI shares the engine copy and the bridge file with the hook and the MCP server.
- Windows: ``mcp_config.json``'s ``./adapter/mcp`` works because Antigravity resolves it itself, against the plugin
  directory, through PATHEXT, to an absolute backslash path, and starts ``cmd.exe /c ""<root>\\adapter\\mcp.cmd""``
  (process tree measured on CLI 1.5.9; the app is not measured). Handed as is to ``cmd /c`` or ``CreateProcess`` the
  relative ``./`` path would fail (``'.' is not recognized``, or WinError 193 on the extension-less sh script).
- Windows, measured with ``enableTerminalSandbox`` on: inside ``run_command`` the ``py`` launcher exists but finds
  no Python (the launchers therefore try each interpreter before using it), and reading the workspace, which lies
  outside the project, is denied (``--add-dir`` does not lift it). The agent then reruns the command with
  ``BypassSandbox``; with the AUTO permission preset that happens without a prompt. Hooks and the MCP server are
  not sandboxed. ``PERMISSION_HINT`` turns the denial into one line that names the cause.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

NAME = "antigravity"
reinjects_on_compact = False  # no hook fires after compaction
options_reach_hooks = False  # the workspace variable reaches only the MCP server
REVIEW_COMMAND = "/mindslice:review"

PERMISSION_HINT = ("Access to the memory workspace was denied. Antigravity's terminal sandbox does not let "
                   "commands read folders outside the project, so `mindslice` commands that use the workspace "
                   "have to run outside the sandbox (Antigravity asks the user first when its permission "
                   "settings require it).")

PLUGIN_ROOT = Path(os.path.abspath(__file__)).parent.parent
REAL_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
HOOK_BYTE_LIMIT = 48000  # Antigravity truncates a system message beyond 49,152 bytes, its own ~230-byte wrapper included
BRIDGE_WAIT = 5.0  # seconds the hook waits for the MCP server's first bridge file
FRESH_ERROR = 15.0  # seconds: a bridge error newer than this came from the MCP server starting with this hook
APP_DIRS = ("antigravity-cli", "antigravity", "antigravity-ide")  # ~/.gemini/<app>: CLI, Antigravity 2.0, IDE
STAGE_WRITES_WARNING = "stage_writes_warning.txt"
COLD_START_HINT = (" (If the MindSlice MCP tools `manifest`, `search`, `read`, `write` are available in this "
                   "conversation, the MCP server finished starting after the startup hook: call `manifest` with "
                   "`include_always=true` before you reply.)")


def cli_hint() -> str:
    return ("The `mindslice` CLI is on the PATH of your terminal tool (run_command) and uses this workspace by "
            "default (pass -w for another one); management commands (status, diff, apply, discard, mount, bake, "
            "doctor) are CLI-only. Run `mindslice apply` or `discard` only when the user approves it explicitly "
            "(see /mindslice:review).")


def setup_hint() -> str:
    """How the user names the workspace (completes "To choose one, ..." and "Point the plugin at ... (...)")."""
    return ("set \"Memory workspace\" in the plugin's settings (/plugin in the CLI, or the plugin's page in the "
            "Antigravity app), or run /mindslice:setup for guided setup")


def _clean(value: str | None) -> str | None:
    """A setting, or None when empty or left unsubstituted (``${workspace}``). Callers read each variable by its
    literal name."""
    value = (value or "").strip()
    return value if value and "${" not in value else None


def home_dir() -> Path | None:
    """The user's home, read by its literal variable name (USERPROFILE on Windows, else HOME)."""
    value = _clean(os.environ.get("USERPROFILE")) if os.name == "nt" else _clean(os.environ.get("HOME"))
    return Path(value) if value else None


def _dir_names() -> tuple[str, ...]:
    names = [PLUGIN_ROOT.name]
    for extra in (REAL_PLUGIN_ROOT.name, "mindslice"):
        if extra not in names:
            names.append(extra)
    return tuple(names)


def plugin_data_dir() -> Path:
    # Hooks and the MCP server: PLUGIN_DATA (installed plugins only). The agent's terminal tool: the app's data
    # directory when an installed plugin has used it, else the cache directory a workspace plugin uses. The user's
    # own terminal: the data directory that holds the newest bridge file.
    data = _clean(os.environ.get("PLUGIN_DATA")) or _clean(os.environ.get("MINDSLICE_PLUGIN_DATA"))
    if data:
        return Path(data)
    home = home_dir()
    cache = home / ".cache" / "mindslice-plugin" / NAME if home is not None else None
    app = _clean(os.environ.get("ANTIGRAVITY_APP_DATA_DIR"))
    if app:
        app_base = Path(app) / "plugin_data"
        dirs = [app_base / name for name in _dir_names()]
        newest = _newest_bridge_dir(dirs)
        if newest is not None:
            return newest
        for candidate in dirs:
            if candidate.is_dir():
                return candidate
        if cache is not None and (cache / "active_workspace.json").is_file():
            return cache
        return dirs[0]
    if cache is None:
        raise OSError("mindslice plugin: no plugin data directory (PLUGIN_DATA) and no home directory")
    candidates = [home / ".gemini" / app_dir / "plugin_data" / name
                  for app_dir in APP_DIRS for name in _dir_names()] + [cache]
    return _newest_bridge_dir(candidates) or cache


def _newest_bridge_dir(candidates: list[Path]) -> Path | None:
    """The candidate whose bridge file was written last (several can exist: an old install folder name, a
    workspace plugin's cache directory)."""
    found = []
    for candidate in candidates:
        try:
            found.append(((candidate / "active_workspace.json").stat().st_mtime, str(candidate), candidate))
        except OSError:
            pass
    return max(found)[2] if found else None


def _invalid_workspace_message(raw: str, reason: str) -> str:
    return (f"The configured MindSlice memory workspace {raw!r} {reason}. The plugin loaded no memory. "
            "Set \"Memory workspace\" in the plugin's settings (/plugin in the CLI, or the plugin's page in the "
            "Antigravity app) to an absolute path outside the plugin folder (for example ~/mindslice), then start "
            "a new conversation.")


def _clear_bridge() -> None:
    import core

    try:
        core.bridge_path().unlink(missing_ok=True)
    except OSError:
        pass


def _bridge_error() -> str | None:
    import core

    try:
        value = json.loads(core.bridge_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    err = value.get("error") if isinstance(value, dict) else None
    return err if isinstance(err, str) and err else None


def configured_workspace() -> str | None:
    # the MCP server's copy of the "workspace" variable (mcp_config.json); hooks never have it
    raw = os.environ.get("MINDSLICE_PLUGIN_OPTION_WORKSPACE")
    if raw is None:
        return None
    value = _clean(raw)
    if value is None:
        # An empty or unsubstituted setting means the plugin is unconfigured (e.g. after reinstall): drop any bridge
        # left in plugin_data from an earlier install so hooks do not keep delivering memory without the MCP tools.
        _clear_bridge()
        return None
    return _record_setting(value)


def _record_setting(value: str) -> str:
    """Point the bridge file at the setting as soon as the MCP server reads it, before the workspace is checked:
    the server refuses an invalid or occupied folder and exits, and the hook must then report that setting, not
    keep delivering the workspace an earlier setting named.

    An invalid setting raises instead of returning None: resolve() would otherwise fall through to
    MINDSLICE_WORKSPACE and silently serve (and record in the bridge) a workspace the user did not choose."""
    import core

    path, why = core.check_workspace_setting(value)
    err = None if why is None else _invalid_workspace_message(value, why)
    if err is not None or path is None:
        try:
            core.atomic_write(core.bridge_path(),
                              json.dumps({"invalid_workspace": value, "error": err}, ensure_ascii=False) + "\n")
        except OSError:
            pass
        raise core.PluginError(err)
    if core.classify(path) == core.OCCUPIED:
        error = core.occupied_message(path)
        try:
            core.atomic_write(core.bridge_path(), json.dumps({"workspace": str(path), "error": error}) + "\n")
        except OSError:
            pass
    else:
        core.write_bridge(path)
    return value  # ensure_workspace rechecks under its lock before deciding whether to initialise


def stage_writes_enabled() -> bool:
    import core

    cleaned = _clean(os.environ.get("MINDSLICE_PLUGIN_STAGE_WRITES"))
    low = (cleaned or "").lower()
    if low in ("", "0", "false", "no", "off"):
        _set_stage_warning(None)
        return False
    if low in ("1", "true", "yes", "on"):
        _set_stage_warning(None)
        return True
    note = (f"Note: when the MindSlice MCP server last started, the plugin setting \"Review every write\" "
            f"(`stage_writes`) was {cleaned!r}, which is not `true` or `false`, so it stages every write for safety "
            "until the user sets it to `true` or `false` (if they already have, this note disappears from the next "
            "conversation).")
    sys.stderr.write(f"mindslice plugin: {note}\n")
    _set_stage_warning(note)
    return True


def _set_stage_warning(note: str | None) -> None:
    import core

    try:
        target = plugin_data_dir() / STAGE_WRITES_WARNING
        if note is None:
            target.unlink(missing_ok=True)
        else:
            core.atomic_write(target, note + "\n")
    except OSError:
        pass


def startup_notes() -> list[str]:
    try:
        text = (plugin_data_dir() / STAGE_WRITES_WARNING).read_text(encoding="utf-8").strip()
    except OSError:
        return []
    return [text] if text else []


def launcher_dir() -> Path:
    """The plugin's ``bin/``: Antigravity puts it on the agent's PATH; the user's own terminal can use it too."""
    return PLUGIN_ROOT / "bin"


def _hook_workspace() -> str:
    """Pin this hook to the current host setting, or a bridge refreshed while this hook waits."""
    import core

    home = home_dir()
    installed = Path(os.environ.get("PLUGIN_ROOT") or PLUGIN_ROOT)
    if home and installed.parent == home / ".gemini" / "config" / "plugins":
        name = installed.name
        try:
            config = json.loads((installed.parent.parent / "config.json").read_text(encoding="utf-8"))
            plugin = config["plugins"][name]
            raw = plugin["mcp"][name + "_mindslice"]["variables"]["workspace"] if plugin.get("enabled") else ""
            value = _clean(raw) if isinstance(raw, str) else None
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            value = None
        if not value:
            raise core.PluginError(core.unset_message())
    else:
        value = _clean(os.environ.get("MINDSLICE_PLUGIN_OPTION_WORKSPACE"))
        if not value:
            value = _await_bridge()
    path, why = core.check_workspace_setting(value)
    if why or path is None:
        raise core.PluginError(_invalid_workspace_message(value, why or "is invalid"))
    return str(path)


def _await_bridge() -> str:
    import core

    started = time.time_ns()
    deadline = time.monotonic() + BRIDGE_WAIT
    while True:
        try:
            # Read the timestamp and the value from the same inode across atomic replacements.
            with core.bridge_path().open(encoding="utf-8") as bridge:
                fresh = os.fstat(bridge.fileno()).st_mtime_ns >= started
                data = json.load(bridge)
            if fresh and isinstance(data, dict) and isinstance(data.get("workspace"), str):
                return data["workspace"]
        except (OSError, ValueError):
            pass
        if _fresh_bridge_error(started / 1e9 - FRESH_ERROR):
            raise core.PluginError(_bridge_error() or core.unset_message())
        if time.monotonic() >= deadline:
            if err := _bridge_error():
                raise core.PluginError(err)
            if value := _clean(os.environ.get("MINDSLICE_WORKSPACE")):
                return value
            raise core.PluginError(core.unset_message())
        time.sleep(0.1)


def _fresh_bridge_error(after: float) -> bool:
    import core

    if _bridge_error() is None:
        return False
    try:
        return core.bridge_path().stat().st_mtime >= after
    except OSError:
        return False


def inject(pages: list[str]) -> dict:
    """The SessionStart output: one system message per page, each checked against Antigravity's byte limit."""
    import core

    n = len(pages)
    steps = []
    for i, page in enumerate(pages, 1):
        if len(page.encode("utf-8")) > HOOK_BYTE_LIMIT:
            page = core.FAULT.format(i=i, n=n)
        steps.append({"systemMessage": {"systemMessage": page}})
    return {"injectSteps": steps} if steps else {}


def run_hook(args: list[str]) -> int:
    import core

    if core.isolated():  # no memory, no output
        sys.stdout.write("{}\n")
        return 0
    cfg = core.target_config()
    info = core.hook_input()
    session = str(info.get("conversationId") or _clean(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
                  or f"ppid-{os.getppid()}")
    try:
        workspace = _hook_workspace()
        result = core.hook_pages(session, int(cfg["page_limit"]), int(cfg["hook_slots"]), cli_workspace=workspace,
                                 cwd=core.hook_cwd(info))
        pages = list(result.pages)
    except core.PluginError as exc:
        pages = [f"[MindSlice plugin: memory not loaded] {exc}" + COLD_START_HINT]
    sys.stdout.buffer.write((json.dumps(inject(pages), ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.flush()
    return 0
