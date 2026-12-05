"""Tests for the LiteSVM dynamic stage (2a functional + 2b adversarial).

No Rust toolchain or LLM: cargo is replaced by a fake subprocess and the
test writer by scripted bodies. What is checked here is LeVer's side: the
generated test files, reading `cargo test` output, telling breaches apart
from broken tests, the retry / repair decisions and the API mapping.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

LEVER_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if LEVER_ROOT not in sys.path:
    sys.path.insert(0, LEVER_ROOT)

from core.adapters import solana_adapter
from core.adapters.solana_adapter import SolanaAdapter
from core.pipeline import litesvm_tests as lt
from core.pipeline.checkpoint import CheckpointManager
from core.pipeline.context import PipelineContext
from core.pipeline.workflows import workflow_solana_generate_only
from core.solana_agents import validate_test_body
from core.solana_property_selector import ATTACK_BASELINE, select_solana_attack_properties

CRATE = "counter"
PROGRAM_ID = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
CODE = """use anchor_lang::prelude::*;
declare_id!("9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin");
#[program]
pub mod counter {
    use super::*;
    pub fn initialize(ctx: Context<Initialize>) -> Result<()> { Ok(()) }
}
#[derive(Accounts)]
pub struct Initialize<'info> {
    #[account(init, payer = user, space = 8 + 8, seeds = [b"counter"], bump)]
    pub counter: Account<'info, Counter>,
    #[account(mut)]
    pub user: Signer<'info>,
    pub system_program: Program<'info, System>,
}
#[account]
pub struct Counter { pub count: u64 }
"""

LIBTEST_OUTPUT = """   Compiling counter v0.1.0 (/ws/simulation_env/programs/counter)
    Finished `test` profile [unoptimized + debuginfo] target(s) in 4.20s
     Running tests/lever_attacks.rs (target/debug/deps/lever_attacks-1234)

running 4 tests
test attack_sol_01_mallory_increments ... FAILED
test attack_sol_02_fake_counter ... ok
test attack_sol_12_reinitialize ... FAILED
test attack_sol_04_alias ... ignored

failures:

---- attack_sol_01_mallory_increments stdout ----

thread 'attack_sol_01_mallory_increments' (4242) panicked at programs/counter/tests/lever_attacks.rs:{line}:13:
LEVER_BREACH: mallory increments alice's counter: the program accepted the attack transaction
note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace

---- attack_sol_12_reinitialize stdout ----

thread 'attack_sol_12_reinitialize' panicked at programs/counter/tests/lever_attacks.rs:{line2}:9:
LEVER_SETUP_FAILED: alice initializes: InstructionError(0, Custom(3012))
Program log: AnchorError caused by account: counter


failures:
    attack_sol_01_mallory_increments
    attack_sol_12_reinitialize

test result: FAILED. 1 passed; 2 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.31s

error: test failed, to rerun pass `-p counter --test lever_attacks`
"""

COMPILE_FAILURE = """   Compiling counter v0.1.0 (/ws/simulation_env/programs/counter)
error[E0560]: struct `counter::accounts::Initialize` has no field named `payer`
  --> programs/counter/tests/lever_functional.rs:{line}:9
   |
{line} |         payer: env.alice.pubkey(),
   |         ^^^^^ unknown field

error: could not compile `counter` (test "lever_functional") due to 1 previous error
"""

DEPENDENCY_FAILURE = """    Updating crates.io index
error: failed to get `litesvm` as a dependency of package `counter v0.1.0`
Caused by:
  network failure
