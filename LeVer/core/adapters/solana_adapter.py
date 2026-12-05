# ──────────────────────────────────────────────────────────────────────
# core/adapters/solana_adapter.py  (Blue Box)
# SolanaAdapter(TargetAdapter)
#
# Phase 1 (implemented):
#   generate_code()   → core.solana_agents.AnchorCoder.generate_anchor_code()
#   repair_code()     → core.solana_agents.AnchorCoder.repair_anchor_code()
#   is_valid_source() → core.pipeline.solana_utils.is_plausible_anchor_source()
#
# Phase 2 (implemented):
#   generate_formal_spec()   → core.solana_agents.KaniHarnessWriter (scaffold fallback)
#   verify_spec()            → "cargo kani" on a standalone crate (pipeline/kani_utils.py)
#   extract_counterexample() → kani_utils.extract_kani_counterexample()
#   check_compilation()      → "anchor build" in <workspace>/simulation_env
#                              (pipeline/anchor_build.py)
#   generate_test_harness()  → core.solana_agents.AnchorTestWriter: LiteSVM tests,
#                              functional (2a) or adversarial (2b)
#   run_tests()              → "cargo test" with LiteSVM, in-process, no validator
#                              (pipeline/litesvm_tests.py)
# ──────────────────────────────────────────────────────────────────────

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from core.adapters.base import TargetAdapter


#: Default wall-clock limit for one ``cargo kani`` run, in seconds.
DEFAULT_KANI_TIMEOUT = 300
#: Environment variable that overrides DEFAULT_KANI_TIMEOUT.
KANI_TIMEOUT_ENV = "KANI_TIMEOUT"
#: Flags passed to every ``cargo kani`` run.
KANI_ARGS = ("--output-format", "regular", "-Z", "concrete-playback", "--concrete-playback=print")
#: Per-harness limit (seconds) used when the all-harness run times out.
DEFAULT_KANI_HARNESS_TIMEOUT = 180
#: Environment variable that overrides DEFAULT_KANI_HARNESS_TIMEOUT.
KANI_HARNESS_TIMEOUT_ENV = "KANI_HARNESS_TIMEOUT"
#: Loop bound for harnesses without their own #[kani::unwind]; $KANI_DEFAULT_UNWIND
#: overrides it, and 0 turns it off. Without a bound a long loop can run until timeout.
DEFAULT_KANI_UNWIND = 64


def _kani_args() -> List[str]:
    """KANI_ARGS plus ``--default-unwind N`` (N from $KANI_DEFAULT_UNWIND, else 64)."""
    raw = os.getenv("KANI_DEFAULT_UNWIND", "").strip()
    try:
        unwind = int(raw) if raw else DEFAULT_KANI_UNWIND
    except ValueError:
        unwind = DEFAULT_KANI_UNWIND
    return list(KANI_ARGS) + (["--default-unwind", str(unwind)] if unwind > 0 else [])


def _harness_timeout() -> float:
    raw = os.getenv(KANI_HARNESS_TIMEOUT_ENV, "").strip()
    try:
        value = float(raw) if raw else DEFAULT_KANI_HARNESS_TIMEOUT
    except ValueError:
        value = DEFAULT_KANI_HARNESS_TIMEOUT
    return value if value > 0 else DEFAULT_KANI_HARNESS_TIMEOUT


def kani_command(cli: str) -> List[str]:
    """Build the argv prefix for ``cargo kani`` from a CARGO_KANI_CLI setting.

    Accepts ``"cargo kani"`` (run through cargo) or ``"cargo-kani"`` / a path to it
    (run the plugin binary directly). Cargo runs a plugin as ``cargo-kani kani <args>``,
    so when the binary is called directly the ``kani`` subcommand word is added to
    match exactly what cargo would pass.
    """
    cli = (cli or "").strip() or "cargo-kani"
    parts = [cli] if os.path.isfile(cli) else cli.split()
    leaf = os.path.basename(parts[-1]).lower()
    if leaf.endswith(".exe"):
        leaf = leaf[:-4]
    if leaf == "cargo-kani":
        parts.append("kani")
    return parts


