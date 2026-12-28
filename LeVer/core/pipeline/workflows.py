import json
import os

from core.kani_templates import KANI_ELIGIBLE, UNVERIFIED_SURFACE
from core.logger import GLOBAL_LOGGER
from core.pipeline.dataset import build_dataset_targets
from core.pipeline.iteration import run_common_pipeline
from core.pipeline.solidity_utils import is_plausible_solidity_source


THREE_MODES = {"full", "lean_only", "no_lean"}

#: Solana modes that run the Kani stage. "lean_only" is the CLI's lean mode.
SOLANA_KANI_MODES = {"full", "lean_only"}

#: Solana modes that run the LiteSVM dynamic tests (as Solidity runs Foundry in these modes).
SOLANA_DYNAMIC_MODES = {"full", "no_lean"}

#: Extra test-writer attempts per suite when its tests do not compile or cannot set up
#: their scenario ($LEVER_TEST_WRITER_RETRIES).
DEFAULT_TEST_WRITER_RETRIES = 2

#: Static default Kani property set until property selection is wired in.
DEFAULT_SOLANA_KANI_PROPERTIES = tuple(
    pid for pid in ("SOL-01", "SOL-02", "SOL-04", "SOL-07", "SOL-08") if pid in KANI_ELIGIBLE
)

_KANI_PROPERTY_STATUS = {"SUCCESSFUL": "passed", "FAILED": "failed"}
_SCAFFOLD_WARNING = (
    "Kani harnesses are unfilled scaffold placeholders (harness generation fell back); "
    "this result proves nothing about the program."
)


