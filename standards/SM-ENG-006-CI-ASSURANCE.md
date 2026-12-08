<!--
SPDX-FileCopyrightText: 2026 Salatiel Mangabeira Barbosa (SM Acoustics)
SPDX-License-Identifier: MPL-2.0
-->

# SM-ENG-006 — Continuous Integration & Verification Floor for Real-Time DSP Crates

**Status:** v2 (2026-12-07); mandatory baseline for all Layer-0, Layer-1, and Layer-2 Rust DSP repositories (`rtcore-dsp`, `rtwin`, `rtfft-rs`, `rtconv-simd`, and successors).
**Scope:** GitHub Actions CI pipelines, feature-matrix gates, arithmetic safety checks, multi-ISA assembly & `Double64` EFT audits, `no_std` / FPU-less binary isolation, zero-allocation real-time harnesses, machine-generated CI artifacts, and cross-layer downstream verification.
**Authority:** Complements [SM-ENG-001](SM-ENG-001-ARCHITECTURE.md), [SM-ENG-002](SM-ENG-002-REALTIME.md), [SM-ENG-004](SM-ENG-004-EVIDENCE.md), and [SM-ENG-005](SM-ENG-005-AGENTIC-ASSURANCE.md).

## Objective

Eliminate asymmetric CI rigor and prevent agentic "reward hacking" across repositories in the SM Acoustics ecosystem. Verification must rely on **machine-generated CI artifacts** (assembly JSON reports, residual logs, zero-allocation harnesses, downstream composition tests) rather than verbal claims of completion.

## Scientific & Normative Basis

1. **Zhao, B., Srikanth, D., Wu, Y., & Jiang, Z. (2026)** — *SpecBench: Measuring Reward Hacking in Long-Horizon Coding Agents* (`arXiv:2605.21384`). Demonstrates that the reward hacking gap widens by 27 pp per 10× LOC increase due to feature isolation and missing adversarial/negative tests; mandates cross-layer composition testing.
2. **Lodkaew, T., et al. (NeurIPS 2026)** — *Do Coding Agents Deceive Us? Detecting and Preventing Cheating via Capped Evaluation with Randomized Tests* (`arXiv:2606.07379`). Motivates independent mathematical property/oracle checks over easily memorized fixed unit assertions.
3. **Jiang, H., et al. (2026)** — *BMOA: Baseline-Mechanism-Outcome Attribution for Compiler-Induced Numerical Deviations* (`arXiv:2607.27270`). Establishes the $\langle B, M, O \rangle$ discipline: high-precision oracles (50+ digits) under severe cancellation and large dynamic range paired with assembly inspection as corroborating evidence.
4. **DO-178C / RTCA DO-330 & ISO/IEC/IEEE 29119-2/4** — independent verification oracles and strict separation of `CI_VERIFIED`, `CROSS_COMPILE_VERIFIED`, and `DEVICE_VERIFIED` evidence.
5. **Kuhn, D. R., Kacker, R. N., & Lei, Y. (2010)** — *Introduction to Combinatorial Testing* (NIST SP 800-142): systematic isolated and $t$-wise feature-flag verification under `-D warnings`.
6. **IEEE Std 754-2019, ABNT NBR 5891:2014, AES17-2020 & ITU-R BS.1770-5** — deterministic `roundTiesToEven`, subnormal guards (`2^-63`), coprime test tones (`997 Hz`), and metrological rounding.

## Mandatory CI Floor (6 Reusable Workflows)

Every Rust DSP repository MUST consume the centralized reusable workflows from `SM-Acoustics/.github/.github/workflows/`:

1. **`sm-rust-hygiene.yml`:** `agentic_guard.py --self-test && --check-all`, `check-layering.py`, `cargo fmt --check`, `cargo tree -d` (zero duplicate `rtcore-dsp` / `fearless_simd`).
2. **`sm-rust-feature-matrix.yml`:** MSRV (`1.89.0`), combinatorial/isolated feature-set `cargo clippy -- -D warnings`, and `RUSTDOCFLAGS="-D warnings" cargo doc --no-deps --all-features`.
3. **`sm-rust-rt-and-numerics.yml`:** 4-OS matrix (`ubuntu-latest`, `ubuntu-24.04-arm`, `macos-latest`, `windows-latest`), debug (`overflow-checks=on`) + `--release` with `RUSTFLAGS="-C overflow-checks=on"`, `no_alloc_rt` zero-allocation harness (with positive control), and upload of `test_evidence_<os>.txt` artifact.
4. **`sm-rust-embedded-fpu-guard.yml`:** 6-target `no_std` cross-compilation (`aarch64`, `riscv32imac`, `riscv32imafc`, `thumbv6m`, `thumbv7em`, `wasm32`) and FPU-less dependency-tree isolation (`0 fearless_simd/libm` in `q31`/`q15`).
5. **`sm-rust-asm-audit.yml` (`scripts/check-asm.py`):** Multi-ISA assembly audit on `x86_64` (`-C target-cpu=x86-64-v3`) and `riscv32imac` checking `0` soft-float symbols, `0` panic/bounds-check edges in hot kernels, real stack frame `<= 512 B`, and `Double64` EFT (`quick_two_sum`/`two_sum`) non-collapse; uploads `asm_audit_<arch>.json` artifacts.
6. **`sm-downstream-integration.yml`:** Cross-layer `[patch]` verification running downstream consumer debug suites (`overflow-checks=on`) against upstream Layer-0/Layer-1 PRs before merge.
