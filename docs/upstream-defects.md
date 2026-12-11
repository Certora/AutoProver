# Upstream defects found while building the CVLR backend

Everything here was found by pointing the CVLR backend (`docs/cvlr-backend-plan.md`) at real Anchor
programs, and every entry is reproducible. This document is the one record of which are routed.
**Two have Prover tickets:** P7 is CERT-10103, fixed on the Prover's master branch by
[EVMVerifier#8673](https://github.com/Certora/EVMVerifier/pull/8673), and P8 is CERT-10061, which the
Prover's own source names. P15 to P20 have no tickets and are fixed on master by
[EVMVerifier#8762](https://github.com/Certora/EVMVerifier/pull/8762),
[EVMVerifier#8771](https://github.com/Certora/EVMVerifier/pull/8771),
[EVMVerifier#8773](https://github.com/Certora/EVMVerifier/pull/8773), [EVMVerifier#8776](https://github.com/Certora/EVMVerifier/pull/8776),
[EVMVerifier#8777](https://github.com/Certora/EVMVerifier/pull/8777) and
[EVMVerifier#8792](https://github.com/Certora/EVMVerifier/pull/8792). Two more Prover bugs,
CERT-10183 (float comparisons) and CERT-10184 (a memory-partitioning crash on `realloc`'s
zero-fill), were filed from the starting-layer investigation in [cvlr-todo.md](./cvlr-todo.md) L1
and are recorded there, not here; CERT-10184 is fixed on master by [EVMVerifier#8696](https://github.com/Certora/EVMVerifier/pull/8696).
C1's fix is released as a commit and not yet published (below).
The rest are not filed, and this document exists so that routing is a decision somebody makes rather than one I guess at, since the
groups below belong in different places and one of them cannot be public.

**Group P — the Solana Prover.** Closed source, so these can only be reported. Two of them have been
downgraded after the fact and one has replaced them, which is worth stating plainly because this file
was wrong twice in the same direction. P1 does not block: production depends on `Certora/anchor`, a
maintained fork whose `Error` is unboxed. P4 does not block either, and the cause turned out to be
our own author prompt rather than the prover — see its correction. **P6 was downgraded too**: a
direct probe on 2026-09-29 did not reproduce it, and the handler form it was observed in is
unmeasured. **P7
blocked any function that multiplies in `i128`** on a released Prover; it is fixed on master, which
AutoProver runs during development. **P8 blocks
nothing today and blocks a change we wanted**: two shipped flags that defeat each other, measured
rather than argued, and named by a TODO in the prover's own source. **P9 blocks a whole shape of
property** — anything that asserts a handler *succeeds* — and it is the uncomfortable one, because
the mechanism it points at is the fork P1 says we depend on. **P10 makes true rules vacuous**
whenever the compiler happens to emit a loop after the rule's last assertion, which every harness
invites by dropping its nondet account array; worked around in the author prompt, and possibly the
real cause of P9. **P12 is the price of P11's fix**: the sound-math mode asserts that a value it
takes for a pointer stays below `2^64`, and an expression it wrongly takes for a pointer can fail
that check. Which expressions it takes depends on how the rule is laid out, so bounding the inputs
clears it only sometimes. It costs coverage, never soundness; the author bounds once, then restates
the property below the handler or skips it. **P13 is why a stand-in CPI cannot move lamports**, measured against a
control group. **P14 is the Prover's CPI substitution not recognizing SDK 3's `invoke`**; it
matters only with `-solanaCpiAnalysis`, which AutoProver does not set. **P15 crashed the Prover** on
an SDK 3 `Clock::get()`, failing the whole job; it is fixed on master by
[EVMVerifier#8762](https://github.com/Certora/EVMVerifier/pull/8762). **P16 to P19 came out of one
large lending program's run**, where every failed job was one of them. P16 is the general form of
P15's escape: any internal error while encoding one rule failed the job; it is fixed on master by
[EVMVerifier#8771](https://github.com/Certora/EVMVerifier/pull/8771). P17, a 32 KB heap counted
over allocation sites, caused most of those failures, and an existing option fixes it once you know
to pass it; with P16 fixed, what was left of it was the error message, and that is fixed on master by
[EVMVerifier#8773](https://github.com/Certora/EVMVerifier/pull/8773). P18 and P19 are the allocator on a current toolchain, fixed on master by
[EVMVerifier#8776](https://github.com/Certora/EVMVerifier/pull/8776) and [EVMVerifier#8777](https://github.com/Certora/EVMVerifier/pull/8777).
**P20 came out of the same program's second run**, once those were fixed: the u128 logical right
shift was not modeled, so its result was never written and the jobs succeeded anyway. It is fixed on
master by [EVMVerifier#8792](https://github.com/Certora/EVMVerifier/pull/8792).

**Group U — `prover_output_utility`.** The library the report stack reads verdicts through. One
entry, and unlike the others it was corrupting our own output rather than merely obstructing us;
`composer/spec/source/report_prover.py` now works around it.

**Group T — the recommended starting template.** A public repository, and every one of these has a
concrete fix we have already verified locally. `composer/spec/cvlr/env_paths.py` works around T1 at
emit time and `composer/spec/cvlr/forks.py` works around T7 by writing the fork redirect the
template omits; the rest are worked around by not reproducing them.

**Group M — the published Solana manual.** Two examples in the manual that fail to compile
against every CVLR release, found by compiling them. Small, public, and cheap to fix in the
`Certora/Documentation` repository.

**Group C — the CVLR crates.** The `cvlr-*` releases the reference set pins. One entry, and it is
the odd one here: not a bug but a release-cadence gap. The port is done and released as a commit,
which AutoProver reads directly; what is left is publishing it to crates.io.

One note on naming, because it constrains how T2 is written up: this repository is public, so no
client, project or repository names appear in it. T2 is about a canonical file that carries one, and
the write-up gives the line number rather than the name.

| id | defect | severity |
|---|---|---|
| [P1](#p1) | `Box::new` of a stack-built struct rejected as an illegal stack-pointer store | worked around upstream |
| [P2](#p2) | Un-inlining a call with no summary kills the job in 3.6s with no diagnostic | major |
| [P3](#p3) | `solanaOptimisticJoinWithStackPtr` is documented as a conf key and is not one | minor |
| [P4](#p4) | `-solanaAggressiveGlobalDetection` does not fix the [3308] it is recommended for, and neither does any summary | minor — **not** blocking; see the correction |
| [P5](#p5) | A [3308] in the generated vacuity check is reported as a clean `VERIFIED` when `rule_sanity` is off | **critical** |
| [P6](#p6) | A summarized CPI havocs the caller's *deserialized* `Account<T>`, not just the account buffer | **not reproduced** by a direct probe; the handler form is unmeasured |
| [P7](#p7) | A checked `i128` multiply is rejected outright — `__muloti4` is not modelled | **major** — fixed on the Prover's master branch (CERT-10103) |
| [P8](#p8) | `-solanaTACSoundSignedMath` disables most of `-solanaTACMathInt`; together they turn a 7-minute green run into a 2-hour timeout | **major** — fixed on the Prover's master branch, not yet all released (CERT-10061) |
| [P9](#p9) | Binding a handler's `Result` makes the rule vacuous, so an *acceptance* property is unstatable | **major** |
| [P10](#p10) | The vacuity check's `satisfy` sits after the rule's drop glue, so a loop there makes a verified rule `SANITY_FAILED` | **major**, worked around |
| [P11](#p11) | Without `-solanaTACSoundSignedMath`, a `u64` compared against a constant with the top bit set (`u64::MAX`, `1 << 63`) is modelled as comparing against a negative number | **critical** — unsound by default; `-solanaTACSoundSignedMath` fixes it, and AutoProver runs it on Prover master during development |
| [P12](#p12) | Under `-solanaTACSoundSignedMath`, an expression the Prover wrongly takes for a pointer fails a "Cannot overflow" check it generated, depending on the rule's layout, so the rule never reaches its property | **major**, partly worked around in the prompt |
| [P13](#p13) | An `AccountInfo` selected from a slice by key loses its provenance, so a stand-in `invoke` cannot move lamports | **major**, worked around in the prompt |
| [P14](#p14) | The CPI analysis matches only `solana_program`'s `invoke`, so on SDK 3 no CPI is substituted and nothing says so | minor — only with `-solanaCpiAnalysis`, which AutoProver does not set; not filed |
| [P15](#p15) | An SDK 3 `Clock::get()` can crash the Prover: "TAC Clock::get expected to extract 5 TAC variables from call sol_get_clock_sysvar" | **major** — the job FAILS with no verdicts; fixed on the Prover's master branch ([EVMVerifier#8762](https://github.com/Certora/EVMVerifier/pull/8762)) |
| [P16](#p16) | An internal error while encoding one rule (`TACTranslationError`, `PointerDomainError`) escapes the per-rule `catch` and fails every rule in the job | **major** — all 10 failed jobs of a 56-job run; fixed on the Prover's master branch ([EVMVerifier#8771](https://github.com/Certora/EVMVerifier/pull/8771)) |
| [P17](#p17) | Running out of the TAC heap does not say that `-solanaHeapSize` raises it, and the option's help calls the bound the runtime heap | fixed on the Prover's master branch ([EVMVerifier#8773](https://github.com/Certora/EVMVerifier/pull/8773)); 8 of those 10 failed jobs were this, and the option fixes it, reproduced |
| [P18](#p18) | `sol_alloc_free_` crashes the points-to analysis: "TODO(5): support sol_alloc_free" | **major** — 2 of those 10; trigger not pinned; fixed on the Prover's master branch ([EVMVerifier#8776](https://github.com/Certora/EVMVerifier/pull/8776)) |
| [P19](#p19) | The allocator recognizer misses `__rustc::__rust_realloc` and `__rustc::__rust_alloc_zeroed` | major — the suspected path to P18; fixed on the Prover's master branch ([EVMVerifier#8777](https://github.com/Certora/EVMVerifier/pull/8777)) |
| [P20](#p20) | `__lshrti3`, the u128 logical right shift, is neither inlined nor summarized, so its result is never written | **major** — silent: the job succeeds on a value the call never wrote; fixed on the Prover's master branch ([EVMVerifier#8792](https://github.com/Certora/EVMVerifier/pull/8792)) |
| [U1](#u1) | `extract_job_id_from_url` cannot parse a Solana Prover job link | **major**, worked around |
| [T1](#t1) | Tuning files are spelled for pre-2.2 `solana-program` paths | major |
| [T2](#t2) | A canonical tuning file names one specific on-chain program | hygiene |
| [T3](#t3) | `[package.metadata.certora] sources` omits `Cargo.toml` | major |
| [T4](#t4) | `README` names files the template does not ship | minor |
| [T5](#t5) | `certora/mod.rs` never declares `utils.rs` | minor |
| [T6](#t6) | `[workspace.dependencies]` pins CVLR by hand | minor |
| [T7](#t7) | Nothing points a new project at the Anchor fork it needs | **major** |
| [T8](#t8) | A canonical summary is spelled for a `RawVec` symbol current toolchains no longer emit | major |
| [T9](#t9) | The allocator directives are spelled for shim names current toolchains no longer emit (`__rustc::`) | fixed in AutoProver; redundant on the Prover's master branch since [EVMVerifier#8777](https://github.com/Certora/EVMVerifier/pull/8777) |
| [M1](#m1) | The manual's `cvlr_rules!` example puts a trailing comma after `bases: [...]`, which the macro rejects | minor |
| [M2](#m2) | The manual types `cvlr_deserialize_nondet_accounts()` as `[AccountInfo; 8]`; it returns 16 | minor |
| [C1](#c1) | `cvlr-solana` is bound to `solana-program` 2.2, so no program on the current Solana SDK can be scaffolded at all | ported and released as a commit (0.6.0), which AutoProver reads; **not published** |

---

## P1

### `Box::new` of a stack-built struct is rejected as an illegal store of a stack pointer

**This is already solved in practice, and the first draft of this entry did not know that.** The
effect is real — no path that constructs an Anchor error can be analyzed — but it applies to the
*crates.io* `anchor-lang`, and production does not use it. `Certora/anchor` carries a branch per
upstream release (`certora-v0.26.0` … `certora-v0.32.1`) whose `Error` is unboxed, and a verification
project depends on that. The reference project's verification branch pins exactly that fork at
`certora-v0.31.1`; its non-verification branch uses crates.io, which is why a glance at the wrong
branch shows no fork at all.

So this is a defect with a maintained workaround, not a blocker. Still worth reporting — `Box::new` of
a stack-built value is ordinary Rust, and rejecting it means every Anchor project carries a forked
dependency in perpetuity — but the severity is "upstream should not need a fork", not "Anchor cannot
be verified".

**How the mistake happened, since it is the more useful finding.** The scaffold this backend writes
depends on crates.io Anchor, because the template it follows does. So the backend reproduced a
condition no real project is in, hit the resulting error, and I wrote it up as a property of the
prover without checking what real projects depend on — which was one `grep` over the local checkouts.
Generalised: *before reporting that a tool cannot do something, check what the people who do it every
day actually run.*

Reproduced against a minimal Anchor 0.31.1 lamports vault
(`test_scenarios/solana_vault_idl` in this repository), harness
`tests/data/anchor_reach_probe.rs`, driver `tests/test_cvlr_anchor_reach.py`. certora-cli 8.18.0,
`emv-8.18.0.jar`, platform-tools v1.43.

The prover's own output:

```
[3006] illegal store of a stack pointer
source: .../certora-solana-platform-tools/out/rust/library/alloc/src/boxed.rs:218
  from: /CARGO_HOME/.../anchor-lang-0.31.1/src/error.rs:296
  from: /CARGO_HOME/.../anchor-lang-0.31.1/src/error.rs:21
help: A stack pointer escapes by being stored into an illegal memory segment (i.e., heap,
      account data, external memory, etc.)
Dev message(0x1c6b0): Pointer domain: stack is escaping:
      (Node605[Stack:RX (fwd=null),16256) is being stored into (Node620[Heap:X (fwd=null),112)
```

`error.rs:296` is the whole of the offending function:

```rust
impl From<AnchorError> for Error {
    fn from(ae: AnchorError) -> Self {
        Self::AnchorError(Box::new(ae))          // <- error.rs:296
    }
}
```

`error.rs:21` is `#[error_code(offset = 0)] pub enum ErrorCode`, whose generated
`impl From<ErrorCode> for Error` reaches the same construction.

This is not an unusual idiom. It is "build a value on the stack, move it to the heap" — what
`Box::new` is for — and the pointer analysis appears to treat the move's source address as an escape
rather than as a copy. The construct is byte-identical in anchor-lang 0.29.0, 0.30.1 and 0.31.1
(`src/error.rs:242` / `:296` / `:296`), so it is not a regression in any of them.

**Why the tuning files do not already prevent it.** `cvlr_inlining_anchor.txt` is a blanket
`#[inline(never)] ^.*anchor_lang.*$` plus a named allowlist, and lines 35 and 36 of that allowlist
force-*inline* exactly these two conversions — so their bodies are analyzed. Those lines exist so
that error *codes* stay observable, which is a real requirement; the two goals are in direct conflict
today.

**Graded reproducer, weakest tier first.** The boundary is sharp and worth recording precisely,
because it says the problem is narrower than "Anchor does not work":

| rule | traverses | result |
|---|---|---|
| `rule_vault_state_deserializes` | `Account::try_from`, borsh, arithmetic on real account data | **VERIFIED** |
| `rule_deposit_credits_exactly_the_amount` | one handler and its account-creating CPI | ERROR [3006] |
| `rule_dispatch_is_reachable` | `crate::entry`, full dispatch | ERROR [3006] |

The control tier also calls `Account::try_from`, and passes, because it uses `.unwrap()` — a panic,
assumed away under `-solanaAssertOnPanic false` — while the handler's `?` actually constructs an
`Error`. So account deserialization and post-state arithmetic over real account data both work. The
only thing that fails is error *construction*.

**Three workarounds attempted from inside the configuration, none of which works.** Each was a
separate cloud submission; details under P2, P3 and below. All three are beside the point given the
fork, and are kept because two of them turned up separate defects.

1. Removing the two `#[inline]` allowlist entries, so the blanket leaves the conversions
   un-inlined — see P2. Worse than the original.
2. `-solanaOptimisticJoinWithStackPtr true` — no effect, and its mechanism says why: the flag is
   about joining paths whose stack pointers diverge, and this is a store.
3. Summarizing both conversions in `cvlr_summaries_anchor.txt` (the layer the template ships empty),
   declaring `Error`'s layout — a 16-byte enum, so an 8-byte tag and a `ptr_heap` at offset 8. No
   effect, and the PTA node identifiers came back byte-identical to the baseline run
   (`Node605`/`Node620`), which indicates the summary was never applied rather than applied and
   insufficient. If points-to summaries are expected to work on a function that is also in the
   inlining allowlist, that is a fourth defect; if they are not, the interaction is worth
   documenting.

**What would resolve it** so that no fork is needed: treat a stack-to-heap *move* as distinct from a
stack pointer *escaping*. Failing that, give the tuning files a way to say "do not analyze this body,
and here is its result" that works on a function in the inlining allowlist — the summary attempt above
suggests they cannot today, which is arguably the more tractable ask.

**And a fourth workaround, which is the one that works.** Depend on the fork. This backend now writes
that `[patch.crates-io]` itself ([forks.py](../composer/spec/cvlr/forks.py)); the gap it fills is T7.

---

## P2

### Un-inlining a call the prover has no summary for kills the job in 3.6 seconds with no diagnostic

Arguably worse than P1, because it discards the configuration instead of reporting a problem with it.

Reproducer: the P1 project, with lines 35 and 36 removed from `cvlr_inlining_anchor.txt` — that is,
the two error conversions left to the file's own blanket `#[inline(never)] ^.*anchor_lang.*$`.
Nothing else changed. **Reproduced twice.**

```
jobStatus: FAILED
errorString: null
startTime:  19:44:37.693
finishTime: 19:44:41.329      (3.6 seconds)
```

The cloud log ends at `Start <date>` with no further output, `resource_errors.json` is
`{"topics": []}`, and the local `certora_debug_log.txt` contains no error, warning or exception. The
CLI reports only that the job produced no results, so a caller sees a failure with no attributable
cause — and the natural next step, "the conf must be wrong", is wrong.

The edited file is well-formed: two directive lines removed, comments added using the file's own `;;`
syntax. The removal is exactly the change a reader of the file would make to stop a function being
analyzed.

**What would resolve it**: any diagnostic at all. Even "no summary for un-inlined function X" would
turn a dead end into a next step.

---

## P3

### `solanaOptimisticJoinWithStackPtr` is used as a conf key in practice and is not one

certora-cli 8.18.0 rejects it before upload:

```
Error when reading .../reach_probe_stackptr.conf:
solanaOptimisticJoinWithStackPtr appears in the conf file but is not a known attribute.
```

It works when passed through `prover_args` as `-solanaOptimisticJoinWithStackPtr true`.

Worth reporting because real project confs set it as a top-level conf key, so either they are
silently doing nothing on this CLI version, or the CLI dropped an attribute it used to accept. Either
answer is useful; a validator that names the key but not the alternative is a third possibility.

The same question applies to the five `solanaOptimistic*` memory-model flags and to
`solanaEnablePTAPseudoCanonicalize`, which appear as top-level conf keys in the same confs. We have
only tested the one.

---

## P4

### `-solanaAggressiveGlobalDetection` does not fix the [3308] it is recommended for

[3308] "illegal dereference of an absolute address" comes with the prover's own remedy in the help
text:

```
help: To resolve this error consider one of the following:
	(1) add prover option "-solanaAggressiveGlobalDetection true"
```

It does not work. Measured on the P1 reproducer with the Anchor fork in place: the flag reached the
jar (confirmed in the job's `jarSettings` as `['-solanaAggressiveGlobalDetection', 'true']`) and the
error is byte-identical with and without it, same trace and same dev message.

The trace starts in the program's own `#[error_code]` enum and runs through `ToString` / `Display`
into `String::push_str` → `Vec::extend` → `copy_nonoverlapping`:

```
[3308] illegal dereference of an absolute address
source: .../core/src/intrinsics.rs:2978
  from: .../alloc/src/vec/mod.rs:2147          (Vec::extend_from_slice)
  from: .../alloc/src/string.rs:1065           (String::push_str)
  from: .../core/src/fmt/mod.rs:1627
  from: programs/vault/src/lib.rs:133          <- #[error_code] pub enum VaultError
  from: programs/vault/src/lib.rs:75           <- the `?` that builds the error
Dev message(0xd840): dereference of an absolute address 1 (0x1) at *(u32 *) (r2 + 15) = r3
```

Worth noting what is *not* the cause, since it was the first guess: `cvlr_summaries_core.txt:104`
summarizes `alloc::fmt::format::format_inner`, and that symbol is present in this binary, so the
summary does apply. The failing path reaches `String` through `ToString`/`Display` rather than
through `format_inner`, which the summaries do not cover.

**Two asks**, either of which resolves it: make the flag actually identify the `#[msg("...")]` string
literals as globals, or ship a summary for the `ToString`/`Display`-into-`String` path in the core
env file, alongside the `format_inner` one that is already there.

**Severity — corrected, and it was wrong in the reassuring direction.** This section previously read
"major rather than blocking, because it only bites a rule that goes through Anchor's full `entry`
dispatch", and concluded that it "bounds an edge case". That was inferred from the reference project's
harness — zero occurrences of `entry`, four of `Context::new` — and the inference does not hold.

A rule that builds a context and calls the handler directly reaches this path whenever the handler's
own error path constructs an `#[error_code]` value, which is what `require!` and `?` expand to. An
end-to-end authoring run measured it: of three units against one small Anchor vault, two could
formalize nothing at all. `deposits` skipped all five of its properties and `withdrawal_fee_distribution`
ten of twelve, both blocked on exactly this, both calling `crate::vault_program::<handler>` directly
and neither going anywhere near `entry`. 17 of 24 properties were lost to it.

So: **blocking**, for any handler that can return a program-defined error — which is most of them.
The misleading remedy is the smaller half of the report. The larger half is that the only workaround
is a summary for `<Error as Display>::fmt`, which means every Anchor project needs a hand-written
tuning entry that nothing tells it to write (compare T7).

**The summary remedy does not work either, and this is now measured rather than assumed.** An
authoring run given a tool to add its own summaries spent nine submissions on eleven directives
against one vault's `deposit`/`withdraw` error path. Seven of the eleven matched real symbols in the
build — `core::fmt::write`, `<&T as core::fmt::Display>::fmt`,
`<anchor_lang::error::ErrorCode as core::fmt::Display>::fmt`,
`<alloc::string::String as core::fmt::Write>::write_str`/`write_char`, `ConvertVec::to_vec`,
`drop_in_place<String>` — and **the error trace was byte-identical across all of them.** The other
four named the program's own `VaultError::Display`, `ToString::to_string`, `String::push_str` and
`Vec::spec_extend`, none of which is a symbol in any build of that program: rustc inlines them into
the handler.

That is the whole finding. The code the pointer analysis objects to ends up inlined *inside the
handler function*, so there is no symbol to address and summaries cannot reach it at any level. A
summary for the `ToString`/`Display`-into-`String` path in the core env file — this section's second
ask — would very likely fail for the same reason. **The fix has to be in the pointer analysis, or in
whatever controls inlining for the analyzed build.**

`composer/spec/cvlr/tuning.py` gives the loop the tool anyway, because a project whose blocking
symbol *does* survive is worth unblocking, and because a run that tries and reports precisely why it
failed is worth more than one that gives up without evidence — the eleven-directive enumeration
above is that run's own account, carried into its report.

**And the flag set real engagements run does not fix it either — measured, matched pair.** The three
Anchor projects verified against this prover carry a much larger `prover_args` than this backend's
default: one of them sets it in **39 of 39** confs, and another in the shared `base.conf` every one
of its confs inherits. The full set adds the five `-solanaOptimistic*` memory-model flags,
`-solanaAggressiveGlobalDetection true`, `-solanaRemoveCFGDiamonds true`, `-solanaSlicerIter 6`,
`-solanaEnablePTAPseudoCanonicalize false` and `-solanaPrintDevMsg true`. Two jobs were submitted
from one tree, one harness and one fork commit, differing in nothing but those ten flags:

| rule | drives | baseline | engagement flags |
|---|---|---|---|
| `rule_withdraw_debits_exactly_the_amount` | `withdraw`, past `require!` | [3308] | [3308] |
| `rule_prompt_example_verbatim` | `deposit` | [3308] | [3308] |

**The error text is byte-identical between the two jobs** — same trace, same
`dereference of an absolute address 1 (0x1) at *(u32 *) (r2 + 15) = r3`. The flags did reach the jar
(they appear in the job's inputs, and the emitted TAC differs), so this is a negative result rather
than a misconfiguration. `-solanaOptimisticMemcpyPromotion` was the specific hope, since the trace's
innermost frame is a `copy_nonoverlapping`; it makes no difference.

The two traces land on the two `?`-on-`VaultError` sites — `lib.rs:49` in `deposit` and `lib.rs:75`
in `withdraw` — both by way of `lib.rs:133`, the `#[error_code]` enum, through
`ToString::to_string` → `String` → `Vec::spec_extend` → `copy_nonoverlapping`. That is the same chain
this section already describes, now confirmed from two independent handlers.


## P5

### A [3308] in the generated vacuity check is reported as a clean `VERIFIED` when `rule_sanity` is off

The most consequential entry in this file, because it is the only one whose failure mode is a green
result rather than an error, and it was found by accident while measuring P4.

`rule_sanity` makes the prover generate a companion `rule_not_vacuous_cvlr` subrule per rule. When
the pointer analysis fails with [3308] on the rule's path, **the failure is attributed to that
generated subrule**, and the rule's own `Assertions` subrule comes back `VERIFIED` — "determined
without running SMT solver (i.e. solely by static analysis)", `attempted 0 splits, proved a total
weighing 0 %`. With `rule_sanity` on, the rule's roll-up status becomes `ERROR` and the [3308] is
visible. With it off, there is no vacuity subrule to fail, and the same build on the same tree
reports:

```
rule_prompt_example_verbatim  -> VERIFIED  (7ms)
```

with no error, no warning and no dev message anywhere in the results tarball.

**Reproducer — a matched pair, identical but for `rule_sanity`.** One tree, one harness, one fork
commit, the default `prover_args`:

| `rule_sanity` | `Assertions` | vacuity subrule | rule status | [3308] anywhere in output |
|---|---|---|---|---|
| `none` | VERIFIED (7ms, 0 % proved) | not generated | **VERIFIED** | **no** |
| `basic` | VERIFIED (6s, static only) | ERROR [3308] | ERROR | yes |

Both rows reach the handler: the `basic` row's trace runs through the handler's own `?` on line 49.
So the code was analyzed, the analysis failed, and in the first row the run reported success.

**Why this is worse than an error.** A rule whose body is unreachable passes trivially, which is what
"determined solely by static analysis, 0 % proved" describes — and the check designed to catch that
is the one the [3308] disabled. The prover therefore cannot distinguish "your rule is vacuous" from
"the analysis could not proceed", and off the sanity path it calls both of them verified.

**What would resolve it**: report a [3308] raised while analyzing a rule against the *rule*, not
only against whichever generated subrule happened to trigger it. Failing that, refuse to emit
`VERIFIED` for a rule discharged at `0 %` with a pointer-analysis error recorded anywhere in its
analysis.

**Not worked around, and it does not need to be here**: this backend's conf default is
`rule_sanity: "basic"` (`composer/spec/cvlr/conf.py`), which was added for an unrelated reason — to
catch the rule a blocked author writes by assuming the conclusion. It is what makes this visible, and
it is now load-bearing for soundness rather than merely useful. Any project that turns it off is
exposed.

---

**CORRECTION — this was never blocking, and the cause was ours.** Everything above is still true: the
recommended flag does not work, summaries cannot reach the inlined code, and the engagement flag set
makes no difference. What was wrong is the conclusion drawn from it — that Anchor handlers with error
paths cannot be verified. They can, and the corpus has been doing it all along.

**The rule's own idiom decides it.** A rule that consumes the handler's `Result` with `.unwrap()`
verifies; the same rule, same program, same property, written `if handler(..).is_ok() { assert }`
returns [3308]. Measured as two rules in a single job on the stock fork:

| rule | idiom | result | vacuity check |
|---|---|---|---|
| `rule_withdraw_unwrap` | `h(..).unwrap(); assert` | **VERIFIED** | VERIFIED, `satisfy reached` |
| `rule_withdraw_is_ok` | `if h(..).is_ok() { assert }` | ERROR [3308] | ERROR |

`.unwrap()` makes the failure path a `panic`, and `assert_on_panic` defaults to false — the CLI's own
`default_desc` is *"Rust panic functions are not treated as assertion violations"* — so the prover
prunes that path and the error is never constructed. `.is_ok()` keeps the failure path live and merges
it back, forcing the analysis through the `#[error_code]` enum's generated `Display` and its `String`.

The two forms assert the same property over the same states, so this is not a weakening. It is simply
the idiom every verified project already uses: across three engagement repositories the counts are
6385 / 218 / 146 uses of `.unwrap()` against 87 / 36 / **0** of `.is_ok()`.

**Why we did not see it.** The `.is_ok()` form was in *our own author prompt's worked example*, so
every run reproduced it, and the resulting [3308] was read as a property of Anchor rather than of the
example. §7.6.2 of the plan recorded the clue and it was not followed: the control tier there "passes,
because it uses `.unwrap()` — a panic, assumed away". That generalises to the handler call, and the
inference was not made. The prompt now teaches `.unwrap()` and says why, including the coupling to
`assert_on_panic` — with that flag on, an `.unwrap()` that can fail asserts the handler never fails,
which is a different claim.

**What remains genuinely upstream**, and why this section is kept rather than deleted: the flag in the
title still does not do what its help text promises, and a project that legitimately needs to reason
about a failure path — a "rejects a bad input" property — still cannot, because that requires the
error value the analysis refuses. That is a real limit, now correctly scoped to a property class
rather than to every handler.

**Candidate fix, still valid and now measured.** Independently of the idiom, the allocation can be
removed at its source. On `Certora/anchor` both *readers* of `AnchorError`'s strings are already
no-ops — `impl Display` returns `Ok(())`, `log` is empty — while both *writers* remain
(`lang/attribute/error/src/lib.rs:110,112` and `lang/syn/src/codegen/error.rs:82,84`). Setting
`error_name` and `error_msg` to `String::new()` — four lines, no API change — makes the `.is_ok()`
form verify too, measured on a locally patched fork: both rules VERIFIED, both vacuity checks
VERIFIED. That would restore failure-path reasoning, and it is a small PR to a repository Certora
owns. `certora-v0.29.0` and `certora-v0.31.1` are byte-identical at all four sites, so one change
applies across branches.

## P6

### A summarized CPI havocs the caller's deserialized `Account<T>`, not just the account buffer

**Measured 2026-09-29, and not reproduced.** `tests/test_cvlr_dropped_writes.py` deserializes an
`Account<VaultState>`, performs a successful `invoke` transfer with `invoke_signed_unchecked`
summarized, as below, and asserts the deserialized `balance` is unchanged. It VERIFIES, with the
branch reachable. The same probe shows what the CPI stand-in does do: it moves nothing. The payer's
lamports are unchanged after a successful transfer, so the stand-in is not "unconstrained" as this
entry says. It drops the call's writes, and a property about what the CPI did fails rather than
being out of reach. The handler form this entry was observed in could not be measured on the vault
scenario, because its `deposit` path hits [3308] in `#[error_code]` formatting that is inlined where no
summary reaches. So what this entry describes is either specific to that path or had a different
cause. The account of it below is the run's own, and its mechanism was inferred, not measured.

The blocker that replaced [3308] once the idiom in P4 was fixed. It cost **six of seven** properties
in one component of an end-to-end run, and unlike P4 it is not ours.

A cross-program invocation is replaced by an unconstrained stand-in — sound and expected, and a
property about what the CPI *did* is legitimately out of reach. That is not the complaint. The
complaint is what else the stand-in is allowed to change.

An Anchor `Account<T>` is a **deserialized copy** of the account's bytes, living in the caller's own
memory. A CPI receives `AccountInfo`s, so havocking the account *data buffers* they point at is
correct. It cannot reach the caller's deserialized copy — nothing in the real execution writes to it
across the call. The prover's pointer analysis appears to conflate the two, so after
`invoke_signed_unchecked` the fields of the caller's `Account<VaultState>` are unconstrained.

**The witness, from the run's own account of it.** A deposit handler transfers lamports by CPI and
then updates one field:

```rust
// the CPI, then:
vault.balance = vault.balance.checked_add(amount).ok_or(VaultError::Overflow)?;
```

The handler never writes `vault.authority` or `vault.bump`. The counterexamples show them changing
anyway — one reported `bump` changing across a deposit of `amount = 0`, which no execution of this
program can produce. Properties lost to it: exact balance increment, PDA canonicality, authority
unchanged, bump unchanged, overflow reverts, and lamport/balance consistency.

**Three remedies were attempted and recorded, none of which works:**

1. `fun_acc_infos_with_mem_layout`, to pin the accounts at fixed memory addresses — produces *vacuous*
   rules, because the layout constraints conflict with `Account::try_from`'s validation. Caught by
   `rule_sanity`, which is the P5 defense doing its job.
2. `is_u64` range constraints on the deserialized fields — no effect.
3. A points-to summary for `solana_system_interface::instruction::transfer` — no effect, and the
   reason is instructive: the havoc originates in `invoke_signed_unchecked`, which is *already*
   summarized, so there is nothing further to summarize.

**What would resolve it**: let the CPI stand-in havoc the account data buffers without havocking
caller-local deserialized copies of them — or, failing a general fix, give the tuning files a way to
say "this CPI does not write account X's data", which is exactly what a `system_program::transfer`
guarantees.

**Why this one matters commercially.** Nearly every non-trivial Solana handler does a CPI — a token
transfer, a system-program transfer, a sysvar read — and then updates its own state. That is the shape
this defeats, and it bounds a much larger class of programs than [3308] ever did.

**There is a workaround, and it is a scope reduction rather than a fix.** No harness idiom survives a
CPI — the run tried three. What shipped verification projects do instead is not to cross it: their
rules drive the program's own *accounting core* with `nondet()` domain structs, not the handler with
deserialized accounts. A representative rule builds the domain structs that core operates on by
`nondet()` and calls the core function directly — no `Context`, no accounts struct, no CPI in the
way. The function is the program's own; only the entry point differs.

What it costs is real and has to reach the report: account validation, the CPI's effects and Anchor's
dispatch are all outside such a rule, so a bug in the handler's own glue is out of scope. And it is
only available to programs that *have* such a core — where the accounting is the handler, the
property stays unreachable. The author and judge prompts now teach this as a declared, justified
descent; the earlier "the handler is the floor" rule forbade it, which was written to stop harness-
authored reimplementations and over-shot into forbidding the legitimate move as well.

**CVLR does ship CPI models**, and they are worth knowing about even though they do not help here:
`cvlr-spl-token`'s `cpis` module replaces `invoke` for SPL Token instructions with a modelled effect
on the accounts (`cvlr_invoke_transfer` performs an actual `spl_token_transfer`), so a token CPI can
be reasoned about rather than havocked. Two limits: the Anchor fork's `anchor-spl` is unmodified
upstream and still calls `solana_program::program::invoke_signed`, so nothing wires the models in
automatically; and there is **no model for a native-SOL system-program transfer** at all, which is
what the reproducer here uses.

---

## P7

### A checked `i128` multiply is rejected outright: `[7000] __muloti4 is not currently supported`

**Filed as CERT-10103; fixed on the Prover's master branch by [Certora/EVMVerifier#8673](https://github.com/Certora/EVMVerifier/pull/8673).**
A released Prover without the fix still rejects the multiply. The entry documents the *cost* of it,
and the second half — what an author does when a function cannot be executed at all — outlives the fix.

Rust lowers an overflow-aware 128-bit signed multiplication to the compiler-rt intrinsic
`__muloti4` (the pair of a product and an overflow flag). The Solana Prover has no model for that
symbol, and rather than summarizing or havocking it, it stops:

```text
[7000] __muloti4 is not currently supported
source: .../core/src/num/int_macros.rs:2370
  from: <the workspace's shared checked-arithmetic helper>
  from: <the accounting function under test>
```

Minimal shape, in a shared `safe_math` helper of the sort every project of any size has:

```rust
impl SafeMath for i128 {
    fn safe_mul(self, v: Self) -> Result<Self> {
        self.checked_mul(v).ok_or(ErrorCode::MathOverflow.into())   // -> __muloti4
    }
}
```

**What it costs is not the multiply.** The failure is total for the *whole call chain*: no rule that
reaches such a function gets a verdict at all — not a timeout, not a counterexample, an error. In the
run that found it, the blocked function was a cross-program position update computing
`raw = ceil(amount * 1e12 / exchange_price)` in `i128`, which is the single most load-bearing
computation in the property being proved. Nothing about it is exotic; fixed-point scaling in `i128`
is the ordinary way to carry a signed delta at 12 decimal places.

Two escapes were tried and both are worse than the defect:

* **Summarize `__muloti4`.** A points-to or havoc summary of the intrinsic havocs the product — which
  is the very quantity the property is about. The rule then proves nothing.
* **`redirect_module` the helper crate.** Substituting `NativeInt` arithmetic for the helper is the
  sanctioned move for *nonlinearity* (see the author charter) and it does clear this error too. But
  the helper lives in a dependency, so the redirect is run-global, and the substituted arithmetic is
  code the editor wrote — which moves the very transcription being questioned inside the trusted
  boundary rather than discharging it.

A third escape has since been built and was not available then: `cvlr` 0.6.5's
`cvlr_mathint::native_math` computes `checked_mul` and the other checked and saturating
operations on native integers, with the standard library's results and failures, and makes no
`__muloti4` call. The editor's `native_math` kind swaps the helper's calls for it, so nothing is
assumed away and the editor writes no arithmetic of its own (`cvlr-todo.md` U61).

**What the run actually did**, and it is the honest answer rather than a good one: hand-transcribe the
blocked function's post-condition into the rule as two inequalities pinning an unconstrained value,
and say so in the report. That downgrades the headline property from *verified* to *verified
conditionally on a transcription an auditor must check by eye* — the largest single reduction in
claim strength anywhere in the run.

**And it compounds with P-class nonlinearity.** The transcription of a ceiling is two more symbolic
products (`raw * price >= amount * prec` and `< amount * prec + price`), injected into the one query
that was already the hardest in the batch. So this defect did not merely block a function; it is a
direct contributor to the two-hour solve that had to be broken up with a lemma. A prover that could
execute the `i128` multiply would have removed both problems at once.

We have not seen the *unsigned* 128-bit checked multiply rejected — that one is analyzed, expensively,
as a bitvector multiply with an overflow branch. The gap is specific to the signed intrinsic.

---

## P8

### `-solanaTACSoundSignedMath` and `-solanaTACMathInt` defeat each other, and the prover says so in a TODO

**Status, 2026-10-12: fixed on the Prover's master branch, not yet all released.** AutoProver's
Solana conf now sets the flag and pins `prover_version: master` for development (P11,
[cvlr-todo.md](./cvlr-todo.md) U25). The measurement below is against release 8.19.x and has not
been retaken on master.

Two shipped flags whose combination is un-reconciled upstream. Turning the first on silently disables
most of what the second does, and on a real harness that converts a seven-minute green run into a
two-hour run in which most rules return no verdict at all.

**The measurement.** One build, one harness, eighteen rules, resubmitted with a single prover argument
changed. Nothing else differs — same `.so`, same tuning files, same rule selection, same
`loop_iter`. The control was checked against the original job that shipped this harness and
reproduces it within 9%, so the delta is the flag and not prover drift or queueing (`runtime` below
is the job's post-dequeue execution window, which excludes queue wait).

| prover args | runtime | verdicts |
|---|---|---|
| baseline (includes `-solanaTACMathInt true`) | **6.7 min** | 18 VERIFIED |
| baseline **+ `-solanaTACSoundSignedMath true`** | **120.1 min** (global timeout) | **5 VERIFIED, 13 TIMEOUT** |
| baseline + sound math + `-solanaTACOptimisticOverflowOptimization true` | **120.2 min** (global timeout) | **4 VERIFIED, 14 TIMEOUT** |

**The mechanism, in the prover's own source.** `TACIntegerU128CompilerRtSummarizer.kt`:

```kotlin
// TODO CERT-10061 revisit the TACSoundSignedMath and UseTACMathInt logic
if (SolanaConfig.TACSoundSignedMath.get()) {
    return super.summarizeMulti3(args)
}
```

`SummarizeIntegerU128CompilerRtWithMathInt` is the specialization that summarizes 128-bit compiler-rt
intrinsics over mathematical integers. With sound signed math on, `summarizeMulti3` defers to the
base implementation, so `__multi3` — what a `u128` multiply lowers to — goes back to a bitvector
multiply with an overflow branch hanging off it. Two sibling guards do the same thing elsewhere:
`SbfCFGToTAC.kt` skips the MathInt promotion for `SAFE_MATH`-annotated add/sub under the same
condition (also marked `TODO CERT-10061`), and switches the TAC builder from lazy to eager masking.

Note what is *not* guarded: `summarizeUDivti3` keeps its MathInt path. So the interaction is
specifically with multiplication, which is also the operation a solver finds hardest.

**Which rules died is the confirmation.** The five survivors are not an arbitrary five:

* the two rules that are pure algebra over free `NativeInt`s with no program in them — a `cvlr_lemma!`
  in spirit, hypotheses assumed and conclusion asserted — survive untouched, because no 128-bit
  intrinsic is reached;
* three of the four rules that *consume* those lemmas — asserting the hypotheses at the use site and
  assuming the conclusion — survive, because the lemma is what spares them from re-deriving the
  products.

Every rule that timed out is one that performs live `u128` multiplication inside an executing
handler. The decomposition that makes a nonlinear property tractable is exactly the thing that
protects a rule from this defect, which is a strong secondary argument for teaching it.

**The `Cannot overflow` assertions never fired — zero, across all eighteen rules.** That is worth
recording because it is the opposite of what the flag's documented caveat predicts. Sound signed math
annotates pointer arithmetic it believes cannot exceed 64 bits and then asserts the belief
(`TACModSimplifier.removeNoOverflow`), and the assertion is expected to fail where a pointer is
computed from a value the analysis cannot pin down. The CVLR account builder derives every field
pointer from one allocated base at constant offsets, with one exception — the data slice, whose
offset runs through a nondeterministic `data_len` — and a harness that pins each account's
`data_len` closes that. This one did, for unrelated reasons. So the concreteness precondition is
satisfiable in practice, and `-solanaTACOptimisticOverflowOptimization` is answering a question that
did not arise: it converts those asserts to assumes and leaves the multiplication path alone. The
third arm measures that rather than assuming it — it recovers nothing, running to the same wall a
tenth of a per cent apart, with the same surviving rules less one. The fallback is not a mitigation
here, which is worth stating because it is the obvious thing to reach for.

**Scope, stated carefully.** This is not an argument that sound signed math is broken. One project in
the surveyed corpus enables it across a whole rule set and is evidently content. It is an argument
that the *pair* is not usable, and any project whose arithmetic strategy leans on `-solanaTACMathInt`
— which is the strategy the Solana Prover's own guidance recommends for 128-bit work — is in that
pair by default.

**What would resolve it**: CERT-10061, which the source already names. Failing that, a diagnostic
would be most of the value: a job that silently discards a requested optimization because another
flag turned it off should say so, rather than presenting the result as a timeout. That is the same
complaint as P2 from a third direction — the prover declining to do something, with no line of output
saying it declined.

Not blocking, because the flag is off by default and we do not set it. It blocks *adopting* it, which
is what this entry exists to record.

**A postscript, measured on the same rig and pointing the other way.** The remedy this backend
offered authors for nonlinear arithmetic, until it was dropped ([cvlr-todo.md](./cvlr-todo.md) U16),
was the solver portfolio the reference project's conf carries — an adaptive backend, both
arithmetic theories, and twelve solver instances on different random seeds. It was untested by us
when it shipped, so it was tested the same way this entry was: the harness above with its lemma
decomposition removed, so that four solvency rules had to find the whole ring rearrangement inline
with a live Anchor handler in the query. Without the portfolio:
**109.3 minutes**, nine rules verified and the hardest one — the solvency rule over `redeem` —
TIMEOUT with no verdict. With it: **4.6 minutes**, all ten verified. So the portfolio is worth
roughly 24x on the rules that do finish, and it is the difference between a verdict and none on the
rule that does not.

Recorded here rather than in a defect of its own because it is the control the entry above needs:
this prover is not simply slow on nonlinear arithmetic, and the two-hour collapse P8 describes is
specific to the flag combination rather than a property of the queries. It is also the reason the
author's charter ranked the portfolio after the lemma on grounds of what each leaves behind for a
reviewer, and not on cost.

---

## P9

### Binding a handler's `Result` makes the rule vacuous, so an *acceptance* property is unstatable

Found by a pinned run of `test_scenarios/solana_vault_idl` on 2026-09-21 (thread
`cvlr_e924521c4199`, nine prover jobs), which is also the run that exercised the `swap_import` munge
kind. Seven of nine properties verified; the three that did not are all this defect, and the author
recorded the evidence as three skips rather than as findings.

**The delta is a control group, not an anecdote.** Six rules share the same prologue, build the same
`Deposit` accounts struct from the same unconstrained `AccountInfo`s, and call the same handler. The
six that consume the result with `.unwrap()` all return `VERIFIED` and all pass `rule_sanity` on
three consecutive builds. The one that instead binds it —

```rust
let res = crate::vault_program::deposit(ctx, amount);
cvlr_assert!(res.is_ok());
```

— returns `SANITY_FAILED`: the rule is vacuous, so it proves nothing. The success path *is*
reachable; the other six rules' own vacuity checks establish that. It is not reachable in a rule
that looks at the `Result`.

**Why that is worse than it sounds.** `.unwrap()` assumes the handler succeeded. An acceptance
property — "a non-authority signer can deposit", "this input is not rejected" — is trying to
*establish* that. So the only way to consume the value assumes the conclusion, and the property
cannot be stated at all. Nor can it honestly be replaced by `deposit(..).unwrap();
cvlr_satisfy!(true);`, which passes whether or not the property holds; the run's author identified
that substitution and declined it, and the harness judge confirmed it would have rejected the draft
had it been made.

Four formulations were tried and are recorded in the run's skips: through Anchor's generated
`try_accounts` and directly; with the validation half `.unwrap()`ed away; and with
`core::mem::forget(res)` after reading the discriminant, on the theory that the drop glue was the
problem. The last is worth repeating because it narrows the cause: **forgetting the value instead of
dropping it did not help**, so this is about the encoding rather than the destructor.

**The same boundary is unreliable in the other direction too.** Rules driving
`crate::Deposit::try_accounts` — Anchor's generated account validation, which returns the same
`Result` type — flip verdict under edits that cannot affect them. One rule went `VIOLATED` →
`VERIFIED` → `VIOLATED` across three builds, the last transition on a byte-identical body (a
diagnostic `clog!` was deleted and an `early_panic` landed on a function the rule never calls). Its
final counterexample shows validation **accepting** an execution in which `depositor.is_signer = 0`
*and* `depositor.is_writable = 0` — two independent constraints, `Signer::try_from`'s and
`#[account(mut)]`'s, bypassed simultaneously, with the returned `Signer` confirmed to be the account
in that slot. Nothing in `#[account(mut)] pub depositor: Signer<'info>` can disable either. What has
failed is the ability to observe the validation's outcome, not the validation.

**That paragraph — corrected: it describes our configuration, not the encoding.** Until
`efd870b5` the Anchor inlining layer's `^.*anchor_lang.*$` blanket matched every
`<… as anchor_lang::Accounts<…>>::try_accounts`, the program's own included, so
`Deposit::try_accounts` was external. It returned an arbitrary `Result` and wrote nothing into the
struct it handed back, which is what the counterexample shows: validation "accepting" with both
`is_signer` and `is_writable` zero. An external call's arbitrary output is also free to change from
one build to the next, which accounts for the drift. The externals report added in `b669601d` is what
made this visible. With validation inlined, the vault re-recording of 2026-09-29 validated through
`Withdraw::try_accounts(..).unwrap()` and asserted the signer and `has_one` constraints on the struct
it returned, and both rules verified. Validation's outcome is observable, so this paragraph is no
evidence for the mechanism below. The run's own author had localized it: "every rule that avoids
`crate::Deposit::try_accounts` verifies; every rule that uses it is unstable."

The handler half above is untouched by this. Those rules build `Deposit` by hand with
`Account`/`Signer`/`Program::try_from`, never calling `try_accounts`, and reach the system program
through a `swap_import` stand-in for `invoke`, not through Anchor's `system_program::transfer`. The
control group and the `forget` experiment stand, and so does the mechanism, as a suspicion.

**Suspected mechanism, and why it is uncomfortable.** `Result<T, anchor_lang::error::Error>` is
niche-encoded, and this workspace depends on `Certora/anchor`, whose `Error` is **unboxed** — so the
discriminant lives among the fields of an inlined `AnchorError`, which carries `String`s. Every
`[3308] illegal dereference of an absolute address` this unit saw was the analysis losing exactly
those `String` buffers, at the dangling `0x1` pointer `String::new()` starts from. The fork's
unboxing is the remedy for [P1](#p1) and the reason an Anchor handler is analyzable at all; if it is
also what makes the handler's `Result` unobservable, then the two entries are about one design
choice with effects in both directions, and that is the shape of the question to put upstream.

**What it costs us.** Every acceptance or reachability property, on every Anchor program — the class
that answers "is this guard over-strict?", which is half of what an audit is for.

This previously went on to claim every property enforced by Anchor's generated account validation —
the signer check, `#[account(mut)]`, `seeds`/`bump`, `has_one`, on the vault properties 4, 5 and 9 of
nine. That was the external `try_accounts` above. Stated as "validation succeeds implies the
constraint held", the signer, `mut`, `has_one` and owner constraints are provable. `seeds` is still
out of reach, for the PDA-summary reason below.

**Two lesser limits recorded alongside it**, both real and neither previously written down.
`find_program_address` — the only way to speak of the *canonical* bump rather than the stored one —
iterates up to 255 times, far past a `loop_iter` of 2, so a property worded in terms of the canonical
PDA is out of reach and only the stored-bump form is statable. And that form re-invokes
`Pubkey::create_program_address` inside the rule, which needs the Prover to relate two invocations of
the `sol_create_program_address` syscall; the run's vacuity left that unconfirmed.

**Corrected: neither function is analyzed at all.** The core summaries file has carried points-to
summaries for `find_program_address` and `create_program_address`, in both the `solana_program` and
`solana_pubkey` spellings, since `ac30e217`, before this run. Each call is an opaque one whose
result is typed `num`, which makes it an unconstrained address independent of every other call. So
the 255-iteration loop is not what the model sees, and the two invocations are unrelated by
construction rather than unconfirmed. That is why a `seeds` constraint's verdict is unconstrained,
in either direction: it compares the account against an address the constraint derives for itself.
The author and judge prompts name it as a skip reason (`ae782f71`). Lifting it means modelling the
derivation, which is a question for the Prover rather than for this backend.

---

## P10

### The vacuity check's `satisfy` sits after the rule's drop glue, so a loop there makes a verified rule `SANITY_FAILED`

Found 2026-09-30 on a native `solana-program` SPL-token vault, by comparing the two programs the
Prover builds for one rule with `ctac`. Three jobs reproduce it; each has the rule's own program
(`SbfToTac-<rule>.tac`) and its vacuity check's (`SbfToTac-<rule>-rule_not_vacuous_cvlr.tac`) in its
outputs.

**What happens.** `rule_not_vacuous_cvlr` is compiled as a separate program whose `satisfy` is at the
very end of the rule function, after the function's locals are dropped. Every harness holds its
accounts as `Box::new(cvlr_deserialize_nondet_accounts())`, a 16-element `AccountInfo` array, and
dropping it is a loop: a 48-byte stride to 768, decrementing each account's `Rc`s. Under the
conf's `loop_iter: 2` and `optimistic_loop: false`, the third iteration is `assert false
"Unwinding condition in a loop"`, so no path reaches the `satisfy`. The presolver folds the whole
vacuity program to a single `NopCmd`, and the rule is reported `SANITY_FAILED` while its assertion
check — whose `assert` comes before the drop — is `VERIFIED`. Neither the treeView node
(`"assertMessage": null`) nor the alert report says why.

**The evidence is three jobs and one line.**

| job | rule | unwinding asserts in the vacuity program | verdict |
|---|---|---|---|
| `2837f59e` | assets backed by the token balance, stated with `u128` sums | 2 | `SANITY_FAILED` |
| `8d1f457e` | the same property, stated over `u64` | 0 | `VERIFIED` |
| `b84a2576` | vault shares equal the shares mint's supply | 1 | `SANITY_FAILED` |
| `c0e99f74` | the same harness as `b84a2576`, ending in `core::mem::forget(accounts);` | — | `VERIFIED`, vacuity check passing |

**Whether the loop appears is the compiler's choice**, which is what made it hard to find. The `u64`
restatement verified because it changed how the drop compiled, not because of anything about the
relation; the `u128` form was blamed for a day, and the shares rule went through three
"encoding" fixes that changed nothing. The rule's unsat core cannot show the cause either: with the
vacuity check off, the core is of the assertion's proof, and the loop is after the assertion.

**Workaround.** End every rule with `core::mem::forget(accounts);`, so the array is never dropped.
The author prompt and its worked examples now say so. Raising `loop_iter` to 16 would also work,
soundly, at the cost of unrolling every loop in the unit that far.

**What to ask upstream.** The `satisfy` belongs where the rule's last assertion is, not after its
epilogue: code after the last assertion cannot affect whether that assertion was reachable. Failing
that, a vacuity verdict that names the unwinding assertion it ran into would have made this a
five-minute diagnosis.

**This may be [P9](#p9).** P9's control group differs in binding the handler's `Result` rather than
`.unwrap()`ing it, which changes the rule function's codegen; its `forget` experiment forgot the
`Result`, not the account array. Its jobs' vacuity programs would show an unwinding assert if so.

---

## P11

### A `u64` compared against a constant with the top bit set is modelled as a negative comparison

**Effect: any comparison between a nondeterministic `u64` and a constant at or above `2^63` is
decided wrongly, in the harness and in the program alike.** An assumption that a value equals
`u64::MAX` makes a rule vacuous. A branch in the program on `x == u64::MAX` is never taken for a
value that came from an account. Nothing reports either.

**The measurement.** One probe of seven rules, each a `cvlr_satisfy!` over a fresh `nondet::<u64>()`,
submitted three ways against the same build:

| constraint on `x` | default conf | without `-solanaTACMathInt` | with `-solanaTACSoundSignedMath true` |
|---|---|---|---|
| `x < 10` | satisfiable | satisfiable | satisfiable |
| `x == 1 << 62` | satisfiable | satisfiable | satisfiable |
| `x == (1 << 63) - 1` | satisfiable | satisfiable | satisfiable |
| `x >= 1 << 63` | satisfiable | satisfiable | satisfiable |
| `x == 1 << 63` | **unsatisfiable** | **unsatisfiable** | satisfiable |
| `x == u64::MAX` | **unsatisfiable** | **unsatisfiable** | satisfiable |
| `x > u64::MAX - 2` | **unsatisfiable** | **unsatisfiable** | satisfiable |

A value at or above `2^63` exists (`x >= 1 << 63`, which compiles to a sign test), but no value
equals any particular such constant. The SBF immediate for `u64::MAX` is `-1`, and the TAC carries
it as `assume(r1 == -1)`. `-solanaTACMathInt` is not the cause: removing it changes nothing.
`-solanaTACSoundSignedMath` is the fix.

**Why it is critical rather than a trap.** The harness half can be avoided by assigning a sentinel
rather than assuming it, and the AutoProver author on the stake program found exactly that by
itself, after two vacuous runs. It also measured the converse: under `cvlr_assume!(x != u64::MAX)` a
witness had `x == 2^64 - 1`. The program half cannot be avoided. The stake program's `is_bootstrap`
(`activation_epoch == u64::MAX`), and `merge.rs`'s `deactivation_epoch == Epoch::MAX` over an epoch
read from account data, are branches the prover never takes, so any rule through them verifies a
program with those branches deleted. A `u64::MAX` sentinel is a common Solana idiom.

**Why the fix is not simply to turn the flag on.** P8: on a `u128`-heavy harness the sound flag
turned a 6.7-minute green run into a two-hour timeout. On the stake probe, with no `u128` work, it
cost nothing measurable, and the stake-math rules verified under both settings.

**What AutoProver does about it.** The Solana conf sets `-solanaTACSoundSignedMath true` and pins
`prover_version: master`, where P8's fixes are. On master the seven-rule probe above is satisfiable
throughout. The pin is a ship blocker ([cvlr-todo.md](./cvlr-todo.md) U25).

**What would resolve it**: sign-correct handling of 64-bit immediates without the cost of the
full sound-signed-math mode, or CERT-10061, which would make the sound mode affordable. Failing
either, a warning when a comparison against a top-bit constant is encoded under the unsound mode.

---

## P12

### Under `-solanaTACSoundSignedMath`, an expression the Prover wrongly takes for a pointer fails a "Cannot overflow" check it generated

**Effect: a rule stops on an assertion it did not write, `Cannot overflow: inferred pointer` or
`Cannot overflow: computing TAC map index`, and never reaches its property.** The expression
involved carries a number read from an account, not an address. Leaving that number free is one
trigger: the solver puts it within a few hundred of `u64::MAX`. But bounding it is not always enough,
because whether the Prover takes the expression for a pointer at all depends on how the rule's code
is laid out (*The measurement*, below). Nothing is unsound: the extra assertion can only add
failures. AutoProver classifies it as an incomplete check, so it never becomes a finding
(`composer/prover/ptypes.py`, `_GENERATED_ASSERTIONS`). But it costs coverage. On the 2026-10-15
`solana_vault_idl` recording, two of the four units hit it. Deposits deleted a lamport-conservation
rule over it, and Withdrawals moved its property-7 rules off the handler and onto
`vault_accounting::apply_withdrawal`. Neither author was told what the assertion meant.

**The mechanism** (EVMVerifier at 54c5c4bad0). Under the flag, `EagerMaskSbfTACBuilder` masks every
64-bit result with `mod 2^64`, and the expressions believed never to exceed 64 bits are annotated
`CANNOT_OVERFLOW_64_REASON` instead. There are five kinds:
- pointer addition (`SbfCFGToTAC.kt`);
- byte-map indexes, "computing TAC map index" (`TACMaps.kt` `computeTACMapIndex`);
- "inferred pointer", where `findMorePointers` (`TACModSimplifier.kt`) annotates `b` in
  `a := b.mod(2^64)` whenever the pointer analysis counts `a` as a pointer;
- two in the floating-point summaries.

`removeNoOverflow` then drops the `mod` and inserts `assert(b <= 2^64 - 1)`. That is an assume only
under `-solanaTACOptimisticOverflowOptimization`, which is the flag's only use. The source's own
comment reads "We assume pointer addition never overflows", and for a genuine pointer that is
true: every plausible address is below `SBF_IMPLAUSIBLE_MEM_ADDRESS` (`0x5_0000_0000`). The check
fails when the annotated expression carries a value that is no pointer at all.

**The measurement.** Probe rules in a copy of the recorded vault project, built and submitted
exactly as the pipeline does: the shipped conf, Prover `master`, 2026-10-16. First, the Withdrawals
rule that hit it, resubmitted verbatim:

| rule | conf | verdict |
|---|---|---|
| `withdraw` reachable, nothing bounded | shipped | `VIOLATED`: `Cannot overflow: inferred pointer` |
| same | `+ -solanaTACOptimisticOverflowOptimization true` | `VIOLATED`: the rule's own `assertion failed` |
| same, balance and lamports `<= 2^40` | shipped | `VIOLATED`: the rule's own `assertion failed` |
| same, balance and lamports `< 2^63` | shipped | `VIOLATED`: the rule's own `assertion failed` |

In the first row's counterexample the vault's deserialized `balance` and `amount` are both
`0xfffffffffffffe81`. That is `u64::MAX - 382`, a number from the account's bytes. The bounded rows'
remaining failure is their own `r.is_ok()` at `balance = 4, amount = 2`, which is [P9](#p9)'s
territory. **Those rows do not show the bound removes the generated assertion.** The Prover reports
one violated assertion per rule, so they show only that the solver picked another one.

The same rules with their own assertion replaced by `cvlr_assert!(true)`, so that only generated
assertions can fail, settle it, and show the bound is not reliable:

| rule, own assertion removed | verdict |
|---|---|
| nothing bounded | `VIOLATED`: `Cannot overflow: computing TAC map index` |
| balance and lamports `< 2^63` (probe I) | `VERIFIED` |
| balance and lamports `<= 2^40` | `VERIFIED` |
| the `< 2^63` rule as the 2026-10-16 container run's author wrote it (probe S) | `VIOLATED`: `Cannot overflow: computing TAC map index` |
| eight more variants of the author's shape, each dropping one assumption or `clog!` | all `VIOLATED`: `Cannot overflow: inferred pointer` or `computing TAC map index` |

Probes I and S mean the same thing. They differ only in statement order (whether `amount` is chosen
and bounded before or after `vault.authority == authority.key()` is assumed) and in whether the
account infos are bound to locals first. In the run, the author's counterexample had every value
near `2^48`. Which `mod 2^64` results `findMorePointers` counts as pointers evidently follows the
compiled code's register use, not the values, so no rewording of a rule is a dependable way past
it. In that run the Withdrawals author bounded as told, stopped on the assertion twice more with the
bound in place, and moved its acceptance rules to `apply_withdrawal` on its own.

The probes (`probe.rs`, H to T) and their jobs are in the 2026-10-16 session scratchpad; I and S are
the pair to send with the ticket. The recording's other message, "computing TAC map index", came from a stand-in `invoke` that
moved lamports through infos it was handed. The probe of that shape stops earlier, on
[P13](#p13)'s `[3003]`.

**Why not simply turn on the optimistic flag.** For a genuine pointer, the assumption it makes is
harmless. For an "inferred pointer" that is really arithmetic on data, it assumes the arithmetic did
not wrap. That prunes exactly the overflow paths a property about a balance or an amount exists to
find. A bound on the input is narrower, and it is visible, because it is an assumption in the
harness that the report carries.

**What AutoProver does about it** (decided 2026-10-16: keep sound math, and spend at most one
attempt per rule). The author's system prompt (`cvlr_property_generation_system_prompt.j2`) and the
gate's message when a rule stops on this assertion (`composer/spec/cvlr/verify.py`) say the same
thing. Bound the account-data values on the rule's path once, below `2^63`, and record the bound as
an assumption. If the stop comes back with the bound in place, state the property against the
program's logic below the handler, in a function that takes no `AccountInfo`, or skip it with the
stop as the reason. A property about the top of the range cannot take the bound and is skipped. The
cost is coverage that varies from rule to rule, and the report shows it as skips and assumptions.

**What would resolve it**: making `findMorePointers` annotate only expressions with pointer
provenance, so a data value is never asserted on as an address (CERT-10098 narrowed pointer addition
the same way). Alternatively, assuming the bound for genuine pointers, since every address is below
`SBF_IMPLAUSIBLE_MEM_ADDRESS`, and asserting it only for annotated arithmetic. Not yet filed.

---

## P13

### An `AccountInfo` selected from a slice by key loses its provenance, so moving lamports through it does not analyze

**Effect: a stand-in `invoke` cannot model the System Program's transfer.** The stand-in has to find
the source and destination among the infos it was handed, and then write their lamports. Written
the obvious way, a hand-unrolled lookup by key followed by
`cvlr_solana_stake::processor::relocate_lamports`, the rule ends in an encoding error:

```
[3003] dereference of a register (pointer) with unknown provenance
source: cvlr-solana-stake/src/processor.rs:639   (try_borrow_mut_lamports on the selected info)
```

**The control group.** Same project, same conf, Prover `master`, 2026-10-16:

| rule | verdict |
|---|---|
| read two accounts' lamports | `VERIFIED` |
| move lamports through `.clone()`s of the infos, as a handler does through `to_account_info()` | `VERIFIED` |
| `relocate_lamports` on those clones | `VERIFIED` |
| `relocate_lamports` on infos looked up by key in a slice of those clones | `ERROR` [3003] |

So the write is not the problem, and neither is `relocate_lamports`. Selecting the info from a slice
by comparing keys is.

**On the recording** (2026-10-15, the Deposits unit) the same design produced two other symptoms.
In one draft it was the [P12](#p12) assertion, "computing TAC map index", on all four rules that drove
the handler. In the next, the stand-in's own assertions held and the write was simply invisible: the
deposit was 3711, and both accounts' lamports were unchanged. The author deleted the
conservation rule, correctly, since nothing in that counterexample was a defect in the program.

**What AutoProver does about it.** Already in the author prompt: "Move nothing". A stand-in records
the transfer it was asked for, and the rule adds the effect in arithmetically
(`cvlr_property_generation_system_prompt.j2`, "Writing the stand-in"). The Deposits author added
the transfer anyway, to prove a stronger property, and spent two prover rounds learning why the
prompt says this.

**What would resolve it**: pointer analysis that keeps provenance through a choice among slice
elements, which here are all clones of infos with known regions. Not yet filed.

---

## P14

### The CPI analysis matches only `solana_program`'s `invoke`, so on SDK 3 no CPI is substituted

**Effect: with `-solanaCpiAnalysis` on, an SDK 3 program's token CPIs are neither mocked nor
flagged.** The analysis replaces an SPL Token or Token-2022 CPI it can resolve with a
`cvlr_spl_token` mock, and every other CPI with `assert(false)` ("Unresolved CPI call"). It finds the
calls by exact demangled name: `solana_program::program::invoke` and
`solana_program::program::invoke_signed` (EVMVerifier `src/main/kotlin/sbf/analysis/cpis/CpisAnalysis.kt`,
`INVOKE_FUNCTION_NAME` and `INVOKE_SIGNED_FUNCTION_NAME`, compared with `==`).

An SDK 3 program has no `solana_program`; it calls `solana_cpi::invoke` and
`solana_cpi::invoke_signed`. The analysis finds no invokes, so it neither substitutes a mock nor
asserts. A rule crossing a token CPI could pass while checking nothing about the transfer, and
nothing reports it.

**Why it is minor here.** AutoProver does not set `-solanaCpiAnalysis`: it is experimental and off
by default, and one of its original developers says it never worked well
([cvlr-todo.md](./cvlr-todo.md) L2). Without it a CPI is an opaque call whose writes are dropped, on
either SDK (L1). `cvlr-spl-token`'s SDK 3 models are substituted only through this analysis, so
until it is fixed they are unused on SDK 3.

**What would resolve it**: recognize both spellings, in the names `CpisAnalysis.kt` compares calls
against and in the `mockFor` names `CpisSubstitutionMap.kt` passes to `getCallInstructionToThis`.
The mangled names the substitution map carries for the mocks are only metadata, so a new
`cvlr-spl-token` release does not need a Prover change. A test needs an SDK 3 program that transfers
tokens by CPI; the stake probe makes none. Not yet filed.

---

## P15

### An SDK 3 `Clock::get()` can crash the Prover

**Fixed on the Prover's master branch by [Certora/EVMVerifier#8762](https://github.com/Certora/EVMVerifier/pull/8762).**
A points-to-dead `sol_get_clock_sysvar` has no memory-splitter entry, so `getTACVariables` returns
nothing and the arity check throws `IllegalStateException`. `solanaSbfToTAC` catches only
`SolanaError`, and one such call fails every rule in the job. The PR encodes a missing entry as
unreachable TAC, as a dead load already is, and does the same for `Clock::set` and `Rent::get`. A
recorded summary whose field count is wrong throws `SolanaError` with the actual count. The
five-field clock summary is unchanged: it already matches the lowered call.

**Effect: the whole cloud job ends `FAILED`**, so every rule it carried comes back with no verdict.
`Reports/alertReport.json` holds one `ERROR`, "An internal Prover error occurred", with the hint:

```
TAC Clock::get expected to extract 5 TAC variables from call sol_get_clock_sysvar
```

Seen four times on the 2026-10-16 container run on `solana-program/stake` `main` (`bed72d0`, SDK 3),
Prover `master` at `d530cfdc69`:

| job | unit | the harness's own `Clock::get()` calls |
|---|---|---|
| `d347b5af8522405f84207968ab2a41b1` | Delegation & Deactivation | 12 |
| `e7760d2d…` | Delegation & Deactivation | 1 |
| `9fc4c8ae6e1944dca697e568d679772f` | Delegation & Deactivation, resubmitted | 1 |
| `8f604d46bcde47a3aac5c9d2a75c864d` | Protocol Parameters / Queries | 0 |

The first three harnesses call `solana_clock::Clock::get().unwrap()` themselves, which suggested a
harness-side call as the trigger. The fourth calls it nowhere, and crashed the same way, so the
program's own `Clock::get()` calls in `processor.rs` can trigger it too. Account Initialization and
Authority Management drive handlers that read the clock and ran without the crash, so it depends on
which call, or on what else the job analyzes. The crashing call is one the points-to analysis
skipped and TAC encoding still walked.

**What AutoProver does about it.** A `FAILED` job includes the alert's `hint`, which names the
syscall and the call address, and the text says resubmitting the same draft will fail the same way.
A Prover build without the fix still fails this way.

**Not yet re-measured** against a Prover master that includes the fix.

---

## P16

### An internal error while encoding one rule fails every rule in the job

**Fixed on the Prover's master branch by [Certora/EVMVerifier#8771](https://github.com/Certora/EVMVerifier/pull/8771)**,
as proposed below: the per-rule loop also catches `SolanaInternalError`, reports it as that rule's
error with an alert naming the rule, and the other rules keep their verdicts.

`solanaSbfToTAC` (`sbf/SolanaEntryPoint.kt:148`) encodes each rule inside
`try { … } catch (e: SolanaError)`, so a rule that fails to encode becomes that rule's
`RuleEncodingException` and the others go on. But the translator's own failures are not
`SolanaError`s. `TACTranslationError` (`sbf/tac/SbfCFGToTAC.kt:51`) and `PointerDomainError`
(`sbf/domains/memory/PointerDomain.kt:118`) both extend `SolanaInternalError`, which is a
`CertoraInternalException`. They pass the per-rule `catch`, end the whole run, and the cloud job ends
`FAILED`.

**Effect: one rule's encoding failure throws away every verdict in the job.** On a ~36k-line Anchor
lending program (2026-10-22, Prover `master`), all 10 of a run's 56 cloud jobs that failed did so
this way: 8 with P17's heap overflow and 2 with P18's `sol_alloc_free`. Each carried a whole unit's
rules, 11 to 22 of them, and the authoring agent got no verdict for any. It had to guess which rule
was at fault, because the alert names none. In the reproduction under P17, the rules that do not
overflow encode and run normally once the overflow is gone, and the per-rule errors that remain
(`[3001]`, `[6000]`) are reported per rule, as they should be.

P15 was the same escape through the same `catch`, and its fix encoded that one case instead of
catching the class.

**Fix:** catch `SolanaInternalError` in the per-rule loop too, and report it as that rule's
`RuleEncodingException`, keeping the internal-error alert. The other rules then keep their verdicts.

---

## P17

### Running out of the TAC heap does not say that `-solanaHeapSize` raises it

**Fixed on the Prover's master branch by [Certora/EVMVerifier#8773](https://github.com/Certora/EVMVerifier/pull/8773)**, as proposed
below: a coded `SolanaError` (6001) naming the bound, the total reached and `-solanaHeapSize N`, and
reworded help. It also fixes two edge cases in the allocator's bound check: a huge size could wrap
the free pointer, and an allocation that exactly filled the bound was refused.

**What is left after P16.** Before P16's fix a heap overflow failed the whole job, and that was
P16's defect. Now it fails one rule, and this entry is about what that rule's error says.

The heap is a per-rule `TACBumpAllocator` (`sbf/tac/SbfCFGToTAC.kt:121`,
`sbf/tac/TACAllocators.kt:48`). Every allocation site in the rule's inlined program gets fresh
addresses at translation time, and nothing is freed. An allocation whose size the analysis cannot
read is charged `-solanaTACHeapAllocSize`, 512 bytes, which every `msg!` with arguments is. When
the total passes `-solanaHeapSize` (default 32768), `next()` throws:

```
TACTranslationError("TACHeapAllocator ran out of memory of 32768 bytes!")
```

Nothing in it names the option, or how much the rule needed, so the reader cannot tell this is a
setting rather than a fault in the program or the rule. The option's own help makes it worse: it
calls 32 KB "the actual SBF runtime constraint", which reads as "your program uses too much memory".
It is not that. The bound is on translation-time allocation sites, and a program well inside its
runtime heap can exceed it.

**The option does fix it.** On a ~36k-line Anchor lending program (2026-10-22, Prover `master`), 8
cloud jobs failed this way. One of them, rebuilt from its own uploaded sources and resubmitted on
2026-10-23:

| job | prover args | result |
|---|---|---|
| `400485abc6c440aca1ed1cbef6ea8b75` | as the run submitted them | `FAILED`, `TACHeapAllocator ran out of memory of 32768 bytes!` |
| `0ec2cec8d7b045419a70e60e97da3855` | the same plus `-solanaHeapSize 262144` | `SUCCEEDED` in 3.5 minutes: 16 verified, 7 violated, 7 per-rule errors |

**Fix: report it the way stack exhaustion is reported.** Running out of stack is a `SolanaError`
with code 6000 (`smashedStackUserInfo`, `sbf/support/Errors.kt:292`), whose help names
`-solanaStackSize` and a size, `nearestPowerOfTwo(current + overflow)`. For the heap, throw a
`SolanaError` with its own code from `TACBumpAllocator.next()`. It should give the bound, the total
reached at the failing allocation, and "increase it with `-solanaHeapSize N`". The total at failure
is a lower bound on what the rule needs, since translation stops there, so `N` should be at least
the next power of two above it, and the message should say so. Reword the option's help to say what
the bound counts: allocation sites in the translated rule, not the runtime heap.

**What AutoProver does about it.** Nothing yet. AutoProver can pass `-solanaHeapSize` in the
backend's default prover args (`composer/spec/cvlr/conf.py`), which avoids the error whether or not
this is fixed.

---

## P18

### `sol_alloc_free_` crashes the points-to analysis

**Fixed on the Prover's master branch by [Certora/EVMVerifier#8776](https://github.com/Certora/EVMVerifier/pull/8776)**, with the
model proposed below: `free_addr == 0` allocates on the heap, a pointer or a nonzero number is a
no-op free returning 0. A call whose `free_addr` the analysis cannot decide gets a per-rule error
(3311) naming the inlined source frames, rather than a guess. The two crashing jobs were not rerun
against it, so the trigger is still not pinned.

`PointerDomain`'s syscall handling (`sbf/domains/memory/PointerDomain.kt:5088`) has
`SOL_ALLOC_FREE -> throw PointerDomainError("TODO(5): support sol_alloc_free")`. A program reaches
that syscall whenever an allocation goes through Rust's System allocator instead of a modelled
allocator call. On SBF, `__rustc::__rdl_alloc`, `__rdl_alloc_zeroed`, `__rdl_dealloc` and
`__rdl_realloc` are `sol_alloc_free_(size, 0)` and its variants. With `no-entrypoint`, which a
verification build enables, the program defines no `#[global_allocator]`, so those are the
allocator.

**Effect: before P16's fix, the job ended `FAILED`; now the rule that reaches it ends in an
internal error.** On the lending program above, 2 of the 56 jobs, in two units, ended:

```
PointerDomain error: TODO(5): support sol_alloc_free
```

The alert names no function. The likeliest path is P19: a `__rustc::__rust_realloc` call the Prover
does not recognize as an allocation is inlined, through `__rdl_realloc`, down to the syscall. That
is not confirmed. The crashing jobs (`4a053e6282c74296b3a75d41902a0815`,
`f0d5e1cda0bb49cd9dd5d5c47baa7002`) carry their sources, and rebuilding one the way P17's was
rebuilt would show the call.

**Fix:** model the syscall: `free_addr == 0` allocates `size` bytes on the heap, and anything else is
a no-op free, which is what the allocator call it stands behind already gets. Short of that, raise a
`SolanaError` naming the caller, so the rule's error says which call to summarize instead of
asking for a Prover bug report.

---

## P19

### The allocator recognizer misses `__rustc::__rust_realloc` and `__rustc::__rust_alloc_zeroed`

**Fixed on the Prover's master branch by [Certora/EVMVerifier#8777](https://github.com/Certora/EVMVerifier/pull/8777)**,
stacked on #8776. The recognizers strip a leading `__rustc::`, as proposed below. Realloc gets a stronger
model than the one proposed: it is expanded right after inlining into an allocation of the new size
plus a `sol_memcpy_` of the first `min(old_size, new_size)` bytes, so a `Vec`'s elements stay known
after it grows. Plain allocation would have made them unknown.

rustc 1.89, which platform-tools v1.53 ships, emits the allocator shims under a `__rustc::` path:
`__rustc::__rust_alloc`, `__rustc::__rust_dealloc`, `__rustc::__rust_realloc`, and behind them
`__rustc::__rdl_*` (P18). `isAllocFn` (`sbf/cfg/SbfInstruction.kt:563`) accepts `__rust_alloc`,
`__rust_alloc_zeroed` and `__rustc::__rust_alloc`, and `isDeallocFn` accepts `__rust_dealloc` and
`__rustc::__rust_dealloc`. Nothing accepts `__rustc::__rust_alloc_zeroed`, and nothing accepts
`realloc` under any name.

**Effect.** A call to an unrecognized shim is an ordinary call. Unless a tuning file never-inlines
it, the analysis inlines it and walks into the System allocator, which ends at P18's syscall. In a
v1.53 build of the lending program, `__rustc::__rust_realloc` is called from
`alloc::raw_vec::finish_grow` (Vec growth). The canonical tuning files never-inline `^<?alloc::.*$`,
which covers that caller, so the stock configuration is protected on that path. A program, or a
tuning edit, that reaches the shim another way is not. The stale tuning patterns are T9.

**Fix:** recognize `__rustc::__rust_alloc_zeroed` as an allocation, and give realloc a model:
allocate the new size, as `isAllocFn` already does for a fresh allocation. Matching the `__rustc::`
prefix generally, rather than name by name, would keep the next rename from breaking it again.

---

## P20

### `__lshrti3`, the u128 logical right shift, is neither inlined nor summarized

**Fixed on the Prover's master branch by [Certora/EVMVerifier#8792](https://github.com/Certora/EVMVerifier/pull/8792).**

The Solana frontend models the compiler-rt u128 routines `__multi3`, `__muloti4`, `__udivti3`,
`__divti3`, `__ashlti3` and `__ashrti3` (`sbf/callgraph/CompilerRuntimeFunctions.kt`,
`sbf/tac/TACIntegerU128CompilerRtSummarizer.kt`), but it did not model `__lshrti3`. Any `x >> s` on a
`u128` whose shift amount is not a compile-time constant lowers to a call to it on SBF. The Prover
reports the call as neither inlined nor summarized, and treats it as external.

**Effect.** Like the other `*ti3` routines, `__lshrti3` returns its result through memory, as the
low and high words at `*(r1+0)` and `*(r1+8)`. An external call with no memory summary drops that
write, so the caller reads whatever the two slots held before: a stale value, or an indeterminate
stack location. A rule over it can wrongly verify, wrongly fail, or fail with `[3001] access to an
indeterminate stack location`, and the job still succeeds. The only sign is the external-function
warning. Every finished job of the lending program's second run carried it, because that program's
fixed-point arithmetic is unsigned 128-bit. The cause is the same as when `AccountInfo::realloc` was
left uninlined (see `tests/test_cvlr_dropped_writes.py`). AutoProver's `#[inline(never)] ^__lshrti3$`
directive was not the cause: it keeps the routine out of inlining, as for the routines the Prover does
model.

**Fix:** model it as `__ashrti3` is modeled, with a logical shift in place of the arithmetic one: the
same memory summary of the two result words, and a TAC summary over a 128-bit logical right shift.

---

## P21

### A `memcmp` off the stack ignores the last `len % 8` bytes

**Not filed.** Found while reviewing recipe K20 against EVMVerifier `6e2191b097`.

`translateMemcmp` compares two non-stack ranges through `mapLoads` (`TACMaps.kt`), which loads
`length / wordSize` whole words. The tail is dropped: a range that differs only in its last
`len % 8` bytes compares equal, and a range shorter than 8 bytes compares nothing and is always
equal. The result is also only equal or not equal, never an order.

**Effect.** A rule asserting two byte ranges equal (account data unchanged, a key or a seed matching)
can verify when they differ. Recipe K20 works around it by comparing the tail byte by byte.

**Fix:** compare the tail with narrow loads, or refuse a non-constant or non-multiple-of-8 length
rather than encode it as a shorter compare.

---

## P22

### A narrow load is masked to its width only under `optimisticMemset`

**Not filed.** Found in the same review.

`maskToLoadWidth` applies only when `optimisticMemset` is on. Otherwise a 1-, 2- or 4-byte load of a
cell written by a wider store, or of a copy, returns the whole stored word or a fresh value, so a
`bool` can read as 2, a `u8` as 256, and one field can hold two values on one path.

**Effect.** Spurious counterexamples, and false proofs: a property that depends on a value truncated
by a narrow store (`x as u8` stored, then compared with `x`) can verify. Section "Values the program
cannot produce" of `cvlr_baseline_facts.md` gives the workarounds (`write_volatile` field writes,
literal cases for a steering field).

**Fix:** mask every narrow load to its width.

---

## U1

### `extract_job_id_from_url` cannot parse a Solana Prover job link

`prover_output_utility.api.url_utils.extract_job_id_from_url` recognizes two shapes:

```python
# https://prover.certora.com/output/userid/jobid/...
# https://prover.certora.com/job/jobid
```

The Solana Prover emits neither. Its report link — the one `certoraSolanaProver` prints, and the one
the CLI records — is:

```
https://prover.certora.com/jobStatus/<userId>/<jobHash>?anonymousKey=<key>
```

There is no `jobStatus` branch, so the function raises `ProverAPIError: Could not extract job ID from
URL`. Reproduced directly against a green job:

```
File ".../prover_output_utility/api/url_utils.py", line 125, in extract_job_id_from_url
    raise ProverAPIError(f"Could not extract job ID from URL: {url}")
```

**Why it mattered more than an obstruction.** `get_all_checks` is how the report reads per-rule
verdicts, and the caller treats any failure as "no verdicts". So a CVLR run whose every rule VERIFIED
produced a report in which every rule was `UNKNOWN`, with no line numbers and no durations — a
false negative in the deliverable, arrived at silently, from a run that was green. The job's own
`output.json` said `SUCCESS` for all seven rules at the same time as the report said `UNKNOWN`.

**The fix upstream** is a `jobStatus` branch taking the segment after the user id. **The workaround
here**, in `composer/spec/source/report_prover.py`, has two halves. The verdict fetch rewrites the
link to its `/output/` view, which POU parses. Every other call goes through `job_input`, which
hands POU the bare job id (its public entry points accept one) and passes every shape POU already
parses through untouched.

## T1

### The tuning files are spelled for `solana-program` paths that no longer define anything

**Effect: fourteen directives silently do not apply on any modern target, and one of them is the
blanket that sets the never-inline default for the entire platform layer.** Nothing errors; the
prover simply runs a different configuration than the file describes.

`solana-program` stopped *defining* the platform types at **2.2** — not at 3.0. Checked against the
published sources: 1.17.18 and 1.18.26 carry a real `src/account_info.rs`; 2.2.1, 2.3.0 and 3.0.0 all
re-export, e.g. `pub use solana_account_info::{self as account_info, …}` at
`solana-program-2.3.0/src/lib.rs:587`. A demangled Rust symbol carries the *defining* crate's path,
so a directive anchored on `solana_program::account_info::AccountInfo` cannot match a symbol on any
target from 2.2 on.

Measured by building the P1 project for SBF and matching every directive against
`llvm-nm --defined-only … | rustfilt`:

| directive | names | symbol emitted |
|---|---|---|
| `cvlr_inlining_core.txt:7` | `^solana_program::.*$` — the never-inline blanket | matches **2** symbols in the whole platform layer |
| `cvlr_summaries_core.txt:95` | `solana_program::program::invoke_signed_unchecked` | `solana_cpi::invoke_signed_unchecked` |
| `cvlr_summaries_core.txt:60` | `…account_info::AccountInfo::realloc` | `solana_account_info::AccountInfo::realloc` |
| `cvlr_inlining_core.txt:116–122, 129` | the eight `AccountInfo` data / lamports accessors | `solana_account_info::AccountInfo::…` |
| `cvlr_inlining_core.txt:133–134, 138` | `Rent::minimum_balance`, `Sysvar for Rent`, `ProgramError::from` | `solana_rent::`, `solana_sysvar::`, `solana_program_error::` |
| `cvlr_inlining_anchor.txt:37` | `…From<solana_program::program_error::ProgramError>>::from` | `…From<solana_program_error::ProgramError>>::from` |

The blanket is the serious one. `cvlr_inlining_core.txt` is a suppression plus an allowlist of
exceptions; on a post-2.2 target the suppression covers almost nothing, so **the default for the
platform layer flips from never-inline to inline**, while the allowlist entries that would have
carved out the parts needing inlining are dead alongside it.

**This is already known at two places.** `cvlr_summaries_core.txt` carries duplicate blocks for
`solana_pubkey::Pubkey::create_program_address` (`:76`) and `find_program_address` (`:92`) beside the
`solana_program::` originals — the only split spellings anywhere in the four files. So somebody hit
this, fixed the two symbols that bit them, and the other fourteen were not revisited.

**Verified fix.** Renames, all confirmed against the symbol table rather than read off the module,
because `solana-program` is a *partial* facade and per-module reasoning gives the wrong answer:

```
solana_program::account_info   -> solana_account_info
solana_program::pubkey         -> solana_pubkey
solana_program::program_error  -> solana_program_error
solana_program::program_pack   -> solana_program_pack
solana_program::rent           -> solana_rent
solana_program::clock          -> solana_clock
solana_program::sysvar         -> solana_sysvar
solana_program::hash           -> solana_hash
solana_program::system_program -> solana_sdk_ids::system_program
solana_program::incinerator    -> solana_sdk_ids::incinerator

solana_program::program::invoke_signed_unchecked
      -> BOTH solana_program::program::invoke_signed_unchecked
         AND  solana_cpi::invoke_signed_unchecked

^solana_program::.*$ -> ^solana_[a-z0-9_]*::.*$      (a superset: correct on either generation)
```

Deliberately **not** renamed: `solana_program::program::{invoke, invoke_signed, set_return_data}` and
`solana_program::instruction::get_stack_height`, which are real functions in the monolith on this
generation and appear in the symbol table under the canonical spelling; and
`solana_program::poseidon::…`, which the generation does not have under any spelling.

Measured effect on the P1 project, against a 70-symbol fixture
(`tests/data/vault_sbf_symbols.txt`): directives matching at least one symbol go 4→15 (core
inlining), 6→7 (anchor inlining), 2→6 (core summaries); symbols reached go 6→35, 26→26, 2→4; **no
symbol loses coverage.**

Note this is a defect in the *files*, not in the prover: they were correct when written.

**Correction, 2026-10-12: the blanket is no longer widened.** Widening it was wrong. Inlining
less library code is not a safe direction, because a function that is not inlined is external: it
returns an arbitrary value and writes nothing. On solana-program-stake the widened blanket made
`Sysvar::from_account_info` never return `Ok`, and made `solana_stake_interface`'s authorization
and stake math into oracles. 29 of the 50 skipped properties trace to it, and so do the munges
that route every `Clock` and `Rent` read around a handler (`docs/stake-benchmark.md`, "Expert
review"). Projects verified on this generation, such as Stake Pool on `solana-program` 2.2.1, run
the unwidened blanket and analyze the split crates. The renames above stand. Against the fixture,
core inlining now reaches 6→19 symbols rather than 35: the sixteen the widening added were
split-crate symbols it made external.

---

## T2

### A canonical tuning file names one specific on-chain program

`cvlr_inlining_anchor.txt:39` is an `#[inline]` directive whose regex names a particular program's
error enum and its module path. Two consequences. It is inert for every other project, which is
harmless; and a file presented as canonical carries the name of somebody's codebase, which is a
question about the file rather than about verification. Across the surveyed projects this is the
*project-specific* idiom, and it belongs in the per-package layer, which is exactly where the
template's own three-layer split says it should live.

Fix: move it to the package layer, or drop it.

Line number rather than the name because this repository is public — and this backend had *copied*
the line, name and all, into its own canonical layer, so the same name sat in this public repository
until it was replaced with the generic
`^.+ for anchor_lang::error::Error>::from$`. That generic form is not an invention: it is what the
three engagement projects carry in place of the named line, so the template's version is behind its
own users. The replacement is also strictly more useful, since the named line matches nothing on any
other program while the generic one matches every program's own error conversion.

---

## T3

### `[package.metadata.certora] sources` omits `Cargo.toml`

`.certora_sources` is what the report and the counterexample analyzer read, so a collected tree with
no manifest cannot be rebuilt. The public examples include it; the template does not. This one is
easy to miss because the job still ends VERIFIED.

Fix: `sources = ["Cargo.toml", "src/**/*.rs"]`.

Related, and separate: the prover's source collector **skips `.certora_internal`**. A project whose
build directory sits inside it uploads no Rust at all — measured as 7 `.rs` files from a plain path
versus 0 from under `.certora_internal` — and the job still ends VERIFIED either way. That is
arguably a fourth prover defect rather than a template one; it is recorded here because the two were
found together.

---

## T7

### Nothing points a new project at the Anchor fork it needs

The template is the recommended way to start a Solana spec, and it does not mention
`Certora/anchor`. A project scaffolded from it depends on crates.io `anchor-lang`, and the first rule
that calls a handler fails with [3006] — a message about pointer analysis, with no indication that a
fork exists or that every real Anchor verification uses one.

This is the defect that actually cost time here, and it is a template and documentation gap rather
than a technical one. Two things would close it: a `[patch.crates-io]` stanza in the template's
workspace manifest carrying the branch table, and a line in the README saying why.

Major because of the shape of the failure, not its difficulty: somebody hitting it has no path from
the symptom to the answer.

## T4

### `README` names files the template does not ship

The `README` refers to `solana_inlining.txt` and `solana_summaries.txt`. The shipped files are
`cvlr_inlining*.txt` and `cvlr_summaries*.txt`, so a reader following the README edits nothing and
gets no error.

---

## T5

### `certora/mod.rs` never declares `utils.rs`

The file ships and is never compiled.

---

## T6

### `[workspace.dependencies]` pins CVLR by hand

The template pins the CVLR line in the workspace manifest, so a project has two places that decide
what "current CVLR" means. Not a bug so much as a maintenance seam, and it dates: the pin is 0.4
while the current line is 0.6.

---

## T8

### A canonical summary is spelled for a `RawVec` symbol current toolchains no longer emit

`cvlr_summaries_core.txt` carries the one directive in the whole set whose comment describes the
dangling-pointer precondition that [3308] is about:

```
;;; - precondition: (*i64)(r1+0) is a Rust dangling pointer
;;; - post-condition: (*i64)(r1+0) points to new allocated memory (malloc)
#[type((*i64)(r1+0):ptr_heap)]
^alloc::raw_vec::RawVec<T,A>::reserve_for_push(_[0-9][0-9]*)*$
```

`reserve_for_push` is not defined in a program built with platform-tools v1.43. Read back with
`composer/cargo/symbols.py`, the alloc-related functions that *are* defined are
`RawVec<T,A>::grow_one`, `raw_vec::finish_grow`, `RawVec<T,A>::reserve::do_reserve_and_handle`,
`raw_vec::handle_error`, `raw_vec::capacity_overflow` and `alloc::handle_alloc_error`. Upstream Rust
renamed the push-growth path: `reserve_for_push` became `grow_one`. The sibling directive for
`do_reserve_and_handle` still matches.

So on a current toolchain the directive is inert, silently — which is P2's complaint from the other
side: a summary that matches nothing produces no diagnostic. Every project surveyed carries the same
stale pattern and none mentions `grow_one`, so this is inherited from the template rather than
anybody's local mistake, and it is not what separated our results from theirs.

Fix: add `grow_one` (and probably `finish_grow`) alongside the existing pattern rather than replacing
it, since older toolchains still emit the old name. More usefully, a way to *report* a directive that
binds to no symbol would have caught this the first time it went stale — `composer/cargo/symbols.py`
exists here for exactly that reason and could be pointed at the canonical files, not just at
author-written ones.

---

## T9

### The allocator directives are spelled for shim names current toolchains no longer emit

`cvlr_inlining_core.txt` never-inlines the allocator shims by their old names:

```
#[inline(never)] ^__rust_alloc$
#[inline(never)] ^__rust_dealloc$
#[inline(never)] ^__rust_alloc_zeroed$
#[inline(never)] ^__rg_alloc$
#[inline(never)] ^__rg_dealloc$
#[inline(never)] ^__rg_oom$
```

A program built with platform-tools v1.53 (rustc 1.89) defines `__rustc::__rust_alloc`,
`__rustc::__rust_dealloc`, `__rustc::__rust_realloc`, `__rustc::__rg_oom` and the `__rustc::__rdl_*`
functions behind them. None of the six patterns matches any of them, silently, as T8's does not. The
Prover's own recognizer catches two of these by name (P19), so most of the gap is covered by that.
But no directive covers `__rustc::__rust_realloc`, in a block headed "Rust memory allocation
functions".

**Fixed in AutoProver.** Every allocator directive accepts the prefix, `^(__rustc::)?__rust_alloc$`
and so on, and `__rust_realloc`, which the file never had, is added. On the Prover's master branch
the directives are redundant for the shims: since
[Certora/EVMVerifier#8777](https://github.com/Certora/EVMVerifier/pull/8777) the inliner leaves any
call it recognizes as an allocation, a free or a realloc uninlined, under either name, whatever the
tuning file says. The same `composer/cargo/symbols.py` check T8 suggests would have caught the stale
names.

The same rename reached the counterexample renderer: the Solana trace shape dropped allocator frames
named `__rust_alloc` and not `__rustc::__rust_alloc`, so a v1.53 build's traces were full of them.
That is fixed too (`SOLANA_TRACE` in `composer/prover/results.py`).

---

## C1

### `cvlr-solana` is bound to `solana-program` 2.2, so a program on the current SDK cannot be scaffolded at all

**Fixed: `cvlr-solana` 0.6.0 is published (2026-10-27).** It is on the split `solana-*` 3.x crates
and has both program models ([cvlr-solana#24](https://github.com/Certora/cvlr-solana/pull/24),
release commit `13bb381`). AutoProver's `SOLANA_V3` reference set pins it
([`reference.py`](../composer/spec/cvlr/reference.py)), so SDK 3 programs are scaffolded and run
([cvlr-sdk3-support.md](./cvlr-sdk3-support.md)).

What follows is the gap as 0.5.x and earlier leave it.

**Effect, on 0.5.x and earlier: every program on the Solana SDK 3.x line is refused before a
single rule is authored.** Not a degraded run or a silent misconfiguration —
[`_check_platform`](../composer/spec/cvlr/scaffold.py) returns `Blocked`, and a plan carrying one
applies nothing.

`cvlr-solana` 0.5.0 declares its platform dependency as:

```toml
[dependencies.solana-program]
version = "2.2"
```

Read from the registry checkout, not from the repository. **0.5.0 is the newest release on
crates.io** (published 2026-01-16; 0.4.5 the same day, 0.4.4 before that in April 2025). So there is
no published CVLR line to move *to*.

The refusal, from a scaffold dry run against `solana-program/stake` at `main`:

```
BLOCKED Cargo.toml: this project builds solana-account-info 3.1.1, but the CVLR releases the
reference set names are bound to solana-program 2.x (the last monolithic line) — and each
generation has its own AccountInfo type, so the pairing does not compile rather than merely
warning.
```

The gate is right to refuse. `solana-program` 2.2 re-exports `solana-account-info` **2.x**; a program
built against `solana-account-info` 3.1.1 has a different `AccountInfo` type, and handing one of its
accounts to a CVLR helper is a type error, not a version warning.

**This is not one project's problem.** Two live, maintained Solana Foundation programs were measured
and both are on the same generation:

| target | platform pins | outcome |
|---|---|---|
| `solana-program/stake` | `solana-account-info` 3.1.1 | `Blocked` |
| `solana-program/token-wrap` | `solana-account-info` 3.1.1, `solana-pubkey` 4.2.0, `solana-cpi` 3.1.0 | same `Blocked` |

It went unnoticed because every project in the development corpus is on `solana-program` 2.x or
1.18. Pointing the backend at a program somebody is still shipping is what surfaced it, and it will
refuse the next such target too.

**Distinct from T1, and not covered by its workaround.** T1 is about directives *spelled* for paths
that no longer define anything, and `composer/spec/cvlr/env_paths.py` fixes it at emit time by
respelling them — confirmed working here, twelve aliases in force on this target. Respelling a
directive is a text substitution. It cannot reconcile two incompatible `AccountInfo` types in one
dependency graph, which is a compile-time fact about the crates.

The fix is a `cvlr-solana` release line per platform generation, which is how
[`reference.py`](../composer/spec/cvlr/reference.py) models the world: `PlatformGeneration` exists
because a chain crate implies a generation, and `scaffold.select_generation` picks the reference set
whose platform the package links. Widening the existing pin would not have been enough: the identity
of `AccountInfo` comes from the crate that defines it, so one release cannot satisfy both
generations regardless of how the facade is pinned.

**What would resolve it**: publishing 0.6.0 (and 0.5.1) to crates.io, after which the reference set
drops the commits and nothing else changes.

---

## M1

### The manual's `cvlr_rules!` example puts a trailing comma after `bases: [...]`

The manual's parametric-rules example writes `cvlr_rules! { … bases: [a, b, c], }`. The macro arm is
`bases: [ $($base:ident),* $(,)? ]`, which accepts a trailing comma *inside* the brackets and not
after them, so the example fails to compile against every release.

Fix: drop the comma after the closing bracket.

## M2

### The manual types `cvlr_deserialize_nondet_accounts()` as `[AccountInfo; 8]`; it returns 16

The manual writes `let acc_infos: [AccountInfo; 8] = cvlr_deserialize_nondet_accounts();`. Both
`cvlr-solana` 0.5.0 and its development branch return a hard-coded `[AccountInfo<'a>; 16]`, so the
example is a type error. The research sub-agent caught the same disagreement at run time, between the
manual and the generated API reference, and named the manual stale
([cvlr-api-docs-plan.md](./cvlr-api-docs-plan.md) §8).

Fix: `[AccountInfo; 16]`, or let the type be inferred.
