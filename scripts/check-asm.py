#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Salatiel Mangabeira Barbosa (SM Acoustics)
# SPDX-License-Identifier: MPL-2.0

"""SM-ENG-006 Multi-ISA Assembly & EFT Auditor (x86_64, aarch64, riscv, thumb).

Audits emitted `.s` assembly files and emits machine-readable JSON reports:
1. Soft-float & FPU symbol isolation (`--forbid-softfloat`) for FPU-less builds (q31/q15).
2. Hot-loop panic/bounds-check guard (`core::panicking`, `slice_index_fail`, etc.).
3. Real stack-frame measurement across riscv, thumb, aarch64, and x86_64 (`--max-stack`).
4. Hot-kernel SIMD hygiene: spills (`--forbid-spills`), x86_64 `vperm2f128` (`--forbid-vperm2f128`)
   and FMA presence (`--require-fma`), aarch64 `fmla`/`fmls` counts and vector `fneg`
   (`--forbid-vec-fneg`). Hot kernels are the functions whose symbol matches `--hot-regex`.
5. Double64 EFT preservation (`--check-eft`): verifies LLVM did not collapse `(a + b) - a -> b`
   in `quick_two_sum` (>= 3 FP add/sub) or `two_sum` (>= 6 FP add/sub). Finding neither symbol
   is an error: build with `--cfg sm_asm_audit` so the crate keeps them out of line.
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

# Symbols are mangled in .s files (`_RNvNtCs.._4core9panicking18panic_bounds_check`), so
# `core::panicking` is matched in both its demangled and its length-prefixed form.
PANIC_EDGE_RE = re.compile(
    r"(core(?:::|\d+)panicking|panic_bounds_check|slice_index_fail"
    r"|slice_end_index_len_fail|slice_start_index_len_fail|unwrap_failed|expect_failed)"
)

# fearless_simd's `dispatch!` keeps `unreachable!("this SIMD level was pruned from dispatch")` arms
# for levels below the target baseline; `Level::__dispatch_target` never yields them (fearless_simd
# 1.3.0 macros.rs/lib.rs), so a `panic_fmt` call fed that message is dead by construction.
PRUNED_DISPATCH_RE = re.compile(
    r'^([.\w$]+):[ \t]*\n[ \t]*\.asci[iz][ \t]+"[^"\n]*this SIMD level was pruned from dispatch', re.M
)
PANIC_FMT_RE = re.compile(r"panicking\d*panic_fmt|panicking::panic_fmt")

DEFAULT_HOT_RE = re.compile(
    r"(stage_radix|stage_r[2345]|radix4_pass|bfp_stage|butterfly|untangle|tangle"
    r"|gauss_3mul|exec_bluestein|apply_window_|dot_product_"
    r"|aosoa|pass0|soa_wide|four_step|cfft_direct_f64)"
)

# Length-prefixed path segments match both legacy (`3eft7two_sum17h..E`) and v0 (`3eft7two_sum`)
# mangling, and never `two_sum_f64`/`two_sum_f32` (other algorithms, other precisions).
EFT_QUICK_RE = re.compile(r"(?<![0-9])13quick_two_sum(?![A-Za-z_])")
EFT_TWO_RE = re.compile(r"(?<![0-9])7two_sum(?![A-Za-z_])")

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
X86_PACKED_FP_RE = re.compile(r"\bv(?:add|sub|mul|div|fn?m(?:add|sub)\d{3})p[sd]\b")
# LLVM picks the 132/213/231 form by register allocation, and `mul_sub` lowers to `vfmsub`.
X86_FMA_RE = re.compile(r"\bvfn?m(?:add|sub)(?:132|213|231)[ps][sd]\b")
AARCH64_SP_REF_RE = re.compile(r"\[sp\b")
# Prologue/epilogue saves of callee-saved registers are frame setup, not spills.
AARCH64_CALLEE_SAVE_RE = re.compile(r"\b(?:stp|ldp|str|ldr)\s+(?:x(?:19|2\d|30)|d(?:8|9|1[0-5])|fp|lr)\b")
AARCH64_FMA_RE = re.compile(r"\bfml[as]\s+v\d+\.")
AARCH64_VEC_FNEG_RE = re.compile(r"\bfneg\s+v\d+\.")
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


def count_spills(arch: str, lines: list[str]) -> int:
    if arch == "x86_64":
        return sum(1 for ln in lines if X86_SPILL_RE.search(ln))
    if arch == "aarch64":
        return sum(
            1 for ln in lines if AARCH64_SP_REF_RE.search(ln) and not AARCH64_CALLEE_SAVE_RE.search(ln)
        )
    return 0


def live_panic_edges(lines: list[str], pruned_labels: set[str]) -> tuple[int, int]:
    """Returns (live, exempt) panic-edge lines; exempt = panic_fmt fed fearless_simd's pruned-level message."""
    live = exempt = 0
    for i, ln in enumerate(lines):
        if not PANIC_EDGE_RE.search(ln):
            continue
        window = " ".join(lines[max(0, i - 6) : i])
        if PANIC_FMT_RE.search(ln) and any(label in window for label in pruned_labels):
            exempt += 1
        else:
            live += 1
    return live, exempt


