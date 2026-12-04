"""Unit tests for the Kani robustness work (no LLM, no Kani, no network).

Covers:
  - validate_kani_harness rejects truncated output (unbalanced braces);
  - KaniHarnessWriter retries once on a rejected harness, but not on an LLM error;
  - SolanaAdapter.verify_spec falls back to per-harness runs after a timeout;
  - the Solana result mapper shows "no verdict" runs as unknown, not as counterexamples.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.adapters import solana_adapter
from core.adapters.solana_adapter import SolanaAdapter
from core.solana_agents import KaniHarnessWriter, validate_kani_harness

GOOD = (
    "#[cfg(kani)]\n"
    "#[kani::proof]\n"
    "fn sol_07_arithmetic_overflow() {\n"
    "    let a: u8 = kani::any();\n"
    "    assert!(a.checked_add(0) == Some(a));\n"
    "}\n"
)
TRUNCATED = GOOD[: GOOD.rindex("}")]  # last closing brace cut off


class TestTruncationCheck(unittest.TestCase):
    def test_complete_harness_accepted(self):
        self.assertEqual(validate_kani_harness(GOOD, ["SOL-07"]), [])

    def test_truncated_harness_rejected(self):
        errors = validate_kani_harness(TRUNCATED, ["SOL-07"])
        self.assertTrue(any("unbalanced braces" in e for e in errors), errors)

    def test_braces_in_comments_and_strings_ignored(self):
        src = GOOD + '// a stray { in a comment\nconst S: &str = "{";\n'
        self.assertEqual(validate_kani_harness(src, ["SOL-07"]), [])


class TestHarnessWriterRetry(unittest.TestCase):
    def setUp(self):
        self.writer = KaniHarnessWriter(model_name="mock-model", api_key="test", base_url="http://127.0.0.1:9")

    def test_retry_recovers_from_truncated_output(self):
        with mock.patch.object(self.writer, "_query_llm", side_effect=[TRUNCATED, GOOD]) as llm:
            out = self.writer.write_kani_harness("program", ["SOL-07"])
        self.assertEqual(llm.call_count, 2)
        self.assertIn("[PREVIOUS ATTEMPT REJECTED]", llm.call_args_list[1].args[1])
        self.assertFalse(self.writer.last_used_fallback)
        self.assertIn("fn sol_07_arithmetic_overflow", out)

    def test_two_bad_outputs_fall_back_to_scaffold(self):
        with mock.patch.object(self.writer, "_query_llm", side_effect=[TRUNCATED, TRUNCATED]) as llm:
            self.writer.write_kani_harness("program", ["SOL-07"])
        self.assertEqual(llm.call_count, KaniHarnessWriter.MAX_ATTEMPTS)
        self.assertTrue(self.writer.last_used_fallback)

    def test_llm_error_is_not_retried(self):
        with mock.patch.object(self.writer, "_query_llm", side_effect=RuntimeError("connection refused")) as llm:
            self.writer.write_kani_harness("program", ["SOL-07"])
        llm.assert_called_once()
        self.assertTrue(self.writer.last_used_fallback)


def _kani_out(harness, verdict, checks):
    text = f"Checking harness proofs::{harness}...\n"
    for i, (name, status, desc) in enumerate(checks, 1):
        text += (f"Check {i}: {name}\n\t - Status: {status}\n\t - Description: \"{desc}\"\n"
                 f"\t - Location: src/lib.rs:{10 + i}:5 in function {harness}\n\n")
    return text + f"\nVERIFICATION:- {verdict}\n"


SPEC = (
    "#[kani::proof] fn sol_01_signer_check() {}\n"
    "#[kani::proof] fn sol_04_duplicate_accounts() {}\n"
    "#[kani::proof] fn sol_09_state_transition() {}\n"
    "#[kani::proof] fn sol_16_remaining_accounts() {}\n"
)


def _fake_kani(cmd, **kwargs):
    """Full run times out; per-harness runs: pass, counterexample, timeout, loop bound too small."""
    if "--harness" not in cmd:
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
    h = cmd[cmd.index("--harness") + 1]
    if h.startswith("sol_09"):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
    if h.startswith("sol_01"):
        return subprocess.CompletedProcess(cmd, 0, _kani_out(h, "SUCCESSFUL", [(f"{h}.assertion.1", "SUCCESS", "ok")]), "")
    if h.startswith("sol_04"):
        return subprocess.CompletedProcess(cmd, 1, _kani_out(h, "FAILED", [(f"{h}.assertion.1", "FAILURE", "assertion failed: a != b")]), "")
    return subprocess.CompletedProcess(cmd, 1, _kani_out(h, "FAILED", [
        (f"{h}.assertion.1", "SUCCESS", "ok"), ("memcmp.unwind.0", "FAILURE", "unwinding assertion loop 0")]), "")


class TestPerHarnessFallback(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for key in ("KANI_TIMEOUT", "KANI_HARNESS_TIMEOUT", "KANI_DEFAULT_UNWIND"):
            os.environ.pop(key, None)
        self.addCleanup(self.env.stop)
        self.ws = tempfile.mkdtemp(prefix="lever_kani_robust_")
        self.adapter = SolanaAdapter()
        self.adapter.last_fidelity = "model"

    def test_timeout_falls_back_to_one_run_per_harness(self):
        with mock.patch.object(solana_adapter.subprocess, "run", side_effect=_fake_kani) as run:
            ok, messages = self.adapter.verify_spec(SPEC, self.ws)
        self.assertFalse(ok)
        self.assertEqual(run.call_count, 5)  # 1 full run + 4 per-harness runs
        result = self.adapter.last_kani_result
        self.assertFalse(result["infra_error"])
        self.assertEqual(result["timeouts"], ["sol_09_state_transition"])
        statuses = {pid: entry["status"] for pid, entry in result["properties"].items()}
        self.assertEqual(statuses, {"SOL-01": "SUCCESSFUL", "SOL-04": "FAILED",
                                    "SOL-09": "UNKNOWN", "SOL-16": "UNKNOWN"})
        self.assertEqual([c["property_id"] for c in result["counterexamples"]], ["SOL-04"])
        self.assertTrue(any(m.startswith("UNDETERMINED SOL-09") for m in messages), messages)

    def test_every_harness_timing_out_keeps_infra_error(self):
        boom = mock.Mock(side_effect=lambda cmd, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd, kw["timeout"])))
        with mock.patch.object(solana_adapter.subprocess, "run", boom):
            ok, messages = self.adapter.verify_spec(SPEC, self.ws)
        self.assertFalse(ok)
        self.assertTrue(self.adapter.last_kani_result["infra_error"])
        self.assertEqual(messages, ["infra_error: kani timeout after 300s"])

    def test_default_unwind_can_be_turned_off(self):
        os.environ["KANI_DEFAULT_UNWIND"] = "0"
        self.assertNotIn("--default-unwind", solana_adapter._kani_args())


class TestMapperNoVerdict(unittest.TestCase):
    """A run where Kani gave no verdict must not be shown as counterexamples."""

    def _run(self, kani_section, kani_raw):
        from api.result_mapper import get_result_mapper
        from api.runners import RunSpec
        from api.schemas import GenerationResult

        ws = Path(tempfile.mkdtemp(prefix="lever_mapper_"))
        (ws / "kani_workspace" / "src").mkdir(parents=True)
        (ws / "Target.rs").write_text("use anchor_lang::prelude::*;\n", encoding="utf-8")
        (ws / "kani_workspace" / "src" / "lib.rs").write_text(SPEC, encoding="utf-8")
        (ws / "result.json").write_text(json.dumps({
            "generation_valid": True, "iterations": 1, "verification": {"kani": kani_section}}), encoding="utf-8")
        (ws / "kani_workspace" / "kani_result.json").write_text(json.dumps(kani_raw), encoding="utf-8")
        spec = RunSpec(run_id="t", name="t", requirement="", target="solana", cli_mode="lean_only",
                       max_iters=3, attack_rounds=3, workspace=ws)
        out = get_result_mapper("solana").map(spec, 0, [])
        GenerationResult.model_validate(out)
        return out

    def test_harness_that_did_not_compile_is_unknown(self):
        out = self._run(
            {"status": "failed", "fidelity": "model",
             "properties": {"SOL-01": "undetermined", "SOL-07": "undetermined"},
             "messages": ["kani: verification did not succeed (exit code 101, no failing check parsed)"],
             "unverified_surface": []},
            {"success": False, "harnesses": {}, "counterexamples": []})
        self.assertEqual(out["verification"]["status"], "unknown")
        titles = [i["title"] for i in out["issues"]]
        self.assertIn("Kani did not produce a verdict", titles)
        self.assertFalse(any("counterexample" in t for t in titles), titles)

    def test_partial_verdict_reports_proven_count(self):
        out = self._run(
            {"status": "failed", "fidelity": "model",
             "properties": {"SOL-01": "passed", "SOL-09": "undetermined"},
             "messages": ["UNDETERMINED SOL-09 sol_09_state_transition: kani timeout after 180s"],
             "unverified_surface": []},
            {"success": False, "harnesses": {}, "counterexamples": []})
        self.assertEqual(out["verification"]["status"], "unknown")
        kani_check = next(c for c in out["verification"]["checks"] if c["name"].startswith("Kani formal"))
        self.assertIn("1/2 properties proven", kani_check["detail"])

    def test_real_counterexample_stays_failed(self):
        out = self._run(
            {"status": "failed", "fidelity": "model",
             "properties": {"SOL-01": "passed", "SOL-04": "failed"},
             "messages": ["SOL-04 proofs::sol_04_duplicate_accounts: assertion failed: a != b @ src/lib.rs:11:5 in function x"],
             "unverified_surface": []},
            {"success": False, "harnesses": {}, "counterexamples": [{
                "property_id": "SOL-04", "harness": "proofs::sol_04_duplicate_accounts",
                "check": "a.assertion.1", "description": "assertion failed: a != b", "location": "src/lib.rs:11:5"}]})
        self.assertEqual(out["verification"]["status"], "failed")
        issue = next(i for i in out["issues"] if i["title"].startswith("SOL-04"))
        self.assertEqual(issue["line"], 11)


if __name__ == "__main__":
    unittest.main()