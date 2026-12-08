<!--
SPDX-FileCopyrightText: 2026 Salatiel Mangabeira Barbosa (SM Acoustics)
SPDX-License-Identifier: MPL-2.0
-->

# SM-ENG-006 — Continuous Integration & Verification Floor for Real-Time DSP Crates

**Status:** Proposed v1 (2026-12-07); mandatory baseline for all Layer-0, Layer-1, and Layer-2 Rust DSP repositories (`rtcore-dsp`, `rtwin`, `rtfft-rs`, `rtconv-simd`, and successors).
**Scope:** GitHub Actions CI pipelines, feature-matrix gates, arithmetic safety checks, `no_std` / FPU-less binary isolation, zero-allocation real-time harnesses, and cross-layer downstream verification.
**Authority:** Complements [SM-ENG-001](SM-ENG-001-ARCHITECTURE.md), [SM-ENG-002](SM-ENG-002-REALTIME.md), [SM-ENG-004](SM-ENG-004-EVIDENCE.md), and [SM-ENG-005](SM-ENG-005-AGENTIC-ASSURANCE.md).

## Objective

Eliminate asymmetric CI rigor across repositories in the SM Acoustics ecosystem. A defect introduced in a lower layer (such as a sentinel-value mismatch, an unguarded `#[cfg(...)]` re-export, or a silent integer wrap-around under `--release`) must be caught **at the originating PR**, not discovered accidentally by a stricter downstream consumer.

Every Rust DSP repository under `SM-Acoustics` must consume the centralized reusable workflows in `SM-Acoustics/.github/.github/workflows/` rather than maintaining ad-hoc, divergent YAML copies.

## Scientific & Normative Basis

1. **DO-178C / RTCA DO-330** — *Software Considerations in Airborne Systems and Equipment Certification*: independent verification oracles, traceability between requirements and test cases, and strict separation of host-verified vs. target-verified evidence (`CI_VERIFIED` vs. `CROSS_COMPILE_VERIFIED` vs. `DEVICE_VERIFIED`).
2. **ISO/IEC/IEEE 29119-2 & 29119-4** — *Software Testing: Test Processes & Test Techniques*: risk-based test design covering positive, boundary, negative, and adversarial inputs.
3. **Kuhn, D. R., Kacker, R. N., & Lei, Y. (2010)** — *Introduction to Combinatorial Testing* (NIST SP 800-142): systematic $t$-wise / isolated feature-flag testing to eliminate dead-code and `#[cfg(...)]` compilation failures across build configurations.
4. **IEEE Std 754-2019 & ABNT NBR 5891:2014** — deterministic `roundTiesToEven` rounding, subnormal/denormal guards (`DENORMAL_GUARD = 2^-63`), and independent extended-precision (`f64` / 50-digit `mpmath`) numerical oracles.
5. **AES17-2020 & ITU-R BS.1770-5** — coprime test stimuli (`997 Hz`), silence tails for denormal/limit-cycle checks, `+6 dBFS` overload, and `NaN`/`Inf` injection resilience.

## Mandatory CI Floor (5 Reusable Workflows)

Every Rust DSP repository MUST wire the applicable reusable workflows from `SM-Acoustics/.github/.github/workflows/`:

### 1. Hygiene, Governance & Layering (`sm-rust-hygiene.yml`)
- `python3 scripts/agentic_guard.py --self-test && python3 scripts/agentic_guard.py --check-all` (500-LoC anti-monolith cap, zero stubs, zero leaks).
- `cargo fmt --all -- --check`.
- Optional `scripts/check-layering.py` (when present) enforcing strict downward dependency boundaries (`L0 rtcore-dsp` → `L1 rtwin / rtfft-rs` → `L2 rtconv-simd`).
- Dependency deduplication check (`cargo tree -d`) ensuring zero duplicate versions of `rtcore-dsp` or `fearless_simd`.

### 2. Combinatorial Feature Matrix & MSRV (`sm-rust-feature-matrix.yml`)
- Compiles and lints (`cargo clippy ... -- -D warnings`) under MSRV (`1.89.0`) and stable across:
  - `--no-default-features`
  - each declared feature subset in isolation (e.g., `q31`, `q15`, `q31-fft`, `q15-fft`, `f32`, `f64`, `double64`, `auto`)
  - `--all-features`
- `RUSTDOCFLAGS="-D warnings" cargo doc --no-deps --all-features`.

### 3. Arithmetic Safety, Real-Time & Multi-OS Suite (`sm-rust-rt-and-numerics.yml`)
- Runs across `ubuntu-latest` (x86-64), `ubuntu-24.04-arm` (AArch64 NEON), `macos-latest` (Apple Silicon), and `windows-latest`.
- **Mandatory dual-profile overflow enforcement:** runs test suites in **debug** (default `overflow-checks = true`) AND **`--release` with `RUSTFLAGS="-C overflow-checks=on"`** so integer wrap-around bugs (e.g., BFP exponent addition overflow) can never hide behind release optimization.
- **Zero-allocation real-time harness:** when `no_alloc_rt` test target exists, executes it in `--release` with a positive control confirming `0` heap allocations in RT paths.

### 4. Embedded `no_std` & FPU-Less Binary Guard (`sm-rust-embedded-fpu-guard.yml`)
- Cross-compiles (`RUSTFLAGS="-D warnings"`) on all 6 bare-metal/portable targets:
  - `aarch64-unknown-none`
  - `riscv32imac-unknown-none-elf` (FPU-less, e.g. ESP32-C6)
  - `riscv32imafc-unknown-none-elf` (RV32F, e.g. ESP32-P4)
  - `thumbv6m-none-eabi` (Cortex-M0/M0+, FPU-less)
  - `thumbv7em-none-eabihf` (Cortex-M4F/M7)
  - `wasm32-unknown-unknown`
- **FPU-less isolation gate:** builds fixed-point feature sets (`--no-default-features --features q31` / `q15`) and verifies via `cargo tree` / symbol scan that zero `fearless_simd`, `libm`, soft-float (`__mulsf3`, `__muldf3`), or float-table symbols enter FPU-less builds.
- **Hardware lockfile integrity:** verifies any `hardware/*/Cargo.lock` remains synchronized under `--locked`.

### 5. Cross-Layer Downstream Integration (`sm-downstream-integration.yml`)
- Mandatory on PRs to Layer-0 (`rtcore-dsp`) and Layer-1 (`rtfft-rs`, `rtwin`) repositories.
- Checks out downstream consumers and overrides the dependency via Cargo `[patch]` against the PR checkout, running their debug (`overflow-checks=on`) test suites before merge.
- Prevents silent cross-layer contract regressions (constants, trait signatures, BFP sentinels) from reaching `main`.

## Waiver Policy

Any temporary waiver of a mandatory gate requires a tracked GitHub issue, explicit technical rationale, expiration milestone, and maintainer approval per [SM-ENG-005](SM-ENG-005-AGENTIC-ASSURANCE.md). Agents may never weaken or bypass these workflows to obtain a green check.
