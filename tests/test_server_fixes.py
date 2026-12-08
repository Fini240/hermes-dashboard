"""Audit fixes: sensor parsing, request gate, CPU delta resets, prompt handling (no PC needed)."""
import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("dashboard", Path(__file__).resolve().parents[1] / "hermes-dashboard-server.py")
dashboard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dashboard)

TAIL = "100.91.75.45"      # a tailnet client
LAN = "192.168.178.50"     # home Wi-Fi, no Tailscale


class NumTests(unittest.TestCase):
    def test_missing_and_empty_are_none(self):
        self.assertIsNone(dashboard._num({}, "x"))
        self.assertIsNone(dashboard._num({"x": ""}, "x"))
        self.assertIsNone(dashboard._num({"x": "  "}, "x"))
        self.assertIsNone(dashboard._num(None, "x"))

    def test_garbage_is_none(self):
        for v in ("abc", "12abc", "nan", "inf", None, [1]):
            self.assertIsNone(dashboard._num({"x": v}, "x"), v)

    def test_numbers_and_scale(self):
        self.assertEqual(dashboard._num({"x": "0"}, "x"), 0)          # a real zero stays zero
        self.assertEqual(dashboard._num({"x": "42"}, "x"), 42)
        self.assertIsInstance(dashboard._num({"x": "42"}, "x"), int)
        self.assertEqual(dashboard._num({"x": "12.5"}, "x"), 12.5)
        self.assertEqual(dashboard._num({"x": "50000"}, "x", 1000), 50.0)
        self.assertEqual(dashboard._num({"x": "28000000"}, "x", 1e6), 28.0)


class PcStatsTests(unittest.TestCase):
    PROBE = {"_os": "linux", "gpu_busy": "12.4", "vram_used": "2187538432", "vram_total": "12868124672",
             "gpu_temp_edge": "47000", "gpu_temp_junction": "50000", "gpu_temp_junction_crit": "110000",
             "gpu_temp_mem": "58000", "gpu_power": "28000000", "gpu_power_cap": "211000000",
             "gpu_fan": "0", "gpu_fan_max": "3300", "pcie_speed": "8", "pcie_width": "16",
             "pcie_max_speed": "8", "pcie_max_width": "16", "mem_total": "49220572", "mem_avail": "43315312",
             "cpu_temp": "44750", "cpu_freq": "3845685", "cpu_freq_max": "4204630", "ncpu": "16",
             "load": "0.85", "uptime": "3241"}

    def test_full_probe(self):
        p = dashboard.pc_stats(self.PROBE, 40.0, 10.0)
        self.assertEqual(p["temp"], 50.0)            # junction, not the hottest (mem) and not edge
        self.assertEqual(p["temp_mem"], 58.0)
        self.assertEqual(p["temp_edge"], 47.0)
        self.assertEqual(p["temp_crit"], 110.0)
        self.assertEqual(p["busy"], 12.4)
        self.assertEqual(p["fan"], 0)
        self.assertAlmostEqual(p["cpu_freq_max"], 4.20463)
        self.assertEqual(p["pcie_link"], "Gen3 x16 · 8 GT/s")
        self.assertEqual((p["pcie_gen"], p["pcie_gen_max"], p["pcie_width"]), (3, 3, 16))
        self.assertAlmostEqual(p["total_watts"], (40 + 28 + dashboard.SYSTEM_OVERHEAD_W) / dashboard.PSU_EFFICIENCY)
        self.assertAlmostEqual(p["ram_pct"], 100 * (49220572 - 43315312) / 49220572)

    def test_empty_probe_gives_none_not_zero(self):
        p = dashboard.pc_stats({"_os": "windows", "gpu_power": "", "gpu_temp_junction": ""}, None, None)
        for k in ("busy", "temp", "temp_mem", "power", "power_cap", "fan", "cpu_temp", "cpu_freq",
                  "cpu_freq_max", "mem_used", "ram_pct", "load", "total_watts", "pcie_link", "vram_total"):
            self.assertIsNone(p[k], k)

    def test_unlabelled_temps_fall_back_to_hottest(self):
        j, mem, edge, crit = dashboard.gpu_temps({"gpu_temp_temp1": "40000", "gpu_temp_temp2": "71000"})
        self.assertEqual((j, mem, edge, crit), (71.0, None, None, None))

    def test_hardware_block_keys(self):
        hw = dashboard.hardware(dashboard.pc_stats(self.PROBE, None, None))
        self.assertEqual(hw["gpu_temp"], 50.0)
        self.assertEqual(hw["gpu_mem_temp"], 58.0)
        self.assertEqual(hw["gpu_pcie_gen"], 3)
        self.assertEqual(hw["gpu_pcie_width"], 16)
        self.assertIsNone(hw["gpu_pcie_rx_mb"])      # amdgpu has no throughput counter
        self.assertIsNone(hw["total_watts"])         # no CPU watts yet -> no estimate


