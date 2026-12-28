"""Tests for the static model-fidelity check (no LLM, no Kani)."""
import io
import json
import tempfile
import unittest
from pathlib import Path

from core.pipeline.kani_fidelity import check_fidelity, run_fidelity_check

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


def _gaps(report):
    return report["summary"]["missing_checks"]


class FidelityTests(unittest.TestCase):
    def test_faithful_model_is_consistent(self):
        r = check_fidelity(PROGRAM, MODEL)
        self.assertEqual(r["status"], "consistent", r["summary"])
        self.assertEqual(r["summary"]["checks_found"], r["summary"]["checks_total"])

    def test_missing_instruction(self):
        model = MODEL.replace("pub fn initialize(", "pub fn init_renamed(")
        r = check_fidelity(PROGRAM, model)
        self.assertEqual(r["summary"]["missing_instructions"], ["initialize"])
        self.assertEqual(r["status"], "gaps")

    def test_removed_signer_check_is_flagged(self):
        model = MODEL.replace("pub fn withdraw(o: &Info, v: &mut VaultAcc, amount: u64) -> Result<(), E> {\n"
                              "    if !o.signer { return Err(E::MissingSigner); }",
                              "pub fn withdraw(o: &Info, v: &mut VaultAcc, amount: u64) -> Result<(), E> {")
        self.assertTrue(any("withdraw: owner must sign" in g for g in _gaps(check_fidelity(PROGRAM, model))))

    def test_account_owner_test_does_not_count_as_has_one(self):
        model = MODEL.replace("    if v.data.owner != o.key { return Err(E::HasOne); }\n", "")
        self.assertTrue(any("has_one = owner" in g for g in _gaps(check_fidelity(PROGRAM, model))))

    def test_removed_overflow_guard_is_flagged(self):
        model = MODEL.replace(".checked_sub(amount).ok_or(E::Insufficient)?", ".wrapping_sub(amount)")
        self.assertTrue(any("balance.checked_sub" in g for g in _gaps(check_fidelity(PROGRAM, model))))

    def test_payer_owner_test_is_not_an_init_check(self):
        model = MODEL.replace("    if v.info.owner != SYSTEM_ID || v.info.data_len != 0 { return Err(E::AlreadyInUse); }\n",
                              "    if o.owner != SYSTEM_ID { return Err(E::Owner); }\n")
        self.assertTrue(any("initialize: vault: init" in g for g in _gaps(check_fidelity(PROGRAM, model))))

    def test_extra_model_arithmetic_does_not_hide_a_missing_one(self):
        program = PROGRAM.replace("v.balance = v.balance.checked_sub(amount)",
                                  "v.count = v.count.checked_add(1).ok_or(VaultError::Insufficient)?;\n        v.balance = v.balance.checked_sub(amount)")
        model = MODEL.replace("v.data.balance = v.data.balance.checked_sub",
                              "let _t = o.lamports.checked_add(1).ok_or(E::Insufficient)?;\n    v.data.balance = v.data.balance.checked_sub")
        self.assertEqual(check_fidelity(program, model)["status"], "consistent")
        model2 = model.replace("v.data.balance = v.data.balance.checked_sub(amount).ok_or(E::Insufficient)?;",
                               "v.data.balance = v.data.balance.wrapping_sub(amount);")
        self.assertTrue(any("balance.checked_sub" in g for g in _gaps(check_fidelity(program, model2))))

    def test_check_only_in_a_comment_does_not_count(self):
        model = MODEL.replace("    if amount == 0 { return Err(E::ZeroAmount); }\n",
                              "    // if amount == 0 { return Err(E::ZeroAmount); }\n")
        self.assertTrue(any("require!(amount > 0" in g for g in _gaps(check_fidelity(PROGRAM, model))))

    def test_require_matched_through_its_error(self):
        program = PROGRAM.replace("require!(amount > 0, VaultError::ZeroAmount);",
                                  "require!(!ctx.remaining_accounts.is_empty(), VaultError::ZeroAmount);")
        self.assertEqual(check_fidelity(program, MODEL)["status"], "consistent")

    def test_two_signers_need_two_tests(self):
        program = PROGRAM.replace("pub struct Withdraw<'info> {\n    pub owner: Signer<'info>,",
                                  "pub struct Withdraw<'info> {\n    pub owner: Signer<'info>,\n    pub cosigner: Signer<'info>,")
        self.assertTrue(any("must sign" in g for g in _gaps(check_fidelity(program, MODEL))))

    def test_instruction_not_called_by_any_harness(self):
        model = MODEL.replace("let _ = initialize(todo(), todo()); ", "")
        self.assertEqual(check_fidelity(PROGRAM, model)["summary"]["not_called_by_harness"], ["initialize"])

    def test_program_without_program_module_is_unparsed(self):
        self.assertEqual(check_fidelity("fn main() {}", MODEL)["status"], "unparsed")

    def test_run_writes_report(self):
        with tempfile.TemporaryDirectory() as d:
            run = Path(d)
            (run / "kani_workspace" / "src").mkdir(parents=True)
            (run / "Target.rs").write_text(PROGRAM)
            (run / "kani_workspace" / "src" / "lib.rs").write_text(MODEL)
            run_fidelity_check(str(run), out=io.StringIO())
            report = json.loads((run / "fidelity_report.json").read_text())
            self.assertEqual(report["status"], "consistent")


if __name__ == "__main__":
    unittest.main()