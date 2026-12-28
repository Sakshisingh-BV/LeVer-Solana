"""Static fidelity check of a saved Kani run (no LLM, no Kani, no network).

Kani does not check the Anchor program itself: it checks the plain-Rust *model*
that the LLM writes in ``kani_workspace/src/lib.rs``. A "passed" therefore only
means something if the model really contains the program's checks. This tool
compares the two files and lists what the model seems to be missing:

  1. instructions of the program that have no function in the model;
  2. model instructions that no harness ever calls;
  3. checks of the program that leave no trace in the model's version of that
     instruction: Signer accounts, has_one, seeds/bump, owner and discriminator
     of Account<T>, init, close, realloc, constraint = ..., require!(...) and
     checked arithmetic.

It reads the code with regular expressions, so it is a heuristic: a finding is a
*possible* gap to look at, never a verdict. It does not change any Kani result.

Usage, from LeVer/:
    python3 -m core.pipeline.kani_fidelity experiments/confirm_crowdfund
Writes <run>/fidelity_report.json.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from core.pipeline.kani_utils import _mask_rust, _matching_brace

_CFG_KANI_RE = re.compile(r"#\s*\[\s*cfg\s*\(\s*kani\s*\)\s*\]")
_PROGRAM_MOD_RE = re.compile(r"#\s*\[\s*program\s*\]\s*pub\s+mod\s+\w+\s*\{")
_INSTR_RE = re.compile(
    r"pub\s+fn\s+(\w+)\s*(?:<[^>]*>)?\s*\(\s*\w+\s*:\s*Context\s*<\s*(?:'\w+\s*,\s*)*(\w+)\s*(?:<[^>]*>)?\s*>")
_ACCOUNTS_RE = re.compile(r"#\s*\[\s*derive\s*\(\s*Accounts\s*\)\s*\]")
_STRUCT_RE = re.compile(r"pub\s+struct\s+(\w+)\s*(?:<[^>]*>)?\s*\{")
_FN_RE = re.compile(r"\bfn\s+(\w+)\s*(?:<[^>]*>)?\s*\(")
_CALL_RE = re.compile(r"\b([a-z_]\w*)\s*\(")
_CHECKED_RE = re.compile(r"\.checked_(add|sub|mul|div|pow)\s*\(")
_REQUIRE_RE = re.compile(r"\brequire(?:_keys)?(?:_eq|_neq|_gt|_gte)?\s*!\s*\(")
_IDENT_RE = re.compile(r"[A-Za-z_]\w*")
_E_VARIANT_RE = re.compile(r"\bE\s*::\s*(\w+)|\bErr\s*\(\s*(?:\w+\s*::\s*)?(\w+)")

# Words that say nothing about *which* check it is.
_NOISE = {
    "ctx", "accounts", "key", "as_ref", "len", "unwrap", "some", "none", "self", "crate",
    "id", "to_account_info", "pubkey", "default", "true", "false", "is_empty", "iter",
    "get", "clock", "unix_timestamp", "ok", "err", "info", "to_le_bytes", "map_err",
    "error", "as", "u8", "u16", "u32", "u64", "u128", "i64", "usize", "program_id",
}
_GENERIC_FIELDS = {"owner", "key", "signer", "is_signer", "bump"}
_VAGUE_PARTS = {"address", "key", "id", "info", "account"}
_WEAK_VARIANTS = {"insufficient", "owner", "seeds", "signer", "duplicate", "overflow", "underflow", "unauthorized"}


@dataclass
class Check:
    kind: str            # signer | has_one | seeds | owner | init | close | realloc | constraint | require | checked_math
    detail: str          # what the program says, e.g. "has_one = creator"
    found: bool = False
    evidence: str = ""   # how the model shows it, or why it looks missing


@dataclass
class Instruction:
    name: str
    in_model: bool
    called_by_harness: bool = False
    checks: List[Check] = field(default_factory=list)


# ----------------------------------------------------------------- helpers

def _block(masked: str, open_idx: int) -> Tuple[int, int]:
    close = _matching_brace(masked, open_idx)
    return (open_idx, close if close is not None else len(masked) - 1)


def _paren_args(masked: str, src: str, open_idx: int) -> Tuple[str, int]:
    """Text between the '(' at open_idx and its match (from src), and the index after it."""
    depth = 0
    for i in range(open_idx, len(masked)):
        if masked[i] == "(":
            depth += 1
        elif masked[i] == ")":
            depth -= 1
            if depth == 0:
                return src[open_idx + 1:i], i + 1
    return src[open_idx + 1:], len(src)


def _split_top(text: str, sep: str = ",") -> List[str]:
    parts, depth, cur = [], 0, []
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur).strip())
    return parts


def _idents(expr: str) -> List[str]:
    seen: List[str] = []
    for w in _IDENT_RE.findall(expr):
        if w.lower() in _NOISE or w.isdigit() or w in seen:
            continue
        seen.append(w)
    return seen


def _camel_words(name: str) -> List[str]:
    return [w.lower() for w in re.findall(r"[A-Z][a-z0-9]*|[a-z0-9]+", name)]


def _functions(src: str, masked: str, skip: Set[int]) -> Dict[str, str]:
    """name -> body text of every fn whose start is not inside a skipped span."""
    out: Dict[str, str] = {}
    for m in _FN_RE.finditer(masked):
        if m.start() in skip:
            continue
        brace = masked.find("{", m.end())
        semi = masked.find(";", m.end())
        if brace == -1 or (semi != -1 and semi < brace):
            continue
        a, b = _block(masked, brace)
        out.setdefault(m.group(1), src[m.start():b + 1])
    return out


def _kani_spans(masked: str) -> Set[int]:
    """Character offsets inside #[cfg(kani)] items."""
    spans: Set[int] = set()
    for m in _CFG_KANI_RE.finditer(masked):
        brace = masked.find("{", m.end())
        semi = masked.find(";", m.end())
        if brace == -1 or (semi != -1 and semi < brace):
            continue
        a, b = _block(masked, brace)
        spans.update(range(m.start(), b + 1))
    return spans