class GateTests(unittest.TestCase):
    def allowed(self, method, path, headers=None, ip=TAIL):
        return dashboard._request_allowed(method, path, headers or {}, ip)

    def test_controls_are_tailnet_only(self):
        for path in ("api/power", "api/engine", "api/display", "api/rgb", "api/rgbauto", "slots", "props",
                     "v1/chat/completions", "api/chats/x"):
            self.assertEqual(self.allowed("POST", path, {"Host": "192.168.178.164:8765"}, LAN)[0], 403, path)
        self.assertEqual(self.allowed("GET", "props", {}, LAN)[0], 403)

    def test_wake_stays_open(self):
        self.assertIsNone(self.allowed("POST", "api/wake", {"Host": "192.168.178.164:8765",
                                                            "Content-Length": "0"}, LAN))

    def test_relay_server_to_server(self):
        # wake_via_relay_dashboard: urllib POST, empty body, no Origin, Host = the relay's IP
        self.assertIsNone(self.allowed("POST", "api/wake", {"Host": "100.123.82.82:8765", "Content-Length": "0",
                                                            "Content-Type": "application/x-www-form-urlencoded"}))

    def test_plain_gets_unaffected(self):
        self.assertIsNone(self.allowed("GET", "api/stats", {"Host": "evil.example.com"}, LAN))
        self.assertIsNone(self.allowed("GET", "metrics", {}, LAN))

    def test_host_names(self):
        for host in ("100.123.82.82:8765", "localhost:8765", "zimaos:8765", "zimaos.tailff2e9e.ts.net",
                     "[::1]:8765", "127.0.0.1"):
            self.assertIsNone(self.allowed("POST", "api/power", {"Host": host}), host)
        self.assertEqual(self.allowed("POST", "api/power", {"Host": "rebind.evil.com:8765"})[0], 403)
        with patch.object(dashboard, "ALLOWED_HOSTS", {"dash.example.org"}):
            self.assertIsNone(self.allowed("POST", "api/power", {"Host": "dash.example.org"}))

    def test_origin(self):
        h = {"Host": "100.123.82.82:8765"}
        self.assertIsNone(self.allowed("POST", "api/power", dict(h, Origin="http://100.123.82.82:8765")))
        self.assertEqual(self.allowed("POST", "api/power", dict(h, Origin="https://evil.com"))[0], 403)
        self.assertEqual(self.allowed("POST", "api/power", dict(h, Origin="null"))[0], 403)
        self.assertEqual(self.allowed("POST", "api/wake", dict(h, Origin="http://100.123.82.82:9999"))[0], 403)
        # scheme-agnostic, default ports ignored (tailscale serve https in front)
        ts = {"Host": "zimaos.tailff2e9e.ts.net", "Origin": "https://zimaos.tailff2e9e.ts.net"}
        self.assertIsNone(self.allowed("POST", "api/power", ts))
        # behind a local proxy that rewrote Host, X-Forwarded-Host counts — but only from loopback
        fwd = {"Host": "127.0.0.1:8765", "X-Forwarded-Host": "zimaos.tailff2e9e.ts.net",
               "Origin": "https://zimaos.tailff2e9e.ts.net"}
        self.assertIsNone(self.allowed("POST", "api/power", fwd, "127.0.0.1"))
        self.assertEqual(self.allowed("POST", "api/power", fwd, TAIL)[0], 403)

    def test_body_rules(self):
        h = {"Host": "localhost:8765"}
        self.assertEqual(self.allowed("POST", "api/power", dict(h, **{"Content-Length": "5",
                                                                      "Content-Type": "text/plain"}))[0], 415)
        self.assertIsNone(self.allowed("POST", "api/power", dict(h, **{"Content-Length": "5",
                                       "Content-Type": "application/json; charset=utf-8"})))
        self.assertEqual(self.allowed("POST", "api/power", dict(h, **{"Content-Length": "-1"}))[0], 400)
        self.assertEqual(self.allowed("POST", "api/power", dict(h, **{"Content-Length": "abc"}))[0], 400)
        big = str(dashboard.MAX_BODY + 1)
        self.assertEqual(self.allowed("PUT", "api/chats/x", dict(h, **{"Content-Length": big,
                                      "Content-Type": "application/json"}))[0], 413)

    def test_put_delete_tailnet_only(self):
        self.assertEqual(self.allowed("PUT", "api/chats/x", {}, LAN)[0], 403)
        self.assertEqual(self.allowed("DELETE", "api/chats/x", {}, LAN)[0], 403)
        self.assertIsNone(self.allowed("DELETE", "api/chats/x", {"Host": "localhost"}))


