<!--
SPDX-FileCopyrightText: 2026 Salatiel Mangabeira Barbosa (SM Acoustics)
SPDX-License-Identifier: MPL-2.0
-->

# SM-ENG-006 — Continuous Integration & Verification Floor for Real-Time DSP Crates

**Status:** v3 (2026-12-08); mandatory baseline for all Layer-0, Layer-1, and Layer-2 Rust DSP repositories (`rtcore-dsp`, `rtwin`, `rtfft-rs`, `rtconv-simd`, and successors). Supersedes v2 (2026-12-07).
**Scope:** GitHub Actions CI pipelines, feature-matrix gates, arithmetic safety checks, multi-ISA assembly & `Double64` EFT audits, `no_std` / FPU-less binary isolation, zero-allocation real-time harnesses, BMOA differential oracle matrices, machine-generated CI artifacts, and cross-layer downstream verification.
**Authority:** Complements [SM-ENG-001](SM-ENG-001-ARCHITECTURE.md), [SM-ENG-002](SM-ENG-002-REALTIME.md), [SM-ENG-004](SM-ENG-004-EVIDENCE.md), and [SM-ENG-005](SM-ENG-005-AGENTIC-ASSURANCE.md).

## Objective

Eliminate asymmetric CI rigor and prevent agentic "reward hacking" across repositories in the SM Acoustics ecosystem. Verification must rely on **machine-generated CI artifacts** (assembly JSON reports, residual logs, zero-allocation harnesses, downstream composition tests) rather than verbal claims of completion. A check that inspected nothing MUST fail, never pass.

## Scientific & Normative Basis

1. **Zhao, B., Srikanth, D., Wu, Y., & Jiang, Z. (2026)** — *SpecBench: Measuring Reward Hacking in Long-Horizon Coding Agents* (`arXiv:2605.21384`). The 90th-percentile reward-hacking gap grows by 27 pp per 10× LOC because isolated feature tests miss composition failures; mandates cross-layer composition testing and layering checks.
2. **Lodkaew, T., et al. (NeurIPS 2026)** — *Do Coding Agents Deceive Us? Detecting and Preventing Cheating via Capped Evaluation with Randomized Tests* (`arXiv:2606.07379`). Fixed assertions can be gamed; motivates seeded randomized property tests next to the fixed oracle vectors.
3. **Jiang, H., et al. (2026)** — *BMOA: Baseline-Mechanism-Outcome Attribution for Compiler-Induced Numerical Deviations* (`arXiv:2607.27270`). Every deviation is a $\langle B, M, O \rangle$ record: the baseline it is compared with, the compiler mechanism that produced it, and its outcome (improvement, degradation, neutral) judged only against a high-precision oracle. Cancellation and large dynamic range amplify deviations; assembly is corroborating evidence, not proof of causality.
4. **Joldes, M., Muller, J.-M., & Popescu, V. (2017)** — *Tight and Rigorous Error Bounds for Basic Building Blocks of Double-Word Arithmetic* (ACM TOMS 44(2)), with the Coq-checked bounds of **Muller, J.-M. & Rideau, L. (2022)** (ACM TOMS 48(1)). Error bounds of the `Double64` operations and the reason `quick_two_sum`/`two_sum` must survive optimization intact.
5. **DO-178C / RTCA DO-330 & ISO/IEC/IEEE 29119-2/4** — independent verification oracles and strict separation of `CI_VERIFIED`, `CROSS_COMPILE_VERIFIED`, and `DEVICE_VERIFIED` evidence.
6. **Kuhn, D. R., Kacker, R. N., & Lei, Y. (2010)** — *Introduction to Combinatorial Testing* (NIST SP 800-142): systematic isolated and $t$-wise feature-flag verification under `-D warnings`.
7. **IEEE Std 754-2019, ABNT NBR 5891:2014, AES17-2020 & ITU-R BS.1770-5** — deterministic `roundTiesToEven`, subnormal guards (`2^-63`), coprime test tones (`997 Hz`), and metrological rounding.

## Institutional MSRV

The minimum supported Rust version is **`1.93.0`** (`rust-version = "1.93"` in `Cargo.toml`, `msrv: "1.93.0"` in CI, default of `sm-rust-feature-matrix.yml`). This is an architectural decision: it lets upper layers integrate `embedded-dsp` v0.6.0 without per-crate MSRV exceptions. Edition `2024` and `MPL-2.0` with SPDX headers are unchanged.

## Mandatory CI Floor (6 Reusable Workflows)

Every Rust DSP repository MUST consume the centralized reusable workflows from `SM-Acoustics/.github/.github/workflows/`:

