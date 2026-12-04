"""Tests for vacuity detection (plan item 7). No LLM, no Kani, no network.

The sample output follows the format real `cargo kani` printed in the Codespace.
"""
import unittest

from core.adapters.solana_adapter import _kani_failure_messages, _kani_property_map
from core.pipeline.kani_utils import parse_kani_output


def _harness(name, checks, verdict="SUCCESSFUL"):
    text = f"Checking harness {name}...\n"
    for i, (check, status, desc) in enumerate(checks, 1):
        text += (f"Check {i}: {check}\n\t - Status: {status}\n\t - Description: \"{desc}\"\n"
                 f"\t - Location: src/lib.rs:{i}:5 in function {name}\n\n")
    return text + f"SUMMARY:\n ** 0 of {len(checks)} failed\n\nVERIFICATION:- {verdict}\n"


H = "proofs::sol_01_signer_check"


class TestVacuity(unittest.TestCase):
    def test_unreachable_cover_is_vacuous(self):
        out = _harness(H, [(f"{H}.cover.1", "UNREACHABLE", "SOL-01 success path"),
                           (f"{H}.assertion.1", "SUCCESS", "assertion failed: ok")])
        r = parse_kani_output(out, "", 0)
        self.assertFalse(r["success"])
        self.assertEqual(r["harnesses"][H], "VACUOUS")
        self.assertEqual(r["vacuous"], [H])

    def test_unsatisfiable_cover_is_vacuous(self):
        out = _harness(H, [(f"{H}.cover.1", "UNSATISFIABLE", "SOL-01 success path"),
                           (f"{H}.assertion.1", "SUCCESS", "assertion failed: ok")])
        self.assertEqual(parse_kani_output(out, "", 0)["vacuous"], [H])

    def test_all_assertions_unreachable_is_vacuous_without_cover(self):
        out = _harness(H, [(f"{H}.assertion.1", "UNREACHABLE", "assertion failed: x == 0"),
                           (f"{H}.assertion.2", "UNREACHABLE", "assertion failed: y == 0")])
        r = parse_kani_output(out, "", 0)
        self.assertFalse(r["success"])
        self.assertEqual(r["vacuous"], [H])

    def test_reachable_harness_passes(self):
        out = _harness(H, [(f"{H}.cover.1", "SATISFIED", "SOL-01 success path"),
                           (f"{H}.assertion.1", "SUCCESS", "assertion failed: ok"),
                           ("helper.assertion.1", "UNREACHABLE", "dead branch in a helper")])
        r = parse_kani_output(out, "", 0)
        self.assertTrue(r["success"])
        self.assertNotIn("vacuous", r)
        self.assertEqual(r["harnesses"][H], "SUCCESSFUL")

    def test_some_unreachable_assertions_are_not_vacuous(self):
        out = _harness(H, [(f"{H}.assertion.1", "SUCCESS", "assertion failed: ok"),
                           (f"{H}.assertion.2", "UNREACHABLE", "assertion failed: other branch")])
        self.assertNotIn("vacuous", parse_kani_output(out, "", 0))

    def test_vacuous_property_is_no_verdict_with_message(self):
        out = _harness(H, [(f"{H}.assertion.1", "UNREACHABLE", "assertion failed: x == 0")])
        r = parse_kani_output(out, "", 0)
        self.assertEqual(_kani_property_map(r)["SOL-01"]["status"], "UNKNOWN")
        messages = _kani_failure_messages(r, 0)
        self.assertTrue(any(m.startswith("VACUOUS SOL-01") for m in messages), messages)

    def test_prompt_asks_for_cover(self):
        from core.solana_agents import KaniHarnessWriter
        self.assertIn("kani::cover!", KaniHarnessWriter.SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()