def _with_helpers(name: str, fns: Dict[str, str], depth: int = 3) -> str:
    """Body of *name* plus the bodies of helper functions it calls (transitively)."""
    seen, todo, parts = {name}, [name], []
    for _ in range(depth + 1):
        nxt = []
        for f in todo:
            body = fns.get(f, "")
            parts.append(body)
            for c in _CALL_RE.findall(_mask_rust(body)):
                if c in fns and c not in seen:
                    seen.add(c)
                    nxt.append(c)
        todo = nxt
    return "\n".join(parts)


# ----------------------------------------------------------- the program

def _accounts_structs(src: str, masked: str) -> Dict[str, List[Tuple[str, str, str]]]:
    """Accounts struct name -> [(field, type, account-attribute text)]."""
    out: Dict[str, List[Tuple[str, str, str]]] = {}
    for m in _ACCOUNTS_RE.finditer(masked):
        sm = _STRUCT_RE.search(masked, m.end())
        if not sm:
            continue
        a, b = _block(masked, sm.end() - 1)
        body_m, body = masked[a + 1:b], src[a + 1:b]
        fields: List[Tuple[str, str, str]] = []
        i, attrs = 0, []
        while i < len(body_m):
            at = re.compile(r"#\s*\[\s*account\s*\(").match(body_m, i) if body_m[i] == "#" else None
            if at:
                text, i = _paren_args(body_m, body, at.end() - 1)
                attrs.append(text)
                continue
            fm = re.compile(r"pub\s+(\w+)\s*:\s*").match(body_m, i)
            if fm:
                depth, j = 0, fm.end()
                while j < len(body_m) and not (body_m[j] == "," and depth == 0):
                    depth += body_m[j] in "<(["
                    depth -= body_m[j] in ">)]"
                    j += 1
                fields.append((fm.group(1), " ".join(body[fm.end():j].split()), " ".join(" ".join(attrs).split())))
                attrs, i = [], j + 1
                continue
            i += 1
        out[sm.group(1)] = fields
    return out


