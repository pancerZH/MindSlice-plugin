"""A workspace on another machine (``ssh://host/path`` as the plugin's workspace): hooks, MCP and CLI reach the
engine on that host over SSH.

A stand-in ``ssh`` on PATH runs the remote command string with ``sh -c`` in a separate home directory, with
the pinned engine as the host's ``mindslice``, so quoting, stdin, exit codes and the session directory travel
as they would between two machines.
"""

from __future__ import annotations

import json
import os
import sys
import unittest

import helpers
from helpers import ENGINE, PluginTestCase, write_always

import core
from mindslice import Workspace
from mindslice.interfaces.mcp_server import INSTRUCTIONS

FAKE_SSH = """#!/usr/bin/env python3
import os, subprocess, sys
args = sys.argv[1:]
if os.environ.get("FAKE_SSH_FAIL"):
    sys.stderr.write("ssh: connect to host server port 22: Connection refused\\n")
    sys.exit(255)
os.chdir(os.environ["HOME"])  # a session on the host starts in its home directory
sys.exit(subprocess.call(["sh", "-c", args[args.index("--") + 2]]))
"""


@unittest.skipIf(helpers.WINDOWS, "the stand-in ssh and the host side need a POSIX shell")
class RemoteWorkspaceTest(PluginTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.ws = self.tmp / "host" / "mindslice"
        Workspace.init(self.ws).close()
        bin_dir, home = self.tmp / "sshbin", self.tmp / "host-home"
        bin_dir.mkdir()
        home.mkdir()
        (bin_dir / "ssh").write_text(FAKE_SSH, encoding="utf-8")
        engine = bin_dir / "engine"
        engine.write_text(f'#!/bin/sh\nPYTHONPATH="{ENGINE}" exec "{sys.executable}" -m mindslice "$@"\n',
                          encoding="utf-8")
        for f in (bin_dir / "ssh", engine):
            f.chmod(0o755)
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
        os.environ["HOME"] = str(home)
        self.url = f"ssh://me@server{self.ws}?engine={engine}"
        self.configure(self.url)

    def bind(self, *projects: str) -> None:
        game = self.tmp / "game.slice"
        game.mkdir()
        (game / "rules.md").write_text('+++\ntitle = "Game rules"\nload = "always"\n+++\n\nFITNESS-ONLY-4412.\n',
                                       encoding="utf-8")
        with Workspace(self.ws) as w:
            w.mount(game, alias="@game")
        mounts = self.ws / "mounts.toml"
        mounts.write_text(mounts.read_text(encoding="utf-8") + f"projects = {json.dumps(list(projects))}\n",
                          encoding="utf-8")

    def test_setting_is_accepted_as_a_remote_workspace(self) -> None:
        path, why = core.check_workspace_setting(self.url)
        self.assertIsNone(why)
        self.assertIsInstance(path, core.RemoteWorkspace)
        self.assertEqual(core.classify(path), core.WORKSPACE)
        self.assertEqual(core.resolve("hook").path, self.url)
        path, why = core.check_workspace_setting("ssh://server")
        self.assertIsNone(path)
        self.assertIn("not a usable SSH workspace URL", why)

    def test_hook_pages_come_from_the_host(self) -> None:
        write_always(self.ws, "prefs/tone", "- Answer in TONE-7781.")
        proj = self.tmp / "proj"
        (proj / "src").mkdir(parents=True)
        self.bind(str(proj), "C:\\Users\\me\\game")
        page = self.hook(1, session="r1", host_cwd=proj / "src").stdout
        self.assertIn(f"Memory workspace: `{self.url}`", page)
        self.assertIn("lives on me@server and is used over SSH", page)
        self.assertIn("TONE-7781", page)
        self.assertIn("FITNESS-ONLY-4412", page, "the session's directory reaches the host")
        self.assertNotIn("FITNESS-ONLY-4412", self.hook(1, session="r2", host_cwd=self.tmp).stdout)
        self.assertIn("FITNESS-ONLY-4412", self.hook(1, session="r3", host_cwd="c:\\users\\ME\\game\\src").stdout,
                      "a Windows session directory matches the Windows path in projects")
        self.assertNotIn("mounts.toml", os.listdir(self.tmp / "host-home"))

    def test_pending_approval_points_at_the_host(self) -> None:
        with Workspace(self.ws) as w:
            w.write("prefs/new", summary="A new standing rule.", content="- NEW-RULE-5521.", load="always",
                    reason="needs approval")
        page = self.hook(1, session="pa").stdout
        self.assertIn("Changes awaiting the user's approval", page)
        self.assertIn(f"on me@server, which holds the workspace (`mindslice -w {self.ws} review`", page)

    def test_host_down_is_reported_not_raised(self) -> None:
        r = self.hook(1, session="down", env={"FAKE_SSH_FAIL": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[MindSlice plugin: memory not loaded]", r.stdout)
        self.assertIn("Connection refused", r.stdout)

    def test_mcp_relay_applies_the_plugin_delivery(self) -> None:
        write_always(self.ws, "prefs/tone", "- Answer in TONE-7781.")
        for i in range(6):
            write_always(self.ws, f"big/c{i}", "- " + ("standing rule text " * 300))
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": "m", "method": "tools/call", "params": {"name": "manifest", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "search", "arguments": {"query": "TONE"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "write", "arguments": {
                "id": "notes/remote", "summary": "从远程写入。", "content": "- 内容 REMOTE-9031。", "reason": "test"}}},
        ]
        r = self.run_entry("mcp", stdin="".join(json.dumps(m, ensure_ascii=False) + "\n" for m in requests))
        self.assertEqual(r.returncode, 0, r.stderr)
        replies = {m["id"]: m for m in map(json.loads, r.stdout.splitlines())}
        self.assertEqual(replies[1]["result"]["instructions"], core.SHORT_INSTRUCTIONS)
        self.assertEqual(replies[2]["result"]["tools"], core.plugin_tools())
        manifest = json.loads(replies["m"]["result"]["content"][0]["text"])
        self.assertNotEqual(manifest["instructions"], INSTRUCTIONS)
        self.assertEqual(manifest["instructions"], core.plugin_instructions())
        self.assertIn("always_loaded_note", manifest, "results are bounded as they are locally")
        search = json.loads(replies[4]["result"]["content"][0]["text"])
        self.assertEqual(search["results"][0]["address"], "@overlay/prefs/tone")
        self.assertNotIn("always_loaded_update", search, "the host's server counts the delivered set as seen")
        self.assertFalse(replies[5]["result"]["isError"])
        self.assertIn("REMOTE-9031", (self.ws / "overlay" / "notes" / "remote.md").read_text(encoding="utf-8"))
        self.assertFalse(core.bridge_path().exists() and core.read_bridge() != self.url)

    def test_cli_and_status(self) -> None:
        project = self.tmp / "project"
        project.mkdir()
        r = self.run_entry("write", "t/one", "--summary", "s", "--content", "- x", "--reason", "t",
                           cmd=self.shim(), cwd=project)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.ws / "overlay" / "t" / "one.md").is_file())
        r = self.run_entry("apply", cmd=self.shim(), cwd=project)
        self.assertEqual(r.returncode, 1)
        self.assertIn("runs only on me@server", r.stderr)
        r = self.run_entry("plugin-status", "--json", cmd=self.shim(), cwd=project)
        report = json.loads(r.stdout)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(report["workspace"], self.url)
        self.assertTrue(report["mcp_handshake"]["ok"], report)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
