"""The model-fidelity check inside the Kani stage and in the web interface (no LLM, no Kani)."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from api.result_mapper import SolanaResultMapper
from core.pipeline.workflows import _run_solana_kani

# Same small program and model as tests/test_kani_fidelity.py.
PROGRAM = """
use anchor_lang::prelude::*;
#[program]
pub mod vault {
    use super::*;
    pub fn initialize(ctx: Context<Initialize>) -> Result<()> {
        ctx.accounts.vault.owner = ctx.accounts.owner.key();
        Ok(())
    }
    pub fn withdraw(ctx: Context<Withdraw>, amount: u64) -> Result<()> {
        require!(amount > 0, VaultError::ZeroAmount);
        let v = &mut ctx.accounts.vault;
        v.balance = v.balance.checked_sub(amount).ok_or(VaultError::Insufficient)?;
        Ok(())
    }
}
#[derive(Accounts)]
pub struct Initialize<'info> {
    #[account(mut)]
    pub owner: Signer<'info>,
    #[account(init, payer = owner, space = 64, seeds = [b"vault", owner.key().as_ref()], bump)]
    pub vault: Account<'info, Vault>,
    pub system_program: Program<'info, System>,
}
#[derive(Accounts)]
pub struct Withdraw<'info> {
    pub owner: Signer<'info>,
    #[account(mut, seeds = [b"vault", owner.key().as_ref()], bump = vault.bump, has_one = owner)]
    pub vault: Account<'info, Vault>,
}
"""

MODEL = """
pub fn vault_pda(owner: &Key, bump: u8) -> Key { *owner }
pub fn initialize(o: &mut Info, v: &mut VaultAcc) -> Result<(), E> {
    if !o.signer { return Err(E::MissingSigner); }
    if v.info.owner != SYSTEM_ID || v.info.data_len != 0 { return Err(E::AlreadyInUse); }
    if v.info.key != vault_pda(&o.key, 255) { return Err(E::Seeds); }
    Ok(())
}
pub fn withdraw(o: &Info, v: &mut VaultAcc, amount: u64) -> Result<(), E> {
    if !o.signer { return Err(E::MissingSigner); }
    if v.info.owner != PROGRAM_ID { return Err(E::Owner); }
    if v.info.key != vault_pda(&o.key, v.data.bump) { return Err(E::Seeds); }
    if v.data.owner != o.key { return Err(E::HasOne); }
    if amount == 0 { return Err(E::ZeroAmount); }
    v.data.balance = v.data.balance.checked_sub(amount).ok_or(E::Insufficient)?;
    Ok(())
}
#[cfg(kani)]
mod harness {
    use super::*;
    #[kani::proof]
    fn sol_01() { let _ = initialize(todo(), todo()); let _ = withdraw(todo(), todo(), 1); }
}
"""


class FakeAdapter:
    def __init__(self, spec, fidelity="model"):
        self.spec, self.fidelity = spec, fidelity
        self.last_fidelity = None
        self.last_kani_result = None

    def generate_formal_spec(self, code, properties, **kwargs):
        self.last_fidelity = self.fidelity
        return self.spec

    def verify_spec(self, spec, workspace):
        self.last_kani_result = {"fidelity": self.fidelity,
                                 "properties": {"SOL-01": {"status": "SUCCESSFUL"}}}
        return True, []


def _run(spec, fidelity="model"):
    d = tempfile.mkdtemp()
    ctx = SimpleNamespace(workspace=d, feedback_constraints=[])
    section = _run_solana_kani(ctx, FakeAdapter(spec, fidelity), PROGRAM, "lean_only", properties=["SOL-01"])
    return section, ctx, Path(d)


class KaniStageModelCheckTests(unittest.TestCase):
    def test_faithful_model_is_consistent_and_report_written(self):
        section, ctx, ws = _run(MODEL)
        self.assertEqual(section["status"], "passed")
        self.assertEqual(section["model_check"]["status"], "consistent")
        report = json.loads((ws / "kani_workspace" / "fidelity_report.json").read_text())
        self.assertEqual(report["status"], "consistent")

    def test_missing_instruction_is_reported_but_changes_no_verdict(self):
        section, ctx, _ = _run(MODEL.replace("pub fn initialize(", "pub fn init_renamed("))
        self.assertEqual(section["status"], "passed")
        self.assertEqual(section["properties"], {"SOL-01": "passed"})
        self.assertEqual(section["model_check"]["status"], "gaps")
        self.assertEqual(section["model_check"]["missing_instructions"], ["initialize"])
        self.assertEqual(ctx.feedback_constraints, [])     # a model gap is not a program bug

    def test_scaffold_is_not_checked(self):
        section, _, _ = _run(MODEL, fidelity="scaffold")
        self.assertEqual(section["model_check"]["status"], "not_checked")

    def test_checker_crash_does_not_break_the_stage(self):
        with mock.patch("core.pipeline.kani_fidelity.check_fidelity", side_effect=ValueError("boom")):
            section, _, _ = _run(MODEL)
        self.assertEqual(section["status"], "passed")
        self.assertEqual(section["model_check"]["status"], "error")


def _kani(model_check=None):
    kani = {"status": "passed", "fidelity": "model", "properties": {"SOL-01": "passed"},
            "messages": [], "unverified_surface": []}
    if model_check is not None:
        kani["model_check"] = model_check
    return kani


GAPS = {"status": "gaps", "instructions": 6, "missing_instructions": ["open_contribution"],
        "not_called_by_harness": [], "missing_checks": [], "checks_found": 48, "checks_total": 48}


class MapperModelCheckTests(unittest.TestCase):
    def _checks(self, kani):
        return {c["name"]: c for c in SolanaResultMapper._kani_checks(SimpleNamespace(cli_mode="lean_only"), kani, {})}

    def test_gaps_shown_as_check_and_issue(self):
        checks = self._checks(_kani(GAPS))
        mc = checks["Kani · model vs program"]
        self.assertEqual(mc["status"], "unknown")
        self.assertIn("open_contribution", mc["detail"])
        self.assertIn("open_contribution", checks["Kani formal verification (cargo kani)"]["detail"])
        issues = SolanaResultMapper._issues(_kani(GAPS), {})
        self.assertTrue(any(i["id"] == "kani-model-missing-open_contribution" for i in issues))

    def test_consistent_model_passes(self):
        mc = dict(GAPS, status="consistent", missing_instructions=[])
        self.assertEqual(self._checks(_kani(mc))["Kani · model vs program"]["status"], "passed")

    def test_old_runs_without_the_check_are_unchanged(self):
        self.assertNotIn("Kani · model vs program", self._checks(_kani()))


if __name__ == "__main__":
    unittest.main()