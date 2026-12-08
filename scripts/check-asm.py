#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Salatiel Mangabeira Barbosa (SM Acoustics)
# SPDX-License-Identifier: MPL-2.0

"""SM-ENG-006 Multi-ISA Assembly & EFT Auditor (x86_64, aarch64, riscv, thumb).

Audits emitted `.s` assembly files and emits machine-readable JSON reports:
1. Soft-float & FPU symbol isolation (`--forbid-softfloat`) for FPU-less builds (q31/q15).
2. Hot-loop panic/bounds-check guard (`core::panicking`, `slice_index_fail`, etc.).
3. Real stack-frame measurement across riscv, thumb, aarch64, and x86_64 (`--max-stack`).
4. x86_64 SIMD hygiene: optional `vperm2f128` prohibition and hot-loop spill reporting.
5. Double64 EFT preservation (`--check-eft`): verifies LLVM did not collapse `(a + b) - a -> b`
   in `quick_two_sum` (>= 3 FP add/sub) or `two_sum` (>= 6 FP add/sub).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

SOFTFLOAT_RE = re.compile(
    r"(__aeabi_[fd][A-Za-z0-9_]*"
    r"|__(add|sub|mul|div|neg|pow)[sd]f[23]"
    r"|__(eq|ne|lt|le|gt|ge|unord|cmp)[sd]f2"
    r"|__float(un)?(si|di|ti)[sd]f"
    r"|__fix(uns)?[sd]f(si|di|ti)"
    r"|__extendsfdf2|__truncdfsf2"
    r"|fearless_simd|RtFft|TW_COS_Q|TW_W1|TW_R4|Double64|\bf32\b|\bf64\b)"
)

PANIC_EDGE_RE = re.compile(
    r"(core::panicking|panic_bounds_check|slice_index_fail"
    r"|slice_end_index_len_fail|slice_start_index_len_fail)"
)

DEFAULT_HOT_RE = re.compile(
    r"(stage_radix|stage_r[2345]|radix4_pass|bfp_stage|butterfly|untangle|tangle"
    r"|gauss_3mul|exec_bluestein|apply_window_|dot_product_)"
)

FUNC_LABEL_RE = re.compile(r"^\s*\.type\s+([A-Za-z0-9_$.@]+),\s*[%@]function")
LABEL_LINE_RE = re.compile(r"^([A-Za-z0-9_$.@]+):\s*$")
END_FUNC_RE = re.compile(r"^\s*\.size\s+")

RV_ADDI_SP_RE = re.compile(r"\baddi\s+sp,\s*sp,\s*-(\d+)")
THUMB_SUB_SP_RE = re.compile(r"\bsub(?:\.w)?\s+sp,\s*(?:sp,\s*)?#(\d+)")
THUMB_PUSH_RE = re.compile(r"\bpush(?:\.w)?\s+\{([^}]+)\}")
AARCH64_SUB_SP_RE = re.compile(r"\bsub\s+sp,\s*sp,\s*#(\d+)")
AARCH64_STP_PRE_RE = re.compile(r"\bstp\s+[^,]+,\s*[^,]+,\s*\[sp,\s*#-(\d+)\]!")
X86_SUB_RSP_RE = re.compile(r"\bsubq?\s+\$(\d+),\s*%rsp|\bsub\s+rsp,\s*(\d+)")
X86_PUSH_RE = re.compile(r"^\s*pushq?\s+")
X86_SPILL_RE = re.compile(r"(?:\(%rsp\)|\[rsp\b)")
FP_ADDSUB_RE = re.compile(r"\b(v?(?:add|sub)sd|f(?:add|sub)\s+d\d+|f(?:add|sub)\.d)\b")


def count_thumb_push_bytes(reg_list: str) -> int:
    total = 0
    for part in reg_list.split(","):
        tok = part.strip()
        if "-" in tok:
            lo, hi = tok.split("-", 1)
            m_lo, m_hi = re.search(r"(\d+)$", lo), re.search(r"(\d+)$", hi)
            if m_lo and m_hi:
                total += (int(m_hi.group(1)) - int(m_lo.group(1)) + 1) * 4
        elif tok:
            total += 4
    return total


def parse_functions(asm_text: str) -> list[tuple[str, list[str]]]:
    funcs: list[tuple[str, list[str]]] = []
    cur_name: str | None = None
    cur_lines: list[str] = []
    pending: str | None = None
    for line in asm_text.splitlines():
        m_type = FUNC_LABEL_RE.match(line)
        if m_type:
            pending = m_type.group(1)
            continue
        m_lbl = LABEL_LINE_RE.match(line)
        if m_lbl and pending is not None and m_lbl.group(1) == pending:
            if cur_name is not None:
                funcs.append((cur_name, cur_lines))
            cur_name, cur_lines, pending = m_lbl.group(1), [], None
            continue
        if END_FUNC_RE.match(line) and cur_name is not None:
            funcs.append((cur_name, cur_lines))
            cur_name, cur_lines = None, []
            continue
        if cur_name is not None:
            cur_lines.append(line)
    if cur_name is not None:
        funcs.append((cur_name, cur_lines))
    return funcs


def measure_stack_bytes(arch: str, lines: list[str]) -> int:
    total = 0
    if arch == "riscv":
        for line in lines:
            m = RV_ADDI_SP_RE.search(line)
            if m:
                total += int(m.group(1))
    elif arch == "thumb":
        for line in lines:
            m = THUMB_SUB_SP_RE.search(line)
            if m:
                total += int(m.group(1))
            mp = THUMB_PUSH_RE.search(line)
            if mp:
                total += count_thumb_push_bytes(mp.group(1))
    elif arch == "aarch64":
        for line in lines:
            m = AARCH64_SUB_SP_RE.search(line)
            if m:
                total += int(m.group(1))
            ms = AARCH64_STP_PRE_RE.search(line)
            if ms:
                total += int(ms.group(1))
    elif arch == "x86_64":
        for line in lines:
            m = X86_SUB_RSP_RE.search(line)
            if m:
                total += int(m.group(1) or m.group(2))
            if X86_PUSH_RE.match(line):
                total += 8
    return total


def audit_asm(
    asm_text: str,
    arch: str,
    forbid_softfloat: bool = False,
    max_stack: int | None = None,
    check_eft: bool = False,
    forbid_vperm2f128: bool = False,
    hot_regex: re.Pattern[str] = DEFAULT_HOT_RE,
) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    funcs = parse_functions(asm_text)

    if forbid_softfloat:
        hits = sorted(set(m.group(0) for m in SOFTFLOAT_RE.finditer(asm_text)))
        if hits:
            errors.append(f"soft-float/FPU symbols found in FPU-less build: {hits[:10]}")

    max_seen_stack = 0
    max_stack_fn = ""
    hot_audited = 0
    eft_checked: dict[str, int] = {}

    for name, lines in funcs:
        body = "\n".join(lines)
        stack = measure_stack_bytes(arch, lines)
        if stack > max_seen_stack:
            max_seen_stack, max_stack_fn = stack, name
        if max_stack is not None and stack > max_stack:
            errors.append(f"stack frame {stack}B > {max_stack}B in {name}")

        if hot_regex.search(name):
            hot_audited += 1
            if PANIC_EDGE_RE.search(body):
                errors.append(f"panic/bounds-check edge in hot kernel {name}")
            if arch == "x86_64":
                if forbid_vperm2f128 and "vperm2f128" in body:
                    errors.append(f"forbidden vperm2f128 in hot kernel {name}")
                spills = sum(1 for ln in lines if X86_SPILL_RE.search(ln))
                if spills > 0:
                    warnings.append(f"x86_64 stack refs ({spills}) in {name}")

        if check_eft:
            if "quick_two_sum" in name:
                cnt = sum(1 for ln in lines if FP_ADDSUB_RE.search(ln))
                eft_checked[name] = cnt
                if cnt < 3:
                    errors.append(f"EFT collapse suspected in {name}: only {cnt} FP add/sub ops (expected >= 3)")
            elif "two_sum" in name and "quick_two_sum" not in name:
                cnt = sum(1 for ln in lines if FP_ADDSUB_RE.search(ln))
                eft_checked[name] = cnt
                if cnt < 6:
                    errors.append(f"EFT collapse suspected in {name}: only {cnt} FP add/sub ops (expected >= 6)")

    if check_eft and not eft_checked:
        warnings.append("--check-eft found no quick_two_sum/two_sum symbol (inlined): EFT not verified")

    return {
        "arch": arch,
        "functions_scanned": len(funcs),
        "hot_kernels_audited": hot_audited,
        "max_stack_bytes": max_seen_stack,
        "max_stack_function": max_stack_fn,
        "eft_fp_addsub_counts": eft_checked,
        "warnings": warnings,
        "errors": errors,
        "status": "PASS" if not errors else "FAIL",
    }


def self_test() -> int:
    # 1. Clean RISC-V FPU-less
    rv_ok = ".type stage_r4,@function\nstage_r4:\n  addi sp, sp, -64\n  mul a0, a1, a2\n.size stage_r4, .-stage_r4\n"
    r1 = audit_asm(rv_ok, "riscv", forbid_softfloat=True, max_stack=512)
    assert r1["status"] == "PASS" and r1["max_stack_bytes"] == 64, r1

    # 2. Soft-float leak caught
    rv_bad = ".type foo,@function\nfoo:\n  call __mulsf3\n.size foo, .-foo\n"
    r2 = audit_asm(rv_bad, "riscv", forbid_softfloat=True)
    assert r2["status"] == "FAIL", r2

    # 3. Panic edge in x86_64 hot loop caught
    x86_panic = ".type butterfly_avx2,@function\nbutterfly_avx2:\n  subq $32, %rsp\n  call core::panicking::panic_bounds_check\n.size butterfly_avx2, .-butterfly_avx2\n"
    r3 = audit_asm(x86_panic, "x86_64", max_stack=512)
    assert r3["status"] == "FAIL", r3

    # 4. Double64 EFT preservation check (pass vs collapsed fail)
    eft_ok = ".type quick_two_sum,@function\nquick_two_sum:\n  vaddsd %xmm1, %xmm0, %xmm2\n  vsubsd %xmm0, %xmm2, %xmm0\n  vsubsd %xmm0, %xmm1, %xmm1\n.size quick_two_sum, .-quick_two_sum\n"
    r4 = audit_asm(eft_ok, "x86_64", check_eft=True)
    assert r4["status"] == "PASS" and r4["eft_fp_addsub_counts"]["quick_two_sum"] == 3, r4

    eft_collapsed = ".type quick_two_sum,@function\nquick_two_sum:\n  vaddsd %xmm1, %xmm0, %xmm2\n.size quick_two_sum, .-quick_two_sum\n"
    r5 = audit_asm(eft_collapsed, "x86_64", check_eft=True)
    assert r5["status"] == "FAIL", r5

    # 6. Several codegen-unit files audited as one unit keep every function
    r6 = audit_asm("\n".join([rv_ok, rv_bad]), "riscv", forbid_softfloat=True)
    assert r6["status"] == "FAIL" and r6["functions_scanned"] == 2, r6

    print("check-asm.py --self-test: OK (6/6 multi-ISA & EFT cases passed)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="SM-ENG-006 Multi-ISA Assembly & EFT Auditor")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument(
        "--asm",
        type=Path,
        nargs="+",
        help="Emitted .s file(s); several files (codegen-units > 1) are audited as one unit",
    )
    ap.add_argument("--arch", choices=["x86_64", "aarch64", "riscv", "thumb"], default="x86_64")
    ap.add_argument("--forbid-softfloat", action="store_true")
    ap.add_argument("--max-stack", type=int, default=None)
    ap.add_argument("--check-eft", action="store_true")
    ap.add_argument("--forbid-vperm2f128", action="store_true")
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args()

    if args.self_test:
        return self_test()
    if not args.asm:
        ap.error("--asm is required unless --self-test is given")
    # Path("") becomes "." and is truthy, so an empty shell glob must be rejected explicitly.
    bad = [str(p) for p in args.asm if not str(p).strip() or not p.is_file()]
    if bad:
        ap.error(f"--asm must name existing .s files, got: {bad}")

    report = audit_asm(
        "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in args.asm),
        arch=args.arch,
        forbid_softfloat=args.forbid_softfloat,
        max_stack=args.max_stack,
        check_eft=args.check_eft,
        forbid_vperm2f128=args.forbid_vperm2f128,
    )
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