def _program_checks(ctx_struct: str, body: str, structs: Dict[str, List[Tuple[str, str, str]]]) -> List[Check]:
    checks: List[Check] = []
    for fname, ftype, attr in structs.get(ctx_struct, []):
        if ftype.startswith("Signer"):
            checks.append(Check("signer", f"{fname} must sign"))
        items = _split_top(attr)
        keys = {it.split("=")[0].strip().split("::")[0] for it in items}
        is_init = "init" in keys or "init_if_needed" in keys
        if re.match(r"(Box\s*<\s*)?Account\s*<", ftype) and not is_init:
            checks.append(Check("owner", f"{fname}: owner and discriminator of {ftype}"))
        for it in items:
            k = it.split("=")[0].strip()
            v = it.split("=", 1)[1].strip() if "=" in it else ""
            if k == "has_one":
                checks.append(Check("has_one", f"{fname}: has_one = {v.split('@')[0].strip()}"))
            elif k == "seeds":
                checks.append(Check("seeds", f"{fname}: seeds and bump"))
            elif k in ("init", "init_if_needed"):
                checks.append(Check("init", f"{fname}: {k} (must be a new account)"))
            elif k == "close":
                checks.append(Check("close", f"{fname}: close = {v}"))
            elif k == "realloc":
                checks.append(Check("realloc", f"{fname}: realloc = {v}"))
            elif k == "constraint":
                checks.append(Check("constraint", f"{fname}: constraint = {' '.join(v.split())}"))
    masked = _mask_rust(body)
    for m in _REQUIRE_RE.finditer(masked):
        args, _ = _paren_args(masked, body, m.end() - 1)
        checks.append(Check("require", " ".join(f"{m.group(0).rstrip('(').strip()}({args})".split())))
    for op, recv in _checked_ops(masked):
        checks.append(Check("checked_math", f"{recv}.checked_{op}(..)"))
    return checks


_OP_RE = re.compile(r"([\w.()]+?)\s*\.checked_(add|sub|mul|div|pow)\s*\(")


def _checked_ops(masked: str) -> List[Tuple[str, str]]:
    """[(op, receiver)] e.g. ('add', 'raised') for `campaign.raised.checked_add(x)`."""
    out = []
    for m in _OP_RE.finditer(masked):
        recv = re.sub(r"\(\)", "", m.group(1)).split(".")[-1] or "value"
        out.append((m.group(2), recv))
    return out


def _match_checked_ops(checks: List[Check], model_masked: str) -> None:
    """Pair each checked operation of the program with one of the model.

    First by operation and the name it works on (`raised` + add), then by
    operation alone (a local variable may be named differently). A program
    operation left without a partner is a possible gap."""
    wanted = [c for c in checks if c.kind == "checked_math"]
    if not wanted:
        return
    model_ops = _checked_ops(model_masked)
    free = list(range(len(model_ops)))
    pending = []
    for c in wanted:
        recv, op = c.detail.split(".checked_")[0], c.detail.split(".checked_")[1][:3]
        hit = next((i for i in free if model_ops[i] == (op, recv)), None)
        if hit is None:
            pending.append((c, op, recv))
            continue
        free.remove(hit)
        c.found, c.evidence = True, f"{recv}.checked_{op} in the model"
    for c, op, recv in pending:
        hit = next((i for i in free if model_ops[i][0] == op), None)
        if hit is None:
            c.found, c.evidence = False, f"no checked_{op} left in the model for {recv}"
        else:
            free.remove(hit)
            c.found, c.evidence = True, f"{model_ops[hit][1]}.checked_{op} in the model"


# -------------------------------------------------------------- matching

