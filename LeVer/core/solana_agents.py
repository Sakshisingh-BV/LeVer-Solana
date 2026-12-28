# ──────────────────────────────────────────────────────────────────────
# core/solana_agents.py
# AnchorCoder: LLM agent for Solana / Anchor / Rust code generation.
#
# Reuses core.agents.BaseAgent (same OpenAI-compatible client, retries,
# fence/<think> stripping, GLOBAL_LOGGER agent logging) — mirroring SolidityCoder.
#
# Methods:
#   generate_anchor_code()  → Produce Anchor program (lib.rs) from requirement
#   repair_anchor_code()    → Patch Anchor program given verification feedback
#
# KaniHarnessWriter: LLM agent that writes the standalone Kani crate lib.rs
#   write_kani_harness()    → harnesses for Kani-eligible properties; falls back
#                             to fail-closed scaffolds on LLM error / invalid output
#
# AnchorTestWriter: LLM agent that writes LiteSVM integration tests
#   write_tests()           → "functional" (2a, honest users) or "attacks"
#                             (2b, Mallory/Sybil vs selected SOL properties);
#                             LeVer's prelude (pipeline/litesvm_tests.py) is prepended
# ──────────────────────────────────────────────────────────────────────

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from core.agents import BaseAgent
from core.solana_config import ANCHOR_WORKSPACE_DEFAULTS

#: anchor-lang version the generated program must compile against (devcontainer ENV).
ANCHOR_VERSION = ANCHOR_WORKSPACE_DEFAULTS["anchor_version"]


def _properties_text(properties: Optional[List[Any]]) -> str:
    lines: List[str] = []
    for prop in properties or []:
        if isinstance(prop, dict):
            lines.append(
                f"- [{prop.get('id', '?')}] {prop.get('name', '')}: "
                f"{prop.get('invariant_template') or prop.get('description', '')}"
            )
        elif prop:
            lines.append(f"- {prop}")
    return "\n".join(lines) if lines else "None"


class AnchorCoder(BaseAgent):
    """LLM-backed agent for generating and repairing Solana Anchor programs."""

    SYSTEM_PROMPT = (
        "You are a Solana Anchor + Rust Security Engineer.\n"
        "You write production-grade Anchor programs using the anchor_lang framework.\n"
        "Your code must include:\n"
        "  - Signer validation on every privileged instruction\n"
        "  - Account ownership checks via Anchor constraints\n"
        "  - PDA derivation with bump validation\n"
        "  - CPI program-ID validation\n"
        "  - checked_* arithmetic to prevent overflow\n"
        "  - Proper error handling with custom error enums\n"
        "\n"
        "[OUTPUT RULES]\n"
        f"1. Return ONE complete `lib.rs` for a single Anchor program (anchor-lang {ANCHOR_VERSION}).\n"
        "2. Start with `use anchor_lang::prelude::*;` and a `declare_id!(\"...\");` line.\n"
        "3. Include the `#[program]` module, every `#[derive(Accounts)]` context struct,\n"
        "   `#[account]` state structs with explicit space constants, and exactly ONE `#[error_code]` enum.\n"
        "4. No tests, no client code, no Markdown explanations — Rust source only.\n"
        "\n"
        "[ANCHOR 1.x API — do not use the older 0.29/0.30 forms]\n"
        "- Handlers take `Context<MyAccounts>` (no extra lifetimes like `Context<'_, '_, '_, 'info, ...>`).\n"
        "- CPI: `CpiContext::new(<TargetProgram>::id(), accounts)` — pass the program id, not an AccountInfo.\n"
        "- Two mutable accounts of the same type are rejected unless marked `#[account(mut, dup)]`;\n"
        "  when they must be distinct, add `constraint = a.key() != b.key()` instead.\n"
        "- Use `UncheckedAccount<'info>` (with a `/// CHECK:` comment) instead of raw `AccountInfo<'info>` in Accounts structs.\n"
        "- `#[instruction(...)]` arguments must match the handler's arguments in name, type and order.\n"
    )

    def __init__(self, model_name: Optional[str] = None, api_key: Optional[str] = None,
                 base_url: Optional[str] = None, **kwargs: Any):
        super().__init__(model_name=model_name, api_key=api_key, base_url=base_url)

    def generate_anchor_code(self, requirement: str, properties: List[Dict], *,
                             feedback_constraints: Optional[List[str]] = None) -> str:
        """Generate a complete Anchor program (lib.rs contents) from a requirement."""
        constraints = "\n".join(f"- {c}" for c in (feedback_constraints or [])) or "None"
        user_prompt = f"""
        [REQUIREMENT]
        {requirement}

        [SAFETY PROPERTIES TO ENFORCE]
        {_properties_text(properties)}

        [CONSTRAINTS FROM PREVIOUS ATTEMPTS]
        {constraints}

        [TASK]
        Implement the program described above as a single Anchor `lib.rs`.
        """
        print("   AnchorCoder is generating the Anchor program...")
        return self._query_llm(self.SYSTEM_PROMPT, user_prompt)

    def repair_anchor_code(self, current_code: str, feedback: str, *,
                           properties: Optional[List[Dict]] = None) -> str:
        """Repair an existing Anchor program based on verification/test feedback."""
        user_prompt = f"""
        [CURRENT ANCHOR PROGRAM]
        {current_code}

        [VERIFICATION / TEST FEEDBACK]
        {feedback}

        [SAFETY PROPERTIES TO ENFORCE]
        {_properties_text(properties)}

        [TASK]
        Return the complete repaired `lib.rs`. Make minimal changes that address every
        feedback item while preserving the program's intent and account layout.
        """
        print("   AnchorCoder is repairing the Anchor program...")
        return self._query_llm(self.SYSTEM_PROMPT, user_prompt)