class NetRateTests(unittest.TestCase):
    def st(self, rx, tx, ns, uptime=1000, os_="linux", wall=100.0):
        pc = {"_os": os_, "uptime": str(uptime), "now_ns": str(ns), "net_rx": str(rx), "net_tx": str(tx)}
        return dashboard.cpu_deltas(None, pc, wall, 6)[2]

    def test_rate_from_pc_clock(self):
        a = self.st(1_000_000, 500_000, 10_000_000_000)
        b = self.st(9_000_000, 700_000, 12_000_000_000, wall=103.0)
        self.assertEqual(dashboard.net_rates(a, b, 6), (4_000_000.0, 100_000.0))

    def test_resets(self):
        a = self.st(1_000_000, 500_000, 10_000_000_000)
        self.assertEqual(dashboard.net_rates(None, a, 6), (None, None))
        self.assertEqual(dashboard.net_rates(a, self.st(2, 2, 11_000_000_000, uptime=5, wall=101.0), 6), (None, None))
        self.assertEqual(dashboard.net_rates(a, self.st(2_000_000, 600_000, 11_000_000_000, wall=120.0), 6), (None, None))
        self.assertEqual(dashboard.net_rates(a, self.st(10, 600_000, 11_000_000_000, wall=101.0), 6), (None, 100_000.0))

    def test_in_pc_stats_and_probe(self):
        p = dashboard.pc_stats({"_os": "linux"}, None, None, (5.0, 6.0))
        self.assertEqual((p["net_rx"], p["net_tx"]), (5.0, 6.0))
        self.assertIsNone(dashboard.pc_stats({"_os": "linux"}, None, None)["net_rx"])
        self.assertIn("net_rx=", dashboard.PROBE)