def _find(check: Check, text: str, masked: str) -> Tuple[bool, str]:
    low = masked.lower()
    k = check.kind
    if k == "signer":
        m = re.search(r"!\s*[\w.]*\.\s*(?:is_)?signer\b", masked)
        return (bool(m), m.group(0) if m else "no signer test in the model")
    if k == "has_one":
        target = check.detail.split("has_one =")[1].strip()
        t = re.escape(target)
        rx = rf"[\w.]*\.{t}\s*(?:!=|==)\s*([*&]?[\w.]+)|([*&]?[\w.]+)\s*(?:!=|==)\s*[\w.]*\.{t}\b"
        for m in re.finditer(rx, masked):
            other = (m.group(1) or m.group(2) or "").lstrip("*&")
            if not re.fullmatch(r"[A-Z0-9_]+", other):   # skip `owner != PROGRAM_ID`: that is the account owner
                return True, m.group(0)
        return False, f"stored '{target}' is never compared with an account key"
    if k == "seeds":
        m = re.search(r"[^\n]*(?:!=|==)[^\n]*\w*pda\w*\s*\(|\w*pda\w*\s*\([^\n]*(?:!=|==)", masked, re.I)
        return (bool(m), m.group(0) if m else "no PDA derivation in the model")
    if k == "owner":
        m = re.search(r"owner\s*!=\s*(?!SYSTEM)[A-Z_][A-Z0-9_]*", masked)
        return (bool(m), m.group(0) if m else "no owner or discriminator test")
    if k == "init":
        m = re.search(r"data_len\s*!=\s*0|AlreadyInUse|AlreadyInit\w*|[!|&(]\s*\w+\.disc\b|\|\|\s*\w+\.disc\b", masked)
        return (bool(m), m.group(0) if m else "no 'account already in use' test")
    if k == "close":
        m = re.search(r"lamports\s*=\s*0\s*;", masked)
        return (bool(m), m.group(0) if m else "closed account's lamports are never set to 0")
    if k == "realloc":
        m = re.search(r"if[^\n]*(?:>|<)[^\n]*(?:MAX_PERMITTED_DATA_INCREASE|limit|data_len)|MAX_PERMITTED_DATA_INCREASE[^\n]*ok_or", masked)
        return (bool(m), m.group(0).strip() if m else "no account resize in the model")
    if k == "checked_math":
        return True, ""   # decided per operation in _match_checked_ops
    # require / constraint: condition words, or the error it raises
    expr = check.detail.split("=", 1)[1] if k == "constraint" else check.detail[check.detail.find("(") + 1:-1]
    cond, err = (expr.split("@")[0], expr.split("@")[1] if "@" in expr else "")
    if k == "require":
        parts = _split_top(expr)
        cond, err = (", ".join(parts[:-1]), parts[-1]) if len(parts) > 1 else (expr, "")
    words = _idents(cond)
    # Only lines that test something count: a name used elsewhere (a parameter, a
    # sum) is no evidence that the model checks it.
    # The words must meet on ONE test line, so scattered mentions do not add up.
    def _in(w, line):
        if w.lower() in line:
            return True
        if re.fullmatch(r"[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+", w):      # CampaignState -> state
            return _camel_words(w)[-1] in line
        parts = [x for x in w.lower().split("_") if len(x) >= 3 and x not in _VAGUE_PARTS]
        return "_" in w and bool(parts) and all(x in line for x in parts)
    # Field names, constants and enum variants say *what* is tested; object names
    # like `campaign` appear everywhere, so at least one specific word must match.
    key = [w for w in words if re.search(rf"(?:\.|::)\s*{re.escape(w)}\b", cond) or re.fullmatch(r"[A-Z][A-Z0-9_]+", w)] or words
    if all(w.lower() in _GENERIC_FIELDS for w in key):
        words = []          # `x.owner == ID` matches any owner test: decide by the error instead
    for line in masked.split("\n") if words else []:
        if not re.search(r"\bif\b|\bmatch\b|assert", line) or re.search(r"=\s*if\b", line):
            continue
        l = line.lower()
        hits = [w for w in words if _in(w, l)]
        if words and hits and len(hits) * 2 >= len(words) and any(_in(w, l) for w in key):
            return True, " ".join(line.split())[:80]
    err_name = err.strip().split("::")[-1].strip(" )")
    err_words = set(_camel_words(err_name))
    variants = [a or b for a, b in _E_VARIANT_RE.findall(masked)]
    for v in variants:
        vw = set(_camel_words(v))
        # NotOpen ~ CampaignNotOpen, InvalidProgramData ~ InvalidProgramData;
        # but a bare `Owner` or `Overflow` says too little to count.
        if v == err_name or (vw and vw <= err_words and (len(vw) >= 2 or not (vw & _WEAK_VARIANTS))):
            return True, f"raises {v} (like {err_name})"
    return False, f"none of [{', '.join(words)}] found" + (f", no error like {err_name}" if err_name else "")


_COUNT_RE = {
    "signer": re.compile(r"!\s*[\w.]*\.\s*(?:is_)?signer\b"),
    "owner": re.compile(r"owner\s*!=\s*(?!SYSTEM)[A-Z_][A-Z0-9_]*"),
    "seeds": re.compile(r"(?:!=|==)[^\n]*\w*pda\w*\s*\(|\w*pda\w*\s*\([^\n]*(?:!=|==)", re.I),
}


def _count_per_account(checks: List[Check], masked: str) -> None:
    """Two Signer accounts need two signer tests: one test cannot cover both."""
    for kind, rx in _COUNT_RE.items():
        same = [c for c in checks if c.kind == kind and c.found]
        have = sum(1 for line in masked.split("\n") if rx.search(line))   # one test line = one check
        for c in same[have:]:
            c.found = False
            c.evidence = f"program has {len(same)} such checks, the model shows only {have}"


# ------------------------------------------------------------------ main

