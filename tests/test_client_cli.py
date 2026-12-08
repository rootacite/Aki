from __future__ import annotations

import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

from engine.akid import _b64url
from engine.aki_config import load_config, template_text
from engine.akictl.cli import build_parsers
from engine.akictl.soft_reset import _agent_target
from engine.akictl.support import _reasoning_call


class ClientCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.memory = self.root / "memory"
        self.memory.mkdir()
        (self.memory / "MEMORY.md").write_text("# memory\n", encoding="utf-8")
        self.socket = self.root / "akid.sock"
        self.writable_state = self.root / "writable.json"
        self.repo_cwd = self.root / "repo"
        self.cli_home = self.root / "cli-home"
        (self.cli_home / ".aki").mkdir(parents=True)
        (self.cli_home / ".aki" / "aki.conf").write_text(
            template_text("test-agent"), encoding="utf-8"
        )
        shutil.copytree(ROOT / "userdata", self.repo_cwd / "userdata")
        (self.repo_cwd / "userdata" / "username.txt").write_text("OldName\n", encoding="utf-8")
        (self.repo_cwd / "scripts").mkdir(parents=True)
        shutil.copy2(ROOT / "scripts" / "sync-persona.py", self.repo_cwd / "scripts" / "sync-persona.py")
        env = os.environ.copy()
        env["AKI_REPO_CWD"] = str(self.repo_cwd)
        env["AKI_MCP_NATIVE_STATE"] = str(self.root / "mcp-native.json")
        env["AKI_PROFILE_CONFIG"] = str(self.root / "aki.conf")
        env["AKI_USERNAME"] = "OldName"
        self.server = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "tests" / "serve_fake.py"),
                "--socket",
                str(self.socket),
                "--memory",
                str(self.memory),
                "--writable-state",
                str(self.writable_state),
            ],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self.server.stdout is not None
        ready, _, _ = select.select([self.server.stdout], [], [], 10)
        if not ready:
            self.fail("fake gateway did not become ready")
        line = self.server.stdout.readline().strip()
        if not line.startswith("READY"):
            stderr = self.server.stderr.read() if self.server.stderr else ""
            self.fail(f"fake gateway failed to start: {line}\n{stderr}")

    def tearDown(self) -> None:
        self.server.terminate()
        try:
            self.server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait(timeout=5)
        if self.server.stdout is not None:
            self.server.stdout.close()
        if self.server.stderr is not None:
            self.server.stderr.close()
        self.tempdir.cleanup()

    def run_akictl(
        self,
        *args: str,
        stdin: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["AKI_SOCKET"] = str(self.socket)
        # Never let a CLI test resolve the operator's real ~/.aki/aki.conf.
        env["AKI_CONFIG"] = str(self.root / "aki.conf")
        env.update(extra_env or {})
        return subprocess.run(
            [sys.executable, str(ROOT / "bin" / "akictl"), *args],
            cwd=str(ROOT),
            env=env,
            input=stdin,
            text=True,
            capture_output=True,
            timeout=30,
        )

    def test_akictl_help_and_command_help(self) -> None:
        help_result = self.run_akictl("help")
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("usage: akictl", help_result.stdout)
        self.assertIn("akictl help [command]", help_result.stdout)

        model_help = self.run_akictl("help", "model")
        self.assertEqual(model_help.returncode, 0, model_help.stderr)
        self.assertIn("usage: akictl model", model_help.stdout)
        self.assertIn("--solo", model_help.stdout)

        reasoning_help = self.run_akictl("help", "reasoning")
        self.assertEqual(reasoning_help.returncode, 0, reasoning_help.stderr)
        self.assertIn("usage: akictl reasoning", reasoning_help.stdout)
        self.assertIn("--solo", reasoning_help.stdout)

        compact_help = self.run_akictl("help", "compact")
        self.assertEqual(compact_help.returncode, 0, compact_help.stderr)
        self.assertIn("usage: akictl compact", compact_help.stdout)
        self.assertIn("Keep the newest 40% of messages by count", compact_help.stdout)

        unknown = self.run_akictl("help", "missing")
        self.assertEqual(unknown.returncode, 2)
        self.assertIn("unknown command: missing", unknown.stderr)

        retired = self.run_akictl("reset")
        self.assertEqual(retired.returncode, 2)
        self.assertIn("akictl reset was removed", retired.stderr)

    def test_reasoning_solo_argument_reaches_rpc(self) -> None:
        parser = build_parsers()["reasoning"]
        parsed = parser.parse_args(["set", "low", "--solo"])
        self.assertTrue(parsed.solo)
        self.assertEqual(parsed.reasoning_values, ["low"])

        calls: list[tuple[str, dict[str, object]]] = []

        class Client:
            def call(self, method, params=None, timeout=30.0):
                calls.append((method, dict(params or {})))
                return {}

        _reasoning_call(Client(), ["set", "low"], solo=True)
        _reasoning_call(Client(), ["status", "--solo"])
        self.assertEqual(
            calls,
            [
                ("aki.reasoning.set", {"effort": "low", "solo": True}),
                ("aki.reasoning.get", {"solo": True}),
            ],
        )

    def test_akictl_status_and_writable_management(self) -> None:
        allowed = Path(tempfile.mkdtemp(prefix="akid-cli-allow-", dir=str(Path.home() / ".local" / "share")))
        try:
            status = self.run_akictl("status", "--socket", str(self.socket))
            self.assertEqual(status.returncode, 0, status.stderr)
            status_data = json.loads(status.stdout)
            self.assertIn("sandbox", status_data)

            added = self.run_akictl("allow", str(allowed), "--socket", str(self.socket))
            self.assertEqual(added.returncode, 0, added.stderr)
            added_data = json.loads(added.stdout)
            self.assertTrue(added_data["added"])

            listing = self.run_akictl("allowlist", "--socket", str(self.socket))
            self.assertEqual(listing.returncode, 0, listing.stderr)
            list_data = json.loads(listing.stdout)
            self.assertIn(str(allowed.resolve()), [entry["path"] for entry in list_data["registered"]])

            removed = self.run_akictl("disallow", str(allowed), "--socket", str(self.socket))
            self.assertEqual(removed.returncode, 0, removed.stderr)
            self.assertTrue(json.loads(removed.stdout)["removed"])
        finally:
            shutil.rmtree(allowed, ignore_errors=True)

    def test_akictl_mcp_status_and_local_toggle(self) -> None:
        status = self.run_akictl("mcp", "status", "--socket", str(self.socket))
        self.assertEqual(status.returncode, 0, status.stderr)
        payload = json.loads(status.stdout)
        self.assertIn("local", payload["excluded_servers"])

        enabled = self.run_akictl(
            "mcp", "local", "on", "--socket", str(self.socket)
        )
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        enabled_payload = json.loads(enabled.stdout)
        self.assertTrue(enabled_payload["changed"])
        self.assertNotIn("local", enabled_payload["status"]["excluded_servers"])
        from engine.aki_config import read_mcp_excluded

        state_path = self.root / "mcp-native.json"
        self.assertEqual(read_mcp_excluded(state_path), ())

        disabled = self.run_akictl(
            "mcp", "local", "off", "--socket", str(self.socket)
        )
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        disabled_payload = json.loads(disabled.stdout)
        self.assertTrue(disabled_payload["changed"])
        self.assertIn("local", disabled_payload["status"]["excluded_servers"])
        self.assertEqual(read_mcp_excluded(state_path), ("local",))

    def test_akictl_soft_reset_clears_group_and_solo_conversations(self) -> None:
        conversation_dir = (
            self.root / "backend" / "conversations" / _b64url("default:test-agent")
        )
        solo_dir = (
            self.root
            / "backend"
            / "conversations"
            / _b64url("conversation:solo-test-agent")
        )
        for directory, conversation_id in (
            (conversation_dir, "default"),
            (solo_dir, "solo-test-agent"),
        ):
            directory.mkdir(parents=True)
            (directory / "conversation.json").write_text(
                json.dumps(
                    {
                        "id": conversation_id,
                        "agent_id": "test-agent",
                        "archived": False,
                        "archived_at": None,
                        "created_at": "2026-01-01T00:00:00Z",
                        "updated_at": "2026-01-01T00:00:00Z",
                        "last_message_at": "2026-01-01T00:00:00Z",
                        "summary": None,
                        "in_context_message_ids": ["m1"],
                    }
                ),
                encoding="utf-8",
            )
            (directory / "messages.jsonl").write_text(
                '{"message":"old"}\n', encoding="utf-8"
            )
        env = {"HOME": str(self.cli_home)}
        result = self.run_akictl(
            "soft_reset", "Aki", "--socket", str(self.socket), extra_env=env
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertTrue(data["backend_ready"])
        self.assertEqual(data["conversation_id"], "default")
        self.assertEqual(data["mode"], "group")
        self.assertEqual((conversation_dir / "messages.jsonl").read_bytes(), b"")
        self.assertEqual((solo_dir / "messages.jsonl").read_text(), '{"message":"old"}\n')
        self.assertTrue((self.root / "backups").is_dir())

        solo = self.run_akictl(
            "soft_reset",
            "Aki",
            "--solo",
            "--socket",
            str(self.socket),
            extra_env=env,
        )
        self.assertEqual(solo.returncode, 0, solo.stderr)
        solo_data = json.loads(solo.stdout)
        self.assertEqual(solo_data["conversation_id"], "solo-test-agent")
        self.assertEqual(solo_data["mode"], "solo")
        self.assertEqual((solo_dir / "messages.jsonl").read_bytes(), b"")

    def test_soft_reset_agent_name_supports_profile_and_alias(self) -> None:
        profile, config = _agent_target("aki", home=self.cli_home)
        self.assertEqual(profile, "aki")
        self.assertEqual(config.agent_id, "test-agent")
        alias_profile, _alias_config = _agent_target("秋", home=self.cli_home)
        self.assertEqual(alias_profile, "aki")

    def test_akictl_username_get_and_set(self) -> None:
        (self.memory / "human.md").write_text(
            "---\nname: Human\ndescription: test human\n---\nHuman profile.\n",
            encoding="utf-8",
        )
        conversation_dir = (
            self.root / "backend" / "conversations" / _b64url("default:test-agent")
        )
        conversation_dir.mkdir(parents=True)
        (conversation_dir / "system-prompt.json").write_text(
            json.dumps(
                {
                    "content": (
                        "<human>\n<description>old human</description>\nold\n</human>\n\n"
                        "<memory-policy>\n<description>old policy</description>\nold OldName\n</memory-policy>\n\n"
                        "<persona>\n<description>old persona</description>\nold OldName\n</persona>\n\n"
                        "<memory>\n# Memory\nold\n</memory>"
                    ),
                    "coreMemory": (
                        "<human>\n<description>old human</description>\nold\n</human>\n\n"
                        "<memory-policy>\n<description>old policy</description>\nold OldName\n</memory-policy>\n\n"
                        "<persona>\n<description>old persona</description>\nold OldName\n</persona>\n"
                    ),
                    "compiledAt": "2026-01-01T00:00:00Z",
                    "rawSystemHash": "test",
                    "memfsRevision": "old",
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-q", str(self.memory)], check=True)
        subprocess.run(["git", "-C", str(self.memory), "config", "user.name", "test"], check=True)
        subprocess.run(
            ["git", "-C", str(self.memory), "config", "user.email", "test@example.com"],
            check=True,
        )

        before = self.run_akictl("username", "--socket", str(self.socket))
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertEqual(json.loads(before.stdout)["username"], "OldName")

        changed = self.run_akictl("set-username", "Master", "--socket", str(self.socket))
        self.assertEqual(changed.returncode, 0, changed.stderr)
        data = json.loads(changed.stdout)
        self.assertEqual(data["username"], "Master")
        self.assertTrue(data["changed"])
        self.assertTrue(data["recompiled"])

        after = self.run_akictl("username", "--socket", str(self.socket))
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(json.loads(after.stdout)["username"], "Master")
        self.assertIn("Master", (self.memory / "persona.md").read_text(encoding="utf-8"))

        recompiled = self.run_akictl("recompile", "--socket", str(self.socket))
        self.assertEqual(recompiled.returncode, 0, recompiled.stderr)
        self.assertTrue(json.loads(recompiled.stdout)["recompiled"])
        self.assertIn(
            "username = Master",
            (self.root / "aki.conf").read_text(encoding="utf-8"),
        )
        self.assertEqual(
            (self.repo_cwd / "userdata" / "username.txt").read_text(encoding="utf-8"),
            "OldName\n",
        )

    def test_akictl_mqtt_status_uses_local_default(self) -> None:
        result = self.run_akictl("mqtt", "--socket", str(self.socket))
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertFalse(data["enabled"])
        self.assertEqual(data["host"], "127.0.0.1")
        self.assertEqual(data["port"], 1883)

    def test_akictl_trigger_status_and_toggle(self) -> None:
        conf_path = self.root / "aki.conf"
        conf_path.write_text(template_text("test-agent"), encoding="utf-8")

        trigger_help = self.run_akictl("help", "trigger")
        self.assertEqual(trigger_help.returncode, 0, trigger_help.stderr)
        self.assertIn("usage: akictl trigger", trigger_help.stdout)
        self.assertIn("work", trigger_help.stdout)
        self.assertIn("return", trigger_help.stdout)
        self.assertIn("late_night", trigger_help.stdout)

        initial = self.run_akictl("trigger", "--socket", str(self.socket))
        self.assertEqual(initial.returncode, 0, initial.stderr)
        initial_data = json.loads(initial.stdout)
        self.assertEqual(
            initial_data["triggers"],
            {"work": False, "return": False, "late_night": False},
        )

        status_cmd = self.run_akictl(
            "trigger", "status", "--socket", str(self.socket)
        )
        self.assertEqual(status_cmd.returncode, 0, status_cmd.stderr)
        self.assertEqual(
            json.loads(status_cmd.stdout)["triggers"],
            {"work": False, "return": False, "late_night": False},
        )

        work_on = self.run_akictl(
            "trigger", "work", "on", "--socket", str(self.socket)
        )
        self.assertEqual(work_on.returncode, 0, work_on.stderr)
        self.assertTrue(json.loads(work_on.stdout)["changed"])

        ret_on = self.run_akictl(
            "trigger", "return", "on", "--socket", str(self.socket)
        )
        self.assertEqual(ret_on.returncode, 0, ret_on.stderr)
        self.assertTrue(json.loads(ret_on.stdout)["changed"])

        night_on = self.run_akictl(
            "trigger", "late-night", "on", "--socket", str(self.socket)
        )
        self.assertEqual(night_on.returncode, 0, night_on.stderr)
        night_data = json.loads(night_on.stdout)
        self.assertTrue(night_data["changed"])
        self.assertEqual(
            night_data["triggers"],
            {"work": True, "return": True, "late_night": True},
        )

        loaded_on = load_config(conf_path)
        self.assertTrue(loaded_on.presence_work_enabled)
        self.assertTrue(loaded_on.presence_return_enabled)
        self.assertTrue(loaded_on.presence_late_night_enabled)

        all_off = self.run_akictl(
            "trigger", "all", "off", "--socket", str(self.socket)
        )
        self.assertEqual(all_off.returncode, 0, all_off.stderr)
        all_off_data = json.loads(all_off.stdout)
        self.assertTrue(all_off_data["changed"])
        self.assertEqual(
            all_off_data["triggers"],
            {"work": False, "return": False, "late_night": False},
        )

        loaded_off = load_config(conf_path)
        self.assertFalse(loaded_off.presence_work_enabled)
        self.assertFalse(loaded_off.presence_return_enabled)
        self.assertFalse(loaded_off.presence_late_night_enabled)

        set_alias = self.run_akictl(
            "trigger", "set", "work", "on", "--socket", str(self.socket)
        )
        self.assertEqual(set_alias.returncode, 0, set_alias.stderr)
        self.assertEqual(
            json.loads(set_alias.stdout)["triggers"],
            {"work": True, "return": False, "late_night": False},
        )

        wrong_profile = self.run_akictl("fuyu", "trigger", "status")
        self.assertEqual(wrong_profile.returncode, 2)
        self.assertIn("aki profile", wrong_profile.stderr)

        bad_trigger = self.run_akictl(
            "trigger", "unknown", "on", "--socket", str(self.socket)
        )
        self.assertEqual(bad_trigger.returncode, 1)
        self.assertIn("usage:", bad_trigger.stderr)

        bad_state = self.run_akictl(
            "trigger", "work", "maybe", "--socket", str(self.socket)
        )
        self.assertEqual(bad_state.returncode, 1)
        self.assertIn("usage:", bad_state.stderr)


if __name__ == "__main__":
    unittest.main()