def _resolve_timeout(timeout: Optional[float]) -> float:
    """*timeout* if given, else $KANI_TIMEOUT, else DEFAULT_KANI_TIMEOUT."""
    if timeout is not None:
        return float(timeout)
    raw = os.getenv(KANI_TIMEOUT_ENV, "").strip()
    try:
        value = float(raw) if raw else DEFAULT_KANI_TIMEOUT
    except ValueError:
        value = DEFAULT_KANI_TIMEOUT
    return value if value > 0 else DEFAULT_KANI_TIMEOUT


def _fmt_seconds(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


# ── anchor build helpers ─────────────────────────────────────────────

class _ToolError(Exception):
    """A required CLI is missing or failed: an infrastructure problem, not a code problem."""


def _build_timeout(timeout: Optional[float]) -> float:
    """*timeout* if given, else $ANCHOR_BUILD_TIMEOUT, else DEFAULT_ANCHOR_BUILD_TIMEOUT."""
    from core import solana_config

    if timeout is not None:
        return float(timeout)
    raw = os.getenv(solana_config.ANCHOR_BUILD_TIMEOUT_ENV, "").strip()
    try:
        value = float(raw) if raw else solana_config.DEFAULT_ANCHOR_BUILD_TIMEOUT
    except ValueError:
        value = solana_config.DEFAULT_ANCHOR_BUILD_TIMEOUT
    return value if value > 0 else solana_config.DEFAULT_ANCHOR_BUILD_TIMEOUT


def _positive_env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    return value if value > 0 else default


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def _keygen(cli: str, args: List[str]) -> str:
    cmd = cli.split() + args
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=60)
    except FileNotFoundError as exc:
        raise _ToolError(f"{cmd[0]} not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise _ToolError(f"{' '.join(cmd)} timed out") from exc
    if proc.returncode != 0:
        detail = ((proc.stderr or "") + (proc.stdout or "")).strip().splitlines()
        raise _ToolError(f"{' '.join(cmd[:2])} failed: {detail[-1] if detail else proc.returncode}")
    return (proc.stdout or "").strip()


def _program_keypair_id(keygen_cli: str, keypair_path: str) -> str:
    """Public key of the program keypair at *keypair_path*, creating the keypair if missing."""
    if not os.path.isfile(keypair_path):
        os.makedirs(os.path.dirname(keypair_path), exist_ok=True)
        _keygen(keygen_cli, ["new", "--no-bip39-passphrase", "--silent", "--outfile", keypair_path])
    pubkey = _keygen(keygen_cli, ["pubkey", keypair_path]).split()
    if not pubkey:
        raise _ToolError(f"{keygen_cli} pubkey printed nothing for {keypair_path}")
    return pubkey[-1]


class SolanaAdapter(TargetAdapter):
    """Adapter for Solana / Anchor targets (Anchor CLI + Kani Model Checker)."""

    target = "solana"
    toolchain = "Anchor CLI + LiteSVM + Kani"
    required_tools = ("anchor", "solana", "cargo", "cargo-kani")
    optional_tools = ()
    implemented_stages = ("generate", "repair", "validate", "compile", "formal_spec", "verify",
                          "test_harness", "run_tests", "counterexample")

    def __init__(self, model_name: Optional[str] = None, **kwargs: Any):
        self.model_name = model_name or os.getenv("LLM_MODEL") or None
        self._coder = None
        self._harness_writer = None
        #: Fidelity of the last generated Kani spec (set by the spec stage), if known.
        self.last_fidelity: Optional[str] = None
        #: Contents of kani_result.json from the last verify_spec() call.
        self.last_kani_result: Optional[Dict[str, Any]] = None
        #: Contents of build_result.json from the last check_compilation() call.
        self.last_build_result: Optional[Dict[str, Any]] = None
        self._test_writer = None

    @property
    def coder(self):
        if self._coder is None:
            from core.solana_agents import AnchorCoder
            self._coder = AnchorCoder(model_name=self.model_name)
        return self._coder

    @property
    def harness_writer(self):
        if self._harness_writer is None:
            from core.solana_agents import KaniHarnessWriter
            self._harness_writer = KaniHarnessWriter(model_name=self.model_name)
        return self._harness_writer

    # ── Code Generation ──────────────────────────────────────────────
    def generate_code(self, requirement, properties, *, feedback_constraints=None, **kwargs) -> str:
        return self.coder.generate_anchor_code(requirement, properties or [], feedback_constraints=feedback_constraints)

    def repair_code(self, current_code, feedback, *, properties=None, **kwargs) -> str:
        return self.coder.repair_anchor_code(current_code, feedback, properties=properties)

    # ── Validation ───────────────────────────────────────────────────
    def is_valid_source(self, code: str) -> bool:
        from core.pipeline.solana_utils import is_plausible_anchor_source
        return is_plausible_anchor_source(code)

    def check_compilation(
        self, code: str, workspace: str, *, timeout: Optional[float] = None
    ) -> Tuple[bool, str]:
        """Run ``anchor build`` on *code* in ``<workspace>/simulation_env``.

        The crate is named after the ``#[program]`` module. Its program id comes
        from ``target/deploy/<name>-keypair.json`` (created with solana-keygen on
        the first build and reused by later iterations), and ``declare_id!`` is
        set to it. The source that was actually built is kept in
        ``last_build_result["source"]``.

        Returns ``(True, "")`` when the build succeeds and produced the program
        ``.so``; otherwise ``(False, errors)`` where *errors* are the compiler's
        error blocks with paths shown as ``Target.rs``. A missing tool or a
        timeout is an infrastructure error (``infra_error`` true in
        ``last_build_result``), not a fault of the code.
        """
        from core import solana_config
        from core.pipeline import anchor_build as ab

        defaults = solana_config.ANCHOR_WORKSPACE_DEFAULTS
        name = ab.program_name(code, defaults["program_name"])
        project = os.path.join(workspace, ab.ANCHOR_PROJECT_DIR)
        deploy_dir = os.path.join(project, "target", "deploy")
        result: Dict[str, Any] = {
            "status": "infra_error", "infra_error": True, "program_name": name, "program_id": None,
            "anchor_version": defaults["anchor_version"], "messages": [], "artifacts": {},
            "source": code, "project_dir": project,
        }

        try:
            program_id = _program_keypair_id(
                solana_config.SOLANA_KEYGEN_CLI, os.path.join(deploy_dir, f"{name}-keypair.json")
            )
        except _ToolError as exc:
            result["messages"] = [f"infra_error: {exc}"]
            return self._finish_build(project, result, "")

        source = ab.with_program_id(code, program_id)
        result.update(program_id=program_id, source=source)
        ab.write_anchor_workspace(
            project, name, program_id, source,
            anchor_version=defaults["anchor_version"],
            cluster=solana_config.SOLANA_CLUSTER,
            wallet=solana_config.SOLANA_TEST_CONFIG["accounts"]["Deployer"]["keypair_path"],
            lockfile_template=ab.lockfile_template(),
            dev_dependencies=solana_config.LITESVM_DEV_DEPENDENCIES,
        )

        limit = _build_timeout(timeout)
        cmd = solana_config.ANCHOR_CLI.split() + ["build"]
        result["command"] = cmd
        env = dict(os.environ, CARGO_TERM_COLOR="never", NO_COLOR="1")
        try:
            proc = subprocess.run(
                cmd, cwd=project, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=limit, env=env,
            )
        except FileNotFoundError:
            result["messages"] = [f"infra_error: {cmd[0]} not found"]
            return self._finish_build(project, result, "")
        except subprocess.TimeoutExpired as exc:
            result["messages"] = [f"infra_error: anchor build timeout after {_fmt_seconds(limit)}s"]
            return self._finish_build(project, result, _text(exc.stdout) + _text(exc.stderr))

        output = (proc.stdout or "") + (proc.stderr or "")
        so_path = os.path.join(deploy_dir, f"{name}.so")
        idl_path = os.path.join(project, "target", "idl", f"{name}.json")
        result["infra_error"] = False
        result["returncode"] = proc.returncode
        if proc.returncode == 0 and os.path.isfile(so_path):
            result["status"] = "passed"
            result["artifacts"] = {"program": so_path, **({"idl": idl_path} if os.path.isfile(idl_path) else {})}
        else:
            result["status"] = "failed"
            result["messages"] = ab.extract_build_errors(
                output, source_path=f"programs/{name}/src/lib.rs"
            ) if proc.returncode != 0 else [f"anchor build exited 0 but produced no {name}.so"]
        return self._finish_build(project, result, output)

    def _finish_build(self, project: str, result: Dict[str, Any], output: str) -> Tuple[bool, str]:
        """Save build.log / build_result.json, set last_build_result, return the stage verdict."""
        os.makedirs(project, exist_ok=True)
        from core.pipeline.anchor_build import strip_ansi
        with open(os.path.join(project, "build.log"), "w", encoding="utf-8", newline="\n") as f:
            f.write(strip_ansi(output))
        saved = {k: v for k, v in result.items() if k != "source"}
        with open(os.path.join(project, "build_result.json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(saved, f, indent=2)
        self.last_build_result = result
        ok = result["status"] == "passed"
        return ok, "" if ok else "\n\n".join(result["messages"])

    # ── Formal Verification ──────────────────────────────────────────
    def generate_formal_spec(self, code, properties, **kwargs) -> str:
        """Kani crate ``lib.rs`` for the Kani-eligible subset of *properties*.

        Returns "" (and leaves ``last_fidelity`` unchanged) when no property is
        Kani-eligible. Otherwise sets ``last_fidelity`` to:
          - ``"real"``     — the program's dependency-free ``logic`` module is verified;
          - ``"model"``    — harnesses check an LLM-written plain-struct model;
          - ``"scaffold"`` — the LLM failed or its output was rejected, so the
                             always-failing scaffolds were returned (fail-closed).
        """
        from core.pipeline.kani_utils import extract_logic_module
        from core.solana_agents import kani_property_ids

        eligible = kani_property_ids(properties)
        if not eligible:
            return ""
        logic = extract_logic_module(code)
        self.last_fidelity = "real" if logic is not None else "model"
        writer = self.harness_writer
        spec = writer.write_kani_harness(code, eligible, logic_module=logic,
                                         compiler_feedback=kwargs.get("compiler_feedback"))
        if writer.last_used_fallback:
            self.last_fidelity = "scaffold"
        return spec

    def verify_spec(
        self, spec: str, workspace: str, *, timeout: Optional[float] = None, **kwargs: Any
    ) -> Tuple[bool, List[str]]:
        """Run ``cargo kani`` on *spec* (the Kani crate's ``src/lib.rs``).

        The crate is written to ``<workspace>/kani_workspace`` and the result is saved
        there as ``kani_result.json`` (also kept in ``self.last_kani_result``).

        Returns ``(True, [])`` only when Kani reports success. Otherwise returns
        ``(False, messages)`` with one ``"<SOL-XX> <harness>: <description> @ <location>"``
        message per failed check. A missing ``cargo-kani`` or a timeout is an
        infrastructure error (``"infra_error: ..."`` message, ``infra_error`` true in
        the JSON), never a verification failure.

        *timeout* (seconds) defaults to $KANI_TIMEOUT, else 300.
        """
        from core import solana_config
        from core.pipeline.kani_utils import parse_kani_output, write_kani_crate

        crate_dir = write_kani_crate(os.path.join(workspace, "kani_workspace"), spec)
        limit = _resolve_timeout(timeout)
        cmd = kani_command(solana_config.CARGO_KANI_CLI) + _kani_args()

        infra_message: Optional[str] = None
        timed_out = False
        try:
            proc = subprocess.run(
                cmd,
                cwd=crate_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=limit,
            )
        except FileNotFoundError:
            infra_message = "infra_error: cargo-kani not found"
        except subprocess.TimeoutExpired:
            infra_message = f"infra_error: kani timeout after {_fmt_seconds(limit)}s"
            timed_out = True

        names = _spec_harness_names(spec) if timed_out else []
        # With one harness, running it again on its own would only repeat the same run.
        per_harness = _run_per_harness(cmd, crate_dir, names) if len(names) > 1 else None
        if per_harness is not None:
            infra_message = None
            result, messages = per_harness
        elif infra_message is not None:
            result: Dict[str, Any] = {
                "success": False,
                "verified": 0,
                "failed": 0,
                "passed_checks": [],
                "failed_checks": [],
                "undetermined_checks": [],
                "checks": [],
                "harnesses": {},
                "errors": [infra_message],
                "counterexamples": [],
            }
            messages = [infra_message]
        else:
            result = parse_kani_output(proc.stdout or "", proc.stderr or "", proc.returncode)
            messages = [] if result["success"] else _kani_failure_messages(result, proc.returncode)

        result["infra_error"] = infra_message is not None
        result["fidelity"] = self.last_fidelity or "unknown"
        result["properties"] = _kani_property_map(result)
        result["command"] = cmd

        with open(os.path.join(crate_dir, "kani_result.json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(result, f, indent=2)
        self.last_kani_result = result

        if infra_message is None and result["success"]:
            return True, []
        return False, messages

    # ── Testing / Simulation (LiteSVM, no validator) ─────────────────
    @property
    def test_writer(self):
        if self._test_writer is None:
            from core.solana_agents import AnchorTestWriter
            self._test_writer = AnchorTestWriter(model_name=self.model_name)
        return self._test_writer

    def generate_test_harness(self, code, properties, *, suite: str = "functional", requirement: str = "",
                              crate: str = "", idl: str = "", previous: str = "",
                              problems: Optional[List[str]] = None, **kwargs) -> str:
        """LLM-written LiteSVM test functions for *suite* ("functional" or "attacks").

        *properties* are catalogue entries (dicts) to attack; ignored for "functional".
        *previous* + *problems* ask the writer to fix an earlier file.
        """
        return self.test_writer.write_tests(
            suite, requirement=requirement, code=code, crate=crate, idl=idl,
            properties=properties, previous=previous, problems=problems,
        )

    def run_tests(self, workspace: str, *, suite: str, crate: str, body: str = "",
                  timeout: Optional[float] = None, **kwargs) -> Dict[str, Any]:
        """Write ``lever_<suite>.rs`` (prelude + *body*) and run it with ``cargo test``.

        Needs a successful check_compilation() first (the test loads
        ``target/deploy/<crate>.so``). *suite* "smoke" runs LeVer's own environment
        check and ignores *body*.

        Returns ``success``/``passed``/``failed``/``details`` (base contract) plus
        ``compiled``, ``compile_errors``, ``tests``, and the classification from
        core.pipeline.litesvm_tests.classify (``failed``/``breaches``/``inconclusive``
        are ``{test: message}``; ``failed`` in the base contract is the count of
        tests that did not pass). A missing cargo, a timeout, or a build problem
        outside the test file is ``infra_error``.
        """
        from core import solana_config
        from core.pipeline import litesvm_tests as lt
        from core.pipeline.anchor_build import ANCHOR_PROJECT_DIR, strip_ansi

        project = os.path.join(workspace, ANCHOR_PROJECT_DIR)
        if suite == "smoke":
            body = lt.SMOKE_TESTS
        path = lt.write_test_file(project, crate, suite, body)
        stem = lt.test_file_stem(suite)
        cmd = solana_config.CARGO_CLI.split() + [
            "test", "--manifest-path", os.path.join("programs", crate, "Cargo.toml"),
            "--test", stem, "--color", "never",
        ]
        limit = _positive_env_float(solana_config.LITESVM_TEST_TIMEOUT_ENV,
                                    solana_config.DEFAULT_LITESVM_TEST_TIMEOUT) if timeout is None else float(timeout)
        env = dict(os.environ, CARGO_TERM_COLOR="never", NO_COLOR="1", RUST_BACKTRACE="0")
        base: Dict[str, Any] = {
            "suite": suite, "file": path, "command": cmd, "infra_error": False, "compiled": False,
            "compile_errors": [], "tests": {}, "passed": 0, "failed": 0, "success": False,
            "breaches": {}, "inconclusive": {}, "failures": {}, "ignored": [], "messages": [],
        }

        def finish(result: Dict[str, Any], output: str) -> Dict[str, Any]:
            output = strip_ansi(output)
            result["details"] = output[-20000:]
            with open(os.path.join(project, f"test_{suite}.log"), "w", encoding="utf-8", newline="\n") as f:
                f.write(output)
            return result

        try:
            proc = subprocess.run(cmd, cwd=project, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=limit, env=env)
        except FileNotFoundError:
            return finish({**base, "infra_error": True, "messages": [f"infra_error: {cmd[0]} not found"]}, "")
        except subprocess.TimeoutExpired as exc:
            return finish({**base, "infra_error": True,
                           "messages": [f"infra_error: cargo test timeout after {_fmt_seconds(limit)}s"]},
                          _text(exc.stdout) + _text(exc.stderr))

        output = (proc.stdout or "") + (proc.stderr or "")
        parsed = lt.parse_cargo_test(output, crate=crate, suite=suite)
        result = {**base, "compiled": parsed["compiled"], "compile_errors": parsed["compile_errors"],
                  "tests": parsed["tests"], "failures": parsed["failures"], "returncode": proc.returncode}
        if not parsed["compiled"]:
            if not any(f"{stem}.rs" in e for e in parsed["compile_errors"]):
                # The test file itself was fine; cargo could not build or fetch its dependencies.
                result["infra_error"] = True
                result["messages"] = ["infra_error: cargo test could not build the test environment: "
                                      + (parsed["compile_errors"][0] if parsed["compile_errors"] else "no output")]
            return finish(result, output)

        classified = lt.classify(parsed)
        result.update(
            passed=len(classified["passed"]),
            failed=len(parsed["tests"]) - len(classified["passed"]) - len(classified["ignored"]),
            failures=classified["failed"], breaches=classified["breaches"],
            inconclusive=classified["inconclusive"], ignored=classified["ignored"],
            passed_tests=classified["passed"],
        )
        result["success"] = proc.returncode == 0 and result["failed"] == 0
        return finish(result, output)

    # ── Counterexample Extraction ────────────────────────────────────
    def extract_counterexample(self, tool_output: str) -> Optional[Dict[str, Any]]:
        """Counterexample for the first failing Kani check in *tool_output*, or None."""
        from core.pipeline.kani_utils import extract_kani_counterexample
        return extract_kani_counterexample(tool_output) or None


# ── Kani result helpers ──────────────────────────────────────────────

def _spec_harness_names(spec: str) -> List[str]:
    """Names of the ``sol_XX_...`` harness functions in *spec*, in source order."""
    import re
    from core.pipeline.kani_utils import _mask_rust, harness_property_id

    names: List[str] = []
    for name in re.findall(r"\bfn\s+(sol_\d{2}_\w*)\s*\(", _mask_rust(spec or "")):
        if harness_property_id(name) and name not in names:
            names.append(name)
    return names


def _run_per_harness(cmd: List[str], crate_dir: str, names: List[str]):
    """Run ``cargo kani --harness <name>`` once per harness, each with its own time limit.

    Returns ``(result, messages)`` merged over all runs, or None when there are no
    harness names or every run timed out (the caller keeps its infra_error then).
    A harness that times out is recorded with verdict ``TIMEOUT``, so only its own
    property becomes undetermined.
    """
    from core.pipeline.kani_utils import harness_property_id, parse_kani_output

    if not names:
        return None
    limit = _harness_timeout()
    merged: Dict[str, Any] = {
        "success": True, "verified": 0, "failed": 0, "passed_checks": [], "failed_checks": [],
        "undetermined_checks": [], "checks": [], "harnesses": {}, "errors": [], "counterexamples": [],
    }
    timeouts: List[str] = []
    last_rc = 0
    for name in names:
        try:
            proc = subprocess.run(
                cmd + ["--harness", name], cwd=crate_dir, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=limit,
            )
        except subprocess.TimeoutExpired:
            timeouts.append(name)
            merged["harnesses"][name] = "TIMEOUT"
            merged["success"] = False
            continue
        part = parse_kani_output(proc.stdout or "", proc.stderr or "", proc.returncode)
        last_rc = proc.returncode
        for key in ("passed_checks", "failed_checks", "undetermined_checks", "checks",
                    "errors", "counterexamples"):
            merged[key].extend(part[key])
        merged["harnesses"].update(part["harnesses"])
        if part.get("vacuous"):
            merged.setdefault("vacuous", []).extend(part["vacuous"])
        if not part["harnesses"]:
            merged["harnesses"].setdefault(name, "UNKNOWN")
        merged["success"] = merged["success"] and part["success"]
    if len(timeouts) == len(names):
        return None
    merged["verified"] = len(merged["passed_checks"])
    merged["failed"] = len(merged["failed_checks"])
    merged["per_harness"] = True
    merged["timeouts"] = timeouts

    messages: List[str] = []
    if not merged["success"]:
        if merged.get("vacuous") or any(c["status"] in ("FAILURE", "UNDETERMINED") for c in merged["checks"]):
            messages = _kani_failure_messages(merged, last_rc)
        messages += [
            f"UNDETERMINED {harness_property_id(n) or 'UNKNOWN'} {n}: kani timeout after {_fmt_seconds(limit)}s"
            for n in timeouts
        ]
        if not messages:
            messages = [f"kani: verification did not succeed (exit code {last_rc}, no failing check parsed)"]
    return merged, messages


def _kani_failure_messages(result: Dict[str, Any], returncode: int) -> List[str]:
    """``"<SOL-XX> <harness>: <description> @ <location>"`` per failed check.

    If no check failed but Kani still did not succeed, undetermined checks are
    reported instead (prefixed ``UNDETERMINED``), else one generic message, so a
    failed run never comes back with an empty message list.
    """
    from core.pipeline.kani_utils import harness_property_id

    def fmt(check: Dict[str, Any], prefix: str = "") -> str:
        pid = harness_property_id(check["harness"]) or "UNKNOWN"
        return f"{prefix}{pid} {check['harness']}: {check['description']} @ {check['location']}"

    failed = [fmt(c) for c in result["checks"] if c["status"] == "FAILURE"]
    vacuous = [
        f"VACUOUS {harness_property_id(h) or 'UNKNOWN'} {h}: no input reaches its checks "
        "(cover unreachable or all assertions unreachable)"
        for h in result.get("vacuous", [])
    ]
    if failed or vacuous:
        return failed + vacuous
    undetermined = [fmt(c, "UNDETERMINED ") for c in result["checks"] if c["status"] == "UNDETERMINED"]
    if undetermined:
        return undetermined
    return [f"kani: verification did not succeed (exit code {returncode}, no failing check parsed)"]


def _kani_property_map(result: Dict[str, Any]) -> Dict[str, Any]:
    """``{"SOL-XX": {"status": "SUCCESSFUL"|"FAILED"|"UNKNOWN", "harnesses": {name: verdict}}}``.

    A property is FAILED if any of its harnesses failed and SUCCESSFUL only if all of
    them were verified. Harnesses that don't map to a Kani-eligible property are left out.
    """
    from core.pipeline.kani_utils import harness_property_id

    verdicts: Dict[str, str] = dict(result.get("harnesses", {}))
    for check in result.get("checks", []):
        if check["harness"]:
            verdicts.setdefault(check["harness"], "UNKNOWN")

    props: Dict[str, Any] = {}
    for harness, verdict in verdicts.items():
        pid = harness_property_id(harness)
        if pid is not None:
            props.setdefault(pid, {"status": "UNKNOWN", "harnesses": {}})["harnesses"][harness] = verdict
    for entry in props.values():
        vs = set(entry["harnesses"].values())
        entry["status"] = "FAILED" if "FAILED" in vs else ("SUCCESSFUL" if vs == {"SUCCESSFUL"} else "UNKNOWN")
    return props