"""


def libtest_output():
    base = lt.prelude_line_count(CRATE)
    return LIBTEST_OUTPUT.replace("{line}", str(base + 20)).replace("{line2}", str(base + 3))


class TestTestFiles(unittest.TestCase):

    def test_prelude_targets_the_crate(self):
        text = lt.prelude(CRATE)
        self.assertTrue(text.startswith("#![allow("))
        self.assertIn("pub use ::counter as program;", text)
        self.assertIn('include_bytes!("../../../target/deploy/counter.so")', text)
        self.assertIn(lt.BREACH_MARKER, text)
        self.assertIn(lt.SETUP_MARKER, text)
        self.assertEqual(text.count("{"), text.count("}"))
        self.assertTrue(text.rstrip().endswith("// ── end of LeVer test prelude ──"))

    def test_smoke_tests_follow_the_naming_rule(self):
        self.assertEqual(validate_test_body("smoke", lt.SMOKE_TESTS), [])

    def test_body_is_sanitized(self):
        body = "#![allow(unused)]\nuse lever::*;\n#[test]\nfn functional_a() {}\n"
        self.assertEqual(lt.sanitize_body(body), "#[test]\nfn functional_a() {}")

    def test_write_test_file(self):
        project = tempfile.mkdtemp(prefix="lever_lt_")
        self.addCleanup(shutil.rmtree, project, ignore_errors=True)
        path = lt.write_test_file(project, CRATE, "attacks", "#[test]\nfn attack_sol_01_x() {}")
        self.assertEqual(Path(path), Path(project, "programs", CRATE, "tests", "lever_attacks.rs"))
        content = Path(path).read_text(encoding="utf-8")
        self.assertTrue(content.startswith(lt.prelude(CRATE)))
        self.assertIn("fn attack_sol_01_x()", content)

    def test_skip_lines(self):
        body = "// SKIP SOL-05: no CPI in this program\n//skip sol-14\n#[test]\nfn attack_sol_01_a() {}"
        self.assertEqual(lt.skipped_properties(body),
                         {"SOL-05": "no CPI in this program", "SOL-14": "not applicable"})


class TestValidateBody(unittest.TestCase):

    def test_valid_bodies(self):
        self.assertEqual(validate_test_body("functional", "#[test]\nfn functional_increment() { }"), [])
        self.assertEqual(validate_test_body("attacks", "#[test]\n#[ignore]\nfn attack_sol_07_overflow() { }"), [])

    def test_problems(self):
        self.assertIn("no `#[test] fn ...` found", validate_test_body("functional", "fn helper() {}"))
        wrong = validate_test_body("functional", "#[test]\nfn increments() {}")
        self.assertTrue(any("functional_" in p for p in wrong))
        untagged = validate_test_body("attacks", "#[test]\nfn attack_mallory() {}")
        self.assertTrue(any("attack_sol_XX_" in p for p in untagged))
        copied = validate_test_body("functional", "pub mod lever {}\n#[test]\nfn functional_a() {}")
        self.assertTrue(any("lever" in p for p in copied))
        cut = validate_test_body("functional", "#[test]\nfn functional_a() {")
        self.assertTrue(any("unbalanced" in p for p in cut))


class TestParseCargoTest(unittest.TestCase):

    def test_results_and_classification(self):
        parsed = lt.parse_cargo_test(libtest_output(), crate=CRATE, suite="attacks")
        self.assertTrue(parsed["compiled"])
        self.assertEqual(parsed["tests"], {
            "attack_sol_01_mallory_increments": "FAILED", "attack_sol_02_fake_counter": "ok",
            "attack_sol_12_reinitialize": "FAILED", "attack_sol_04_alias": "ignored"})
        breach = parsed["failures"]["attack_sol_01_mallory_increments"]
        self.assertTrue(breach.startswith("LEVER_BREACH: mallory increments"))
        self.assertNotIn("RUST_BACKTRACE", breach)
        setup = parsed["failures"]["attack_sol_12_reinitialize"]
        self.assertIn("Custom(3012)", setup)
        self.assertIn("AnchorError", setup)

        classified = lt.classify(parsed)
        self.assertEqual(classified["passed"], ["attack_sol_02_fake_counter"])
        self.assertEqual(list(classified["breaches"]), ["attack_sol_01_mallory_increments"])
        self.assertEqual(list(classified["inconclusive"]), ["attack_sol_12_reinitialize"])
        self.assertEqual(classified["ignored"], ["attack_sol_04_alias"])

    def test_functional_failure_is_a_failure(self):
        output = libtest_output().replace("attack_sol_01_mallory_increments", "functional_increment")
        classified = lt.classify(lt.parse_cargo_test(output, crate=CRATE, suite="functional"))
        self.assertIn("functional_increment", classified["failed"])

    def test_compile_error_lines_count_from_the_writers_code(self):
        base = lt.prelude_line_count(CRATE)
        output = COMPILE_FAILURE.replace("{line}", str(base + 7))
        parsed = lt.parse_cargo_test(output, crate=CRATE, suite="functional")
        self.assertFalse(parsed["compiled"])
        (error,) = parsed["compile_errors"]
        self.assertIn("has no field named `payer`", error)
        self.assertIn("--> lever_functional.rs:7:9", error)

    def test_attack_property_from_name(self):
        self.assertEqual(lt.attack_property("attack_sol_07_overflow"), "SOL-07")
        self.assertIsNone(lt.attack_property("attack_overflow"))


class TestAttackSelection(unittest.TestCase):

    def test_baseline_plus_code_signals(self):
        ids, reasons = select_solana_attack_properties(CODE + "\nCpiContext::new(x, y)")
        for pid in ATTACK_BASELINE:
            self.assertIn(pid, ids)
        self.assertIn("SOL-03", reasons)  # seeds = [...]
        self.assertIn("SOL-12", reasons)  # init
        self.assertIn("SOL-05", reasons)  # CPI: not Kani-eligible, still attacked
        self.assertEqual(ids, sorted(ids))

    def test_pinned(self):
        with mock.patch.dict(os.environ, {"LEVER_SOLANA_ATTACK_PROPERTIES": "sol_12, SOL-01, bogus"}):
            ids, reasons = select_solana_attack_properties(CODE)
        self.assertEqual(ids, ["SOL-01", "SOL-12"])
        self.assertEqual(list(reasons), ["SOL-12"])


# ── SolanaAdapter.run_tests with a fake cargo ────────────────────────

class FakeCargo:
    def __init__(self, output, returncode=101, missing=False):
        self.output, self.returncode, self.missing = output, returncode, missing
        self.calls = []

    def __call__(self, cmd, cwd=None, env=None, **kwargs):
        self.calls.append((list(cmd), cwd, env))
        if self.missing:
            raise FileNotFoundError(cmd[0])
        return subprocess.CompletedProcess(cmd, self.returncode, self.output, "")


class TestRunTests(unittest.TestCase):

    def setUp(self):
        self.workspace = tempfile.mkdtemp(prefix="lever_run_tests_")
        self.addCleanup(shutil.rmtree, self.workspace, ignore_errors=True)

    def run_suite(self, fake, suite="attacks", body="#[test]\nfn attack_sol_01_x() {}"):
        with mock.patch.object(solana_adapter.subprocess, "run", fake):
            return SolanaAdapter(model_name="fake").run_tests(self.workspace, suite=suite, crate=CRATE, body=body)

    def test_results(self):
        fake = FakeCargo(libtest_output())
        result = self.run_suite(fake)
        (cmd, cwd, env), = fake.calls
        self.assertEqual(cmd, ["cargo", "test", "--manifest-path", os.path.join("programs", CRATE, "Cargo.toml"),
                               "--test", "lever_attacks", "--color", "never"])
        self.assertEqual(cwd, os.path.join(self.workspace, "simulation_env"))
        self.assertEqual(env["RUST_BACKTRACE"], "0")
        self.assertTrue(result["compiled"])
        self.assertFalse(result["success"])
        self.assertEqual(result["passed"], 1)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(list(result["breaches"]), ["attack_sol_01_mallory_increments"])
        self.assertEqual(list(result["inconclusive"]), ["attack_sol_12_reinitialize"])
        test_file = Path(self.workspace, "simulation_env", "programs", CRATE, "tests", "lever_attacks.rs")
        self.assertIn("fn attack_sol_01_x()", test_file.read_text(encoding="utf-8"))
        self.assertTrue(Path(self.workspace, "simulation_env", "test_attacks.log").is_file())

    def test_smoke_uses_levers_own_test(self):
        fake = FakeCargo("running 1 test\ntest lever_smoke_environment ... ok\n\n"
                         "test result: ok. 1 passed; 0 failed; 0 ignored", returncode=0)
        result = self.run_suite(fake, suite="smoke", body="ignored")
        self.assertTrue(result["success"])
        smoke_file = Path(self.workspace, "simulation_env", "programs", CRATE, "tests", "lever_smoke.rs")
        self.assertIn("fn lever_smoke_environment()", smoke_file.read_text(encoding="utf-8"))

    def test_compile_error_in_the_test_file(self):
        result = self.run_suite(FakeCargo(COMPILE_FAILURE.replace("{line}", "300")), suite="functional",
                                body="#[test]\nfn functional_a() {}")
        self.assertFalse(result["compiled"])
        self.assertFalse(result["infra_error"])
        self.assertTrue(result["compile_errors"])

    def test_dependency_failure_is_infra(self):
        result = self.run_suite(FakeCargo(DEPENDENCY_FAILURE))
        self.assertTrue(result["infra_error"])
        self.assertIn("could not build the test environment", result["messages"][0])

    def test_missing_cargo_is_infra(self):
        result = self.run_suite(FakeCargo("", missing=True))
        self.assertTrue(result["infra_error"])
        self.assertEqual(result["messages"], ["infra_error: cargo not found"])


# ── workflow: retries, repair loop, verdicts ─────────────────────────

def suite_result(suite, tests, failures=None, breaches=None, inconclusive=None, compiled=True, infra=False,
                 compile_errors=None):
    failures, breaches, inconclusive = failures or {}, breaches or {}, inconclusive or {}
    passed = [n for n, s in tests.items() if s == "ok"]
    return {"suite": suite, "infra_error": infra, "compiled": compiled, "compile_errors": compile_errors or [],
            "tests": tests, "passed": len(passed), "failed": len(tests) - len(passed),
            "success": compiled and not infra and len(passed) == len(tests), "failures": failures,
            "breaches": breaches, "inconclusive": inconclusive, "passed_tests": passed,
            "messages": ["infra_error: cargo not found"] if infra else [], "file": None}


SMOKE_OK = suite_result("smoke", {"lever_smoke_environment": "ok"})
FUNCTIONAL_OK = suite_result("functional", {"functional_increment": "ok"})
ATTACKS_OK = suite_result("attacks", {"attack_sol_01_mallory": "ok", "attack_sol_12_reinit": "ok"})
BREACH = suite_result("attacks", {"attack_sol_01_mallory": "FAILED", "attack_sol_12_reinit": "ok"},
                      breaches={"attack_sol_01_mallory": "LEVER_BREACH: mallory increments: accepted"})

FUNCTIONAL_BODY = "#[test]\nfn functional_increment() {\n    let env = setup();\n}\n"
ATTACK_BODY = ("// SKIP SOL-05: no CPI\n#[test]\nfn attack_sol_01_mallory() {\n    let env = setup();\n}\n"
               "#[test]\nfn attack_sol_12_reinit() {}\n")


class DynamicAdapter:
    """Builds always pass; test bodies and cargo results follow per-suite scripts."""

    model_name = "fake-model"

    def __init__(self, runs, bodies=None):
        self.runs = {suite: list(results) for suite, results in runs.items()}
        self.bodies = {suite: list(b) for suite, b in (bodies or {}).items()}
        self.writer_calls = []
        self.run_calls = []
        self.repairs = []
        self.last_build_result = None
        self.last_fidelity = None
        self.last_kani_result = None

    def generate_code(self, requirement, properties, *, feedback_constraints=None, **kw):
        return CODE

    def repair_code(self, current_code, feedback, **kw):
        self.repairs.append(feedback)
        return CODE.replace("Ok(())", "Ok(()) // repaired")

    def is_valid_source(self, code):
        return True

    def check_compilation(self, code, workspace):
        self.last_build_result = {"status": "passed", "infra_error": False, "program_name": CRATE,
                                  "program_id": PROGRAM_ID, "messages": [], "artifacts": {}, "source": code}
        return True, ""

    def generate_formal_spec(self, code, properties, **kw):
        return ""

    def generate_test_harness(self, code, properties, *, suite, previous="", problems=None, **kw):
        self.writer_calls.append({"suite": suite, "properties": [p["id"] for p in properties or []],
                                  "previous": previous, "problems": list(problems or [])})
        queue = self.bodies.get(suite)
        if queue:
            return queue.pop(0)
        return FUNCTIONAL_BODY if suite == "functional" else ATTACK_BODY

    def run_tests(self, workspace, *, suite, crate, body="", **kw):
        self.run_calls.append(suite)
        queue = self.runs[suite]
        return queue.pop(0) if len(queue) > 1 else queue[0]


class TestDynamicWorkflow(unittest.TestCase):

    def setUp(self):
        self.workspace = tempfile.mkdtemp(prefix="lever_dyn_wf_")
        self.addCleanup(shutil.rmtree, self.workspace, ignore_errors=True)

    def run_workflow(self, adapter, mode="no_lean", max_iters=3):
        ctx = PipelineContext(self.workspace, CheckpointManager(os.path.join(self.workspace, "checkpoint.json")))
        passed = workflow_solana_generate_only(ctx=ctx, adapter=adapter, requirement="a counter",
                                               mode=mode, max_iters=max_iters)
        result = json.loads(Path(self.workspace, "result.json").read_text(encoding="utf-8"))
        return passed, result

    def test_everything_passes(self):
        adapter = DynamicAdapter({"smoke": [SMOKE_OK], "functional": [FUNCTIONAL_OK], "attacks": [ATTACKS_OK]})
        passed, result = self.run_workflow(adapter)
        self.assertTrue(passed)
        dynamic = result["verification"]["litesvm_tests"]
        self.assertEqual(dynamic["status"], "passed")
        self.assertEqual(dynamic["functional"]["status"], "passed")
        self.assertEqual(dynamic["attacks"]["status"], "passed")
        self.assertEqual(dynamic["properties"]["SOL-01"], "passed")
        self.assertEqual(dynamic["properties"]["SOL-12"], "passed")
        self.assertEqual(dynamic["properties"]["SOL-02"], "untested")
        self.assertEqual(dynamic["attacks"]["skipped_properties"], {"SOL-05": "no CPI"})
        self.assertEqual(adapter.run_calls, ["smoke", "functional", "attacks"])
        attack_call = next(c for c in adapter.writer_calls if c["suite"] == "attacks")
        self.assertIn("SOL-12", attack_call["properties"])  # added from the code's `init`
        self.assertEqual(adapter.repairs, [])

    def test_breach_is_repaired(self):
        adapter = DynamicAdapter({"smoke": [SMOKE_OK], "functional": [FUNCTIONAL_OK],
                                  "attacks": [BREACH, ATTACKS_OK]})
        passed, result = self.run_workflow(adapter)
        self.assertTrue(passed)
        self.assertEqual(result["iterations"], 2)
        (feedback,) = adapter.repairs
        self.assertIn("Change the program (not the tests)", feedback)
        self.assertIn("SOL-01 (Missing Signer Check): attack `attack_sol_01_mallory` succeeded", feedback)
        self.assertIn("Remediation:", feedback)
        self.assertIn("fn attack_sol_01_mallory()", feedback)  # the attack's code is shown

    def test_breach_never_fixed(self):
        adapter = DynamicAdapter({"smoke": [SMOKE_OK], "functional": [FUNCTIONAL_OK], "attacks": [BREACH]})
        passed, result = self.run_workflow(adapter, max_iters=2)
        self.assertFalse(passed)
        self.assertEqual(result["reason"], "LiteSVM tests failed: 0 functional failure(s), 1 successful attack(s)")
        dynamic = result["verification"]["litesvm_tests"]
        self.assertEqual(dynamic["status"], "failed")
        self.assertEqual(dynamic["properties"]["SOL-01"], "breached")
        self.assertEqual(len(adapter.repairs), 1)

    def test_functional_failure_is_repaired(self):
        failing = suite_result("functional", {"functional_increment": "FAILED"},
                               failures={"functional_increment": "assertion `left == right` failed: count\n left: 0\n right: 1"})
        adapter = DynamicAdapter({"smoke": [SMOKE_OK], "functional": [failing, FUNCTIONAL_OK],
                                  "attacks": [ATTACKS_OK]})
        passed, _ = self.run_workflow(adapter)
        self.assertTrue(passed)
        self.assertIn("Functional test `functional_increment` failed", adapter.repairs[0])

    def test_test_compile_error_goes_back_to_the_writer(self):
        broken = suite_result("functional", {}, compiled=False,
                              compile_errors=["error[E0560]: no field `payer`\n  --> lever_functional.rs:7:9"])
        adapter = DynamicAdapter({"smoke": [SMOKE_OK], "functional": [broken, FUNCTIONAL_OK],
                                  "attacks": [ATTACKS_OK]})
        passed, _ = self.run_workflow(adapter)
        self.assertTrue(passed)
        functional_calls = [c for c in adapter.writer_calls if c["suite"] == "functional"]
        self.assertEqual(len(functional_calls), 2)
        self.assertEqual(functional_calls[1]["previous"], FUNCTIONAL_BODY)
        self.assertIn("no field `payer`", "\n".join(functional_calls[1]["problems"]))
        self.assertEqual(adapter.repairs, [])  # a test bug is not a program bug

    def test_unusable_body_goes_back_to_the_writer(self):
        adapter = DynamicAdapter({"smoke": [SMOKE_OK], "functional": [FUNCTIONAL_OK], "attacks": [ATTACKS_OK]},
                                 bodies={"functional": ["#[test]\nfn increments() {}", FUNCTIONAL_BODY]})
        passed, _ = self.run_workflow(adapter)
        self.assertTrue(passed)
        second = [c for c in adapter.writer_calls if c["suite"] == "functional"][1]
        self.assertTrue(any("functional_" in p for p in second["problems"]))
        self.assertEqual(adapter.run_calls.count("functional"), 1)  # the unusable file never ran

    def test_inconclusive_attacks_end_without_program_repair(self):
        stuck = suite_result("attacks", {"attack_sol_01_mallory": "FAILED"},
                             inconclusive={"attack_sol_01_mallory": "LEVER_SETUP_FAILED: alice initializes: x"})
        adapter = DynamicAdapter({"smoke": [SMOKE_OK], "functional": [FUNCTIONAL_OK], "attacks": [stuck]})
        with mock.patch.dict(os.environ, {"LEVER_TEST_WRITER_RETRIES": "1"}):
            passed, result = self.run_workflow(adapter)
        self.assertFalse(passed)
        attack_calls = [c for c in adapter.writer_calls if c["suite"] == "attacks"]
        self.assertEqual(len(attack_calls), 2)
        self.assertIn("LEVER_SETUP_FAILED", "\n".join(attack_calls[1]["problems"]))
        dynamic = result["verification"]["litesvm_tests"]
        self.assertEqual(dynamic["status"], "unknown")
        self.assertEqual(dynamic["properties"]["SOL-01"], "inconclusive")
        self.assertEqual(adapter.repairs, [])
        self.assertIn("gave no verdict", result["reason"])

    def test_smoke_failure_is_infra_and_writes_no_tests(self):
        broken_env = suite_result("smoke", {}, compiled=False, compile_errors=["error[E0432]: unresolved import"])
        adapter = DynamicAdapter({"smoke": [broken_env], "functional": [FUNCTIONAL_OK], "attacks": [ATTACKS_OK]})
        passed, result = self.run_workflow(adapter)
        self.assertFalse(passed)
        dynamic = result["verification"]["litesvm_tests"]
        self.assertEqual(dynamic["status"], "infra_error")
        self.assertIn("LiteSVM test environment check failed", dynamic["messages"][0])
        self.assertEqual(adapter.writer_calls, [])
        self.assertEqual(adapter.repairs, [])

    def test_writer_exception_is_infra(self):
        adapter = DynamicAdapter({"smoke": [SMOKE_OK], "functional": [FUNCTIONAL_OK], "attacks": [ATTACKS_OK]})
        adapter.generate_test_harness = mock.Mock(side_effect=RuntimeError("llm down"))
        passed, result = self.run_workflow(adapter)
        self.assertFalse(passed)
        self.assertEqual(result["verification"]["litesvm_tests"]["status"], "infra_error")
        self.assertIn("RuntimeError: llm down", result["reason"])

    def test_lean_only_skips_dynamic_tests(self):
        adapter = DynamicAdapter({"smoke": [SMOKE_OK], "functional": [FUNCTIONAL_OK], "attacks": [ATTACKS_OK]})
        passed, result = self.run_workflow(adapter, mode="lean_only")
        self.assertTrue(passed)
        self.assertEqual(adapter.run_calls, [])
        self.assertEqual(result["verification"]["litesvm_tests"]["status"], "skipped")
        self.assertEqual(result["decision_policy"], "anchor_build")


# ── API mapping ──────────────────────────────────────────────────────

class TestDynamicMapping(unittest.TestCase):

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="lever_dyn_map_"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def map(self, dynamic):
        from api.result_mapper import get_result_mapper
        from api.runners import RunSpec
        from api.schemas import GenerationResult

        (self.ws / "Target.rs").write_text(CODE, encoding="utf-8")
        tests_dir = self.ws / "simulation_env" / "programs" / CRATE / "tests"
        tests_dir.mkdir(parents=True)
        (tests_dir / "lever_attacks.rs").write_text(lt.prelude(CRATE) + ATTACK_BODY, encoding="utf-8")
        result = {"generation_valid": True, "passed": dynamic["status"] == "passed", "iterations": 1, "reason": "r",
                  "verification": {
                      "anchor_build": {"status": "passed", "program_name": CRATE, "program_id": PROGRAM_ID,
                                       "messages": [], "artifacts": {"program": "x.so"}},
                      "kani": {"status": "skipped", "reason": "kani not run in mode 'no_lean'",
                               "properties": {}, "messages": [], "unverified_surface": []},
                      "litesvm_tests": dynamic}}
        (self.ws / "result.json").write_text(json.dumps(result), encoding="utf-8")
        spec = RunSpec(run_id="t", name="t", requirement="", target="solana", cli_mode="no_lean",
                       max_iters=3, attack_rounds=3, workspace=self.ws)
        out = get_result_mapper("solana").map(spec, 0, [])
        GenerationResult.model_validate(out)
        return out

    @staticmethod
    def dynamic(status, breaches=None, properties=None):
        return {"status": status, "crate": CRATE, "messages": [], "feedback": [],
                "functional": {"status": "passed", "passed": ["functional_increment"], "failed": {}, "breaches": {},
                               "inconclusive": {}, "compile_errors": []},
                "attacks": {"status": "failed" if breaches else "passed", "passed": ["attack_sol_12_reinit"],
                            "failed": {}, "breaches": breaches or {}, "inconclusive": {}, "compile_errors": [],
                            "skipped_properties": {"SOL-05": "no CPI"}},
                "properties": properties or {"SOL-01": "passed", "SOL-05": "not_applicable", "SOL-12": "passed"}}

    def check(self, out, prefix):
        return next(c for c in out["verification"]["checks"] if c["name"].startswith(prefix))

    def test_passed(self):
        out = self.map(self.dynamic("passed"))
        self.assertEqual(out["verification"]["status"], "passed")
        self.assertIn("every attack was rejected", out["verification"]["detail"])
        self.assertEqual(self.check(out, "Functional tests")["status"], "passed")
        self.assertEqual(self.check(out, "Adversarial tests")["status"], "passed")
        self.assertEqual(self.check(out, "Attack · SOL-01 (Missing Signer Check)")["status"], "passed")
        self.assertEqual(self.check(out, "Attack · SOL-05")["status"], "skipped")
        attack_file = next(f for f in out["files"] if f["path"].endswith("lever_attacks.rs"))
        self.assertEqual(attack_file["path"], f"simulation_env/programs/{CRATE}/tests/lever_attacks.rs")
        self.assertTrue(attack_file["content"].startswith("// SKIP SOL-05"))  # prelude not shown

    def test_breach(self):
        out = self.map(self.dynamic("failed", breaches={"attack_sol_01_mallory": "LEVER_BREACH: accepted"},
                                    properties={"SOL-01": "breached", "SOL-12": "passed"}))
        self.assertEqual(out["verification"]["status"], "failed")
        self.assertEqual(self.check(out, "Attack · SOL-01")["status"], "failed")
        issue = next(i for i in out["issues"] if i["id"] == "breach-attack_sol_01_mallory")
        self.assertEqual(issue["severity"], "attack")
        self.assertEqual(issue["title"], "SOL-01: attack succeeded (attack_sol_01_mallory)")
        self.assertTrue(issue["file"].endswith("lever_attacks.rs"))

    def test_infra(self):
        out = self.map({"status": "infra_error", "crate": CRATE, "messages": ["infra_error: cargo not found"],
                        "functional": None, "attacks": None, "properties": {}, "feedback": []})
        self.assertEqual(out["verification"]["status"], "unknown")
        self.assertEqual(self.check(out, "Dynamic tests (LiteSVM)")["status"], "unknown")
        self.assertTrue(any(i["id"] == "litesvm-infra" for i in out["issues"]))


if __name__ == "__main__":
    unittest.main()