def check_fidelity(program_src: str, model_src: str) -> dict:
    p_mask = _mask_rust(program_src)
    pm = _PROGRAM_MOD_RE.search(p_mask)
    if not pm:
        return {"status": "unparsed", "reason": "no #[program] module found in the program",
                "instructions": [], "summary": {}}
    a, b = _block(p_mask, pm.end() - 1)
    structs = _accounts_structs(program_src, p_mask)
    p_fns = _functions(program_src, p_mask, set(range(a, b + 1)))   # helpers outside the module
    instrs: List[Tuple[str, str, str]] = []
    for m in _INSTR_RE.finditer(p_mask, a, b):
        brace = p_mask.find("{", m.end())
        x, y = _block(p_mask, brace)
        body = program_src[m.start():y + 1]
        helpers = {k: v for k, v in p_fns.items()}
        helpers[m.group(1)] = body
        instrs.append((m.group(1), m.group(2), _with_helpers(m.group(1), helpers)))

    m_mask = _mask_rust(model_src)
    kani = _kani_spans(m_mask)
    m_fns = _functions(model_src, m_mask, kani)
    harness_text = "".join(model_src[i] for i in sorted(kani))
    harness_calls = set(_CALL_RE.findall(_mask_rust(harness_text)))

    result: List[Instruction] = []
    for name, ctx_struct, body in instrs:
        ins = Instruction(name, in_model=name in m_fns, called_by_harness=name in harness_calls)
        ins.checks = _program_checks(ctx_struct, body, structs)
        if ins.in_model:
            text = _with_helpers(name, m_fns)
            tmask = _mask_rust(text)
            for c in ins.checks:
                c.found, c.evidence = _find(c, text, tmask)
            _count_per_account(ins.checks, tmask)
            _match_checked_ops(ins.checks, tmask)
        else:
            for c in ins.checks:
                c.evidence = "instruction missing from the model"
        result.append(ins)

    missing_instr = [i.name for i in result if not i.in_model]
    not_called = [i.name for i in result if i.in_model and not i.called_by_harness]
    missing_checks = [f"{i.name}: {c.detail}" for i in result if i.in_model for c in i.checks if not c.found]
    total = sum(len(i.checks) for i in result if i.in_model)
    found = sum(c.found for i in result if i.in_model for c in i.checks)
    status = "consistent" if not (missing_instr or not_called or missing_checks) else "gaps"
    return {
        "status": status,
        "summary": {
            "instructions": len(result),
            "missing_instructions": missing_instr,
            "not_called_by_harness": not_called,
            "missing_checks": missing_checks,
            "checks_found": found,
            "checks_total": total,
        },
        "instructions": [asdict(i) for i in result],
    }


def run_fidelity_check(run_dir: str, out=sys.stdout) -> dict:
    run = Path(run_dir)
    program = run / "Target.rs"
    model = run / "kani_workspace" / "src" / "lib.rs"
    for f in (program, model):
        if not f.exists():
            raise FileNotFoundError(f"{f} not found")
    report = check_fidelity(program.read_text(encoding="utf-8"), model.read_text(encoding="utf-8"))
    report["run"] = str(run)
    (run / "fidelity_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    s = report["summary"]
    print(f"Fidelity check: {run}", file=out)
    if report["status"] == "unparsed":
        print(f"  could not read the program: {report['reason']}", file=out)
        return report
    modelled = s["instructions"] - len(s["missing_instructions"])
    print(f"  instructions in the model: {modelled}/{s['instructions']}", file=out)
    print(f"  program checks found in those instructions: {s['checks_found']}/{s['checks_total']}", file=out)
    by_name = {i["name"]: i for i in report["instructions"]}
    for name in s["missing_instructions"]:
        n = len(by_name[name]["checks"])
        print(f"  MISSING INSTRUCTION  {name}: not in the model, so Kani never checked it ({n} checks)", file=out)
    for name in s["not_called_by_harness"]:
        print(f"  NOT CALLED           {name}: in the model, but no harness calls it", file=out)
    for item in s["missing_checks"]:
        print(f"  POSSIBLE GAP         {item}", file=out)
    print(f"  status: {report['status']}  (report: {run / 'fidelity_report.json'})", file=out)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Compare a saved run's Anchor program with its Kani model (no LLM, no Kani).")
    parser.add_argument("run_dir", help="run folder containing Target.rs and kani_workspace/src/lib.rs")
    args = parser.parse_args(argv)
    report = run_fidelity_check(args.run_dir)
    return 0 if report["status"] == "consistent" else 1


if __name__ == "__main__":
    sys.exit(main())