1. **`sm-rust-hygiene.yml`:** `agentic_guard.py --self-test && --check-all`, `check-layering.py` (`check_layering: true` once the repository has `docs/ARCHITECTURE.md` and the script), `cargo fmt --check`, `cargo tree -d` (zero duplicate `rtcore-dsp` / `fearless_simd`).
2. **`sm-rust-feature-matrix.yml`:** MSRV (`1.93.0`), combinatorial/isolated feature-set `cargo clippy -- -D warnings`, and `RUSTDOCFLAGS="-D warnings" cargo doc --no-deps --all-features`.
3. **`sm-rust-rt-and-numerics.yml`:** 4-OS matrix (`ubuntu-latest`, `ubuntu-24.04-arm`, `macos-latest`, `windows-latest`), debug (`overflow-checks=on`) + `--release` with `RUSTFLAGS="-C overflow-checks=on"`, `no_alloc_rt` zero-allocation harness (with positive control), upload of `test_evidence_<os>.txt`, and:
   - **Oracle residuals** (`oracle_residuals_path`): on every OS, `cargo test --all-features` with `SM_ORACLE_RESIDUALS_OUT` set; the oracle test writes `*_oracle_residuals.json`. A missing or invalid file fails the job.
   - **BMOA differential matrix** (`bmoa_test_name`, `ubuntu-latest`): the oracle test runs in 4 profiles — `debug --all-features`; `--release --all-features`; `RUSTFLAGS="-C target-cpu=x86-64-v3" --release --all-features`; `--release --no-default-features --features "double64,fma,std"` — each writing `<profile>_oracle_residuals.json` (with `SM_BMOA_PROFILE`), then `bmoa_matrix.json` records $\langle B, M, O \rangle$ per profile and family, with the `debug` profile as the strict baseline.
4. **`sm-rust-embedded-fpu-guard.yml`:** 6-target `no_std` cross-compilation (`aarch64`, `riscv32imac`, `riscv32imafc`, `thumbv6m`, `thumbv7em`, `wasm32`) and FPU-less dependency-tree isolation (`0 fearless_simd/libm` in `q31`/`q15`).
5. **`sm-rust-asm-audit.yml` (`scripts/check-asm.py`):** assembly audit in **5 profiles over 4 ISAs**, each uploading `asm_audit_<profile>.json`:

   | Job | ISA / profile | Checks |
   | :--- | :--- | :--- |
   | `asm-audit-x86` | `x86_64`, `-C target-cpu=x86-64-v3` (AVX2+FMA) | hot-kernel panic edges, spills, optional `vperm2f128` ban and FMA presence, `Double64` EFT |
   | `asm-audit-x86-v4` | `x86_64`, `-C target-cpu=x86-64-v4` (AVX-512) | same as `x86-64-v3` |
   | `asm-audit-aarch64` | `aarch64` NEON, native `ubuntu-24.04-arm` | panic edges, spills (`[sp`, callee-saved frame saves excluded), `fmla`/`fmls` counts, optional vector-`fneg` ban, `Double64` EFT |
   | `asm-audit-riscv` | `riscv32imac-unknown-none-elf` | `0` soft-float symbols, stack frame `<= max_stack_bytes` (512 B) |
   | `asm-audit-thumb` | `thumbv6m-none-eabi` (Cortex-M0) | `0` soft-float symbols, stack frame `<= max_stack_bytes` (512 B) |

   `--check-eft` is **strict**: finding no `quick_two_sum` (`>= 3` FP add/sub) or `two_sum` (`>= 6`) symbol is an error, because an inlined EFT was never inspected. Crates expose the symbols under `--cfg sm_asm_audit` (`extra_rustflags`), declared in `[lints.rust] unexpected_cfgs.check-cfg`. Hot kernels are the symbols matching the default regex (FFT stages, butterflies, `aosoa`, `pass0`, `soa_wide`, `four_step`, `cfft_direct_f64`, window and dot-product kernels) or the caller's `hot_regex`. A panic edge is any call to `core::panicking::*` (matched in its mangled form), a bounds/slice-index failure, `unwrap_failed` or `expect_failed`; the single exemption is a `panic_fmt` fed `fearless_simd`'s `"this SIMD level was pruned from dispatch"` message, an `unreachable!` arm that `Level::__dispatch_target` never selects, and each exempted call is counted in `hot_exempt_pruned_dispatch_panics`.
6. **`sm-downstream-integration.yml`:** Cross-layer `[patch]` verification running downstream consumer debug suites (`overflow-checks=on`) against upstream Layer-0/Layer-1 PRs before merge.

## Oracle Residual Artifact (`*_oracle_residuals.json`)

Written by the crate's oracle test only after every assertion passed, when `SM_ORACLE_RESIDUALS_OUT` names the output path:

| Field | Content |
| :--- | :--- |
| `schema` | `sm-eng-006/oracle-residuals/v1` |
| `crate`, `commit`, `profile` | package name, `git rev-parse HEAD`, `SM_BMOA_PROFILE` (`unset` outside CI) |
| `oracle` | the independent high-precision reference (e.g. `mpmath` 60 dps) |
| `tolerances`, `max_residuals` | per family: the asserted bound and the raw maximum residual (`f64`, never rounded; `null` when the family was not built) |
| `summary_abnt_nbr_5891` | the same residuals rounded to 2 significant digits by ABNT NBR 5891:2014 (ties to even on the stored decimal), `NOT_RUN` when not measured |
| `status` | `PASS` |

## Layering

Each crate documents its module graph in `docs/ARCHITECTURE.md` and enforces it with `scripts/check-layering.py` (with `--self-test`): lower layers never import higher ones, internal code imports canonical layer paths, never the `lib.rs` facade (`crate::Type`), and `lib.rs` holds only module declarations and re-exports. Known debts must be listed in the script and are not allowed in Layer-0/Layer-1 crates.