def audit_asm(
    asm_text: str,
    arch: str,
    forbid_softfloat: bool = False,
    max_stack: int | None = None,
    check_eft: bool = False,
    forbid_vperm2f128: bool = False,
    hot_regex: re.Pattern[str] = DEFAULT_HOT_RE,
    forbid_spills: bool = False,
    require_fma: bool = False,
    forbid_vec_fneg: bool = False,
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
    spill_counts: dict[str, int] = {}
    fma_counts: dict[str, int] = {}
    vec_fneg_counts: dict[str, int] = {}
    exempt_dispatch: dict[str, int] = {}
    pruned_labels = set(PRUNED_DISPATCH_RE.findall(asm_text))

    for name, lines in funcs:
        body = "\n".join(lines)
        stack = measure_stack_bytes(arch, lines)
        if stack > max_seen_stack:
            max_seen_stack, max_stack_fn = stack, name
        if max_stack is not None and stack > max_stack:
            errors.append(f"stack frame {stack}B > {max_stack}B in {name}")

        if hot_regex.search(name):
            hot_audited += 1
            live, exempt = live_panic_edges(lines, pruned_labels)
            if live:
                errors.append(f"panic/bounds-check edge in hot kernel {name}")
            if exempt:
                exempt_dispatch[name] = exempt
            spills = count_spills(arch, lines)
            if spills > 0:
                spill_counts[name] = spills
                msg = f"{arch} stack spills ({spills}) in hot kernel {name}"
                (errors if forbid_spills else warnings).append(msg)
            if arch == "x86_64":
                if forbid_vperm2f128 and "vperm2f128" in body:
                    errors.append(f"forbidden vperm2f128 in hot kernel {name}")
                if X86_PACKED_FP_RE.search(body):
                    fma = sum(1 for ln in lines if X86_FMA_RE.search(ln))
                    fma_counts[name] = fma
                    if require_fma and fma == 0:
                        errors.append(f"no FMA (vfmadd/vfmsub/vfnmadd) in SIMD hot kernel {name}")
            elif arch == "aarch64":
                fma_counts[name] = sum(1 for ln in lines if AARCH64_FMA_RE.search(ln))
                fneg = sum(1 for ln in lines if AARCH64_VEC_FNEG_RE.search(ln))
                if fneg > 0:
                    vec_fneg_counts[name] = fneg
                    msg = f"vector fneg ({fneg}) in hot kernel {name}: use (-a).mul_add (fmls)"
                    (errors if forbid_vec_fneg else warnings).append(msg)

        if check_eft:
            for eft_re, need in ((EFT_QUICK_RE, 3), (EFT_TWO_RE, 6)):
                if eft_re.search(name):
                    cnt = sum(1 for ln in lines if FP_ADDSUB_RE.search(ln))
                    eft_checked[name] = cnt
                    if cnt < need:
                        errors.append(
                            f"EFT collapse suspected in {name}: only {cnt} FP add/sub ops (expected >= {need})"
                        )

    if check_eft:
        for eft_re, label in ((EFT_QUICK_RE, "quick_two_sum"), (EFT_TWO_RE, "two_sum")):
            if not any(eft_re.search(name) for name in eft_checked):
                errors.append(
                    f"--check-eft found no {label} symbol (inlined?): EFT not verified; "
                    "build with RUSTFLAGS='--cfg sm_asm_audit'"
                )

    return {
        "arch": arch,
        "functions_scanned": len(funcs),
        "hot_kernels_audited": hot_audited,
        "max_stack_bytes": max_seen_stack,
        "max_stack_function": max_stack_fn,
        "eft_fp_addsub_counts": eft_checked,
        "hot_spill_counts": spill_counts,
        "hot_fma_counts": fma_counts,
        "hot_vec_fneg_counts": vec_fneg_counts,
        "hot_exempt_pruned_dispatch_panics": exempt_dispatch,
        "warnings": warnings,
        "errors": errors,
        "status": "PASS" if not errors else "FAIL",
    }


def fn_asm(name: str, *body: str) -> str:
    return f".type {name},@function\n{name}:\n" + "".join(f"  {ln}\n" for ln in body) + f".size {name}, .-{name}\n"


def self_test() -> int:
    cases = 0

    def check(cond: bool, report: dict) -> None:
        nonlocal cases
        assert cond, json.dumps(report, indent=2)
        cases += 1

    # 1. Clean RISC-V FPU-less
    rv_ok = fn_asm("stage_r4", "addi sp, sp, -64", "mul a0, a1, a2")
    r = audit_asm(rv_ok, "riscv", forbid_softfloat=True, max_stack=512)
    check(r["status"] == "PASS" and r["max_stack_bytes"] == 64, r)

    # 2. Soft-float leak caught
    rv_bad = fn_asm("foo", "call __mulsf3")
    r = audit_asm(rv_bad, "riscv", forbid_softfloat=True)
    check(r["status"] == "FAIL", r)

    # 3. Panic edges in hot kernels, in the mangled form rustc really emits
    for callee in ("core::panicking::panic_bounds_check", "_RNvNtCs1_4core9panicking5panic",
                   "_RNvNtCs1_4core6option13unwrap_failed"):
        r = audit_asm(fn_asm("butterfly_avx2", "subq $32, %rsp", f"call {callee}"), "x86_64", max_stack=512)
        check(r["status"] == "FAIL", r)
        r = audit_asm(fn_asm("butterfly_neon", f"bl {callee}"), "aarch64")
        check(r["status"] == "FAIL", r)

    # 4. Double64 EFT preservation (legacy and v0 mangling) vs collapse
    quick_legacy = "_ZN10rtcore_dsp8double643eft13quick_two_sum17h0123456789abcdefE"
    two_v0 = "_RNvNtNtCs1_10rtcore_dsp8double643eft7two_sum"
    eft_ok = fn_asm(quick_legacy, "vaddsd %xmm1, %xmm0, %xmm2", "vsubsd %xmm0, %xmm2, %xmm0",
                    "vsubsd %xmm0, %xmm1, %xmm1")
    two_legacy = "_ZN10rtcore_dsp8double643eft7two_sum17h0123456789abcdefE"
    two_x86 = fn_asm(two_legacy, *(["vaddsd %xmm1, %xmm0, %xmm2"] + ["vsubsd %xmm0, %xmm2, %xmm3"] * 4
                                   + ["vaddsd %xmm0, %xmm1, %xmm1"]))
    r = audit_asm(eft_ok + two_x86, "x86_64", check_eft=True)
    check(r["status"] == "PASS" and r["eft_fp_addsub_counts"][quick_legacy] == 3, r)
    quick_v0 = "_RNvNtNtCs1_10rtcore_dsp8double643eft13quick_two_sum"
    quick_a64 = fn_asm(quick_v0, "fadd d2, d0, d1", "fsub d0, d2, d0", "fsub d1, d1, d0")
    two_ok = fn_asm(two_v0, "fadd d2, d0, d1", "fsub d3, d2, d0", "fsub d4, d2, d3", "fsub d1, d1, d3",
                    "fsub d0, d0, d4", "fadd d1, d1, d0")
    r = audit_asm(quick_a64 + two_ok, "aarch64", check_eft=True)
    check(r["status"] == "PASS" and r["eft_fp_addsub_counts"][two_v0] == 6, r)
    r = audit_asm(fn_asm(quick_legacy, "vaddsd %xmm1, %xmm0, %xmm2") + two_x86, "x86_64", check_eft=True)
    check(r["status"] == "FAIL", r)
    # one EFT kept out of line is not enough: the other one was never inspected
    r = audit_asm(two_ok, "aarch64", check_eft=True)
    check(r["status"] == "FAIL" and len(r["errors"]) == 1 and "quick_two_sum" in r["errors"][0], r)

    # 5. --check-eft with no EFT symbol (inlined) is an error, never a vacuous PASS
    r = audit_asm(rv_ok, "riscv", check_eft=True)
    check(r["status"] == "FAIL" and not r["eft_fp_addsub_counts"], r)
    # ... and `two_sum_f32`/`two_sum_f64` (other algorithms) are not mistaken for the EFT
    r = audit_asm(fn_asm("_RNvNtCs1_10rtcore_dsp3vec11two_sum_f32", "fadd s0, s0, s1"), "aarch64", check_eft=True)
    check(r["status"] == "FAIL" and not r["eft_fp_addsub_counts"], r)

    # 6. Several codegen-unit files audited as one unit keep every function
    r = audit_asm("\n".join([rv_ok, rv_bad]), "riscv", forbid_softfloat=True)
    check(r["status"] == "FAIL" and r["functions_scanned"] == 2, r)

    # 7. New default hot patterns are audited; --hot-regex overrides them
    for name in ("aosoa8_kernel", "pass0_f32", "soa_wide_r4", "four_step_mid", "cfft_direct_f64_n64"):
        r = audit_asm(fn_asm(name, "bl _RNvNtCs1_4core9panicking5panic"), "aarch64")
        check(r["status"] == "FAIL" and r["hot_kernels_audited"] == 1, r)
    custom = re.compile(r"my_kernel")
    r = audit_asm(fn_asm("aosoa8_kernel", "bl x"), "aarch64", hot_regex=custom)
    check(r["hot_kernels_audited"] == 0, r)
    r = audit_asm(fn_asm("my_kernel", "bl x"), "aarch64", hot_regex=custom)
    check(r["hot_kernels_audited"] == 1, r)

    # 8. Spills: warning by default, error under --forbid-spills (x86_64 and aarch64)
    x86_spill = fn_asm("butterfly_avx2", "vmovups %ymm3, 32(%rsp)", "vmulps %ymm0, %ymm1, %ymm2")
    r = audit_asm(x86_spill, "x86_64")
    check(r["status"] == "PASS" and r["warnings"] and r["hot_spill_counts"]["butterfly_avx2"] == 1, r)
    r = audit_asm(x86_spill, "x86_64", forbid_spills=True)
    check(r["status"] == "FAIL", r)
    a64_spill = fn_asm("butterfly_neon", "stp d9, d8, [sp, #-16]!", "str q3, [sp, #32]",
                       "ldr q3, [sp, #32]", "ldp d9, d8, [sp], #16")
    r = audit_asm(a64_spill, "aarch64", forbid_spills=True)
    check(r["status"] == "FAIL" and r["hot_spill_counts"]["butterfly_neon"] == 2, r)
    # callee-saved register saves alone are frame setup, not spills
    a64_frame = fn_asm("butterfly_neon", "stp x29, x30, [sp, #-16]!", "stp d9, d8, [sp, #16]",
                       "ldp d9, d8, [sp, #16]", "ldp x29, x30, [sp], #16")
    r = audit_asm(a64_frame, "aarch64", forbid_spills=True)
    check(r["status"] == "PASS" and not r["hot_spill_counts"], r)

    # 9. --require-fma: SIMD hot kernel without FMA fails; any FMA form passes; scalar kernels exempt
    no_fma = fn_asm("dot_product_avx2", "vmulps %ymm0, %ymm1, %ymm2", "vaddps %ymm2, %ymm3, %ymm3")
    r = audit_asm(no_fma, "x86_64", require_fma=True)
    check(r["status"] == "FAIL" and r["hot_fma_counts"]["dot_product_avx2"] == 0, r)
    for op in ("vfmadd231ps", "vfnmadd231ps", "vfmsub213ps", "vfmadd132pd"):
        r = audit_asm(fn_asm("dot_product_avx2", f"{op} %ymm0, %ymm1, %ymm2"), "x86_64", require_fma=True)
        check(r["status"] == "PASS" and r["hot_fma_counts"]["dot_product_avx2"] == 1, r)
    r = audit_asm(fn_asm("dot_product_scalar", "vmulss %xmm0, %xmm1, %xmm2"), "x86_64", require_fma=True)
    check(r["status"] == "PASS" and not r["hot_fma_counts"], r)

    # 10. aarch64: fmla/fmls counted; vector fneg warns, fails under --forbid-vec-fneg
    neon_ok = fn_asm("butterfly_neon", "fmul v2.4s, v0.4s, v1.4s", "fmls v2.4s, v3.4s, v4.4s",
                     "fmla v5.4s, v3.4s, v1.4s", "fneg d0, d0")
    r = audit_asm(neon_ok, "aarch64", forbid_vec_fneg=True)
    check(r["status"] == "PASS" and r["hot_fma_counts"]["butterfly_neon"] == 2, r)
    neon_fneg = fn_asm("butterfly_neon", "fneg v4.4s, v4.4s", "fmla v2.4s, v3.4s, v4.4s")
    r = audit_asm(neon_fneg, "aarch64")
    check(r["status"] == "PASS" and r["warnings"] and r["hot_vec_fneg_counts"]["butterfly_neon"] == 1, r)
    r = audit_asm(neon_fneg, "aarch64", forbid_vec_fneg=True)
    check(r["status"] == "FAIL", r)

    # 11. fearless_simd's pruned-dispatch unreachable!() is dead by construction; any other panic is not
    msg = '.Lanon.ab.35:\n\t.ascii\t"internal error: entered unreachable code: this SIMD level was pruned from dispatch"\n'
    other = '.Lanon.ab.36:\n\t.ascii\t"index out of range"\n'
    x86_disp = fn_asm("apply_window_f32_with", "vmulss (%rdi), %xmm0, %xmm0", "leaq .Lanon.ab.35(%rip), %rdi",
                      "movl $82, %esi", "callq *_RNvNtCs1_4core9panicking9panic_fmt@GOTPCREL(%rip)")
    r = audit_asm(msg + x86_disp, "x86_64")
    check(r["status"] == "PASS" and r["hot_exempt_pruned_dispatch_panics"]["apply_window_f32_with"] == 1, r)
    r = audit_asm(other + x86_disp.replace(".Lanon.ab.35", ".Lanon.ab.36"), "x86_64")
    check(r["status"] == "FAIL", r)
    a64_disp = fn_asm("apply_window_f32_with", "adrp x0, .Lanon.ab.35", "add x0, x0, :lo12:.Lanon.ab.35",
                      "mov w1, #82", "bl _RNvNtCs1_4core9panicking9panic_fmt")
    r = audit_asm(msg + a64_disp, "aarch64")
    check(r["status"] == "PASS" and r["hot_exempt_pruned_dispatch_panics"], r)
    # the exemption is per call: a bounds check next to an exempt arm still fails
    r = audit_asm(msg + a64_disp.replace("  bl _RNvNtCs1_4core9panicking9panic_fmt\n",
                                         "  bl _RNvNtCs1_4core9panicking9panic_fmt\n  bl panic_bounds_check\n"), "aarch64")
    check(r["status"] == "FAIL", r)

    print(f"check-asm.py --self-test: OK ({cases}/{cases} multi-ISA, hot-kernel & EFT cases passed)")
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
    ap.add_argument("--forbid-spills", action="store_true", help="stack spills in hot kernels fail")
    ap.add_argument("--require-fma", action="store_true", help="x86_64 SIMD hot kernels must use FMA")
    ap.add_argument("--forbid-vec-fneg", action="store_true", help="aarch64 vector fneg in hot kernels fails")
    ap.add_argument("--hot-regex", default=None, help="override the hot-kernel symbol regex")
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
    hot_regex = DEFAULT_HOT_RE
    if args.hot_regex is not None:
        if not args.hot_regex.strip():
            ap.error("--hot-regex must not be empty (it would mark every function hot)")
        try:
            hot_regex = re.compile(args.hot_regex)
        except re.error as exc:
            ap.error(f"--hot-regex is not a valid regex: {exc}")

    report = audit_asm(
        "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in args.asm),
        arch=args.arch,
        forbid_softfloat=args.forbid_softfloat,
        max_stack=args.max_stack,
        check_eft=args.check_eft,
        forbid_vperm2f128=args.forbid_vperm2f128,
        hot_regex=hot_regex,
        forbid_spills=args.forbid_spills,
        require_fma=args.require_fma,
        forbid_vec_fneg=args.forbid_vec_fneg,
    )
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