class DownloadTests(unittest.TestCase):
    CMD = "\x1f".join(["/v/bin/python3", "/v/bin/hf", "download", "leejet/flux-3-image-klein-GGUF",
                         "flux3-image-klein-Q8_0.gguf", "--local-dir", "/m/flux3-klein"])

    def test_hf_args(self):
        a = dashboard.hf_args(self.CMD)
        self.assertEqual((a["repo"], a["files"], a["rev"], a["type"]),
                         ("leejet/flux-3-image-klein-GGUF", ["flux3-image-klein-Q8_0.gguf"], "main", "model"))
        a = dashboard.hf_args("hf\x1fdownload\x1fo/r\x1f--repo-type=dataset\x1f--include\x1f*.gguf\x1f*.json\x1f--revision\x1fv2")
        self.assertEqual((a["repo"], a["files"], a["rev"], a["type"]), ("o/r", [], "v2", "dataset"))
        self.assertIsNone(dashboard.hf_args("python3\x1fother"))

    def test_progress_rate_eta(self):
        size = lambda *a: 4_000_000_000
        pc1 = {"dl_hf_7": "1000000000|" + self.CMD, "rxproc_7": "hf|5000000000", "rxproc_9": "sshd-session|9"}
        l, st = dashboard.downloads(pc1, None, 100.0, size)
        self.assertEqual((l[0]["name"], l[0]["done"], l[0]["total"], l[0]["rate"]),
                         ("flux3-image-klein-Q8_0.gguf", 1_000_000_000, 4_000_000_000, None))
        pc2 = {"dl_hf_7": "1020000000|" + self.CMD, "rxproc_7": "hf|5020000000"}
        l, st = dashboard.downloads(pc2, st, 102.0, size)
        self.assertEqual(l[0]["rate"], 10_000_000.0)                # from the process's own traffic
        self.assertAlmostEqual(l[0]["eta"], 298.0)

    def test_steam_pacman_other(self):
        pc1 = {"dl_steam_730": "100|1000|Counter-Strike 2", "dl_pacman": "500|3", "rxproc_5": "pacman|0",
               "rxproc_6": "chrome|0", "rxproc_8": "steamwebhelper|0"}
        _, st = dashboard.downloads(pc1, None, 100.0, lambda *a: None)
        pc2 = {"dl_steam_730": "300|1000|Counter-Strike 2", "dl_pacman": "900|3", "rxproc_5": "pacman|4000000",
               "rxproc_6": "chrome|2000000", "rxproc_8": "steamwebhelper|9000000"}
        l, _ = dashboard.downloads(pc2, st, 102.0, lambda *a: None)
        by = {d["kind"]: d for d in l}
        self.assertEqual(by["steam"]["rate"], 100.0)                # Steam's own counters
        self.assertEqual(by["pacman"]["rate"], 2_000_000.0)
        self.assertEqual(by["pacman"]["detail"], "3 packages")
        self.assertEqual(by["other"]["name"], "chrome")              # Steam's helper is counted under Steam
        self.assertEqual(len(l), 3)


class BenchParseTests(unittest.TestCase):
    def test_bench_and_compare(self):
        out = "\n".join(["z-image__gpu0.png|100|2000", "../evil.png|1|1", "---",
                          '{"model": "z-image", "mode": "gpu0", "rc": 0}', "not json", "===",
                          "fisherman__flux3.png|200|3000", "---",
                          '{"prompt_id": "fisherman", "model": "flux3", "rc": 0, "wall_s": 29.1}', "compare_done=1"])
        d = dashboard.bench_parse(out)
        self.assertEqual([i["name"] for i in d["images"]], ["z-image__gpu0.png"])
        self.assertEqual(len(d["results"]), 1)
        self.assertEqual(d["compare"]["images"], [{"name": "fisherman__flux3.png", "mtime": 200}])
        self.assertEqual(d["compare"]["results"][0]["wall_s"], 29.1)
        self.assertTrue(d["compare"]["done"])
        self.assertFalse(dashboard.bench_parse("---\n===\n---\n")["compare"]["done"])

    def test_steps(self):
        out = "\n".join(["---", "===", "---", "@@@", "z-image/step_001.png|5", "z-image/final.png|9", "../x/step_001.png|1",
                          "---", '{"model": "z-image", "steps": 8}', "steps_done=1"])
        st = dashboard.bench_parse(out)["steps"]
        self.assertEqual([(i["model"], i["name"]) for i in st["images"]], [("z-image", "final.png"), ("z-image", "step_001.png")])
        self.assertEqual(st["results"], [{"model": "z-image", "steps": 8}])
        self.assertTrue(st["done"])

    def test_picture_names(self):
        self.assertIsNone(dashboard.bench_image("../x.png", "1", True))
        self.assertIsNone(dashboard.bench_image("a.png", "1", True, ""))       # that folder is not set up