# ── Kani harness writer ──────────────────────────────────────────────

_SOL_HARNESS_FN_RE = re.compile(r"\bfn\s+(sol_(\d+)\w*)\s*(?:<[^>{]*>)?\s*\(", re.IGNORECASE)
_KANI_PROOF_RE = re.compile(r"#\s*\[\s*kani\s*::\s*proof\s*\]")
_ANCHOR_LANG_RE = re.compile(r"\banchor_lang\b")


def kani_property_ids(properties: Optional[List[Any]]) -> List[str]:
    """Normalized, de-duplicated Kani-eligible ids (``"SOL-07"``) from dicts or strings, in order.

    Unknown ids and unverified-surface properties are dropped.
    """
    from core.kani_templates import KANI_ELIGIBLE, normalize_property_id

    ids: List[str] = []
    for prop in properties or []:
        raw = prop.get("id") if isinstance(prop, dict) else prop
        pid = normalize_property_id(raw) if isinstance(raw, str) else None
        if pid in KANI_ELIGIBLE and pid not in ids:
            ids.append(pid)
    return ids


def validate_kani_harness(source: str, property_ids: List[str], *,
                          logic_module: Optional[str] = None) -> List[str]:
    """Problems with an LLM-written Kani ``lib.rs``; an empty list means it is acceptable.

    Checks (comments and string literals are ignored):
      - at least one ``#[kani::proof]``;
      - exactly one ``fn sol_XX_...`` harness for each requested property id;
      - no ``sol_XX_`` harness for any other (unrequested or unknown) property id;
      - no ``anchor_lang`` reference (the Kani crate has no dependencies);
      - when *logic_module* is given, it appears verbatim (ignoring whitespace), so a
        "real" fidelity claim really verifies the program's own code.
    """
    from core.pipeline.kani_utils import _mask_rust

    if not source or not source.strip():
        return ["empty output"]
    masked = _mask_rust(source)
    errors: List[str] = []
    if not _KANI_PROOF_RE.search(masked):
        errors.append("no #[kani::proof] harness")
    if _ANCHOR_LANG_RE.search(masked):
        errors.append("references anchor_lang")
    depth = 0
    for ch in masked:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                break
    if depth != 0:
        errors.append("unbalanced braces (output truncated or malformed)")

    found: Dict[str, List[str]] = {}
    for m in _SOL_HARNESS_FN_RE.finditer(masked):
        found.setdefault(f"SOL-{int(m.group(2)):02d}", []).append(m.group(1))
    for pid in property_ids:
        count = len(found.get(pid, []))
        if count != 1:
            errors.append(f"expected exactly one {pid} harness, found {count}")
    unknown = sorted(name for pid, names in found.items() if pid not in property_ids for name in names)
    if unknown:
        errors.append(f"harnesses for unrequested/unknown properties: {', '.join(unknown)}")

    if logic_module is not None:
        def squash(s: str) -> str:
            return re.sub(r"\s+", "", s)
        if squash(logic_module) not in squash(source):
            errors.append("logic module not included verbatim")
    return errors


