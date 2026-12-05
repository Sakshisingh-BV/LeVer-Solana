# Solana Verification Roadmap

Current state: `SolanaAdapter` has generate / repair / validate / `check_compilation` (anchor build) / Kani (`generate_formal_spec`, `verify_spec`, `extract_counterexample`). Stubs (`NotImplementedError`): `generate_test_harness`, `run_tests`. Helpers `kani_utils.py` (`parse_kani_output` partial) and `solana_utils.py` exist. Config in `core/solana_config.py`. Template workspace: `experiments/{exp_name}/{run_id}/simulation_env`.

Target loop (mirrors Solidity): generate → build → formal (Kani) → dynamic (Anchor tests) → counterexample → repair → repeat.

## Prerequisites (install once)
```bash
# Rust + Solana + Anchor (versions from core/solana_config.py)
# Codespaces: all of this is done by .devcontainer/Dockerfile (versions defined there once)
rustup toolchain install 1.91.0
sh -c "$(curl -sSfL https://release.anza.xyz/v3.1.10/install)"
cargo install --git https://github.com/otter-sec/anchor --tag v1.0.3 avm --locked --force && avm install 1.0.3 && avm use 1.0.3
cargo install --locked kani-verifier && cargo kani setup
node -v && yarn -v            # for Anchor TS tests
# Lean (optional, Phase 6): already used by Solidity – elan/lake on PATH
```
Windows: run the Solana/Anchor/Kani toolchain in **WSL2** (Anchor/Solana tooling is Linux/macOS first). Point `ANCHOR_CLI`, `SOLANA_CLI`, `CARGO_KANI_CLI` env vars at the WSL wrappers.

## Phase 1 – Workspace + `anchor build` (implemented)
- `SolanaAdapter.check_compilation` (helpers in `core/pipeline/anchor_build.py`) writes `<run>/simulation_env/` with `Anchor.toml`, a workspace `Cargo.toml` and `programs/<name>/` where `<name>` is the program's `#[program] mod` name.
- `anchor-lang` / `anchor-spl` are pinned to exactly `$ANCHOR_VERSION` (`=1.0.3`); anchor-lang features (`init-if-needed`, `event-cpi`, `lazy-account`) and `anchor-spl` are added only when the source uses them.
- Program id: `solana-keygen` creates `target/deploy/<name>-keypair.json` once per run, and `declare_id!` is set to its public key. `Target.rs` holds that built source.
- Optional: a `Cargo.lock` at `LeVer/core/templates/anchor/Cargo.lock` (or `$ANCHOR_CARGO_LOCK`) is copied into each new workspace so all runs resolve the same crates.
- Workflow step 3 (every mode): build errors (paths shown as `Target.rs`) go to the next `repair_code` call; the run passes only once the build succeeds. A missing tool or timeout (`$ANCHOR_BUILD_TIMEOUT`, default 1200 s) is `infra_error` and ends the run without repair. Kani runs only on a program that built.
- Output: `simulation_env/build.log`, `simulation_env/build_result.json`, `result.json["verification"]["anchor_build"]`; UI stage `Compile`, check "Anchor build", one issue per compiler error.

## Phase 2 – Property selection
- **What:** choose from `properties/solana.json` (SOL-01 signer, SOL-02 owner, PDA, CPI, overflow…) per requirement.
- **How:** reuse `PropertySelector` pattern with the flat schema; store in checkpoint `selected_properties`; start with a static default set (signer, owner, checked arithmetic) so the stage works without LLM.
- **Commands:** `GET /api/properties?target=solana` (already works)
- **Expected:** list of property ids per run, shown on Specification tab.
- **Deliverables:** `select_properties(code, requirement)`; selected ids passed to harness generation.

## Phase 3 – Kani formal verification
- **What:** bounded model checking of pure logic (arithmetic, state transitions, authority checks) extracted from the Anchor program.
- **How:** implement `generate_formal_spec` (`kani_utils.generate_kani_harness_scaffold`, LLM-assisted, template per property) → `#[cfg(kani)] #[kani::proof]` harnesses in `kani_workspace/`; `verify_spec` runs cargo-kani and `parse_kani_output`. Model account state as plain structs (Kani cannot run the Solana runtime); use `kani::any()` + `kani::assume`/`assert!`.
- **Commands:** `cargo kani --harness <name> --output-format terse` (in `kani_workspace/`)
- **Expected:** `VERIFICATION:- SUCCESSFUL` per harness; failure prints a failing check + trace.
- **Deliverables:** harness generator, runner, parsed per-property results → mapper "Kani" check + issues.

## Phase 4 – Dynamic testing (Anchor + local validator)
- **What:** behavioural tests incl. attacker cases (missing signer, wrong owner, replayed init, overflow).
- **How:** implement `generate_test_harness` (TS tests in `tests/`, accounts Alice/Bob/Mallory from `solana_config`) and `run_tests`; parse mocha output into `{success, passed, failed, details}`.
- **Commands:** `anchor test` (spins up `solana-test-validator`), or `solana-test-validator --reset` + `anchor test --skip-local-validator`
- **Expected:** `N passing`; failures list test names + program logs.
- **Deliverables:** test generator, runner, timeout/cleanup of validator, mapper "Anchor tests" check.

## Phase 5 – Counterexample handling + repair loop
- **What:** turn Kani traces / failing tests into repair constraints.
- **How:** finish `extract_kani_counterexample` (variable assignments) and a program-log parser (`Program log:`/`AnchorError`) → `extract_counterexample`; add to `ctx.feedback_constraints`; call `repair_code`; re-run Phases 1-4; stop at `max_iterations`.
- **Commands:** same as Phases 1-4 inside the loop.
- **Expected:** iteration N+1 resolves counterexample from N, or loop ends with reason in `result.json`.
- **Deliverables:** full `workflow_solana` replacing `workflow_solana_generate_only`; `result.json` same shape as Solidity; per-iteration `metrics_iter_N.json`.

## Phase 6 – Lean (optional, only where it adds value)
- **What:** prove abstract invariants Kani can't (unbounded arithmetic, conservation of supply).
- **How:** reuse `FormalVerifier`/`LeanFormalizer` on a hand-abstracted model of the Anchor state machine; keep non-blocking in `full` mode like Solidity.
- **Commands:** `lake build` / `lean Definitions.lean`
- **Deliverables:** Lean stage for `lean`/`full` modes; Kani stays the default formal engine.

## Phase 7 – API / UI wiring + mode semantics
- **What:** map modes: `lean` = Kani (+Lean), `no_lean` = Anchor tests, `full` = both. Update `SolanaResultMapper`, stage regexes in `runners.py`, `capabilities` (`implemented_stages`).
- **Commands:** `python -m api` then run from UI; `python -m core.main_pipeline --target solana --mode full --req-file req.txt`
- **Deliverables:** UI shows real Solana verification checks/issues; remove "pipeline not implemented" notes.

## Order & dependencies
1 → 2 → 3 → 4 → 5 → 7; Phase 6 optional after 5. Each phase is independently shippable: after Phase 1 the UI already shows real build status; after Phase 3 real Kani proofs.

## Risks
- Kani can't execute Solana syscalls/CPI → verify extracted logic only; document unverified surface.
- LLM-generated Anchor code often fails `anchor build` (version drift) → the AnchorCoder prompt names the anchor-lang version from ANCHOR_VERSION and lists the 1.x API forms.
- `anchor test` is slow/flaky on cold start → per-run validator on a free port, hard timeouts.
- Windows tooling → use WSL2.
