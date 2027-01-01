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

## Run modes

`--run-mode` (or `AUTOPROVER_RUN_MODE`) picks how much of the run to do.

- **`comprehensive`**, the default, writes rules for every property of every component.
- **`prioritized`** ranks the properties and spends the run on the most important one and the properties it rests on, all in one component. The report lists the rest as not examined. A rule here drives only the entry points it names, so a property that also names other components' entry points is checked at the chosen component's only. The report's `run_scoped` lists each property narrowed that way, and a group that rests on one is at best `PARTIAL`.
- **`property_generation`** infers the properties, writes `certora/cvlr/reports/property_set.json`, and stops. It does not change the project's crates or build anything.

The `evaluate` mode is EVM only.

`--withhold-crate <crate>` is for a target that is itself a program CVLR has a model of. It keeps that model (`cvlr-solana-stake` or `cvlr-spl-token`) out of the project, so the author does not get a ready-made answer to what it is asked to specify. A project that already depends on the crate is refused.

## Output

The harness is a Rust module inside the verified crate, under `<pkg>/src/certora/`, with the rules in `specs/`. It is wired into the crate's `Cargo.toml` (a `certora` feature, and one `certora_unit_<module>` feature per component) and `lib.rs`. To build one component's rules, turn on `certora` and that component's feature. Everything else goes under `certora/cvlr/` in the project root: the report, the property-to-rule mapping and the per-component deliverables.

Each component with a harness gets a directory, `certora/cvlr/components/<module>/`, and each delivered component that has rules a conf, `certora/cvlr/confs/<module>.conf`. The report's `unit_deliverables` names both.

- `<module>.patch` is that component's tree: the scaffold, its harness module, its cargo feature and summaries file, and its edits to the program. `git apply` it on the project as it was before AutoProver changed it. Apply one component's patch to that clean project: each patch creates the scaffold, so it does not apply on top of another's. If the project is a subdirectory of its git repository, run `git apply --directory=<project> <patch>` from the repository's root: from the subdirectory, git skips any empty file the patch adds.
- `files/` has a copy of each file the patch adds, for reading the harness without applying anything. Edits to files the project already has are in the patch only.
- `confs/<module>.conf` reruns the component's rules with the cargo features, loop settings and summaries it was verified with. After applying the patch, run it from the package directory: `cd <pkg> && certoraSolanaProver <path to the conf>`. The Prover CLI builds with `cargo certora-sbf` there, unsandboxed.

A component the run budget cut short gets a patch that rebuilds its unvalidated draft, if it left one, and no conf. A component whose patch cannot be written, for example because it edits a file through a symlink, or because `--cache-ns` replayed edits made before you changed the same file, has no entry, and the log says why.

A property that holds across the whole program, such as solvency, is often stated by several components. When a run has more than one component, those move into an added one, `Protocol invariants`, and are formalized once there; if the run finds no valid way to group them, each component keeps its own. The report's `hoisted` lists each one with the components' properties it stands for, and says when the run had to word it itself.

Read the report's qualifiers with its verdicts. It names the part of a property that its rules do not establish, the rules that check harness code instead of the program's own function, and why a component gave up. It also says whether the builds were sandboxed.

An author may also ask for an edit to the program where the Prover cannot analyze it as written. Those edits are not applied to the project. The component's patch has them, the report's `source_edits` shows them as a diff, and that component's verdicts are about the edited program.

The wiring is written at the start of the run, so a run that stops early leaves it in the project too. Each run removes the rules, features, mappings and deliverables an earlier one left, so commit a harness you want to keep before running again.

The first run keeps a copy of the project's sources in `.certora_internal/cvlr/`, which the patches are made against. You can change the program between runs, and the next run's patches apply to the program with your changes. Sometimes a run cannot tell your change from its own: the two overlap, `git` is not installed, or the last run was killed while it was writing to the project. The log then warns on every run and names the files, whose patches are made against an older version. Take AutoProver's lines out of a named file to settle it. Or restore your own version of the project and delete the copy: the next run takes whatever it finds as the original, so never delete the copy alone. The same goes for a project that an earlier version of AutoProver, which kept no copy, has already run on, and for a fresh clone with AutoProver's changes committed: the log warns on every run that the patches will not apply to the project as it was before AutoProver, until you restore it and delete the copy.

The run builds in a copy of the project in a temporary directory, which is deleted when the run ends.

## Known limitations

- **What a verdict assumes is not listed.** To make a rule tractable an author may replace a function with a summary, or have the Prover assume loops end within the unrolling bound. A rule verified that way holds only if the assumption does. Neither is written to the report or the harness yet.
- **PDA derivation is not checked.** The Prover gives each derived address an arbitrary value, so no rule here shows that a program refuses the wrong PDA.
- **Solana only.** CVLR also targets Soroban, which has no entry point yet.
