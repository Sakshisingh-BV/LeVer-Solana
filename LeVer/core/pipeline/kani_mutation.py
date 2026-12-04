"""Automated mutation testing for a saved Kani run (no LLM, no network).

Takes a run's ``kani_workspace/src/lib.rs``, makes one small bug at a time in the
*model* code (never in the harnesses), reruns Kani on each, and reports whether the
harnesses catch it:

  - remove a check:        ``if cond { return Err(..); }``  or  ``return Err(..);``  -> commented out
  - remove overflow guard: ``.checked_add(x).ok_or(..)?``  ->  ``.wrapping_add(x)``  (also sub, mul)

Outcomes: KILLED (a property failed: caught), SURVIVED (all passed: not caught),
INVALID (the mutant does not compile), NO VERDICT (timeout, loop bound, vacuous).
A SURVIVED mutant is either a weak harness or dead code: check it by hand.

Usage, from LeVer/:
    python3 -m core.pipeline.kani_mutation experiments/repeat4/run_1 [--max 30]
Writes <run>/mutation_report.json.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import List, Optional, Set, Tuple

from core.pipeline.kani_utils import _mask_rust, _matching_brace, kani_compile_error

_CFG_KANI_RE = re.compile(r"#\s*\[\s*cfg\s*\(\s*kani\s*\)\s*\]")
_RETURN_LINE_RE = re.compile(r"^\s*return\s+Err\s*\(.*\)\s*;?\s*$")
_IF_RETURN_LINE_RE = re.compile(r"^\s*if\b.*\{\s*return\s+Err\s*\(.*\)\s*;?\s*\}\s*$")
_CHECKED_RE = re.compile(r"\.checked_(add|sub|mul)\(([^()]*)\)\.ok_or\(([^()]*)\)\?")


@dataclass
class Mutant:
    line: int          # 1-based line number in lib.rs
    kind: str          # "remove check" | "remove overflow guard"
    before: str
    after: str
    source: str = ""   # the whole mutated lib.rs (not saved in the report)


def _kani_only_lines(masked: str) -> Set[int]:
    """0-based line numbers inside #[cfg(kani)] items (the harnesses and their helpers)."""
    excluded: Set[int] = set()
    for m in _CFG_KANI_RE.finditer(masked):
        brace = masked.find("{", m.end())
        semi = masked.find(";", m.end())
        if brace == -1 or (semi != -1 and semi < brace):
            continue  # e.g. #[cfg(kani)] use ...;
        close = _matching_brace(masked, brace)
        if close is None:
            continue
        first = masked.count("\n", 0, m.start())
        last = masked.count("\n", 0, close)
        excluded.update(range(first, last + 1))
    return excluded


def generate_mutants(source: str) -> List[Mutant]:
    """All single-change mutants of the model code in *source*, in line order."""
    masked = _mask_rust(source)
    lines = source.split("\n")
    mlines = masked.split("\n")
    skip = _kani_only_lines(masked)
    mutants: List[Mutant] = []
    for i, (line, mline) in enumerate(zip(lines, mlines)):
        if i in skip:
            continue
        if _RETURN_LINE_RE.match(mline) or _IF_RETURN_LINE_RE.match(mline):
            new = line[: len(line) - len(line.lstrip())] + "// LEVER-MUTANT " + line.lstrip()
            mutants.append(Mutant(i + 1, "remove check", line.strip(), "(removed)",
                                  "\n".join(lines[:i] + [new] + lines[i + 1:])))
        for m in _CHECKED_RE.finditer(mline):
            new = line[: m.start()] + f".wrapping_{m.group(1)}({line[m.start(2):m.end(2)]})" + line[m.end():]
            mutants.append(Mutant(i + 1, "remove overflow guard", line.strip(), new.strip(),
                                  "\n".join(lines[:i] + [new] + lines[i + 1:])))
    return mutants


def _outcome(ok: bool, result: dict) -> Tuple[str, List[str]]:
    props = {pid: e.get("status") for pid, e in (result.get("properties") or {}).items()}
    failed = sorted(p for p, s in props.items() if s == "FAILED")
    if ok:
        return "SURVIVED", []
    if failed:
        return "KILLED", failed
    if kani_compile_error(result):
        return "INVALID", []
    return "NO VERDICT", []


def run_mutation_test(run_dir: str, max_mutants: int = 30, adapter=None, out=sys.stdout) -> dict:
    """Mutation-test one saved run; returns the report and writes mutation_report.json."""
    if adapter is None:
        from core.adapters.solana_adapter import SolanaAdapter
        adapter = SolanaAdapter()
    adapter.last_fidelity = "model"
    run = Path(run_dir)
    source = (run / "kani_workspace" / "src" / "lib.rs").read_text(encoding="utf-8")
    work = tempfile.mkdtemp(prefix="lever_mutation_")

    print(f"Baseline: verifying the unchanged harness file of {run} ...", file=out, flush=True)
    ok, _ = adapter.verify_spec(source, work)
    if not ok:
        print("Baseline does not pass, so mutants cannot be judged. Stopping.", file=out)
        return {"run": str(run), "baseline_passed": False, "mutants": []}

    mutants = generate_mutants(source)
    if len(mutants) > max_mutants:
        print(f"{len(mutants)} mutants found; testing the first {max_mutants} (--max).", file=out)
    mutants = mutants[:max_mutants]
    rows = []
    for n, mut in enumerate(mutants, 1):
        start = time.time()
        ok, _ = adapter.verify_spec(mut.source, work)
        outcome, caught_by = _outcome(ok, getattr(adapter, "last_kani_result", None) or {})
        row = {k: v for k, v in asdict(mut).items() if k != "source"}
        row.update(outcome=outcome, caught_by=caught_by, seconds=round(time.time() - start, 1))
        rows.append(row)
        print(f"[{n}/{len(mutants)}] line {mut.line:>4} {mut.kind:<22} {outcome:<10} "
              f"{','.join(caught_by):<16} {mut.before[:60]}", file=out, flush=True)

    killed = sum(r["outcome"] == "KILLED" for r in rows)
    survived = sum(r["outcome"] == "SURVIVED" for r in rows)
    judged = killed + survived
    report = {
        "run": str(run), "baseline_passed": True, "mutants": rows,
        "killed": killed, "survived": survived,
        "invalid": sum(r["outcome"] == "INVALID" for r in rows),
        "no_verdict": sum(r["outcome"] == "NO VERDICT" for r in rows),
        "mutation_score": round(killed / judged, 3) if judged else None,
    }
    (run / "mutation_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nKilled {killed}, survived {survived}, invalid {report['invalid']}, "
          f"no verdict {report['no_verdict']}. Score: {report['mutation_score']}", file=out)
    if survived:
        print("Check each SURVIVED mutant by hand: a weak harness, or dead code (cannot be caught).", file=out)
    print(f"Report: {run / 'mutation_report.json'}", file=out)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Mutation-test a saved Kani run (no LLM calls).")
    parser.add_argument("run_dir", help="run folder containing kani_workspace/src/lib.rs")
    parser.add_argument("--max", type=int, default=30, help="most mutants to test (default 30)")
    args = parser.parse_args(argv)
    report = run_mutation_test(args.run_dir, args.max)
    return 0 if report.get("baseline_passed") else 1


if __name__ == "__main__":
    sys.exit(main())