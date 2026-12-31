# Auto-Prove for Solana (CVLR)

`console-solana` and `tui-solana` write [CVLR](https://docs.certora.com/en/latest/docs/solana/index.html) rules for a Solana program and verify them with the Certora Solana Prover in the cloud. This page covers running them from a checkout of this repository. The EVM pipeline, and the parts the two share, are in [README.md](README.md).

```bash
console-solana <cargo_workspace_root> programs/<pkg>/src/lib.rs:<program> [design_doc]
```

The path is relative to the workspace root and picks the crate the harness is written into (`--package` overrides it). The identifier is the program the analysis must name. The design document is optional; without one, an agent looks for one in the project. `--help` lists the rest, including the budget flags.

## What the target project must look like

- **A cargo workspace.** The first argument is the directory holding the root `Cargo.toml`. A single-crate project is a workspace of one.
- **A supported platform generation.** Each has one CVLR line, pinned in [composer/spec/cvlr/reference.py](composer/spec/cvlr/reference.py). The run reads the generation from the crates the verified package links and adds that line.
  - `solana-*` 3.x, `solana-program` 2.x and `solana-program` 1.18.
  - [jiminy](https://github.com/igneous-labs/jiminy), through `jiminy-entrypoint`, and [Pinocchio](https://github.com/anza-xyz/pinocchio) 0.8 through 0.12. The package must declare the framework crate itself. The scaffold writes a harness module for the framework in place of a chain crate, and there is no token or stake model.

  A project on any other generation, or one that already depends on a different CVLR line, is refused before anything is written.
- **Anchor, if used, at a version Certora's fork covers.** The Prover cannot analyze crates.io `anchor-lang`. The run redirects it to [Certora/anchor](https://github.com/Certora/anchor) through `[patch.crates-io]`, and stops with the covered versions for any other. The `fixed` crate is handled the same way.

The program's own `rust-toolchain.toml` is not used. Every cargo command uses `HOST_RUST_TOOLCHAIN` ([composer/spec/cvlr/conf.py](composer/spec/cvlr/conf.py)), and the platform tools' rustc compiles the program.

## Setup

You need the EVM pipeline's prerequisites from [README.md](README.md#prerequisites), except the Solidity compilers, and Certora cloud credentials. You also need:

- **The host toolchain:** `rustup toolchain install 1.90.0`.
- **`cargo-certora-sbf` and the platform tools:** `cargo install --locked cargo-certora-sbf`, then `cargo certora-sbf --no-build --tools-version v1.53`. Both versions here are the ones `conf.py` names (`HOST_RUST_TOOLCHAIN`, `PLATFORM_TOOLS_VERSION`). The tools go under `~/.cache/solana`. If yours are elsewhere, set `CERTORA_PLATFORM_TOOLS_ROOT`.
- **`rustfilt` on `$PATH`:** `cargo install rustfilt`. Without it, the check that each summary directive matches a symbol in the build is skipped, with a warning.
- **The sandbox launcher.** `uv sync` builds `rust/run-confined` into `.venv/bin`. Every cargo build runs under it, because a build runs the project's own `build.rs` and proc-macros ([docs/command-sandbox.md](docs/command-sandbox.md)). Without it a run fails. `COMPOSER_SANDBOX_PROVIDER=none` runs builds unconfined, for trusted inputs during development, and the run says so on stderr.

The CVLR corpora the author searches ship in the package.

## Output

The harness is a Rust module inside the verified crate, under `<pkg>/src/certora/`, with the rules in `specs/`. It is wired into the crate's `Cargo.toml` (a `certora` feature, and one `certora_unit_<module>` feature per component) and `lib.rs`. To build one component's rules, turn on `certora` and that component's feature. The report and the property-to-rule mapping go under `certora/cvlr/` in the project root.

An author may also ask for an edit to the program where the Prover cannot analyze it as written. Those edits are not applied to the project. The report's `source_edits` carries each component's as a diff, and that component's verdicts are about the edited program.

The wiring is written at the start of the run, so a run that stops early leaves it in the project too. Each run removes the rules, features and mappings an earlier one left, so commit a harness you want to keep before running again.

The run builds in a copy of the project in a temporary directory, which is deleted when the run ends.

## Known limitations

- **Every run is comprehensive.** The other run modes are EVM only, and a run that asks for one through `AUTOPROVER_RUN_MODE` is refused.
- **The report leaves out what an author says it did not establish.** An author records when a property's rules cover only part of it, and when a rule checks a stand-in rather than the program's function. Neither reaches the report or any other file yet, so a property the report shows as verified may be verified only in part. Read the rules before relying on it.
- **A component that gave up is listed without its reason.** The reason is in the console output and the run's log.
- **What a verdict assumes is not listed.** To make a rule tractable an author may replace a function with a summary, or have the Prover assume loops end within the unrolling bound. A rule verified that way holds only if the assumption does. Neither is written to the report or the harness yet.
- **PDA derivation is not checked.** The Prover gives each derived address an arbitrary value, so no rule here shows that a program refuses the wrong PDA.
- **Solana only.** CVLR also targets Soroban, which has no entry point yet.