class SdJobTests(unittest.TestCase):
    def job(self, rest):
        return dashboard.sd_jobs({"sdjob_9": "z_image_turbo-Q8_0.gguf|12|/home/u/ai-models/out/a.log|" + rest})[0]

    def test_phases(self):
        j = self.job("0|0|0|0||load|120|400|Qwen3-4B-Instruct-2507-Q8_0.gguf|0")
        self.assertEqual((j["model"], j["source"], j["te"]["note"], j["image"]["pct"]), ("Z-Image Turbo", "picture", "loading 30 %", 0))
        j = self.job("1|1|0|0|8|step|3|8|z_image_turbo-Q8_0.gguf|1")
        self.assertEqual((j["te"]["pct"], j["image"]["pct"], j["image"]["note"]), (100, 38, "step 3 of 8"))
        j = self.job("1|1|0|0|8||||ae.safetensors|1")
        self.assertEqual(j["image"]["note"], "preparing the model · 8 steps")
        j = self.job("1|1|1|0|8|step|10|49|ae.safetensors|1")
        self.assertEqual((j["image"]["pct"], j["image"]["note"]), (100, "decoding 10/49"))
        self.assertEqual(dashboard.sd_jobs({"sdjob_1": "short|1"}), [])


class CpuDeltaTests(unittest.TestCase):
    def pc(self, energy, stat_total_idle, uptime=1000, os_="linux", now_ns=None):
        total, idle = stat_total_idle
        d = {"_os": os_, "cpu_energy": str(energy), "cpu_energy_max": "1000000000", "uptime": str(uptime),
             "cpu_stat": "cpu %d 0 0 %d" % (total - idle, idle)}
        if now_ns is not None:
            d["now_ns"] = str(now_ns)
        return d

    def test_normal_delta(self):
        _, _, st = dashboard.cpu_deltas(None, self.pc(1_000_000, (1000, 900)), 100.0, 6)
        w, pct, st = dashboard.cpu_deltas(st, self.pc(81_000_000, (1200, 1000), 1002), 102.0, 6)
        self.assertAlmostEqual(w, 40.0)
        self.assertAlmostEqual(pct, 50.0)

    def test_uses_pc_clock(self):
        _, _, st = dashboard.cpu_deltas(None, self.pc(0, (1, 0), now_ns=10_000_000_000), 100.0, 6)
        w, _, _ = dashboard.cpu_deltas(st, self.pc(50_000_000, (2, 0), now_ns=11_000_000_000), 103.0, 6)
        self.assertAlmostEqual(w, 50.0)                   # 1 s on the PC, not 3 s here

    def test_resets(self):
        _, _, st = dashboard.cpu_deltas(None, self.pc(1_000_000, (1000, 900)), 100.0, 6)
        self.assertEqual(dashboard.cpu_deltas(st, None, 102.0, 6), (None, None, None))      # unreachable
        w, p, _ = dashboard.cpu_deltas(st, self.pc(9_000_000, (1100, 950), uptime=5), 102.0, 6)
        self.assertEqual((w, p), (None, None))                                           # rebooted
        w, p, _ = dashboard.cpu_deltas(st, self.pc(9_000_000, (1100, 950), os_="windows"), 102.0, 6)
        self.assertEqual((w, p), (None, None))                                           # other OS
        w, p, _ = dashboard.cpu_deltas(st, self.pc(9_000_000, (1100, 950)), 110.0, 6)
        self.assertEqual((w, p), (None, None))                                           # gap too long

    def test_wrap_only_near_the_top(self):
        _, _, st = dashboard.cpu_deltas(None, self.pc(990_000_000, (1, 0)), 100.0, 6)
        w, _, _ = dashboard.cpu_deltas(st, self.pc(30_000_000, (2, 0)), 101.0, 6)
        self.assertAlmostEqual(w, 40.0)                   # (1e9 - 990e6) + 30e6 µJ in 1 s
        _, _, st = dashboard.cpu_deltas(None, self.pc(500_000_000, (1, 0)), 100.0, 6)
        w, _, st2 = dashboard.cpu_deltas(st, self.pc(30_000_000, (2, 0)), 101.0, 6)
        self.assertIsNone(w)                              # a reset, not a wrap: re-seed
        self.assertEqual(st2["energy"], 30_000_000)


