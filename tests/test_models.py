"""Model discovery, routing and shared chat selection contracts (no GPU needed)."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("dashboard", Path(__file__).resolve().parents[1] / "hermes-dashboard-server.py")
dashboard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dashboard)


class ModelTests(unittest.TestCase):
    def setUp(self):
        # Ollama was removed (02.12.2026): Strata is the only engine, "off" frees the GPU.
        self.state = {"online": True, "engine": {"active": None, "state": "none"}}
        self.handler = object.__new__(dashboard.Handler)
        self.handler.headers = {}
        self.proxied = []
        self.errors = []
        self.handler._proxy = lambda *a, **kw: self.proxied.append((a, kw))
        self.handler._err = lambda *a: self.errors.append(a)

    def send(self, model=""):
        with patch.object(dashboard, "_snap", return_value=self.state):
            self.handler._chat(json.dumps({"model": model, "messages": [], "stream": True}).encode())

    def test_no_engine_never_reaches_upstream(self):
        self.send("anything")
        self.assertEqual(self.errors[0][0], 503)
        self.assertFalse(self.proxied)

    def test_no_engine_has_no_model_catalog(self):
        with self.assertRaises(ValueError):
            dashboard.installed_models(self.state)

    def test_engine_change_does_not_silently_use_another_model(self):
        self.handler.headers = {"X-Chat-Model": "qwen3.8-flash-next-q2_0", "X-Chat-Engine": "strata"}
        self.send()
        self.assertEqual(self.errors[0][0], 409)
        self.assertFalse(self.proxied)

    def test_agent_uses_strata_when_it_runs(self):
        self.state["engine"] = {"active": "strata", "state": "idle", "model": "qwen3.8-flash-next-q2_0"}
        self.handler.headers = {"X-Chat-Target": "agent"}
        with patch.object(dashboard, "AGENT_URL", "http://agent"):
            self.send()
        body = json.loads(self.proxied[0][0][2])
        self.assertEqual((body["model"], body["provider"]), ("strata", dashboard.AGENT_PROVIDER_STRATA))

    def test_asleep_agent_keeps_its_default(self):
        self.state["online"] = False
        self.handler.headers = {"X-Chat-Target": "agent"}
        with patch.object(dashboard, "AGENT_URL", "http://agent"):
            self.send()
        body = json.loads(self.proxied[0][0][2])
        self.assertEqual(body["model"], "hermes-agent")
        self.assertNotIn("provider", body)

    def test_shared_history_keeps_selection(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(dashboard, "CHATS_DIR", directory):
            dashboard.chat_put("model-test", {"messages": [{"role": "user", "text": "test"}], "model": "unloaded:8b"})
            dashboard.chat_put("model-test", {"title": "Renamed"})
            self.assertEqual(dashboard.chat_get("model-test")["model"], "unloaded:8b")

    def test_strata_catalog_keeps_both_variants_and_active_default(self):
        self.state["engine"] = {"active": "strata", "state": "loading", "model": "qwen3.8-flash-next-q2_0"}
        self.state["strata_models"] = dashboard.strata_models({"strata_installed_q2_0": "1", "strata_installed_coder_iq1_m": "1"})
        result = dashboard.installed_models(self.state)
        self.assertEqual(result["default"], "qwen3.8-flash-next-q2_0")
        self.assertEqual(result["state"], "loading")
        self.assertEqual(len(result["data"]), 2)

    def test_strata_inventory_excludes_missing_variants(self):
        models = dashboard.strata_models({"strata_installed_coder_iq1_m": "1"})
        self.assertEqual([m["id"] for m in models], ["qwen3.8-flash-next-coder-iq1_m"])

    def test_stale_strata_selection_never_reaches_current_model(self):
        self.state["engine"] = {"active": "strata", "state": "idle", "model": "qwen3.8-flash-next-q2_0"}
        self.handler.headers = {"X-Chat-Model": "qwen3.8-flash-next-coder-iq1_m", "X-Chat-Engine": "strata"}
        self.send()
        self.assertEqual(self.errors[0][0], 409)
        self.assertFalse(self.proxied)

    def test_stale_strata_body_selection_is_rejected(self):
        self.state["engine"] = {"active": "strata", "state": "idle", "model": "qwen3.8-flash-next-q2_0"}
        self.send("qwen3.8-flash-next-coder-iq1_m")
        self.assertEqual(self.errors[0][0], 409)
        self.assertFalse(self.proxied)

    def test_active_strata_id_reaches_upstream(self):
        self.state["engine"] = {"active": "strata", "state": "idle", "model": "qwen3.8-flash-next-q2_0"}
        self.handler.headers = {"X-Chat-Model": "qwen3.8-flash-next-q2_0", "X-Chat-Engine": "strata"}
        with patch.object(dashboard, "STRATA_URL", "http://strata"):
            self.send("qwen3.8-flash-next-q2_0")
        self.assertEqual(json.loads(self.proxied[0][0][2])["model"], "qwen3.8-flash-next-q2_0")

    def test_switch_uses_allowlisted_variant_and_rejects_unknown_model(self):
        with patch.object(dashboard, "pc_os", return_value="linux"), \
             patch.object(dashboard.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "ok"
            self.assertTrue(dashboard.engine_action("strata", "qwen3.8-flash-next-q2_0")[0])
            self.assertEqual(run.call_args.args[0][-1], "/usr/local/bin/llm-engine strata q2_0")
            run.reset_mock()
            self.assertFalse(dashboard.engine_action("strata", "not-installed")[0])
            self.assertFalse(dashboard.engine_action("ollama")[0])
            self.assertFalse(dashboard.engine_action("off", "qwen3.8-flash-next-q2_0")[0])
            run.assert_not_called()
            self.assertTrue(dashboard.engine_action("off")[0])
            self.assertEqual(run.call_args.args[0][-1], "/usr/local/bin/llm-engine off")


if __name__ == "__main__":
    unittest.main()
