"""Tests for the `anchor build` stage (no Anchor / Solana install needed).

subprocess.run is replaced by a fake that plays solana-keygen and anchor, so
these tests check how LeVer prepares the workspace, reads the build output,
feeds errors back to repair and reports the result.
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
from core.pipeline import anchor_build as ab
from core.pipeline.checkpoint import CheckpointManager
from core.pipeline.context import PipelineContext
from core.pipeline.workflows import workflow_solana_generate_only
from core.solana_config import ANCHOR_WORKSPACE_DEFAULTS

PROGRAM_ID = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"

CODE = """use anchor_lang::prelude::*;

declare_id!("Fg6PaFpoGXkYsidMpWTK6W2BeZ7FEfcYkg476zPFsLnS");

#[program]
pub mod lever_counter {
    use super::*;
    pub fn initialize(ctx: Context<Initialize>) -> Result<()> {
        Ok(())
    }
}

#[derive(Accounts)]
pub struct Initialize {}
"""

RUSTC_FAILURE = """   Compiling lever_counter v0.1.0 (/tmp/ws/simulation_env/programs/lever_counter)
error[E0425]: cannot find value `bump` in this scope
  --> programs/lever_counter/src/lib.rs:12:9
   |
12 |         bump
   |         ^^^^ not found in this scope

warning: unused variable: `ctx`
  --> programs/lever_counter/src/lib.rs:8:20
   |