class PromptAndJsonTests(unittest.TestCase):
    def test_with_system_keeps_user_prompts(self):
        body = {"messages": [{"role": "system", "content": "You are a pirate. Answer in rhymes."},
                             {"role": "system", "content": dashboard.system_note("old", False, False)},
                             {"role": "user", "content": "hi"}]}
        dashboard.with_system(body, dashboard.system_note("new-model", False, False))
        contents = [m["content"] for m in body["messages"]]
        self.assertIn("You are a pirate. Answer in rhymes.", contents)
        self.assertEqual(sum(dashboard.IDENTITY_MARK in c for c in contents), 1)
        self.assertIn("new-model", contents[0])

    def test_json_field_non_dict(self):
        h = object.__new__(dashboard.Handler)
        self.assertEqual(h._json_field(b'["action"]', "action"), "")
        self.assertEqual(h._json_field(b'"x"', "action", None), None)
        self.assertEqual(h._json_field(b"not json", "action"), "")
        self.assertEqual(h._json_field(b'{"action": "suspend"}', "action"), "suspend")


class MetricsTests(unittest.TestCase):
    def snap(self, **kw):
        s = {"online": True, "engine": {"active": None, "state": "none"}, "ts": 1.0,
             "pc": dashboard.pc_stats(PcStatsTests.PROBE, None, None), "gen_rate": None, "gen_age": None,
             "last_request": None}
        s.update(kw)
        return s

    def test_no_engine_is_idle_without_requests(self):
        m = dashboard.synth_metrics(self.snap())
        self.assertEqual(m["live"]["state"], "idle")
        self.assertEqual(m["requests"], [])

    def test_states(self):
        gen = self.snap(engine={"active": "strata", "state": "generating"}, gen_rate=30.0, gen_age=0.0)
        self.assertEqual(dashboard.synth_metrics(gen)["live"]["state"], "generating")
        self.assertEqual(dashboard.synth_metrics(self.snap(engine={"active": "h3", "state": "rendering"}))
                         ["live"]["state"], "rendering")
        self.assertEqual(dashboard.synth_metrics(self.snap(engine={"active": "strata", "state": "loading"}))
                         ["live"]["state"], "loading")
        self.assertEqual(dashboard.synth_metrics(self.snap(online=False))["live"]["state"], "asleep")


