"""Comprehensive unit tests for Siemens SIMATIC Verify Studio backend & MCP tools."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from simatic_s7_mcp.verification_studio import (
    SIEMENS_PRESETS,
    SiemensVerificationSession,
    analyze_static_safety_and_xref,
)
import simatic_s7_mcp_server as srv


class TestSiemensVerificationStudio(unittest.TestCase):
    def test_invalid_fat_steps_cannot_pass_a_valid_assertion(self):
        session = SiemensVerificationSession("conveyor_motor")
        valid = {"op": "assert", "address": "M0.0", "expect": False}
        for step in (
            dict(valid, address="INVALID"),
            {"op": "assert_range", "address": "INVALID", "min": 0, "max": 1},
            {"op": "fault", "fault_id": "typo"},
            *({"op": "step", "cycles": n} for n in (0, -1, 501, 1.5, True)),
        ):
            with self.subTest(step=step):
                result = session.run_fat_suite(custom_scenarios=[{"id": "bad", "steps": [valid, step]}])
                self.assertFalse(result["passed"])
                self.assertIn("error", result["cases"][0])
                self.assertFalse(result["fat_gate_certificate"]["passed"])

    def test_empty_custom_fat_does_not_substitute_preset(self):
        session = SiemensVerificationSession("conveyor_motor")
        self.assertFalse(session.run_fat_suite(custom_scenarios=[])["ok"])

    def test_compact_fat_returns_failed_cases_and_selection_errors(self):
        bad = {"id": "typo", "steps": [{"op": "unknown"}]}
        report = json.loads(srv.s7_verify_run_fat(custom_scenarios=[bad]))
        self.assertFalse(report["success"])
        self.assertEqual([case["id"] for case in report["failed_scenarios"]], ["typo"])
        self.assertIn("Unknown FAT", report["failed_scenarios"][0]["error"])
        missing = json.loads(srv.s7_verify_run_fat(test_id="missing"))
        self.assertIn("missing", missing["error"])

    def test_partial_run_cannot_sign_off_or_reuse_previous_suite(self):
        session = SiemensVerificationSession("conveyor_motor")
        first = session.fat_suite[0]["id"]
        for previous_run in (False, True):
            if previous_run:
                session.run_fat_suite()
                self.assertEqual(session.export_fat_report()["certificate"]["verdict"], "APPROVED_FOR_COMMISSIONING")
            result = session.run_fat_suite(test_id=first)
            self.assertTrue(result["passed"])
            report = session.export_fat_report()
            self.assertEqual(report["certificate"]["verdict"], "HOLD_PARTIAL_RUN")
            self.assertIn("HOLD_PARTIAL_RUN", report["content"])
            self.assertEqual(report["certificate"]["fat_results"]["total_count"], 1)

    def test_fat_report_includes_step_failure_reason(self):
        session = SiemensVerificationSession("conveyor_motor")
        session.run_fat_suite(custom_scenarios=[{"id": "bad", "steps": [{"op": "fault", "fault_id": "typo"}]}])
        self.assertIn("Unknown fault 'typo'", session.export_fat_report()["content"])

    def test_rejected_fat_request_cannot_export_previous_approval(self):
        session = SiemensVerificationSession("conveyor_motor")
        for args in ({"custom_scenarios": []}, {"test_id": "missing"}):
            self.assertTrue(session.run_fat_suite()["passed"])
            rejected = session.run_fat_suite(**args)
            self.assertFalse(rejected["ok"])
            report = session.export_fat_report()
            self.assertFalse(report["ok"])
            self.assertEqual(report["error"], rejected["error"])

    def test_invalid_step_container_fails_case(self):
        session = SiemensVerificationSession("conveyor_motor")
        result = session.run_fat_suite(custom_scenarios=[{"id": "bad", "steps": 123}])
        self.assertFalse(result["passed"])
        self.assertIn("steps", result["cases"][0]["error"])

    def test_all_three_presets_load_and_pass_full_fat_suites(self):
        self.assertEqual(
            set(SIEMENS_PRESETS.keys()),
            {"conveyor_motor", "tank_pid", "batch_mixer_sfc"},
        )
        for preset_id in ("conveyor_motor", "tank_pid", "batch_mixer_sfc"):
            with self.subTest(preset=preset_id):
                session = SiemensVerificationSession(preset_id)
                fat = session.run_fat_suite()
                self.assertTrue(fat["ok"])
                self.assertTrue(fat["executed"])
                self.assertGreaterEqual(fat["total_count"], 4)
                failed = [c for c in fat["cases"] if not c["passed"]]
                self.assertEqual(
                    failed,
                    [],
                    f"Preset {preset_id} had failing FAT cases: {json.dumps(failed, indent=2)}",
                )
                self.assertTrue(fat["passed"])

    def test_force_table_overrides_logic_and_lights_frce_led(self):
        session = SiemensVerificationSession("conveyor_motor")
        res = session.set_force("Q0.0", True, "BOOL")
        self.assertTrue(res["ok"])
        snap1 = session.get_state_snapshot()
        self.assertTrue(snap1["cpu"]["leds"]["FRCE"])

        # Step CPU; forced value must persist across OB1 execution
        stepped = session.step(cycles=3, force_step=True)
        self.assertTrue(stepped["ok"])
        snap2 = session.get_state_snapshot()
        self.assertTrue(snap2["cpu"]["leds"]["FRCE"])
        motor_rows = snap2["vat_tables"]["Motors & Actuators"]
        q0_row = next(r for r in motor_rows if r["address"] == "Q0.0")
        self.assertTrue(q0_row["forced"])
        self.assertIs(q0_row["value"], True)

        # Unforce All clears FRCE LED
        session.clear_all_forces()
        snap3 = session.get_state_snapshot()
        self.assertFalse(snap3["cpu"]["leds"]["FRCE"])

    def test_hardware_fault_injection_and_diagnostic_buffer(self):
        session = SiemensVerificationSession("conveyor_motor")
        # Inject PROFINET I/O drop (OB86 -> BF LED)
        r1 = session.set_fault("profinet_io_drop", True)
        self.assertTrue(r1["ok"])
        snap1 = session.get_state_snapshot()
        self.assertTrue(snap1["cpu"]["leds"]["BF"])
        self.assertTrue(any(e["ob_number"] == 86 for e in snap1["diagnostic_buffer"]))

        # Inject scan load spike (OB80 -> SF LED + watchdog headroom drop)
        r2 = session.set_fault("scan_load_spike", True)
        self.assertTrue(r2["ok"])
        session.step(cycles=2, force_step=True)
        snap2 = session.get_state_snapshot()
        self.assertTrue(snap2["cpu"]["leds"]["SF"])
        self.assertGreater(snap2["cpu"]["stats"]["max_scan_ms"], 100.0)

        # 24V brownout -> OB100 warm restart
        r3 = session.trigger_brownout_warm_restart()
        self.assertTrue(r3["ok"])
        snap3 = session.get_state_snapshot()
        self.assertTrue(any(e["ob_number"] == 100 for e in snap3["diagnostic_buffer"]))

    def test_conditional_breakpoint_halts_execution(self):
        session = SiemensVerificationSession("conveyor_motor")
        bp = session.manage_breakpoints("add_condition", address="Q0.0", operator="==", value=True)
        self.assertTrue(bp["ok"])
        # Latch safety relay M0.0 via I0.2, then press Start PB I0.3 -> Q0.0 turns True
        session.write_tag("I0.2", True, "BOOL")
        session.step(cycles=1, force_step=True)
        session.write_tag("I0.2", False, "BOOL")
        session.write_tag("I0.3", True, "BOOL")
        session.step(cycles=5, force_step=True)
        snap = session.get_state_snapshot()
        self.assertEqual(snap["cpu"]["mode"], "PAUSED_BREAKPOINT")
        self.assertIsNotNone(snap["breakpoints"]["last_hit"])

    def test_one_scan_trace_and_csv_export(self):
        session = SiemensVerificationSession("tank_pid")
        session.step(cycles=15, force_step=True)
        exported = session.manage_trace("export_csv")
        self.assertTrue(exported["ok"])
        self.assertGreaterEqual(exported["row_count"], 15)
        self.assertIn("scan,time_ms", exported["csv"])
        self.assertIn("MD10", exported["csv"])

    def test_custom_ai_program_load_and_static_duplicate_coil_detection(self):
        bad_code = """
