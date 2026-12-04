"""Tests for the compile-error retry (plan item 7). No LLM, no Kani, no network."""
import unittest
from unittest import mock

from core.pipeline.kani_utils import kani_compile_error
from core.solana_agents import KaniHarnessWriter

COMPILE_FAIL = {
    "success": False, "infra_error": False, "checks": [], "harnesses": {},
    "errors": ["error[E0425]: cannot find value `x` in this scope\n --> src/lib.rs:3:5\n"
               "error: could not compile `lever-kani` (lib) due to 1 previous error"],
}
GOOD = ("#[cfg(kani)]\n#[kani::proof]\nfn sol_07_arithmetic_overflow() {\n"
        "    let a: u8 = kani::any();\n    assert!(a.checked_add(0) == Some(a));\n}\n")


class TestCompileErrorDetection(unittest.TestCase):
    def test_compile_failure_detected(self):
        self.assertIn("E0425", kani_compile_error(COMPILE_FAIL))

    def test_real_verification_failure_is_not_a_compile_error(self):
        result = dict(COMPILE_FAIL, checks=[{"harness": "h", "status": "FAILURE"}], harnesses={"h": "FAILED"})
        self.assertIsNone(kani_compile_error(result))

    def test_success_timeout_and_empty_are_not_compile_errors(self):
        self.assertIsNone(kani_compile_error(dict(COMPILE_FAIL, success=True)))
        self.assertIsNone(kani_compile_error(dict(COMPILE_FAIL, infra_error=True)))
        self.assertIsNone(kani_compile_error({}))
        self.assertIsNone(kani_compile_error(dict(COMPILE_FAIL, errors=["VERIFICATION:- FAILED"])))


class TestWriterGetsCompilerErrors(unittest.TestCase):
    def test_compiler_feedback_is_in_the_prompt(self):
        writer = KaniHarnessWriter(model_name="mock-model", api_key="test", base_url="http://127.0.0.1:9")
        with mock.patch.object(writer, "_query_llm", return_value=GOOD) as llm:
            writer.write_kani_harness("program", ["SOL-07"], compiler_feedback="error[E0425]: oops")
        prompt = llm.call_args.args[1]
        self.assertIn("[PREVIOUS lib.rs DID NOT COMPILE]", prompt)
        self.assertIn("error[E0425]: oops", prompt)

    def test_no_feedback_no_extra_section(self):
        writer = KaniHarnessWriter(model_name="mock-model", api_key="test", base_url="http://127.0.0.1:9")
        with mock.patch.object(writer, "_query_llm", return_value=GOOD) as llm:
            writer.write_kani_harness("program", ["SOL-07"])
        self.assertNotIn("DID NOT COMPILE", llm.call_args.args[1])


class _Ctx:
    def __init__(self, ws):
        self.workspace = ws
        self.feedback_constraints = []


class _FakeAdapter:
    """First harness does not compile; the retried one verifies."""

    def __init__(self, second_compiles=True, fidelity="model"):
        self.last_fidelity = fidelity
        self.last_kani_result = None
        self.spec_calls = []
        self.second_compiles = second_compiles

    def generate_formal_spec(self, code, properties, **kwargs):
        self.spec_calls.append(kwargs)
        return f"spec{len(self.spec_calls)}"

    def verify_spec(self, spec, workspace, **kwargs):
        if spec == "spec1" or not self.second_compiles:
            self.last_kani_result = dict(COMPILE_FAIL, fidelity=self.last_fidelity, properties={})
            return False, ["kani: verification did not succeed (exit code 101, no failing check parsed)"]
        self.last_kani_result = {"success": True, "infra_error": False, "fidelity": "model",
                                 "properties": {"SOL-07": {"status": "SUCCESSFUL"}}}
        return True, []


class TestWorkflowRetry(unittest.TestCase):
    def _run(self, adapter):
        import tempfile
        from core.pipeline.workflows import _run_solana_kani
        return _run_solana_kani(_Ctx(tempfile.mkdtemp()), adapter, "program", "lean_only", properties=["SOL-07"])

    def test_compile_error_is_retried_once_with_the_errors(self):
        adapter = _FakeAdapter()
        section = self._run(adapter)
        self.assertEqual(len(adapter.spec_calls), 2)
        self.assertIn("E0425", adapter.spec_calls[1].get("compiler_feedback", ""))
        self.assertEqual(section["status"], "passed")
        self.assertEqual(section["properties"], {"SOL-07": "passed"})

    def test_only_one_retry(self):
        adapter = _FakeAdapter(second_compiles=False)
        section = self._run(adapter)
        self.assertEqual(len(adapter.spec_calls), 2)
        self.assertEqual(section["status"], "failed")

    def test_scaffold_is_not_retried(self):
        adapter = _FakeAdapter(fidelity="scaffold")
        self._run(adapter)
        self.assertEqual(len(adapter.spec_calls), 1)


if __name__ == "__main__":
    unittest.main()