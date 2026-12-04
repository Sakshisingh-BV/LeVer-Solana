"""Tests for core.pipeline.kani_mutation (no LLM, no Kani)."""
import json
import tempfile
import unittest
from pathlib import Path

from core.pipeline.kani_mutation import generate_mutants, run_mutation_test

SRC = '''pub fn withdraw(a: &mut A, amt: u64) -> Result<(), E> {
    if !a.signer { return Err(E::Signer); }
    if a.owner != ID {
        return Err(E::Owner);
    }
    let b = a.bal.checked_sub(amt).ok_or(E::Low)?;
    // return Err(E::Comment);
    let s = "return Err(x);";
    } else { return Err(E::Mixed); }
    Ok(())
}
#[cfg(kani)]
use kani::any;
#[cfg(kani)]
mod proofs {
    fn sol_01_x() -> Result<(), E> {
        if true { return Err(E::Signer); }
        let c = 1u8.checked_add(1).ok_or(E::O)?;
        Ok(())
    }
}
'''


class TestGenerateMutants(unittest.TestCase):
    def setUp(self):
        self.mutants = generate_mutants(SRC)

    def test_finds_checks_and_overflow_guards_in_model_code(self):
        self.assertEqual([(m.line, m.kind) for m in self.mutants],
                         [(2, "remove check"), (4, "remove check"), (6, "remove overflow guard")])

    def test_skips_comments_strings_mixed_lines_and_kani_code(self):
        lines = {m.line for m in self.mutants}
        for skipped in (7, 8, 9, 17, 18):
            self.assertNotIn(skipped, lines)

    def test_mutants_change_exactly_one_line(self):
        for m in self.mutants:
            diff = [i for i, (a, b) in enumerate(zip(SRC.split("\n"), m.source.split("\n"))) if a != b]
            self.assertEqual(diff, [m.line - 1])

    def test_overflow_guard_becomes_wrapping(self):
        m = self.mutants[2]
        self.assertIn(".wrapping_sub(amt)", m.source.split("\n")[5])
        self.assertNotIn("ok_or", m.source.split("\n")[5])


class _FakeAdapter:
    """Unchanged source passes; removing the signer check is caught; the rest survive."""

    def __init__(self):
        self.last_kani_result = None
        self.last_fidelity = None

    def verify_spec(self, spec, workspace):
        if "// LEVER-MUTANT if !a.signer" in spec:
            self.last_kani_result = {"properties": {"SOL-01": {"status": "FAILED"}}}
            return False, ["SOL-01 ..."]
        self.last_kani_result = {"properties": {"SOL-01": {"status": "SUCCESSFUL"}}}
        return True, []


class TestRunner(unittest.TestCase):
    def test_report(self):
        run = Path(tempfile.mkdtemp())
        (run / "kani_workspace" / "src").mkdir(parents=True)
        (run / "kani_workspace" / "src" / "lib.rs").write_text(SRC)
        report = run_mutation_test(str(run), adapter=_FakeAdapter(), out=open("/dev/null", "w"))
        self.assertEqual((report["killed"], report["survived"]), (1, 2))
        self.assertEqual(report["mutants"][0]["caught_by"], ["SOL-01"])
        saved = json.loads((run / "mutation_report.json").read_text())
        self.assertEqual(saved["mutation_score"], round(1 / 3, 3))
        self.assertNotIn("source", saved["mutants"][0])


if __name__ == "__main__":
    unittest.main()