8  |     pub fn initialize(ctx: Context<Initialize>) -> Result<()> {
   |                       ^^^ help: prefix it with an underscore

error[E0308]: mismatched types
  --> /tmp/ws/simulation_env/programs/lever_counter/src/lib.rs:20:5
   |
20 |     5
   |     ^ expected `Result<()>`, found integer

error: aborting due to 2 previous errors

Some errors have detailed explanations: E0308, E0425.
error: could not compile `lever_counter` (lib) due to 2 previous errors
"""


class FakeToolchain:
    """Plays solana-keygen and anchor for subprocess.run."""

    def __init__(self, build_rc=0, build_output="Finished release", make_so=True,
                 missing=(), build_timeout=False):
        self.build_rc = build_rc
        self.build_output = build_output
        self.make_so = make_so
        self.missing = set(missing)
        self.build_timeout = build_timeout
        self.calls = []

    def __call__(self, cmd, cwd=None, **kwargs):
        self.calls.append((list(cmd), cwd))
        tool = os.path.basename(cmd[0])
        if tool in self.missing:
            raise FileNotFoundError(cmd[0])
        if tool == "solana-keygen" and cmd[1] == "new":
            path = cmd[cmd.index("--outfile") + 1]
            Path(path).write_text("[1,2,3]", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if tool == "solana-keygen" and cmd[1] == "pubkey":
            return subprocess.CompletedProcess(cmd, 0, PROGRAM_ID + "\n", "")
        if tool == "anchor":
            if self.build_timeout:
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"), output=b"Compiling x", stderr=None)
            if self.build_rc == 0 and self.make_so:
                name = sorted(os.listdir(os.path.join(cwd, "programs")))[0]
                deploy = Path(cwd, "target", "deploy")
                deploy.mkdir(parents=True, exist_ok=True)
                (deploy / f"{name}.so").write_bytes(b"\x7fELF")
                idl = Path(cwd, "target", "idl")
                idl.mkdir(parents=True, exist_ok=True)
                (idl / f"{name}.json").write_text("{}", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, self.build_rc, self.build_output, "")
        raise AssertionError(f"unexpected command {cmd}")

    def anchor_calls(self):
        return [c for c in self.calls if os.path.basename(c[0][0]) == "anchor"]


class TempWorkspace(unittest.TestCase):

    def setUp(self):
        self.workspace = tempfile.mkdtemp(prefix="lever_anchor_build_")
        self.addCleanup(shutil.rmtree, self.workspace, ignore_errors=True)
        self.project = os.path.join(self.workspace, ab.ANCHOR_PROJECT_DIR)


# ── workspace generation ─────────────────────────────────────────────

class TestWorkspaceFiles(TempWorkspace):

    def test_program_name_comes_from_program_module(self):
        self.assertEqual(ab.program_name(CODE, "fallback"), "lever_counter")
        self.assertEqual(ab.program_name("#[program]\nmod vault {}", "fallback"), "vault")
        self.assertEqual(ab.program_name("no program here", "fallback"), "fallback")

    def test_program_id_is_replaced_or_inserted(self):
        replaced = ab.with_program_id(CODE, PROGRAM_ID)
        self.assertIn(f'declare_id!("{PROGRAM_ID}")', replaced)
        self.assertNotIn("Fg6PaFpo", replaced)
        inserted = ab.with_program_id("use anchor_lang::prelude::*;\n#[program]\nmod p {}\n", PROGRAM_ID)
        self.assertIn(f'declare_id!("{PROGRAM_ID}");', inserted)
        self.assertLess(inserted.index("use anchor_lang"), inserted.index("declare_id!"))

    def test_cargo_toml_pins_exact_anchor_version(self):
        toml = ab.program_cargo_toml("lever_counter", CODE, "1.0.3")
        self.assertIn('anchor-lang = { version = "=1.0.3" }', toml)
        self.assertIn('name = "lever-counter"', toml)
        self.assertIn('name = "lever_counter"', toml)
        self.assertNotIn("anchor-spl", toml)

    def test_cargo_toml_follows_what_the_source_uses(self):
        code = CODE + "\nuse anchor_spl::token::Token;\n// #[account(init_if_needed)]\n#[event_cpi]\n"
        toml = ab.program_cargo_toml("p", code, "1.0.3")
        self.assertIn('anchor-spl = { version = "=1.0.3" }', toml)
        self.assertIn('features = ["init-if-needed", "event-cpi"]', toml)
        self.assertIn('idl-build = ["anchor-lang/idl-build", "anchor-spl/idl-build"]', toml)

    def test_workspace_layout_and_stale_program_removed(self):
        ab.write_anchor_workspace(self.project, "old_name", PROGRAM_ID, CODE,
                                  anchor_version="1.0.3", cluster="localnet", wallet="~/id.json")
        paths = ab.write_anchor_workspace(self.project, "lever_counter", PROGRAM_ID, CODE,
                                          anchor_version="1.0.3", cluster="localnet", wallet="~/id.json")
        for path in paths.values():
            self.assertTrue(os.path.isfile(path), path)
        self.assertEqual(os.listdir(os.path.join(self.project, "programs")), ["lever_counter"])
        anchor_toml = Path(paths["anchor_toml"]).read_text(encoding="utf-8")
        self.assertIn(f'[programs.localnet]\nlever_counter = "{PROGRAM_ID}"', anchor_toml)

    def test_litesvm_dev_dependencies_and_stale_tests_removed(self):
        from core.solana_config import LITESVM_DEV_DEPENDENCIES
        toml = ab.program_cargo_toml("p", CODE, "1.0.3", LITESVM_DEV_DEPENDENCIES)
        self.assertIn('[dev-dependencies]\nlitesvm = "0.10.0"', toml)
        self.assertIn('solana-keypair = "3.0.1"', toml)
        stale = Path(self.project, "programs", "p", "tests", "lever_attacks.rs")
        stale.parent.mkdir(parents=True)
        stale.write_text("broken test from the last iteration", encoding="utf-8")
        ab.write_anchor_workspace(self.project, "p", PROGRAM_ID, CODE, anchor_version="1.0.3",
                                  cluster="localnet", wallet="w", dev_dependencies=LITESVM_DEV_DEPENDENCIES)
        self.assertFalse(stale.parent.exists())  # anchor build would compile it while generating the IDL

    def test_lockfile_template_is_copied_once(self):
        template = os.path.join(self.workspace, "template.lock")
        Path(template).write_text("# lock v1", encoding="utf-8")
        args = dict(anchor_version="1.0.3", cluster="localnet", wallet="w", lockfile_template=template)
        ab.write_anchor_workspace(self.project, "p", PROGRAM_ID, CODE, **args)
        lock = Path(self.project, "Cargo.lock")
        self.assertEqual(lock.read_text(encoding="utf-8"), "# lock v1")
        lock.write_text("# resolved by cargo", encoding="utf-8")
        ab.write_anchor_workspace(self.project, "p", PROGRAM_ID, CODE, **args)
        self.assertEqual(lock.read_text(encoding="utf-8"), "# resolved by cargo")


# ── build output parsing ─────────────────────────────────────────────

class TestExtractBuildErrors(unittest.TestCase):

    def test_error_blocks_only_with_target_rs_paths(self):
        errors = ab.extract_build_errors(RUSTC_FAILURE, source_path="programs/lever_counter/src/lib.rs")
        self.assertEqual(len(errors), 2)
        self.assertTrue(errors[0].startswith("error[E0425]: cannot find value `bump`"))
        self.assertIn("--> Target.rs:12:9", errors[0])
        self.assertIn("--> Target.rs:20:5", errors[1])
        joined = "\n".join(errors)
        self.assertNotIn("warning", joined)
        self.assertNotIn("aborting due to", joined)
        self.assertNotIn("could not compile", joined)
        self.assertNotIn("/tmp/ws", joined)

    def test_ansi_colours_are_removed(self):
        errors = ab.extract_build_errors("\x1b[1m\x1b[31merror\x1b[0m: something broke\n")
        self.assertEqual(errors, ["error: something broke"])

    def test_no_error_block_falls_back_to_output_tail(self):
        errors = ab.extract_build_errors("line 1\nSegmentation fault\n")
        self.assertEqual(errors, ["line 1\nSegmentation fault"])
        self.assertEqual(ab.extract_build_errors(""), ["anchor build failed without output"])


# ── SolanaAdapter.check_compilation ──────────────────────────────────

class TestCheckCompilation(TempWorkspace):

    def build(self, fake, code=CODE):
        adapter = SolanaAdapter(model_name="fake")
        with mock.patch.object(solana_adapter.subprocess, "run", fake):
            ok, errors = adapter.check_compilation(code, self.workspace)
        return adapter, ok, errors

    def test_success(self):
        fake = FakeToolchain()
        adapter, ok, errors = self.build(fake)
        self.assertTrue(ok)
        self.assertEqual(errors, "")
        result = adapter.last_build_result
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["program_name"], "lever_counter")
        self.assertEqual(result["program_id"], PROGRAM_ID)
        self.assertIn(f'declare_id!("{PROGRAM_ID}")', result["source"])
        self.assertTrue(result["artifacts"]["program"].endswith("lever_counter.so"))
        self.assertTrue(result["artifacts"]["idl"].endswith("lever_counter.json"))
        lib = Path(self.project, "programs", "lever_counter", "src", "lib.rs").read_text(encoding="utf-8")
        self.assertEqual(lib, result["source"])
        (cmd, cwd), = fake.anchor_calls()
        self.assertEqual(cmd, ["anchor", "build"])
        self.assertEqual(cwd, self.project)
        saved = json.loads(Path(self.project, "build_result.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "passed")
        self.assertNotIn("source", saved)

    def test_keypair_is_reused_on_the_next_build(self):
        fake = FakeToolchain()
        self.build(fake)
        self.build(fake)
        keygen_new = [c for c, _ in fake.calls if c[:2] == ["solana-keygen", "new"]]
        self.assertEqual(len(keygen_new), 1)

    def test_compile_errors(self):
        adapter, ok, errors = self.build(FakeToolchain(build_rc=1, build_output=RUSTC_FAILURE))
        self.assertFalse(ok)
        self.assertIn("error[E0425]", errors)
        self.assertIn("Target.rs:12:9", errors)
        self.assertEqual(adapter.last_build_result["status"], "failed")
        self.assertFalse(adapter.last_build_result["infra_error"])
        self.assertEqual(len(adapter.last_build_result["messages"]), 2)
        self.assertIn("error[E0425]", Path(self.project, "build.log").read_text(encoding="utf-8"))

    def test_exit_zero_without_so_is_a_failure(self):
        adapter, ok, _ = self.build(FakeToolchain(make_so=False))
        self.assertFalse(ok)
        self.assertEqual(adapter.last_build_result["status"], "failed")

    def test_missing_anchor_is_infra_error(self):
        adapter, ok, errors = self.build(FakeToolchain(missing={"anchor"}))
        self.assertFalse(ok)
        self.assertTrue(adapter.last_build_result["infra_error"])
        self.assertEqual(errors, "infra_error: anchor not found")

    def test_missing_keygen_is_infra_error(self):
        fake = FakeToolchain(missing={"solana-keygen"})
        adapter, ok, errors = self.build(fake)
        self.assertFalse(ok)
        self.assertTrue(adapter.last_build_result["infra_error"])
        self.assertIn("solana-keygen not found", errors)
        self.assertEqual(fake.anchor_calls(), [])

    def test_timeout_is_infra_error(self):
        with mock.patch.dict(os.environ, {"ANCHOR_BUILD_TIMEOUT": "42"}):
            adapter, ok, errors = self.build(FakeToolchain(build_timeout=True))
        self.assertFalse(ok)
        self.assertTrue(adapter.last_build_result["infra_error"])
        self.assertEqual(errors, "infra_error: anchor build timeout after 42s")

    def test_compile_stage_is_advertised(self):
        self.assertIn("compile", SolanaAdapter.implemented_stages)
        self.assertNotIn("compile", SolanaAdapter().describe()["missing_stages"])


# ── workflow: build gate and repair loop ─────────────────────────────

class ScriptedAdapter:
    """Fake adapter whose builds follow a script of (ok, messages, infra) tuples."""

    model_name = "fake-model"

    def __init__(self, builds):
        self.builds = list(builds)
        self.repairs = []
        self.built = []
        self.spec_calls = []
        self.last_fidelity = None
        self.last_kani_result = None
        self.last_build_result = None

    def generate_code(self, requirement, properties, *, feedback_constraints=None, **kw):
        return CODE

    def repair_code(self, current_code, feedback, **kw):
        self.repairs.append((current_code, feedback))
        return CODE.replace("Ok(())", f"Ok(()) // repair {len(self.repairs)}")

    def is_valid_source(self, code):
        return "anchor_lang" in code

    def check_compilation(self, code, workspace):
        self.built.append(code)
        ok, messages, infra = self.builds.pop(0)
        self.last_build_result = {
            "status": "infra_error" if infra else ("passed" if ok else "failed"), "infra_error": infra,
            "program_name": "lever_counter", "program_id": PROGRAM_ID, "messages": messages,
            "artifacts": {"program": "x.so"} if ok else {}, "source": ab.with_program_id(code, PROGRAM_ID),
        }
        return ok, "\n\n".join(messages)

    def generate_formal_spec(self, code, properties, **kw):
        self.spec_calls.append(code)
        return ""

    def generate_test_harness(self, code, properties, *, suite="functional", **kw):
        return "#[test]\nfn functional_ok() {}\n" if suite == "functional" else "#[test]\nfn attack_sol_01_ok() {}\n"

    def run_tests(self, workspace, *, suite, crate, body="", **kw):
        """Every LiteSVM suite passes here; the dynamic stage has its own tests (test_litesvm_tests.py)."""
        name = {"smoke": "lever_smoke_environment", "functional": "functional_ok", "attacks": "attack_sol_01_ok"}[suite]
        return {"suite": suite, "infra_error": False, "compiled": True, "compile_errors": [], "tests": {name: "ok"},
                "passed": 1, "failed": 0, "success": True, "failures": {}, "breaches": {}, "inconclusive": {},
                "passed_tests": [name], "messages": [], "file": None}



class TestBuildWorkflow(TempWorkspace):

    def run_workflow(self, adapter, mode="no_lean", max_iters=3):
        ctx = PipelineContext(self.workspace, CheckpointManager(os.path.join(self.workspace, "checkpoint.json")))
        passed = workflow_solana_generate_only(ctx=ctx, adapter=adapter, requirement="counter",
                                               mode=mode, max_iters=max_iters)
        result = json.loads(Path(self.workspace, "result.json").read_text(encoding="utf-8"))
        return passed, result, ctx

    def test_build_passes_first_time(self):
        adapter = ScriptedAdapter([(True, [], False)])
        passed, result, _ = self.run_workflow(adapter)
        self.assertTrue(passed)
        self.assertEqual(result["decision_policy"], "anchor_build+litesvm")
        self.assertEqual(result["verification"]["litesvm_tests"]["status"], "passed")
        build = result["verification"]["anchor_build"]
        self.assertEqual(build["status"], "passed")
        self.assertEqual(build["program_id"], PROGRAM_ID)
        self.assertEqual(result["verification"]["kani"]["status"], "skipped")
        target = Path(self.workspace, "Target.rs").read_text(encoding="utf-8")
        self.assertIn(f'declare_id!("{PROGRAM_ID}")', target)
        self.assertEqual(adapter.repairs, [])

    def test_compile_errors_are_repaired(self):
        error = "error[E0425]: cannot find value `bump`\n  --> Target.rs:12:9"
        adapter = ScriptedAdapter([(False, [error], False), (True, [], False)])
        passed, result, ctx = self.run_workflow(adapter, mode="full")
        self.assertTrue(passed)
        self.assertEqual(result["iterations"], 2)
        (repaired_code, feedback), = adapter.repairs
        self.assertIn(f'declare_id!("{PROGRAM_ID}")', repaired_code)
        self.assertIn("anchor build failed", feedback)
        self.assertIn(error, feedback)
        # Compiler errors steer only the next repair; they are not permanent constraints.
        self.assertEqual(ctx.feedback_constraints, [])
        self.assertEqual(len(adapter.spec_calls), 1)  # Kani runs only on the program that built

    def test_build_never_passes(self):
        error = "error[E0308]: mismatched types"
        adapter = ScriptedAdapter([(False, [error], False)] * 2)
        passed, result, _ = self.run_workflow(adapter, mode="full", max_iters=2)
        self.assertFalse(passed)
        self.assertTrue(result["generation_valid"])
        self.assertEqual(result["reason"], f"anchor build failed: {error}")
        self.assertEqual(result["verification"]["anchor_build"]["status"], "failed")
        self.assertEqual(result["verification"]["kani"]["reason"], "anchor build did not pass")
        self.assertEqual(adapter.spec_calls, [])
        _, second_feedback = adapter.repairs[0]
        self.assertEqual(second_feedback.count(error), 1)

    def test_infra_error_stops_without_repair(self):
        adapter = ScriptedAdapter([(False, ["infra_error: anchor not found"], True)])
        passed, result, _ = self.run_workflow(adapter)
        self.assertFalse(passed)
        self.assertEqual(result["iterations"], 1)
        self.assertEqual(adapter.repairs, [])
        self.assertEqual(result["verification"]["anchor_build"]["status"], "infra_error")
        self.assertIn("anchor not found", result["reason"])

    def test_check_compilation_exception_is_infra_error(self):
        adapter = ScriptedAdapter([])
        adapter.check_compilation = mock.Mock(side_effect=RuntimeError("boom"))
        passed, result, _ = self.run_workflow(adapter)
        self.assertFalse(passed)
        self.assertEqual(result["verification"]["anchor_build"]["status"], "infra_error")
        self.assertIn("RuntimeError: boom", result["reason"])


# ── API: progress stages and result mapping ──────────────────────────

class TestApiMapping(TempWorkspace):

    def map(self, result_json, mode="no_lean"):
        from api.result_mapper import get_result_mapper
        from api.runners import RunSpec
        from api.schemas import GenerationResult

        ws = Path(self.workspace)
        (ws / "Target.rs").write_text(CODE, encoding="utf-8")
        (ws / "result.json").write_text(json.dumps(result_json), encoding="utf-8")
        spec = RunSpec(run_id="t", name="t", requirement="", target="solana", cli_mode=mode,
                       max_iters=3, attack_rounds=3, workspace=ws)
        out = get_result_mapper("solana").map(spec, 0, [])
        GenerationResult.model_validate(out)
        return out

    @staticmethod
    def result(build, kani=None):
        return {"generation_valid": True, "passed": build.get("status") == "passed", "iterations": 1,
                "reason": "r", "verification": {
                    "anchor_build": build,
                    "kani": kani or {"status": "skipped", "reason": "kani not run in mode 'no_lean'",
                                     "properties": {}, "messages": [], "unverified_surface": []},
                    "anchor_test": "not_implemented"}}

    def build_check(self, out):
        return next(c for c in out["verification"]["checks"] if c["name"].startswith("Anchor build"))

    def test_build_passed_no_lean(self):
        out = self.map(self.result({"status": "passed", "program_name": "lever_counter", "program_id": PROGRAM_ID,
                                    "messages": [], "artifacts": {"program": "a.so", "idl": "a.json"}}))
        self.assertEqual(out["verification"]["status"], "passed")
        self.assertEqual(self.build_check(out)["status"], "passed")
        self.assertIn(PROGRAM_ID, self.build_check(out)["detail"])
        self.assertEqual(out["files"][0]["path"], "programs/lever_counter/src/lib.rs")
        kani = next(c for c in out["verification"]["checks"] if c["name"].startswith("Kani"))
        self.assertEqual(kani["status"], "skipped")

    def test_build_failed_lists_compiler_errors(self):
        error = "error[E0425]: cannot find value `bump`\n  --> Target.rs:12:9"
        out = self.map(self.result({"status": "failed", "program_name": "lever_counter", "program_id": PROGRAM_ID,
                                    "messages": [error], "artifacts": {}}))
        self.assertEqual(out["verification"]["status"], "failed")
        self.assertEqual(self.build_check(out)["status"], "failed")
        issue = next(i for i in out["issues"] if i["id"] == "anchor-build-0")
        self.assertEqual(issue["line"], 12)
        self.assertEqual(issue["file"], "programs/lever_counter/src/lib.rs")

    def test_build_infra_error_is_unknown(self):
        out = self.map(self.result({"status": "infra_error", "program_name": None, "program_id": None,
                                    "messages": ["infra_error: anchor not found"], "artifacts": {}}))
        self.assertEqual(out["verification"]["status"], "unknown")
        self.assertEqual(self.build_check(out)["status"], "unknown")
        self.assertTrue(any(i["id"] == "anchor-build-infra" for i in out["issues"]))

    def test_runs_from_before_the_build_stage_still_map(self):
        legacy = self.result({})
        legacy["verification"]["anchor_build"] = "not_implemented"
        out = self.map(legacy)
        self.assertEqual(self.build_check(out)["status"], "skipped")
        self.assertEqual(out["files"][0]["path"],
                         f"programs/{ANCHOR_WORKSPACE_DEFAULTS['program_name']}/src/lib.rs")

    def test_progress_lines_map_to_ui_stages(self):
        from api.runners import StageParser
        parser = StageParser("solana")
        self.assertEqual(parser.stage_for("3. Anchor build (anchor build)..."), "Compile")
        self.assertEqual(parser.stage_for("4. Kani verification (mode: full)..."), "Formal checks")
        self.assertEqual(parser.stage_for("5. Dynamic tests (LiteSVM: functional + adversarial)..."),
                         "Dynamic tests")
        self.assertIsNone(parser.stage_for("5. Dynamic tests: skipped in mode lean_only."))


if __name__ == "__main__":
    unittest.main()