def _read_iteration_metrics(ctx):
    path = os.path.join(ctx.workspace, f"metrics_iter_{ctx.iteration}.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), path
    except (OSError, json.JSONDecodeError):
        return {}, path


def _write_pipeline_result(ctx, *, mode, passed, max_iters, model, reason=""):
    metrics, metrics_path = _read_iteration_metrics(ctx)
    lean_enabled = mode in {"full", "lean_only"}
    non_lean_enabled = mode in {"full", "no_lean"}
    lean_passed = metrics.get("formal_success") is True if lean_enabled else None
    non_lean_passed = None
    if non_lean_enabled:
        # In full, formal verification is non-blocking under the legacy policy,
        # so the overall decision is also the non-Lean decision.
        non_lean_passed = bool(passed)

    slither_enabled = bool(metrics.get("slither_enabled", False))
    audit_enabled = bool(metrics.get("llm_audit_enabled", False))
    external_evaluation_enabled = slither_enabled or audit_enabled
    external_evaluation_complete = external_evaluation_enabled and (
        (
            not slither_enabled
            or (
                not metrics.get("slither_infra_broken", False)
                and metrics.get("slither_pass") is not None
            )
        )
        and (
            not audit_enabled
            or (
                not metrics.get("llm_audit_infra_broken", False)
                and metrics.get("llm_audit_pass") is not None
            )
        )
    )
    result = {
        "mode": mode,
        "model": model,
        "decision_policy": "legacy_core_lenient",
        "passed": bool(passed),
        "iterations": ctx.iteration,
        "max_iterations": max_iters,
        "reason": reason,
        "lean": {
            "enabled": lean_enabled,
            "passed": lean_passed,
        },
        "non_lean": {
            "enabled": non_lean_enabled,
            "passed": non_lean_passed,
        },
        "external_evaluation": {
            "enabled": external_evaluation_enabled,
            "affects_iteration": False,
            "complete": external_evaluation_complete if external_evaluation_enabled else None,
            "slither_pass": metrics.get("slither_pass"),
            "llm_audit_pass": metrics.get("llm_audit_pass"),
        },
        "metrics_path": metrics_path,
    }
    path = os.path.join(ctx.workspace, "result.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    return result


def workflow_from_requirement(ctx, agents, tools, requirement, mode, max_iters=3):
    """Run one of the three public requirement-to-verification workflows."""
    if mode not in THREE_MODES:
        raise ValueError(f"Unsupported mode: {mode}")

    simulator = tools["simulator"]
    model = agents["coder"].model_name
    ctx.checkpoint.save_stage("original_requirement", requirement)
    last_reason = "maximum iterations exhausted"

    while ctx.iteration < max_iters:
        ctx.iteration += 1
        print(f"\n======== ITERATION {ctx.iteration}/{max_iters} ({mode}) ========")

        if ctx.iteration == 1:
            print("1. Generating Solidity from requirement...")
            candidate = agents["coder"].generate_modern_code(requirement)
        else:
            print("1. Repairing the current Solidity implementation...")
            constraints = ctx.feedback_constraints + [
                f"Enforce property: {item}" for item in ctx.security_patches
            ]
            repair_prompt = f"""
            [ORIGINAL REQUIREMENT]
            {requirement}

            [CURRENT SOLIDITY]
            {ctx.solidity_code}

            Return a complete repaired Solidity implementation that still satisfies
            the original requirement and addresses every supplied constraint.
            """
            candidate = agents["coder"].generate_code(repair_prompt, constraints)

        if not is_plausible_solidity_source(candidate):
            last_reason = "Solidity generation returned empty or structurally invalid source"
            ctx.feedback_constraints.append(last_reason)
            print(f"   FAILED: {last_reason}")
            continue

        ctx.solidity_code = candidate
        ctx.checkpoint.save_stage("solidity_code", candidate)
        with open(os.path.join(ctx.workspace, "Target.sol"), "w", encoding="utf-8") as f:
            f.write(candidate)

        print("2. Compiling generated Solidity...")
        simulator.initialize_environment(candidate, "")
        compile_ok, compile_log = simulator.check_compilation()
        if not compile_ok:
            last_reason = "Generated Solidity did not compile"
            compiler_feedback = compile_log[-6000:]
            ctx.feedback_constraints.append(
                f"Fix all Solidity compiler errors. Compiler output:\n{compiler_feedback}"
            )
            print(f"   FAILED: {last_reason}")
            continue

        print("3. Running configured verification stages...")
        passed = run_common_pipeline(
            ctx=ctx,
            agents=agents,
            tools=tools,
            skip_proofs=(mode == "no_lean"),
            ablation_mode="full",
            user_targets=[requirement],
            run_llm_audit=(mode != "lean_only"),
            run_slither=(mode != "lean_only"),
            run_non_lean=(mode != "lean_only"),
            require_formal_success=(mode == "lean_only"),
        )
        if passed:
            _write_pipeline_result(
                ctx,
                mode=mode,
                passed=True,
                max_iters=max_iters,
                model=model,
                reason="legacy_core_lenient criteria passed",
            )
            return True

        last_reason = "required verification stages did not pass"
        ctx.checkpoint.clear_stage("definitions_code")

    _write_pipeline_result(
        ctx,
        mode=mode,
        passed=False,
        max_iters=max_iters,
        model=model,
        reason=last_reason,
    )
    return False

def workflow_modern_verification(
    ctx,
    agents,
    tools,
    dataset_item,
    max_iters=8,
    skip_proofs=False,
    ablation_mode="full",
    run_llm_audit=True,
    run_slither=True,
    reuse_target_root=None,
):
    contract_name = dataset_item.get("contract_name", "Unknown_Contract")
    raw_prompt = dataset_item.get("prompt", "")
    user_targets = build_dataset_targets(dataset_item)

    print(f"\nSTARTING CASE: {contract_name}")

    # Initialize the simulation_env layout required by forge build.
    # At this point, create only base files such as foundry.toml, not mocks.
    tools['simulator']._setup_fs()

    while ctx.iteration < max_iters:
        ctx.iteration += 1
        print(f"\n======== ITERATION {ctx.iteration} ========")

        # --- Step 1: Code Generation ---
        if ctx.iteration == 1:
            reused_target_path = None
            if reuse_target_root:
                reused_target_path = os.path.join(
                    reuse_target_root,
                    f"run_{contract_name}",
                    "simulation_env",
                    "src",
                    "Target.sol",
                )
                if not os.path.exists(reused_target_path):
                    reused_target_path = os.path.join(
                        reuse_target_root,
                        f"run_{contract_name}",
                        "Target.sol",
                    )

            if reused_target_path and os.path.exists(reused_target_path):
                print(f"   Reusing frozen Target.sol: {reused_target_path}")
                with open(reused_target_path, "r", encoding="utf-8") as f:
                    ctx.solidity_code = f.read()
                ctx.checkpoint.save_stage("solidity_code", ctx.solidity_code)
                ctx.checkpoint.save_stage("reused_target_path", os.path.abspath(reused_target_path))
            elif ctx.checkpoint.has_stage("solidity_code"):
                print("   Resuming from checkpoint...")
                ctx.solidity_code = ctx.checkpoint.load_stage("solidity_code")
            else:
                ctx.solidity_code = agents['coder'].generate_modern_code(raw_prompt)
                if is_plausible_solidity_source(ctx.solidity_code):
                    ctx.checkpoint.save_stage("solidity_code", ctx.solidity_code)
        else:
            # Repair the candidate after a failed iteration.
            print("Fixing Code based on feedback...")
            constraints = ctx.feedback_constraints + [f"Enforce property: {p}" for p in ctx.security_patches]
            fix_req = f"""
            Refactor the [CURRENT CODE] to fix security issues identified in [CONSTRAINTS].
            [ORIGINAL REQUIREMENTS]
            {raw_prompt}
            [CURRENT CODE]
            {ctx.solidity_code}
            """
            ctx.solidity_code = agents['coder'].generate_code(fix_req, constraints)
            if is_plausible_solidity_source(ctx.solidity_code):
                ctx.checkpoint.save_stage("solidity_code", ctx.solidity_code)

        if not is_plausible_solidity_source(ctx.solidity_code):
            print("   Critical: SolidityCoder returned empty or structurally invalid Solidity. Aborting this case.")
            ctx.checkpoint.clear_stage("solidity_code")
            failure_path = os.path.join(ctx.workspace, "codegen_failure.json")
            with open(failure_path, "w", encoding="utf-8") as f:
                json.dump({
                    "contract_name": contract_name,
                    "iteration": ctx.iteration,
                    "reason": "SolidityCoder returned empty or structurally invalid Solidity",
                }, f, indent=2)
            return False

        # Save Target.sol in the simulation source directory.
        target_save_path = os.path.join(ctx.workspace, "simulation_env", "src", "Target.sol")
        # Keep a backup at the workspace root as well.
        backup_path = os.path.join(ctx.workspace, "Target.sol")

        with open(target_save_path, "w", encoding="utf-8") as f:
            f.write(ctx.solidity_code)
        with open(backup_path, "w", encoding="utf-8") as f:
            f.write(ctx.solidity_code)
        print(f"   Target.sol saved to: {target_save_path}")

        # =================================================================================
        # === Step 1.5: compilation guard and automatic repair ===
        # =================================================================================
        print("   Verifying Compilation (Syntax Check)...")
        compilation_success = False
        compilation_retries = 0
        max_comp_retries = 3

        while compilation_retries < max_comp_retries:
            # Run forge build as a syntax and compilation check.
            # Mocks do not exist yet, so a target with external dependencies may fail.
            # The generation prompt requires a single file without local imports.
            success, log = tools['simulator'].check_compilation()

            if success:
                print("      Compilation Passed.")
                compilation_success = True
                break
            else:
                compilation_retries += 1
                print(f"      Compilation Failed (Attempt {compilation_retries}/{max_comp_retries})")
                print(f"      Error Log Summary: {log[:500]}...") # Print only the first 500 characters.

                # Ask the coder to repair compilation errors immediately.
                fix_prompt = f"""
                The Solidity code you generated failed to compile.

                [CODE]
                {ctx.solidity_code}

                [COMPILER ERROR]
                {log}

                [TASK]
                Fix the syntax errors (e.g., Unicode strings, missing semicolons, version mismatch).
                Return the COMPLETE fixed Solidity code.
                """
                # Use the configured fast model for this repair attempt.
                ctx.solidity_code = agents['coder'].generate_code(fix_prompt, ["Fix Compilation Errors"])

                # Save the repaired source again.
                with open(target_save_path, "w", encoding="utf-8") as f:
                    f.write(ctx.solidity_code)
                with open(backup_path, "w", encoding="utf-8") as f:
                    f.write(ctx.solidity_code)

        if not compilation_success:
            print(f"   Critical: Failed to compile Target.sol after {max_comp_retries} attempts. Aborting this iteration.")
            # Skip later stages after repeated compilation failures and let the
            # outer workflow retry or terminate.
            ctx.feedback_constraints.append("Fix Critical Compilation Errors")
            continue
        # =================================================================================

        # Continue with verification after compilation succeeds.
        is_safe = run_common_pipeline(
            ctx,
            agents,
            tools,
            skip_proofs=skip_proofs,
            ablation_mode=ablation_mode,
            user_targets=user_targets,
            run_llm_audit=run_llm_audit,
            run_slither=run_slither,
        )

        if is_safe:
            print(f"Case {contract_name} passed verification at iteration {ctx.iteration}.")
            return True
        else:
            harness_issue_record = ctx.checkpoint.load_stage("last_harness_issue") or {}
            if harness_issue_record.get("iteration") == ctx.iteration:
                print(
                    f"Case {contract_name} stopped after harness/infrastructure issue at "
                    f"iteration {ctx.iteration}; target repair is intentionally skipped."
                )
                return False
            print(f"Case {contract_name} failed. Retrying...")
            ctx.checkpoint.clear_stage("definitions_code")

    return False

def workflow_full_generation(
    ctx,
    agents,
    tools,
    user_req,
    max_iters,
    skip_proofs,
    ablation_mode="full",
    run_llm_audit=True,
    run_slither=True,
):
    while ctx.iteration < max_iters:
        ctx.iteration += 1
        GLOBAL_LOGGER.log_system("ITERATION_START", f"Iteration {ctx.iteration}")
        print(f"\n======== ITERATION {ctx.iteration} (Mode: Full Gen) ========")

        # Step 1: Code Gen
        if ctx.checkpoint.has_stage("solidity_code") and ctx.iteration == 1:
            print("   Resuming: Loaded Initial Code.")
            ctx.solidity_code = ctx.checkpoint.load_stage("solidity_code")
        else:
            print("Generating Solidity Code...")
            # Supply accumulated security patches as coder constraints.
            constraints = ctx.feedback_constraints + [f"Enforce property: {p}" for p in ctx.security_patches]
            ctx.solidity_code = agents['coder'].generate_code(user_req, constraints)
            ctx.checkpoint.save_stage("solidity_code", ctx.solidity_code)

        # Save the target in the source directory.
        tools['simulator'].save_file("src/Target.sol", ctx.solidity_code)

        if not run_common_pipeline(
            ctx,
            agents,
            tools,
            skip_proofs=skip_proofs,
            ablation_mode=ablation_mode,
            user_targets=[user_req],
            run_llm_audit=run_llm_audit,
            run_slither=run_slither,
        ):
            print("   Triggering Regeneration...")
            ctx.checkpoint.clear_stage("solidity_code")
        else:
            return True

    return False

def workflow_check_and_fix(
    ctx,
    agents,
    tools,
    initial_code,
    max_iters,
    skip_proofs,
    ablation_mode="full",
    run_llm_audit=True,
    run_slither=True,
):
    # Use the injected initial code when the first iteration has no checkpoint.
    if ctx.iteration == 0 and not ctx.checkpoint.has_stage("solidity_code"):
        ctx.solidity_code = initial_code
        ctx.checkpoint.save_stage("solidity_code", ctx.solidity_code)
    elif ctx.checkpoint.has_stage("solidity_code"):
        ctx.solidity_code = ctx.checkpoint.load_stage("solidity_code")

    while ctx.iteration < max_iters:
        ctx.iteration += 1
        print(f"\n======== ITERATION {ctx.iteration} (Mode: Check & Fix) ========")

        # Regenerate the code after a failed prior iteration.
        if ctx.iteration > 1:
            print("Regenerating Fixed Code...")
            # Repair the initial code using accumulated constraints.
            req = f"Refactor and fix the following contract. Improve security based on constraints.\n\n[ORIGINAL CODE]\n{initial_code}"
            constraints = ctx.feedback_constraints + [f"Fix vulnerability: {p}" for p in ctx.security_patches]
            ctx.solidity_code = agents['coder'].generate_code(req, constraints)
            ctx.checkpoint.save_stage("solidity_code", ctx.solidity_code)

        tools['simulator'].save_file("src/Target.sol", ctx.solidity_code)
        with open(os.path.join(ctx.workspace, "Target.sol"), "w", encoding="utf-8") as f:
            f.write(ctx.solidity_code)

        if not run_common_pipeline(
            ctx,
            agents,
            tools,
            skip_proofs=skip_proofs,
            ablation_mode=ablation_mode,
            user_targets=[initial_code],
            run_llm_audit=run_llm_audit,
            run_slither=run_slither,
        ):
            print("   Vulnerability found. Fixing in next iteration...")
            ctx.checkpoint.clear_stage("solidity_code")
        else:
            return True

    return False

def workflow_audit_only(ctx, agents, tools, target_code, skip_proofs, ablation_mode="full", run_llm_audit=True, run_slither=True):
    ctx.iteration = 1
    print("\n======== AUDIT RUN (Mode: Audit Only) ========")

    ctx.solidity_code = target_code
    tools['simulator'].save_file("src/Target.sol", target_code)

    success = run_common_pipeline(
        ctx,
        agents,
        tools,
        audit_mode=True,
        skip_proofs=skip_proofs,
        ablation_mode=ablation_mode,
        user_targets=[target_code],
        run_llm_audit=run_llm_audit,
        run_slither=run_slither,
    )

    if success:
        print("\nAudit result: configured criteria passed.")
    else:
        print("\nAudit result: configured criteria failed.")
    return success

def _kani_skipped(reason):
    return {
        "status": "skipped",
        "reason": reason,
        "fidelity": None,
        "properties": {},
        "messages": [],
        "unverified_surface": list(UNVERIFIED_SURFACE),
    }


def _run_solana_kani(ctx, adapter, code, mode, properties=DEFAULT_SOLANA_KANI_PROPERTIES):
    """Kani stage for the Solana workflow; returns the result.json ``kani`` section.

    Never raises: an exception from spec generation or ``verify_spec`` is recorded as
    ``infra_error``. Only genuine verification failures (non-scaffold fidelity) add
    ``ctx.feedback_constraints``.
    """
    if mode not in SOLANA_KANI_MODES:
        return _kani_skipped(f"kani not run in mode '{mode}'")

    properties = [pid for pid in properties if pid in KANI_ELIGIBLE]
    try:
        spec = adapter.generate_formal_spec(code, properties)
    except Exception as exc:  # LLM / harness-writer failure is tooling, not code
        message = f"infra_error: formal spec generation raised {type(exc).__name__}: {exc}"
        GLOBAL_LOGGER.log_system("KANI_INFRA_ERROR", message)
        print(f"   Kani INFRA ERROR: {message}")
        return {
            "status": "infra_error",
            "fidelity": getattr(adapter, "last_fidelity", None),
            "properties": {pid: "undetermined" for pid in properties},
            "messages": [message],
            "unverified_surface": list(UNVERIFIED_SURFACE),
        }

    if not spec:
        GLOBAL_LOGGER.log_system("KANI_SKIPPED", "no eligible properties")
        print("   Kani skipped: no eligible properties")
        return _kani_skipped("no eligible properties")

    adapter.last_kani_result = None
    final_spec = spec
    try:
        ok, messages = adapter.verify_spec(spec, ctx.workspace)
        messages = list(messages or [])
    except Exception as exc:
        ok = False
        messages = [f"infra_error: verify_spec raised {type(exc).__name__}: {exc}"]
        kani_result = {"infra_error": True}
    else:
        kani_result = getattr(adapter, "last_kani_result", None) or {}
        from core.pipeline.kani_utils import kani_compile_error
        compile_error = kani_compile_error(kani_result)
        if compile_error and getattr(adapter, "last_fidelity", None) != "scaffold":
            # One retry: hand the compiler errors back to the harness writer.
            print("   Kani harness did not compile; asking the harness writer to fix it (1 retry)...")
            GLOBAL_LOGGER.log_system("KANI_COMPILE_RETRY", compile_error[-500:])
            try:
                retry_spec = adapter.generate_formal_spec(code, properties, compiler_feedback=compile_error)
                if retry_spec:
                    final_spec = retry_spec
                    adapter.last_kani_result = None
                    ok, messages = adapter.verify_spec(retry_spec, ctx.workspace)
                    messages = list(messages or [])
                    kani_result = getattr(adapter, "last_kani_result", None) or {}
            except Exception as exc:
                messages.append(f"kani compile retry failed: {type(exc).__name__}: {exc}")

    fidelity = kani_result.get("fidelity") or getattr(adapter, "last_fidelity", None)
    if kani_result.get("infra_error"):
        status = "infra_error"
    else:
        status = "passed" if ok else "failed"

    raw_props = kani_result.get("properties") or {}
    prop_status = {}
    for pid in properties:
        raw = (raw_props.get(pid) or {}).get("status")
        prop_status[pid] = _KANI_PROPERTY_STATUS.get(raw, "undetermined")

    section = {
        "status": status,
        "fidelity": fidelity,
        "properties": prop_status,
        "messages": messages,
        "unverified_surface": list(UNVERIFIED_SURFACE),
    }
    section["model_check"] = _kani_model_check(code, final_spec, fidelity, ctx.workspace)
    if fidelity == "scaffold":
        section["warning"] = _SCAFFOLD_WARNING
        GLOBAL_LOGGER.log_system("KANI_SCAFFOLD", _SCAFFOLD_WARNING)
        print(f"   WARNING: {_SCAFFOLD_WARNING}")

    # Scaffold harnesses are unfilled placeholders that always fail; their messages
    # say nothing about the program, so they must not steer repair.
    if status == "failed" and fidelity != "scaffold":
        ctx.feedback_constraints.extend(f"Kani: {m}" for m in messages)
    GLOBAL_LOGGER.log_system(
        "KANI_RESULT", json.dumps({"status": status, "fidelity": fidelity, "messages": messages})
    )
    print(f"   Kani {status.upper()} (fidelity: {fidelity})")
    for m in messages:
        print(f"      {m}")
    return section


def _kani_model_check(code, spec, fidelity, workspace):
    """Static check that the Kani model contains the program's instructions and checks.

    Report only (see core/pipeline/kani_fidelity.py): it never changes the Kani
    verdict or the repair feedback, because a gap is in the LLM's model, not in the
    program. Never raises. The full report goes to kani_workspace/fidelity_report.json.
    """
    if fidelity == "scaffold":
        return {"status": "not_checked", "reason": "scaffold harnesses (no model to compare)"}
    try:
        from core.pipeline.kani_fidelity import check_fidelity
        report = check_fidelity(code or "", spec or "")
    except Exception as exc:  # a bug in the checker must not break the Kani stage
        GLOBAL_LOGGER.log_system("KANI_MODEL_CHECK_ERROR", f"{type(exc).__name__}: {exc}")
        return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}
    try:
        path = os.path.join(workspace, "kani_workspace", "fidelity_report.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
    except OSError:
        pass
    summary = report.get("summary") or {}
    section = {"status": report.get("status", "error"), **summary}
    if report.get("status") == "unparsed":
        section["reason"] = report.get("reason", "")
    GLOBAL_LOGGER.log_system("KANI_MODEL_CHECK", json.dumps(section))
    if section["status"] == "consistent":
        print(f"   Kani model check: all {summary.get('instructions')} instruction(s) and "
              f"{summary.get('checks_total')} program check(s) found in the model")
    elif section["status"] == "gaps":
        print(f"   Kani model check: {summary.get('instructions', 0) - len(summary.get('missing_instructions') or [])}"
              f"/{summary.get('instructions')} instruction(s) in the model; "
              f"{summary.get('checks_found')}/{summary.get('checks_total')} program check(s) found")
        for name in summary.get("missing_instructions") or []:
            print(f"      MISSING INSTRUCTION {name}: Kani never checked it")
        for name in summary.get("not_called_by_harness") or []:
            print(f"      NOT CALLED {name}: no harness calls it")
        for item in summary.get("missing_checks") or []:
            print(f"      POSSIBLE GAP {item}")
    else:
        print(f"   Kani model check: {section['status']} ({section.get('reason', '')})")
    return section


def _anchor_build_not_run(reason):
    return {"status": "not_run", "program_name": None, "program_id": None,
            "messages": [reason], "artifacts": {}}


def _run_solana_build(adapter, code, workspace):
    """``anchor build`` stage; returns ``(section, built_source)``. Never raises.

    *section* is result.json["verification"]["anchor_build"]. *built_source* is
    the code that was compiled (its ``declare_id!`` set to the run's program id),
    or *code* when the adapter did not report one.
    """
    adapter.last_build_result = None
    try:
        ok, diagnostics = adapter.check_compilation(code, workspace)
    except Exception as exc:  # tooling bug, not a code problem
        message = f"infra_error: anchor build raised {type(exc).__name__}: {exc}"
        GLOBAL_LOGGER.log_system("ANCHOR_BUILD_INFRA_ERROR", message)
        return {**_anchor_build_not_run(message), "status": "infra_error"}, code

    raw = getattr(adapter, "last_build_result", None) or {}
    if raw.get("infra_error"):
        status = "infra_error"
    else:
        status = "passed" if ok else "failed"
    messages = list(raw.get("messages") or ([] if ok else [diagnostics or "anchor build failed"]))
    section = {
        "status": status,
        "program_name": raw.get("program_name"),
        "program_id": raw.get("program_id"),
        "messages": messages,
        "artifacts": dict(raw.get("artifacts") or {}),
    }
    GLOBAL_LOGGER.log_system("ANCHOR_BUILD_RESULT", json.dumps(
        {k: section[k] for k in ("status", "program_name", "program_id", "messages")}))
    return section, raw.get("source") or code


# ── LiteSVM dynamic tests (2a functional + 2b adversarial) ───────────

def _dynamic_skipped(reason):
    return {"status": "skipped", "reason": reason, "functional": None, "attacks": None,
            "properties": {}, "messages": [], "feedback": []}


def _test_writer_retries():
    raw = os.getenv("LEVER_TEST_WRITER_RETRIES", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_TEST_WRITER_RETRIES
    except ValueError:
        value = DEFAULT_TEST_WRITER_RETRIES
    return max(0, value)


def _test_fn_source(body, name, max_lines=60):
    """Source of test function *name* in *body* (for repair feedback), or ""."""
    import re

    match = re.search(rf"\bfn\s+{re.escape(name)}\s*\(", body or "")
    if not match:
        return ""
    start = body.rfind("\n", 0, match.start()) + 1
    open_brace = body.find("{", match.end())
    if open_brace < 0:
        return ""
    depth, end = 0, open_brace
    for end in range(open_brace, len(body)):
        if body[end] == "{":
            depth += 1
        elif body[end] == "}":
            depth -= 1
            if depth == 0:
                break
    return "\n".join(body[start:end + 1].splitlines()[:max_lines])


def _suite_status(suite, result):
    if not result.get("compiled"):
        return "test_error"
    bad = result.get("failures") if suite == "functional" else result.get("breaches")
    if bad:
        return "failed"
    if result.get("inconclusive") or not result.get("passed_tests"):
        return "unknown"
    return "passed"


def _run_test_suite(adapter, suite, *, code, crate, requirement, idl, properties, workspace):
    """Write, run and, when needed, fix one LLM-written suite.

    The writer gets another attempt (up to $LEVER_TEST_WRITER_RETRIES) when its file
    is unusable, does not compile, or has tests that fail before reaching what they
    check (``inconclusive``): those are test problems, not program problems.
    Returns ``(run_tests result, test body, status)``.
    """
    from core.solana_agents import validate_test_body

    body, problems, result, compiled_run = "", [], {}, None
    attempts = 1 + _test_writer_retries()
    for attempt in range(attempts):
        body = adapter.generate_test_harness(
            code, properties, suite=suite, requirement=requirement, crate=crate, idl=idl,
            previous=body if problems else "", problems=problems or None,
        )
        problems = validate_test_body(suite, body)
        if problems:
            result = {"compiled": False, "tests": {}, "compile_errors": [],
                      "messages": ["unusable test file: " + "; ".join(problems)]}
            print(f"      {suite}: unusable test file ({'; '.join(problems)})")
            continue
        result = adapter.run_tests(workspace, suite=suite, crate=crate, body=body)
        if result.get("infra_error"):
            return result, body, "infra_error"
        if not result.get("compiled"):
            problems = ["The test file does not compile. Fix every error:"] + list(result.get("compile_errors") or [])
            print(f"      {suite}: tests do not compile ({len(result.get('compile_errors') or [])} error(s))")
            continue
        compiled_run = (result, body)
        if result.get("inconclusive") and attempt < attempts - 1:
            problems = [
                "These tests failed before reaching what they check (setup step, missing signer, wrong "
                "account or argument), so they prove nothing. Fix them and keep the other tests unchanged:"
            ] + [f"{name}: {message}" for name, message in result["inconclusive"].items()]
            print(f"      {suite}: {len(result['inconclusive'])} test(s) could not set up their scenario; "
                  "asking the test writer to fix them")
            continue
        break
    if not result.get("compiled") and compiled_run is not None:
        result, body = compiled_run
    return result, body, _suite_status(suite, result)


def _suite_section(result, status):
    return {
        "status": status,
        "tests": dict(result.get("tests") or {}),
        "passed": list(result.get("passed_tests") or []),
        "failed": dict(result.get("failures") or {}) if result.get("compiled") else {},
        "breaches": dict(result.get("breaches") or {}),
        "inconclusive": dict(result.get("inconclusive") or {}),
        "compile_errors": list(result.get("compile_errors") or []),
        "messages": list(result.get("messages") or []),
        "file": result.get("file"),
    }


def _run_solana_dynamic(adapter, *, requirement, code, build, workspace):
    """LiteSVM stage; returns result.json["verification"]["litesvm_tests"]. Never raises.

    1. LeVer's smoke test checks the test environment itself (prelude, .so, LiteSVM);
       if it fails, the stage is ``infra_error``: nothing the LLM writes could pass.
    2. 2a functional tests (honest users) and 2b attack tests (Mallory/Sybil against
       the selected SOL properties) are written by the LLM and run with cargo test.

    ``status``: ``failed`` (a functional test failed or an attack succeeded: the
    program must be repaired; ``feedback`` holds what to tell the repair),
    ``unknown`` (tests could not be made to work), ``infra_error`` or ``passed``.
    """
    from core.pipeline.litesvm_tests import attack_property, skipped_properties
    from core.solana_property_selector import property_entries, select_solana_attack_properties

    crate = build.get("program_name")
    idl = ""
    idl_path = (build.get("artifacts") or {}).get("idl")
    if idl_path and os.path.isfile(idl_path):
        with open(idl_path, encoding="utf-8", errors="replace") as f:
            idl = f.read()
    attack_ids, reasons = select_solana_attack_properties(code)
    entries = {p["id"]: p for p in property_entries(attack_ids)}
    section = {"status": "infra_error", "crate": crate, "attack_properties": attack_ids,
               "property_reasons": reasons, "functional": None, "attacks": None,
               "properties": {}, "messages": [], "feedback": []}
    if reasons:
        print("   Attack properties added from code: "
              + ", ".join(f"{pid} ({why})" for pid, why in reasons.items()))

    try:
        print("   Checking the LiteSVM test environment (LeVer smoke test)...")
        smoke = adapter.run_tests(workspace, suite="smoke", crate=crate)
        if smoke.get("infra_error") or not smoke.get("success"):
            detail = (smoke.get("messages") or smoke.get("compile_errors")
                      or list((smoke.get("failures") or {}).values()) or ["smoke test failed"])
            section["messages"] = ["infra_error: LiteSVM test environment check failed: " + str(detail[0])[:2000]]
            return section
        suites = {}
        for suite in ("functional", "attacks"):
            print(f"   {'2a functional' if suite == 'functional' else '2b adversarial'} tests...")
            result, body, status = _run_test_suite(
                adapter, suite, code=code, crate=crate, requirement=requirement, idl=idl,
                properties=list(entries.values()), workspace=workspace,
            )
            suites[suite] = (result, body, status)
            if status == "infra_error":
                section["messages"] = list(result.get("messages") or ["infra_error: cargo test failed"])
                return section
    except Exception as exc:  # LLM or tooling failure, not a program problem
        section["messages"] = [f"infra_error: dynamic tests raised {type(exc).__name__}: {exc}"]
        GLOBAL_LOGGER.log_system("LITESVM_INFRA_ERROR", section["messages"][0])
        return section

    (f_result, f_body, f_status), (a_result, a_body, a_status) = suites["functional"], suites["attacks"]
    section["functional"] = _suite_section(f_result, f_status)
    section["attacks"] = _suite_section(a_result, a_status)
    section["attacks"]["skipped_properties"] = skipped_properties(a_body)

    tests_by_pid = {}
    for name in (a_result.get("tests") or {}):
        tests_by_pid.setdefault(attack_property(name), []).append(name)
    for pid in attack_ids:
        names = tests_by_pid.get(pid, [])
        if any(n in section["attacks"]["breaches"] for n in names):
            section["properties"][pid] = "breached"
        elif any(n in section["attacks"]["inconclusive"] for n in names):
            section["properties"][pid] = "inconclusive"
        elif names and all(n in section["attacks"]["passed"] for n in names):
            section["properties"][pid] = "passed"
        elif pid in section["attacks"]["skipped_properties"]:
            section["properties"][pid] = "not_applicable"
        else:
            section["properties"][pid] = "untested"

    statuses = {f_status, a_status}
    if "failed" in statuses:
        section["status"] = "failed"
    elif statuses & {"unknown", "test_error"}:
        section["status"] = "unknown"
    else:
        section["status"] = "passed"

    for name, message in section["functional"]["failed"].items():
        section["feedback"].append(
            f"Functional test `{name}` failed: {message}\nTest:\n{_test_fn_source(f_body, name)}")
    for name, message in section["attacks"]["breaches"].items():
        pid = attack_property(name)
        prop = entries.get(pid, {})
        section["feedback"].append(
            f"{pid} ({prop.get('name', 'security property')}): attack `{name}` succeeded; the program must "
            f"reject it. {message}\nRemediation: {prop.get('remediation') or 'enforce the property'}\n"
            f"Attack test:\n{_test_fn_source(a_body, name)}")
    for label, part in (("functional", section["functional"]), ("attacks", section["attacks"])):
        section["messages"].append(
            f"{label}: {part['status']} ({len(part['passed'])} passed, {len(part['failed'])} failed, "
            f"{len(part['breaches'])} breach(es), {len(part['inconclusive'])} inconclusive)")
        if part["compile_errors"] and part["status"] == "test_error":
            section["messages"].append(f"{label}: the test writer's file never compiled")
    GLOBAL_LOGGER.log_system("LITESVM_RESULT", json.dumps(
        {k: section[k] for k in ("status", "properties", "messages")}))
    return section


def workflow_solana_generate_only(ctx, adapter, requirement, mode, max_iters=3):
    """Solana workflow: generate an Anchor program, build it, Kani, then LiteSVM tests.

    Routed through ``SolanaAdapter`` (see core/adapter_factory.py). Per iteration:

    3. ``anchor build`` (every mode). Compiler errors go to the next repair.
    4. Kani (modes "full"/"lean_only"), non-blocking: recorded in
       result.json["verification"]["kani"], it does not change ``passed``.
    5. LiteSVM dynamic tests (modes "full"/"no_lean"): 2a functional tests and 2b
       attacks on the selected SOL properties, run in-process (no validator). A
       failed functional test or a successful attack goes to the next repair.

    The run passes when the build and (where they run) the dynamic tests pass.
    A stage that cannot run (tool missing, timeout) or tests that cannot be made
    to work end the run without further repairs: changing the program would not help.
    """
    if mode not in THREE_MODES:
        raise ValueError(f"Unsupported mode: {mode}")

    model = getattr(adapter, "model_name", None) or os.getenv("LLM_MODEL", "")
    ctx.checkpoint.save_stage("original_requirement", requirement)
    ctx.checkpoint.save_stage("target", "solana")
    last_reason = "maximum iterations exhausted"
    current_code = ctx.checkpoint.load_stage("anchor_code") or ""
    generation_valid = False
    build = _anchor_build_not_run("no structurally valid source")
    kani = dynamic = None
    #: Build errors / test failures of this iteration; only the next repair sees them.
    next_feedback = []

    def _write_result(passed, reason):
        result = {
            "target": "solana",
            "mode": mode,
            "model": model,
            "decision_policy": "anchor_build+litesvm" if mode in SOLANA_DYNAMIC_MODES else "anchor_build",
            "passed": bool(passed),
            "generation_valid": generation_valid,
            "iterations": ctx.iteration,
            "max_iterations": max_iters,
            "reason": reason,
            "verification": {
                "anchor_build": build,
                "kani": kani or _kani_skipped(
                    f"kani not run in mode '{mode}'" if mode not in SOLANA_KANI_MODES
                    else "anchor build did not pass" if generation_valid
                    else "no structurally valid source"),
                "litesvm_tests": dynamic or _dynamic_skipped(
                    f"dynamic tests not run in mode '{mode}'" if mode not in SOLANA_DYNAMIC_MODES
                    else "anchor build did not pass" if generation_valid
                    else "no structurally valid source"),
            },
        }
        with open(os.path.join(ctx.workspace, "result.json"), "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2, ensure_ascii=False)
        return result

    while ctx.iteration < max_iters:
        ctx.iteration += 1
        kani = dynamic = None
        print(f"\n======== ITERATION {ctx.iteration}/{max_iters} (solana:{mode}) ========")

        if ctx.iteration == 1 or not current_code:
            print("1. Generating Anchor program from requirement...")
            candidate = adapter.generate_code(
                requirement, [], feedback_constraints=ctx.feedback_constraints or None
            )
        else:
            print("1. Repairing the current Anchor program...")
            candidate = adapter.repair_code(
                current_code, "\n".join(list(ctx.feedback_constraints) + next_feedback)
            )
        next_feedback = []

        print("2. Validating Anchor program structure...")
        if not adapter.is_valid_source(candidate):
            last_reason = "Anchor generation returned empty or structurally invalid source"
            ctx.feedback_constraints.append(
                "Return ONE complete Anchor program: `use anchor_lang::prelude::*;`, "
                "`declare_id!`, a `#[program]` module and `#[derive(Accounts)]` structs."
            )
            print(f"   FAILED: {last_reason}")
            continue

        generation_valid = True

        print("3. Anchor build (anchor build)...")
        build, candidate = _run_solana_build(adapter, candidate, ctx.workspace)
        current_code = candidate
        ctx.checkpoint.save_stage("anchor_code", candidate)
        ctx.checkpoint.save_stage("anchor_build_result", build)
        with open(os.path.join(ctx.workspace, "Target.rs"), "w", encoding="utf-8") as f:
            f.write(candidate)
        print("   Anchor source saved to Target.rs")

        if build["status"] == "infra_error":
            last_reason = "anchor build could not run: " + "; ".join(build["messages"])
            print(f"   Anchor build INFRA ERROR: {'; '.join(build['messages'])}")
            kani = _kani_skipped("anchor build did not run")
            _write_result(False, last_reason)
            return False
        if build["status"] != "passed":
            first = build["messages"][0].splitlines()[0] if build["messages"] else "no error output"
            last_reason = f"anchor build failed: {first}"
            next_feedback = ["anchor build failed. Fix every compiler error below:"] + build["messages"]
            print(f"   Anchor build FAILED ({len(build['messages'])} error(s)):")
            for message in build["messages"]:
                print("      " + message.replace("\n", "\n      "))
            continue
        print(f"   Anchor build PASSED: program {build['program_name']} ({build['program_id']})")

        if mode in SOLANA_KANI_MODES:
            print(f"4. Kani verification (mode: {mode})...")
            from core.solana_property_selector import select_solana_kani_properties
            kani_props, kani_reasons = select_solana_kani_properties(candidate)
            if kani_reasons:
                print("   Kani properties added from code: "
                      + ", ".join(f"{pid} ({why})" for pid, why in kani_reasons.items()))
            kani = _run_solana_kani(ctx, adapter, candidate, mode, properties=kani_props)
        else:
            # Not "4. Kani verification": the UI would show a Formal checks stage this mode does not have.
            print(f"4. Kani: skipped in mode {mode}.")
            kani = _kani_skipped(f"kani not run in mode '{mode}'")
        ctx.checkpoint.save_stage("kani_result", kani)

        if mode not in SOLANA_DYNAMIC_MODES:
            print(f"5. Dynamic tests: skipped in mode {mode}.")
            dynamic = _dynamic_skipped(f"dynamic tests not run in mode '{mode}'")
            ctx.checkpoint.save_stage("litesvm_result", dynamic)
            _write_result(True, f"anchor build passed; Kani {kani['status']}")
            return True

        print("5. Dynamic tests (LiteSVM: functional + adversarial)...")
        dynamic = _run_solana_dynamic(adapter, requirement=requirement, code=candidate,
                                      build=build, workspace=ctx.workspace)
        ctx.checkpoint.save_stage("litesvm_result", dynamic)
        for message in dynamic["messages"]:
            print(f"   {message}")
        status = dynamic["status"]
        if status == "passed":
            print("   Dynamic tests PASSED")
            _write_result(True, f"anchor build passed; LiteSVM functional and adversarial tests passed; "
                                f"Kani {kani['status']}")
            return True
        if status == "failed":
            functional = len((dynamic.get("functional") or {}).get("failed") or {})
            breaches = len((dynamic.get("attacks") or {}).get("breaches") or {})
            last_reason = (f"LiteSVM tests failed: {functional} functional failure(s), "
                           f"{breaches} successful attack(s)")
            next_feedback = ["LiteSVM tests found problems. Change the program (not the tests) "
                             "so that each of these passes:"] + dynamic["feedback"]
            print(f"   Dynamic tests FAILED: {functional} functional failure(s), {breaches} breach(es)")
            for name in (dynamic.get("attacks") or {}).get("breaches") or {}:
                print(f"      BREACH {name}")
            _write_result(False, last_reason)
            continue
        # infra_error / unknown: repairing the program would not change the outcome.
        last_reason = ("LiteSVM tests could not run: " + "; ".join(dynamic["messages"])
                       if status == "infra_error" else
                       "LiteSVM tests gave no verdict (the test writer could not produce working tests): "
                       + "; ".join(dynamic["messages"]))
        print(f"   Dynamic tests {status.upper()}: {last_reason}")
        _write_result(False, last_reason)
        return False

    _write_result(False, last_reason)
    return False