"""KaniHarnessWriter: one retry when the model leaves out an instruction (fake LLM, no API calls)."""
import unittest

from core.solana_agents import KaniHarnessWriter, coverage_gaps

PROGRAM = """
use anchor_lang::prelude::*;
#[program]
pub mod vault {
    use super::*;
    pub fn initialize(ctx: Context<Initialize>) -> Result<()> { Ok(()) }
    pub fn withdraw(ctx: Context<Withdraw>, amount: u64) -> Result<()> { Ok(()) }
}
#[derive(Accounts)]
pub struct Initialize<'info> { pub owner: Signer<'info> }
#[derive(Accounts)]
pub struct Withdraw<'info> { pub owner: Signer<'info> }
"""

FULL = """
pub fn initialize(o: &Info) -> Result<(), E> { if !o.signer { return Err(E::MissingSigner); } Ok(()) }
pub fn withdraw(o: &Info, amount: u64) -> Result<(), E> { if !o.signer { return Err(E::MissingSigner); } Ok(()) }
#[cfg(kani)]
mod harness {
    use super::*;
    #[kani::proof]
    fn sol_01_signer() { let _ = initialize(&kani::any()); let _ = withdraw(&kani::any(), 1); }
}
"""
NO_INIT = FULL.replace("pub fn initialize(", "pub fn setup(").replace("let _ = initialize(&kani::any()); ", "")
INVALID = "fn nothing() {}"


class FakeWriter(KaniHarnessWriter):
    def __init__(self, replies):
        super().__init__()
        self.replies, self.prompts = list(replies), []

    def _query_llm(self, system, user):
        self.prompts.append(user)
        return self.replies.pop(0)


def write(replies, **kw):
    w = FakeWriter(replies)
    return w, w.write_kani_harness(PROGRAM, ["SOL-01"], **kw)


class CoverageRetryTests(unittest.TestCase):
    def test_complete_model_needs_one_call(self):
        w, out = write([FULL])
        self.assertEqual(len(w.prompts), 1)
        self.assertEqual(out.strip(), FULL.strip())
        self.assertEqual(w.last_coverage_gaps, [])

    def test_missing_instruction_gets_one_retry_naming_it(self):
        w, out = write([NO_INIT, FULL])
        self.assertEqual(len(w.prompts), 2)
        self.assertIn("instruction `initialize` is not in the model", w.prompts[1])
        self.assertIn(NO_INIT.strip(), w.prompts[1])          # previous file is shown
        self.assertEqual(out.strip(), FULL.strip())
        self.assertEqual(w.last_coverage_gaps, [])
        self.assertFalse(w.last_used_fallback)

    def test_retry_that_is_no_better_keeps_the_first_harness(self):
        first = NO_INIT
        w, out = write([first, NO_INIT.replace("fn sol_01_signer", "fn sol_01_other")])
        self.assertEqual(out.strip(), first.strip())
        self.assertEqual(w.last_coverage_gaps, ["instruction `initialize` is not in the model"])

    def test_invalid_retry_keeps_the_valid_harness_not_scaffolds(self):
        w, out = write([NO_INIT, INVALID])
        self.assertEqual(out.strip(), NO_INIT.strip())
        self.assertFalse(w.last_used_fallback)
        self.assertEqual(len(w.last_coverage_gaps), 1)

    def test_no_coverage_retry_after_a_compile_error(self):
        w, out = write([NO_INIT], compiler_feedback="error[E0425]")
        self.assertEqual(len(w.prompts), 1)
        self.assertEqual(w.last_coverage_gaps, [])

    def test_no_coverage_retry_with_a_logic_module(self):
        logic = "pub mod logic { pub fn f() {} }"
        w, out = write([NO_INIT + "\n" + logic], logic_module=logic)
        self.assertEqual(len(w.prompts), 1)

    def test_invalid_then_incomplete_uses_only_two_calls(self):
        w, out = write([INVALID, NO_INIT])
        self.assertEqual(len(w.prompts), 2)
        self.assertEqual(out.strip(), NO_INIT.strip())
        self.assertEqual(len(w.last_coverage_gaps), 1)

    def test_two_invalid_outputs_still_fall_back_to_scaffolds(self):
        w, out = write([INVALID, INVALID])
        self.assertTrue(w.last_used_fallback)

    def test_uncalled_instruction_is_a_gap(self):
        model = FULL.replace("let _ = initialize(&kani::any()); ", "")
        self.assertEqual(coverage_gaps(PROGRAM, model), ["model function `initialize` is not called by any harness"])

    def test_unparsable_program_gives_no_gaps(self):
        self.assertEqual(coverage_gaps("fn main() {}", NO_INIT), [])


if __name__ == "__main__":
    unittest.main()