def coverage_gaps(program_code: str, harness_src: str) -> List[str]:
    """Program instructions the Kani model leaves out or no harness calls (rule 14).

    Uses the static check in core/pipeline/kani_fidelity.py. Only whole instructions
    count here; a single missing check is a heuristic finding and is not retried.
    Returns [] when the program cannot be parsed or the check fails.
    """
    try:
        from core.pipeline.kani_fidelity import check_fidelity
        report = check_fidelity(program_code or "", harness_src or "")
    except Exception:
        return []
    if report.get("status") != "gaps":
        return []
    summary = report.get("summary") or {}
    gaps = [f"instruction `{name}` is not in the model"
            for name in summary.get("missing_instructions") or []]
    gaps += [f"model function `{name}` is not called by any harness"
             for name in summary.get("not_called_by_harness") or []]
    return gaps


class KaniHarnessWriter(BaseAgent):
    """LLM agent that writes a standalone Kani crate ``lib.rs`` for Solana properties.

    Fail-closed: if the LLM errors or its output fails validate_kani_harness(), the
    result is the deterministic always-failing scaffold for each property
    (``generate_kani_harness_scaffold``) and ``last_used_fallback`` is set.
    """

    SYSTEM_PROMPT = (
        "You are a Rust formal-verification engineer writing Kani model-checking harnesses\n"
        "for Solana programs.\n"
        "\n"
        "[OUTPUT RULES]\n"
        "1. Return ONE complete `lib.rs` for a standalone crate with NO dependencies:\n"
        "   never reference anchor_lang, anchor_spl, solana_program or borsh.\n"
        "2. Put every harness behind `#[cfg(kani)]` and mark it `#[kani::proof]`;\n"
        "   add `#[kani::unwind(N)]` when the harness contains loops.\n"
        "3. Write exactly one harness per requested property, named exactly as given\n"
        "   (`sol_XX_<slug>`). Write no other function whose name starts with `sol_`.\n"
        "4. Use `kani::any()` for inputs and `kani::assume()` for preconditions, then assert\n"
        "   the property. Never write a harness that passes vacuously.\n"
        "5. No Markdown explanations — Rust source only.\n"
        "6. Snapshot rule for expected values and 'nothing changed' checks: first finish\n"
        "   ALL setup edits to the inputs (e.g. clearing a signer flag), THEN copy them\n"
        "   (`let accts_before = accts; let state_before = state;`), THEN make the call.\n"
        "   Compare post-call values only against that snapshot, never against an\n"
        "   earlier baseline (like a `good` setup) that the setup has since changed.\n"
        "   Never modify a snapshot or expected value after the call.\n"
        "7. Keep the file compact (aim for well under 450 lines): put shared setup in helper\n"
        "   functions, never repeat model code, keep comments short. A file that is cut off\n"
        "   before its last closing brace does not compile and is rejected.\n"
        "8. PDAs have no private key, so a PDA can never be a Signer. Whenever an account is\n"
        "   required to equal a derived PDA, kani::assume that every signer-capable input key\n"
        "   differs from that PDA (e.g. `kani::assume(depositor.key != pda(&owner, bump))`).\n"
        "   Model every account constraint of the program (signer, mut, owner, seeds, has_one)\n"
        "   exactly; never add checks the program does not have.\n"
        "9. Keep every harness fast and bounded: give #[kani::unwind(N)] with N above the\n"
        "   longest loop it runs (at least 33 when comparing 32-byte keys), and keep\n"
        "   symbolic strings, vectors and account lists small (at most 4 elements/bytes\n"
        "   beyond what the property needs).\n"
        "10. Lamports are bounded by the total supply (< 2^60). When a harness expects a call\n"
        "   to SUCCEED, kani::assume every lamport balance and amount it adds together is\n"
        "   below 1 << 60, so a rejected overflow is never mistaken for a broken property.\n"
        "11. In harness setup, start every field that the operation under test must set or\n"
        "   reset (flags, counters, zeroed data, state) at kani::any(), never at the value\n"
        "   the operation should produce; otherwise the harness cannot tell if it did its job.\n"
        "12. The program uses Anchor 1.x, which itself rejects an instruction when two mutable\n"
        "   accounts have the same key, unless the field is marked `dup`. Model this built-in\n"
        "   check for every pair of mutable accounts not marked `dup`, even though it is not\n"
        "   written in the program; model an explicit `constraint = a.key() != b.key()` too.\n"
        "13. Non-vacuity: right after each call the harness expects to SUCCEED, add\n"
        "   `kani::cover!(r.is_ok(), \"SOL-XX success path\");` for that call's result. Kani\n"
        "   then proves the success path is reachable. Never cover error paths.\n"
        "14. Coverage: each property's harness must exercise EVERY instruction the property\n"
        "   applies to, including create/initialize instructions (e.g. choose the instruction\n"
        "   with kani::any() and dispatch to every handler). For each account whose address\n"
        "   the program checks, also try a look-alike account (right owner and data, wrong\n"
        "   key) and assert it is rejected.\n"
        "15. Name each model function exactly like the program instruction it models\n"
        "   (`pub fn deposit(...)` for the instruction `deposit`), and model EVERY instruction\n"
        "   of the program, even ones no property seems to need.\n"
    )

    #: LLM attempts (first try + retries) before falling back to fail-closed scaffolds.
    MAX_ATTEMPTS = 2

    def __init__(self, model_name: Optional[str] = None, api_key: Optional[str] = None,
                 base_url: Optional[str] = None, **kwargs: Any):
        super().__init__(model_name=model_name, api_key=api_key, base_url=base_url)
        #: True when the last write_kani_harness() call returned the scaffold fallback.
        self.last_used_fallback: bool = False
        #: Why the fallback was used (LLM error or validation problems), else empty.
        self.last_errors: List[str] = []
        #: Coverage gaps left in the returned harness (missing / never-called instructions).
        self.last_coverage_gaps: List[str] = []

    def write_kani_harness(self, program_code: str, properties: List[Any], *,
                           logic_module: Optional[str] = None,
                           compiler_feedback: Optional[str] = None) -> str:
        """Return the Kani crate's ``lib.rs`` text for the Kani-eligible *properties*.

        With *logic_module* (from ``extract_logic_module``) the LLM must copy it
        verbatim and harness its ``logic::`` functions; without it, the LLM writes a
        plain-struct model of the program. Ineligible/unknown properties are ignored;
        returns "" when none remain.
        """
        from core.kani_templates import get_kani_template

        self.last_used_fallback = False
        self.last_errors = []
        self.last_coverage_gaps = []
        ids = kani_property_ids(properties)
        if not ids:
            return ""
        templates = [get_kani_template(pid) for pid in ids]

        prop_lines = "\n".join(
            f"- {t.property_id} {t.name} -> harness `fn {t.harness_name}()`\n  "
            + t.prompt_snippet.replace("\n", "\n  ")
            for t in templates
        )
        if logic_module is not None:
            model_task = (
                "The program has a dependency-free `logic` module. Copy it VERBATIM (unchanged)\n"
                "into lib.rs and write the harnesses against `logic::` functions, so Kani checks\n"
                "the program's real code.\n\n"
                f"[LOGIC MODULE]\n{logic_module}"
            )
        else:
            model_task = (
                "The program has no dependency-free `logic` module. Write a plain-struct model:\n"
                "plain Rust structs (u64 balances, [u8; 32] keys, bool flags) mirroring the\n"
                "accounts and handler logic relevant to each property, then harness that model."
            )
        user_prompt = f"""
        [ANCHOR PROGRAM]
        {program_code}

        [PROPERTIES - ONE HARNESS EACH]
        {prop_lines}

        [MODEL]
        {model_task}

        [TASK]
        Return the complete standalone Kani `lib.rs`.
        """
        if compiler_feedback:
            user_prompt += (
                "\n[PREVIOUS lib.rs DID NOT COMPILE]\n" + compiler_feedback[-3000:]
                + "\nReturn a corrected, complete lib.rs that compiles. Keep the same harness names.\n"
            )
        print("   KaniHarnessWriter is writing Kani harnesses...")
        prompt = user_prompt
        # A valid harness whose model leaves out instructions: kept as the fallback
        # while the remaining attempt asks for the missing ones (no extra LLM calls
        # beyond MAX_ATTEMPTS; never replaced by scaffolds).
        incomplete: Optional[tuple] = None
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            try:
                source = self._query_llm(self.SYSTEM_PROMPT, prompt) or ""
                errors = validate_kani_harness(source, ids, logic_module=logic_module)
            except Exception as e:  # any LLM failure -> fail closed
                source, errors = "", [f"LLM error: {e}"]
                break  # infrastructure error: do not retry, fail closed
            if not errors:
                source = source if source.endswith("\n") else source + "\n"
                # Only for a plain-struct model: with a logic module the model is the
                # program's own code. Not after a compile error: a coverage retry there
                # could return a file that no longer compiles, with no retry left.
                gaps = (coverage_gaps(program_code, source)
                        if logic_module is None and not compiler_feedback else [])
                if incomplete is not None and len(gaps) >= len(incomplete[1]):
                    source, gaps = incomplete  # the retry did not cover more: keep the first
                if gaps and incomplete is None and attempt < self.MAX_ATTEMPTS:
                    incomplete = (source, gaps)
                    print(f"   KaniHarnessWriter model is incomplete ({'; '.join(gaps)}); retrying "
                          f"({attempt + 1}/{self.MAX_ATTEMPTS})...")
                    prompt = (
                        user_prompt
                        + "\n[YOUR PREVIOUS lib.rs]\n" + source
                        + "\n[PREVIOUS lib.rs IS INCOMPLETE - rule 14]\n"
                        + "\n".join(f"- {g}" for g in gaps)
                        + "\nReturn the complete lib.rs again with these instructions added. Name each\n"
                          "model function exactly like the program instruction, copy every account check\n"
                          "of that instruction, and dispatch to it from the harnesses it applies to. Keep\n"
                          "everything else unchanged and the file compact.\n"
                    )
                    continue
                self.last_coverage_gaps = gaps
                return source
            if incomplete is not None:
                break  # the coverage retry was invalid: keep the earlier valid harness
            if attempt < self.MAX_ATTEMPTS:
                print(f"   KaniHarnessWriter output rejected ({'; '.join(errors)}); retrying "
                      f"({attempt + 1}/{self.MAX_ATTEMPTS})...")
                prompt = (
                    user_prompt
                    + "\n[PREVIOUS ATTEMPT REJECTED]\n"
                    + "\n".join(f"- {e}" for e in errors)
                    + "\nWrite the complete lib.rs again. If it was cut off, make it SHORTER: shared "
                      "helpers, no duplicated setup, minimal comments.\n"
                )

        if incomplete is not None:
            print(f"   KaniHarnessWriter retry rejected ({'; '.join(errors)}); keeping the earlier harness.")
            self.last_coverage_gaps = incomplete[1]
            return incomplete[0]
        print(f"   KaniHarnessWriter output rejected ({'; '.join(errors)}); using fail-closed scaffolds.")
        self.last_used_fallback = True
        self.last_errors = errors
        return self.scaffold(program_code, ids)

    @staticmethod
    def scaffold(program_code: str, property_ids: List[str]) -> str:
        """Fail-closed lib.rs: one always-failing scaffold harness per property id."""
        from core.pipeline.kani_utils import generate_kani_harness_scaffold

        parts = ["// LeVer Kani crate: fail-closed scaffolds (no valid LLM harness available).\n"]
        parts += [generate_kani_harness_scaffold(program_code, pid, "") for pid in property_ids]
        return "\n".join(parts)