ORGANIZATION_BLOCK OB 1
BEGIN
NETWORK
TITLE = First coil write
      A I0.0;
      = Q0.0;
NETWORK
TITLE = Duplicate coil write
      A I0.1;
      = Q0.0;
END_ORGANIZATION_BLOCK
"""
        blocks = [{"name": "OB1", "language": "AWL", "source": bad_code}]
        audit, xrefs = analyze_static_safety_and_xref(blocks, {}, "S7-300")
        self.assertFalse(audit["passed"])
        self.assertTrue(
            any(f["id"] == "DUP_COIL_Q0.0" and f["address"] == "Q0.0" for f in audit["findings"])
        )
        self.assertEqual(xrefs["Q0.0"]["write_count"], 2)

        session = SiemensVerificationSession("conveyor_motor")
        loaded = session.load_custom_program(
            name="AI Test",
            source_code=bad_code,
            symbols_text="Start,I0.0,BOOL",
            cpu_family="S7-300",
        )
        self.assertTrue(loaded["ok"])
        snap = session.get_state_snapshot()
        self.assertEqual(snap["project"]["name"], "AI Test")
        self.assertGreaterEqual(snap["static_audit"]["error_count"], 1)

    def test_fat_certificate_markdown_and_json_export(self):
        session = SiemensVerificationSession("conveyor_motor")
        session.run_fat_suite()
        md = session.export_fat_report("markdown")
        self.assertTrue(md["ok"])
        self.assertIn("Factory Acceptance Test (FAT) Sign-Off Certificate", md["content"])
        self.assertIn("PASS", md["content"])

        js = session.export_fat_report("json")
        self.assertTrue(js["ok"])
        parsed = json.loads(js["content"])
        self.assertTrue(parsed["fat_results"]["passed"])

    def test_daemon_stdio_jsonrpc_roundtrip(self):
        repo_root = Path(__file__).resolve().parent.parent
        proc = subprocess.Popen(
            [sys.executable, "-u", "-m", "simatic_s7_mcp.verification_studio", "--daemon"],
            cwd=str(repo_root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            ready_line = proc.stdout.readline()
            ready = json.loads(ready_line)
            self.assertTrue(ready["ok"])
            self.assertTrue(ready["ready"])

            proc.stdin.write(json.dumps({"cmd": "get_state"}) + "\n")
            proc.stdin.flush()
            resp_line = proc.stdout.readline()
            resp = json.loads(resp_line)
            self.assertTrue(resp["ok"])
            self.assertEqual(resp["project"]["id"], "conveyor_motor")
        finally:
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            proc.terminate()
            proc.wait(timeout=5)

    def test_mcp_verification_tools(self):
        load_res = json.loads(srv.s7_sim_load_verification_preset("conveyor_motor"))
        self.assertTrue(load_res["success"])
        self.assertEqual(load_res["project"]["id"], "conveyor_motor")

        fat_res = json.loads(srv.s7_sim_run_fat_suite("conveyor_motor"))
        self.assertTrue(fat_res["success"])
        self.assertTrue(fat_res["passed"])

        fault_res = json.loads(srv.s7_sim_inject_fault("profinet_io_drop", True))
        self.assertTrue(fault_res["success"])
        self.assertTrue(fault_res["leds"]["BF"])

    def test_handle_rpc_all_commands_without_kwarg_collisions(self):
        from simatic_s7_mcp.verification_studio import _handle_rpc

        session = SiemensVerificationSession("conveyor_motor")
        # control (STOP / RUN_P / set_disturbance)
        r_stop = _handle_rpc(session, {"cmd": "control", "action": "stop"})
        self.assertTrue(r_stop["ok"])
        self.assertEqual(r_stop["state"]["cpu"]["mode"], "STOP")
        r_run = _handle_rpc(session, {"cmd": "control", "action": "run_p"})
        self.assertTrue(r_run["ok"])
        self.assertEqual(r_run["state"]["cpu"]["mode"], "RUN_P")

        # vat (add_tag + set_format)
        r_add = _handle_rpc(
            session,
            {
                "cmd": "vat",
                "action": "add_tag",
                "tab": "Safety & E-Stop",
                "address": "MW40",
                "symbol": "TEST_MW40",
                "data_type": "INT",
            },
        )
        self.assertTrue(r_add["ok"])
        r_fmt = _handle_rpc(
            session,
            {"cmd": "vat", "action": "set_format", "tab": "Safety & E-Stop", "address": "MW40", "format": "HEX"},
        )
        self.assertTrue(r_fmt["ok"])

        # breakpoints (toggle_network + add_condition + remove)
        r_nw = _handle_rpc(session, {"cmd": "breakpoints", "action": "toggle_network", "network_id": "OB1:NW1"})
        self.assertTrue(r_nw["ok"])
        self.assertIn("OB1:NW1", r_nw["state"]["breakpoints"]["networks"])
        r_bp = _handle_rpc(
            session,
            {"cmd": "breakpoints", "action": "add_condition", "address": "Q0.0", "operator": "==", "value": True},
        )
        self.assertTrue(r_bp["ok"])
        bpid = r_bp["state"]["breakpoints"]["conditions"][0]["id"]
        r_rm = _handle_rpc(session, {"cmd": "breakpoints", "action": "remove", "id": bpid})
        self.assertTrue(r_rm["ok"])
        self.assertEqual(r_rm["state"]["breakpoints"]["conditions"], [])

        # trace (arm + export_csv + clear)
        r_arm = _handle_rpc(
            session,
            {"cmd": "trace", "action": "arm", "mode": "rising", "channel": "Q0.0", "threshold": 0.5},
        )
        self.assertTrue(r_arm["ok"])
        r_csv = _handle_rpc(session, {"cmd": "trace", "action": "export_csv"})
        self.assertTrue(r_csv["ok"])
        self.assertIn("scan,time_ms", r_csv["csv"])
        r_clr = _handle_rpc(session, {"cmd": "trace", "action": "clear"})
        self.assertTrue(r_clr["ok"])
        self.assertEqual(r_clr["state"]["trace"]["total_samples"], 0)

    def test_preset_fingerprint_reset_aliases_continue_and_fat_guards(self):
        session = SiemensVerificationSession("conveyor_motor")
        custom = session.load_project_blocks(
            name="CustomFP",
            blocks={"OB1": "ORGANIZATION_BLOCK OB 1\nBEGIN\nNETWORK\nTITLE = T\n  A I0.0;\n  = Q0.0;\nEND_ORGANIZATION_BLOCK"},
            hw_cfg="STATION S7300, \"SIMATIC 300(1)\"\nEND\n",
        )
        self.assertTrue(custom["ok"])
        custom_fp = session.project_fingerprint

        loaded = session.load_preset("tank_pid")
        self.assertTrue(loaded["ok"])
        self.assertIsNone(session._hw_cfg_text)
        self.assertNotEqual(session.project_fingerprint, custom_fp)
        self.assertEqual(session.project_fingerprint, session._compute_current_fingerprint())

        # Fault alias resolves cleanly
        alias_res = session.set_fault("sensor_wire_break", True)
        self.assertTrue(alias_res["ok"])
        self.assertTrue(alias_res["faults"]["analog_wire_break"])

        # control_cpu("continue") resumes from paused breakpoint
        session.cpu_mode = "PAUSED_BREAKPOINT"
        cont = session.control_cpu("continue")
        self.assertTrue(cont["ok"])
        self.assertEqual(cont["cpu_mode"], "RUN_P")

        # Monotonic breakpoint IDs avoid collisions after remove
        b1 = session.manage_breakpoints("add_condition", address="Q0.0", operator="==", value=True)
        id1 = b1["condition_breakpoints"][-1]["id"]
        b2 = session.manage_breakpoints("add_condition", address="Q0.1", operator="==", value=True)
        id2 = b2["condition_breakpoints"][-1]["id"]
        session.manage_breakpoints("remove", id=id1)
        b3 = session.manage_breakpoints("add_condition", address="Q0.2", operator="==", value=True)
        id3 = b3["condition_breakpoints"][-1]["id"]
        self.assertNotEqual(id2, id3)
        self.assertEqual(len({id1, id2, id3}), 3)

        # Trace preserves PLANT.level_pct casing
        tr = session.manage_trace("set_channels", channels=["PLANT.level_pct", "q 0.0"])
        self.assertTrue(tr["ok"])
        self.assertEqual(tr["channels"][0]["address"], "PLANT.level_pct")
        self.assertEqual(tr["channels"][1]["address"], "Q0.0")

        # S/R latch is NOT flagged as duplicate '=' coil
        sr_src = (
            "ORGANIZATION_BLOCK OB 1\nBEGIN\n"
            "NETWORK\nTITLE = Set\n  A I0.0;\n  S Q0.0;\n"
            "NETWORK\nTITLE = Reset\n  A I0.1;\n  R Q0.0;\n"
            "END_ORGANIZATION_BLOCK"
        )
        sr_audit, sr_xref = analyze_static_safety_and_xref([{"name": "OB1", "language": "AWL", "source": sr_src}], {}, "S7-300")
        self.assertFalse(any(f["id"] == "DUP_COIL_Q0.0" for f in sr_audit["findings"]))
        self.assertEqual(sr_xref["Q0.0"]["assignment_write_count"], 0)
        self.assertEqual(sr_xref["Q0.0"]["write_count"], 2)

        # FAT rejects zero-assertion, unknown op, and malformed steps
        vacuous = session.run_fat_suite(custom_scenarios=[{"id": "BAD-0", "steps": [{"op": "step", "cycles": 1}]}])
        self.assertFalse(vacuous["passed"])
        self.assertIn("assertion", vacuous["cases"][0]["error"])

        unknown_op = session.run_fat_suite(custom_scenarios=[{"id": "BAD-1", "steps": [{"op": "noop_typo"}]}])
        self.assertFalse(unknown_op["passed"])
        self.assertIn("Unknown FAT step op", unknown_op["cases"][0]["error"])

        malformed = session.run_fat_suite(custom_scenarios=[{"id": "BAD-2", "steps": [{"op": "write"}]}])
        self.assertFalse(malformed["passed"])
        self.assertIn("Invalid FAT step", malformed["cases"][0]["error"])


if __name__ == "__main__":
    unittest.main()
