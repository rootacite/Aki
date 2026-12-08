from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from engine.aki_config import (
    ConfigError,
    atomic_write,
    ensure_config,
    load_config,
    parse_upstream_proxy,
    set_key,
    template_text,
)
from engine.letta_llm import render_provider_mod


class AkiConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.path = self.root / "aki.conf"

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_solo_backend_defaults_and_validation(self) -> None:
        atomic_write(self.path, template_text())
        set_key(self.path, "proxy", "token", "loopback-token")
        config = load_config(self.path)
        self.assertFalse(config.solo_backend.configured)
        self.assertEqual(config.solo_backend.endpoint, "")
        self.assertEqual(config.solo_backend.startup_timeout, 300)
        self.assertEqual(config.solo_backend.idle_timeout, 900)
        self.assertEqual(config.solo_compaction_ratio, 0.85)
        set_key(
            self.path,
            "solo",
            "startup_script",
            "llama-server --host 0.0.0.0 --port 10000 -m /tmp/model.gguf",
        )
        config = load_config(self.path)
        self.assertTrue(config.solo_backend.configured)
        self.assertEqual(
            config.solo_backend.endpoint, "http://127.0.0.1:10000/v1"
        )
        set_key(self.path, "solo", "endpoint", "http://127.0.0.1:10001/v1")
        self.assertEqual(
            load_config(self.path).solo_backend.endpoint,
            "http://127.0.0.1:10001/v1",
        )
        set_key(self.path, "solo", "compaction_ratio", "1.5")
        with self.assertRaises(ConfigError):
            load_config(self.path)
        set_key(self.path, "solo", "compaction_ratio", "0.85")
        set_key(self.path, "solo", "model", "deepseek-flash")
        config = load_config(self.path)
        self.assertEqual(config.solo_model, "deepseek-flash")
        set_key(self.path, "model.deepseek-flash", "local", "true")
        self.assertIs(load_config(self.path).solo_route.local, True)
        set_key(self.path, "model.deepseek-flash", "local", "false")
        self.assertIs(load_config(self.path).solo_route.local, False)
        set_key(self.path, "solo", "model", "missing-model")
        with self.assertRaises(ConfigError):
            load_config(self.path)

    def test_empty_api_key_disables_model(self) -> None:
        atomic_write(self.path, template_text())
        set_key(self.path, "proxy", "token", "loopback-token")
        config = load_config(self.path)
        self.assertEqual(config.enabled_models, ())
        self.assertEqual(config.upstream_proxy, "http://192.168.3.2:7890")
        self.assertIn("deepseek-flash", {model.model_id for model in config.models})

    def test_profile_templates_do_not_pin_extra_body(self) -> None:
        for profile in ("aki", "fuyu", "haru", "natsu"):
            with self.subTest(profile=profile):
                atomic_write(self.path, template_text(profile=profile))
                config = load_config(self.path, profile=profile)
                self.assertTrue(config.models)
                for route in config.models:
                    self.assertEqual(route.extra_body, {})

    def test_only_natsu_template_defaults_to_mention_only(self) -> None:
        for profile in ("aki", "fuyu", "haru"):
            with self.subTest(profile=profile):
                atomic_write(self.path, template_text(profile=profile))
                self.assertFalse(
                    load_config(self.path, profile=profile).channel_mention_only
                )
        atomic_write(self.path, template_text(profile="natsu"))
        self.assertTrue(
            load_config(self.path, profile="natsu").channel_mention_only
        )

    def test_upstream_proxy_can_be_cleared(self) -> None:
        self.assertEqual(parse_upstream_proxy(""), "")
        self.assertEqual(parse_upstream_proxy("http://192.168.4.1:7890"), "http://192.168.4.1:7890")
        with self.assertRaises(ConfigError):
            parse_upstream_proxy("socks5://127.0.0.1:1080")

    def test_upstream_proxy_priority_list(self) -> None:
        self.assertEqual(
            parse_upstream_proxy(
                " http://192.168.50.100:7890 ; http://192.168.3.2:7890 "
            ),
            "http://192.168.50.100:7890;http://192.168.3.2:7890",
        )
        with self.assertRaises(ConfigError):
            parse_upstream_proxy(
                "http://192.168.50.100:7890;socks5://192.168.3.2:7890"
            )
        atomic_write(self.path, template_text())
        set_key(
            self.path,
            "proxy",
            "upstream_proxy",
            "http://192.168.50.100:7890;http://192.168.3.2:7890",
        )
        self.assertEqual(
            load_config(self.path).upstream_proxy,
            "http://192.168.50.100:7890;http://192.168.3.2:7890",
        )

    def test_content_filter_retry_defaults_and_override(self) -> None:
        atomic_write(self.path, template_text())
        config = load_config(self.path)
        route = next(model for model in config.models if model.model_id == "gemini-2.5-flash")
        self.assertEqual(route.content_filter_retry, 1)
        self.assertEqual(route.content_filter_retry_budget_s, 240.0)
        self.assertEqual(route.content_filter_retry_buffer_limit, 32 * 1024 * 1024)
        self.assertEqual(route.content_filter_evidence_dir, "")
        self.assertEqual(route.content_filter_evidence_max_bytes, 256 * 1024 * 1024)
        set_key(self.path, "model.gemini-2.5-flash", "content_filter_retry", "5")
        set_key(
            self.path,
            "model.gemini-2.5-flash",
            "content_filter_evidence_dir",
            "~/.aki/evidence/content-filter",
        )
        config = load_config(self.path)
        route = next(model for model in config.models if model.model_id == "gemini-2.5-flash")
        other = next(model for model in config.models if model.model_id == "deepseek-flash")
        self.assertEqual(route.content_filter_retry, 5)
        self.assertEqual(other.content_filter_retry, 1)
        self.assertEqual(
            route.content_filter_evidence_dir, "~/.aki/evidence/content-filter"
        )
        set_key(self.path, "model.gemini-2.5-flash", "content_filter_retry", "11")
        with self.assertRaises(ConfigError):
            load_config(self.path)

    def test_late_night_trigger_defaults_off_and_can_be_enabled(self) -> None:
        atomic_write(self.path, template_text())
        self.assertFalse(load_config(self.path).presence_late_night_enabled)
        set_key(self.path, "presence", "late_night", "true")
        self.assertTrue(load_config(self.path).presence_late_night_enabled)
        set_key(self.path, "presence", "late_night", "maybe")
        with self.assertRaises(ConfigError):
            load_config(self.path)

    def test_presence_triggers_default_off_and_validate(self) -> None:
        atomic_write(self.path, template_text())
        cfg = load_config(self.path)
        self.assertFalse(cfg.presence_work_enabled)
        self.assertFalse(cfg.presence_return_enabled)
        self.assertFalse(cfg.presence_late_night_enabled)

        for key in ("work", "return", "late_night"):
            set_key(self.path, "presence", key, "true")
        enabled = load_config(self.path)
        self.assertTrue(enabled.presence_work_enabled)
        self.assertTrue(enabled.presence_return_enabled)
        self.assertTrue(enabled.presence_late_night_enabled)

        for key in ("work", "return", "late_night"):
            atomic_write(self.path, template_text())
            set_key(self.path, "presence", key, "invalid")
            with self.assertRaises(ConfigError):
                load_config(self.path)

    def test_listen_must_be_loopback(self) -> None:
        atomic_write(self.path, template_text())
        set_key(self.path, "proxy", "listen", "0.0.0.0:7721")
        with self.assertRaises(ConfigError):
            load_config(self.path)

    def test_added_model_appears_in_routes_and_mod(self) -> None:
        atomic_write(self.path, template_text())
        set_key(self.path, "proxy", "token", "loopback-token")
        set_key(self.path, "upstream.deepseek", "api_key", "deepseek-secret")
        text = self.path.read_text(encoding="utf-8")
        text += (
            "\n[model.deepseek-reasoner]\n"
            "upstream = deepseek\n"
            "upstream_model = deepseek-reasoner\n"
            "api = openai-completions\n"
            "path = /chat/completions\n"
            "context_window = 1000\n"
            "max_tokens = 100\n"
            "input = text\n"
        )
        atomic_write(self.path, text)
        config = load_config(self.path)
        ids = [model.model_id for model in config.enabled_models]
        self.assertIn("deepseek-flash", ids)
        self.assertIn("deepseek-reasoner", ids)
        mod = render_provider_mod(config)
        self.assertIn("deepseek-reasoner", mod)
        self.assertIn("thinkingFormat", mod)
        self.assertNotIn("grok-4.7", mod)
        self.assertNotIn("gemini-3.8-flash", mod)
        set_key(self.path, "upstream.openrouter", "api_key", "openrouter-secret")
        routed = load_config(self.path)
        gemini = next(model for model in routed.enabled_models if model.model_id == "gemini-3.8-flash")
        self.assertEqual(gemini.upstream_model, "google/gemini-3.8-flash")
        self.assertEqual(gemini.url, "https://openrouter.ai/api/v1/chat/completions")
        gemini_mod = render_provider_mod(routed)
        self.assertIn('"thinkingFormat": "openrouter"', gemini_mod)
        self.assertIn("gemini-3.8-flash", gemini_mod)

    def test_local_upstream_can_bypass_global_proxy(self) -> None:
        atomic_write(self.path, template_text())
        set_key(self.path, "proxy", "token", "loopback-token")
        text = self.path.read_text(encoding="utf-8")
        text += (
            "\n[upstream.local-llama]\n"
            "base_url = http://127.0.0.1:10001/v1\n"
            "api_key = local\n"
            "use_proxy = false\n"
            "\n[model.gemma-local]\n"
            "upstream = local-llama\n"
            "upstream_model = gemma.gguf\n"
            "api = openai-completions\n"
            "path = /chat/completions\n"
            "context_window = 256000\n"
            "max_tokens = 32768\n"
            "input = text\n"
        )
        atomic_write(self.path, text)
        config = load_config(self.path)
        local = next(model for model in config.enabled_models if model.model_id == "gemma-local")
        self.assertEqual(local.context_window, 256_000)
        self.assertFalse(local.use_proxy)
        self.assertEqual(local.url, "http://127.0.0.1:10001/v1/chat/completions")
        self.assertIn('"maxTokensField": "max_tokens"', render_provider_mod(config))

    def test_grok_oauth_upstream_needs_no_static_key(self) -> None:
        atomic_write(self.path, template_text())
        set_key(self.path, "proxy", "token", "loopback-token")
        text = self.path.read_text(encoding="utf-8")
        text += (
            "\n[upstream.xai]\n"
            "base_url = https://cli-chat-proxy.grok.com/v1\n"
            "auth = grok-oauth\n"
            "\n[model.grok-4.6]\n"
            "upstream = xai\n"
            "upstream_model = grok-4.6\n"
            "api = openai-responses\n"
            "path = /responses\n"
            "context_window = 500000\n"
            "max_tokens = 65536\n"
            "input = text,image\n"
        )
        atomic_write(self.path, text)
        config = load_config(self.path)
        route = next(model for model in config.enabled_models if model.model_id == "grok-4.6")
        self.assertEqual(route.auth, "grok-oauth")
        self.assertEqual(route.api_key, "")
        self.assertEqual(route.context_window, 500_000)
        self.assertEqual(route.url, "https://cli-chat-proxy.grok.com/v1/responses")
        self.assertIn('"id": "grok-4.6"', render_provider_mod(config))

    def test_unknown_auth_provider_is_rejected(self) -> None:
        atomic_write(self.path, template_text())
        text = self.path.read_text(encoding="utf-8")
        text += (
            "\n[upstream.bad]\n"
            "base_url = https://example.test/v1\n"
            "auth = magic\n"
        )
        atomic_write(self.path, text)
        with self.assertRaises(ConfigError):
            load_config(self.path)

    def test_legacy_files_move_and_line_edit_keeps_secrets(self) -> None:
        legacy = self.root / "share"
        legacy.mkdir()
        (legacy / "mqtt.json").write_text(
            json.dumps({"host": "10.1.1.1", "port": 1884}), encoding="utf-8"
        )
        (legacy / "writable-dirs.json").write_text(
            json.dumps({"revision": 3, "roots": [{"path": "/tmp/projects"}]}),
            encoding="utf-8",
        )
        (legacy / "mcp-native.json").write_text(
            json.dumps({"excluded": ["local", "demo"]}), encoding="utf-8"
        )
        config = ensure_config(self.path, migrate_from=legacy)
        self.assertEqual(config.mqtt_host, "10.1.1.1")
        self.assertEqual(config.mqtt_port, 1884)
        self.assertEqual(config.writable_dirs, ("/tmp/projects",))
        self.assertEqual(config.writable_revision, 3)
        self.assertEqual(config.mcp_excluded, ("local", "demo"))
        self.assertTrue(config.proxy_token)
        self.assertFalse((legacy / "mqtt.json").exists())
        self.assertTrue((self.root / "migrated" / "mqtt.json").exists())

        set_key(self.path, "upstream.deepseek", "api_key", "deepseek-secret")
        before = self.path.read_text(encoding="utf-8")
        self.assertIn("# 多行，一行一个目录。akictl allow / disallow 只改这一键。", before)
        set_key(self.path, "writable", "dirs", "/tmp/one\n/tmp/two")
        after = self.path.read_text(encoding="utf-8")
        self.assertIn("api_key = deepseek-secret", after)
        self.assertIn("# 多行，一行一个目录。akictl allow / disallow 只改这一键。", after)
        reloaded = load_config(self.path)
        self.assertEqual(reloaded.writable_dirs, ("/tmp/one", "/tmp/two"))
        self.assertEqual(reloaded.upstreams["deepseek"].api_key, "deepseek-secret")


if __name__ == "__main__":
    unittest.main()