class NvidiaTests(unittest.TestCase):
    """Two RTX 3060s (08.12.2026): nvidia-smi CSV lines become totals plus a per-card list."""
    PC = {"nvgpu0": "0, 100, 2293, 12288, 58.12, N/A, 65.12, 170.00, 70, 3, 8, 3, 16, NVIDIA GeForce RTX 3060",
          "nvgpu1": "1, 20, 1302, 12288, 53.53, [N/A], 66.40, 170.00, 35, 3, 4, 3, 16, NVIDIA GeForce RTX 3060",
          "mem_total": "48000000", "mem_avail": "24000000"}

    def test_totals_and_cards(self):
        p = dashboard.pc_stats(self.PC, 40.0, 10.0)
        self.assertEqual(p["busy"], 60)                                   # mean load
        self.assertEqual(p["vram_total"], 2 * 12288 * 1048576)            # summed memory
        self.assertEqual(p["temp"], 58.12)                                # hottest card
        self.assertAlmostEqual(p["power"], 131.52)                        # summed power
        self.assertEqual(p["power_cap"], 340)
        self.assertEqual((p["fan"], p["fan_unit"]), (70, "%"))
        self.assertIsNone(p["temp_mem"])                                  # N/A stays unknown, not 0
        self.assertEqual(p["pcie_link"], "Gen3 x4 · 8 GT/s")              # the slower slot
        self.assertIsNotNone(p["total_watts"])
        hw = dashboard.hardware(p)
        self.assertEqual([g["index"] for g in hw["gpus"]], [0, 1])
        self.assertEqual(hw["gpus"][1]["util"], 20)

    def test_per_card_history_series(self):
        for i in range(2):
            for k in ("util", "mem_used", "temp", "power"):
                self.assertIn("gpu%d_%s" % (i, k), dashboard._HIST_KEYS)

    def test_gpu_label(self):
        p = dashboard.pc_stats(self.PC, 40.0, 10.0)
        self.assertEqual(dashboard.gpu_label(p), "2× RTX 3060")
        self.assertEqual(dashboard.gpu_label({}), dashboard.GPU_LABEL)    # AMD: the .env label

    def test_amd_probe_unchanged(self):
        p = dashboard.pc_stats({"gpu_busy": "40", "vram_used": "1", "vram_total": "2", "gpu_fan": "1200"}, None, None)
        self.assertEqual(p["busy"], 40)
        self.assertNotIn("gpus", p)
        self.assertEqual(dashboard.hardware(p)["gpu_fan_unit"], "rpm")


if __name__ == "__main__":
    unittest.main()


class StrataLoadTests(unittest.TestCase):
    """The Monitor's loading bar: phase, memory-based progress, restarts, stall detection."""
    def setUp(self):
        dashboard._load_track.clear()

    def test_no_phase_no_progress(self):
        self.assertIsNone(dashboard.strata_load({"strata_state": "loading"}))

    def test_experts_follow_memory_against_last_full_start(self):
        pc = {"strata_load_phase": "experts", "strata_load_s": "40", "strata_load_mem": "17500000000",
              "strata_load_mem_full": "35000000000", "strata_load_about_gb": "38", "strata_restarts": "0"}
        load = dashboard.strata_load(pc, now=100)
        self.assertEqual(load["pct"], 50.0)       # 8 + 84 * 0.5
        self.assertEqual(load["target"], 35000000000)
        self.assertEqual(load["restarts"], 0)

    def test_falls_back_to_stratas_estimate_and_caps_below_100(self):
        load = dashboard.strata_load({"strata_load_phase": "experts", "strata_load_mem": "50000000000",
                                      "strata_load_about_gb": "38"}, now=1)
        self.assertEqual(load["target"], 38e9)
        self.assertEqual(load["pct"], 92.0)
        self.assertEqual(dashboard.strata_load({"strata_load_phase": "almost"}, now=2)["pct"], 98)

    def test_stall_counts_from_last_growth_and_resets_on_restart(self):
        pc = {"strata_load_phase": "experts", "strata_load_s": "30", "strata_load_mem": "10000000000",
              "strata_load_about_gb": "38"}
        self.assertEqual(dashboard.strata_load(pc, now=100)["still_s"], 0)
        self.assertEqual(dashboard.strata_load(dict(pc, strata_load_s="60"), now=130)["still_s"], 30)
        grown = dict(pc, strata_load_s="70", strata_load_mem="12000000000")
        self.assertEqual(dashboard.strata_load(grown, now=140)["still_s"], 0)
        # systemd restarted it after a crash: elapsed starts over, so does the track
        again = {"strata_load_phase": "weights", "strata_load_s": "3", "strata_load_mem": "900000000",
                 "strata_restarts": "1", "strata_load_err": "vram"}
        load = dashboard.strata_load(again, now=150)
        self.assertEqual((load["still_s"], load["restarts"], load["err"], load["pct"]), (0, 1, "vram", 5))