# ── LiteSVM test writer (dynamic tests, 2a functional + 2b adversarial) ──

_TEST_FN_RE = re.compile(r"#\s*\[\s*test\s*\]\s*(?:#\s*\[[^\]]*\]\s*)*fn\s+(\w+)\s*\(")
#: How much of the IDL JSON goes into the prompt (the source is always sent whole).
MAX_IDL_CHARS = 12000


def validate_test_body(suite: str, body: str) -> List[str]:
    """Problems that make a test file unusable before it is even compiled."""
    from core.pipeline.litesvm_tests import TEST_PREFIX, attack_property

    problems: List[str] = []
    names = _TEST_FN_RE.findall(body or "")
    if not names:
        problems.append("no `#[test] fn ...` found")
    prefix = TEST_PREFIX[suite]
    wrong = [n for n in names if not n.startswith(prefix)]
    if wrong:
        problems.append(f"every test name must start with `{prefix}`; rename: {', '.join(wrong)}")
    if suite == "attacks":
        untagged = [n for n in names if n.startswith(prefix) and attack_property(n) is None]
        if untagged:
            problems.append("attack tests must be named `attack_sol_XX_<what>` with the property number; "
                            f"rename: {', '.join(untagged)}")
    if re.search(r"\bmod\s+lever\b", body or ""):
        problems.append("do not copy or redefine the `lever` prelude module")
    if (body or "").count("{") != (body or "").count("}"):
        problems.append("unbalanced braces (output truncated or malformed)")
    return problems


def _attack_properties_text(properties: Optional[List[Dict]]) -> str:
    lines: List[str] = []
    for prop in properties or []:
        notes = prop.get("annotations") or {}
        lines.append(f"- {prop['id']} {prop.get('name', '')}: {prop.get('invariant_template') or prop.get('description', '')}")
        if notes.get("common_vuln"):
            lines.append(f"    typical bug: {notes['common_vuln']}")
        scenario = notes.get("attacker_test") or {}
        if scenario:
            lines.append(f"    example scenario: setup: {scenario.get('setup', '')} | attack: {scenario.get('attack', '')}"
                         f" | expected: {scenario.get('expected', '')}")
    return "\n".join(lines) or "None"


class AnchorTestWriter(BaseAgent):
    """LLM agent that writes LiteSVM integration tests for a built Anchor program.

    It writes only `#[test]` functions; LeVer prepends its prelude (module `lever`,
    see core/pipeline/litesvm_tests.py) to every file.
    """

    SYSTEM_PROMPT = (
        "You are a Solana security test engineer. You write Rust integration tests that run an\n"
        f"Anchor (anchor-lang {ANCHOR_VERSION}) program inside LiteSVM, an in-process Solana VM.\n"
        "\n"
        "[ENVIRONMENT — already in scope through LeVer's prelude; do NOT redefine or copy it]\n"
        "- `let env = setup();` → fresh chain with the program loaded and four funded users:\n"
        "  `env.alice`, `env.bob` (honest) and `env.mallory`, `env.sybil` (attackers), all `Keypair`.\n"
        "- `program` is the program crate: `program::instruction::<Ix> { args }` (instruction data),\n"
        "  `program::accounts::<Ctx> { field: Pubkey, .. }` (accounts, one Pubkey per Accounts field),\n"
        "  state structs such as `program::Counter`. `env.program_id`, `SYSTEM_PROGRAM` are Pubkeys.\n"
        "- `ix(data, accounts) -> Instruction`; you may edit `ix.accounts[i]` (an `AccountMeta`) afterwards.\n"
        "- Sending (`payer` pays the fee and signs; `extra` = every other required signer):\n"
        "    env.setup_ok(\"what\", &[ix], &payer, &[&other])   // preparation that must succeed\n"
        "    env.expect_ok(\"what\", &[ix], &payer, &[])        // honest action that must succeed\n"
        "    env.expect_err(\"what\", &[ix], &payer, &[])       // honest action the requirement forbids\n"
        "    env.expect_rejected(\"what\", &[ix], &mallory, &[]) // the attack step: must be rejected\n"
        "    env.send(&[ix], &payer, &[]) -> Result<(), String> // raw send\n"
        "- State: `env.fetch::<program::State>(&addr) -> Option<State>`, `env.lamports(&addr)`, `env.exists(&addr)`,\n"
        "  `env.pda(&[b\"seed\", key.as_ref()]) -> (Pubkey, u8)`.\n"
        "- `breach(\"why\")` / `breach_if(cond, \"why\")`: report that an attack changed protected state.\n"
        "- Every signer of a transaction must be passed (payer + extra), otherwise the test panics.\n"
        "  A new account created with `init` (not a PDA) is a `Keypair::new()` that must sign (in `extra`).\n"
        "\n"
        "[OUTPUT RULES]\n"
        "1. Return only Rust test code: `#[test] fn ...` functions plus small helper fns if needed.\n"
        "   No prelude, no `mod lever`, no `#![...]`, no `main`, no Markdown.\n"
        "2. Use only the program crate and the prelude; you may add `use` lines for items of\n"
        "   `anchor_lang` or the program crate. No other crates, no async, no network, no files.\n"
        "3. Each test starts with `let env = setup();` and is independent of the others.\n"
        "4. Read account and instruction names, argument types and PDA seeds from the program source\n"
        "   and IDL exactly; build accounts structs with every field.\n"
        "5. Give every send a short label (`\"what\"`) that says what the step does.\n"
        "6. Keep the file compact: well under 400 lines.\n"
    )

    FUNCTIONAL_TASK = (
        "[TASK: FUNCTIONAL TESTS]\n"
        "Write tests named `functional_<what>` that check the program does what the requirement says,\n"
        "using only honest users (alice, bob): every instruction's main success path, the resulting\n"
        "account state (`assert_eq!(.., .., \"message\")` on fetched state), and each rule the requirement\n"
        "states explicitly (use `expect_err` when the requirement says an action must fail).\n"
        "Do not write attacks here."
    )

    ATTACK_TASK = (
        "[TASK: ADVERSARIAL TESTS]\n"
        "Write tests named `attack_sol_XX_<what>` (XX = property number, e.g. `attack_sol_01_mallory_increments`).\n"
        "For each property below that applies to this program, write at least one attack:\n"
        "  1. prepare a legitimate state with honest users through `env.setup_ok(..)`;\n"
        "  2. let mallory (or sybil) perform the attack with `env.expect_rejected(..)`, OR, when the\n"
        "     attack transaction may succeed without harm, send it with `env.send(..)` and then check the\n"
        "     protected state with `breach_if(..)`;\n"
        "  3. optionally assert afterwards with `breach_if` that the honest state did not change.\n"
        "Only `expect_rejected` / `breach` / `breach_if` may report a vulnerability: never use `assert!`,\n"
        "`unwrap()` or `expect()` to judge the attack itself (only for preparation).\n"
        "Missing-signer attacks: build the honest instruction, set `ix.accounts[i].is_signer = false` for the\n"
        "victim's account and do not pass the victim's keypair.\n"
        "For a property that cannot apply to this program (e.g. it makes no CPI), write no test; add one line\n"
        "`// SKIP SOL-XX: <reason>` instead."
    )

    def __init__(self, model_name: Optional[str] = None, api_key: Optional[str] = None,
                 base_url: Optional[str] = None, **kwargs: Any):
        super().__init__(model_name=model_name, api_key=api_key, base_url=base_url)

    def write_tests(self, suite: str, *, requirement: str, code: str, crate: str, idl: str = "",
                    properties: Optional[List[Dict]] = None, previous: str = "",
                    problems: Optional[List[str]] = None) -> str:
        """Rust test functions for *suite* ("functional" or "attacks").

        *previous* and *problems* (compiler errors, invalid names, tests that could not
        set up their scenario) turn the call into a fix of the earlier file.
        """
        task = self.FUNCTIONAL_TASK if suite == "functional" else self.ATTACK_TASK
        parts = [
            f"[REQUIREMENT]\n{requirement}",
            f"[PROGRAM SOURCE — crate `{crate}`, also available as `program`]\n{code}",
        ]
        if idl:
            parts.append(f"[IDL]\n{idl[:MAX_IDL_CHARS]}")
        if suite == "attacks":
            parts.append(f"[PROPERTIES TO ATTACK]\n{_attack_properties_text(properties)}")
        parts.append(task)
        if previous and problems:
            parts.append("[YOUR PREVIOUS TEST FILE]\n" + previous)
            parts.append("[PROBLEMS TO FIX — return the complete corrected test code]\n"
                         + "\n\n".join(problems))
        print(f"   AnchorTestWriter is writing {suite} tests"
              f"{' (fixing the previous file)' if previous and problems else ''}...")
        return self._query_llm(self.SYSTEM_PROMPT, "\n\n".join(parts))