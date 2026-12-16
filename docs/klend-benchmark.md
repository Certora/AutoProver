# Benchmarking the backend against klend's hand-written spec

A third benchmark for the CVLR backend, to answer a question the other two cannot: on a large
production program, how close does a generated spec get to one that experts wrote by hand?

The vault tutorial (`docs/autoprover-benchmark-2026-10-02.md`) has a hand-written spec, but it is small,
and it is the shape the corpus is made of. Stake (`docs/stake-benchmark.md`) was chosen to be distant
from the corpus, and it has no hand-written spec. klend has both size and a hand-written spec. The
measure is **parity**: does AutoProver state the properties the experts stated, prove them, and need
the same abstractions to do it?

**This is a public document.** It states only what Kamino and Certora have published about the
verification. Every fact about the hand-written spec below comes from the public sources listed at
the end. The checkout, the input commit, and any comparison against parts of the spec that have not
been published are kept in private notes, not here.

## The program

klend (Kamino Lend, [`Kamino-Finance/klend`](https://github.com/Kamino-Finance/klend)): an Anchor 0.29
lending program with 63 instructions and ~36k lines of program source. It has reserves with cToken
collateral, multi-asset obligations, liquidation and auto-deleverage, elevation groups, a withdraw
queue, borrow orders, and fixed-term borrowing with rollover. It is the largest target the backend
has been pointed at.

Its arithmetic is the main difficulty. Values are `Fraction`, a 128-bit fixed-point type from the
`fixed` crate. The interesting properties, solvency and share value, are nonlinear in it.

## The answer key

Certora formally verified Kamino Lend with the Certora Prover. Kamino lists the verification on its
[Formal Verification](https://kamino.com/docs/security/formal-verification) page and publishes the
[report](https://github.com/Kamino-Finance/audits/blob/main/kamino_lend_certora.pdf) (February 2025,
scope `programs/klend/src/*` at commit `5af6cfc`). The report states ten properties, each with its
rules, statuses and assumptions:

| | property |
|---|---|
| P-01 | A healthy account cannot become unhealthy by user operation |
| P-02 | An account with no collateral must have no borrows |
| P-03 | A healthy user cannot lose collateral |
| P-04 | Vault solvency: deposited and withdrawn liquidity cover a reserve's collateral shares |
| P-05 | Reserve solvency: a reserve's total assets cover its collateral shares |
| P-06 | The supply/collateral ratio decreases only on liquidation of bad debt (`socialize_loss`) |
| P-07 | Liquidations of healthy positions must revert |
| P-08 | Integrity of the flow of funds in liquidation |
| P-09 | Liquidation reduces LTV |
| P-10 | Liquidation is profitable |

P-01 to P-05 are inductive invariants. Each has a base case (for example `init_obligation`) and one
step rule per operation, so a single property appears as many rules.

The report also states the abstractions the verification needed. These are what the abstraction
grade below compares against:

- **`Fraction` approximated** by a narrower fixed-point type (`FixedU64<14>` in place of the
  128-bit, 60-fractional-bit original), for tractability, while still catching rounding errors.
- **Loops unrolled twice.** Obligations are bounded to two deposits and one borrow, and account
  vectors to size 2.
- **`calculate_liquidation` replaced** by one that returns arbitrary values (an over-approximation).
  The elevation-group debt trackers and `post_deposit_obligation_invariants` are replaced with
  empty functions. Asset-tier lookups return empty.

The report lists findings Kamino **acknowledged** rather than fixed. A generated counterexample at
one of those sites is a correct result, not a fixture bug.

**The answer key is older than the input.** The report covers code from February 2025, and the
input (below) is from mid-2026. Features added since then (borrow orders, the withdraw queue,
rollover) were reviewed in Certora's later
[audit reports](https://github.com/Kamino-Finance/audits), but those reports publish no formal
properties. In this document, those features are graded only as *properties outside the answer key*.

## The input

The input is unmodified klend: a development snapshot at program version 1.23.0, between public
releases 1.23.0 and 1.24.0. It is on `solana-program ~1.17.18`, Anchor 0.29 from crates.io, and
`fixed` 1.23.1, with Rust 1.74.1 per `rust-toolchain.toml`. It contains no verification code. Any
munge, mock or build change the Prover needs is AutoProver's to make.

**The design document** (`docs/klend-protocol.md` in the benchmark checkout, ~144 KB) is built only
from Kamino's own documentation. It has 15 pages of kamino.com/docs: borrowing concepts,
liquidations, fees and the interest-rate model, fixed rates and rollover, borrow orders, the
withdrawal queue and withdrawal caps, the reserve, risk and market parameter references, and the
glossary. It also has the repository's own `docs/liquidations.md`.

**The documentation must contain nothing from the verification, or the measurement is void.** The
following are excluded:

- kamino.com's *Formal Verification* page. It restates the proved invariants, the answer key's
  headline properties.
- kamino.com's *Security Audits* page.
- The published reports, and Certora's
  [blog post](https://www.certora.com/blog/securing-kamino-lending) on the verification.
- An earlier klend design document used by the Crucible runs. It is of unknown authorship.

The web pages were fetched on 2026-10-22, and the code is older than that. A generated property
about a feature the code does not have yet is a documentation-skew artifact, not an authoring
error.

## Platform support: klend needed a generation AutoProver did not have

AutoProver supports two platform generations, `solana-program` 2.x and the split 3.x crates
(`docs/cvlr-sdk3-support.md`). klend links `solana-program` 1.17. `select_generation` finds the
`solana-program` witness on the wrong major version, and the scaffold refuses the project with
*move the project to solana-program 2.2*. That is the right refusal, and it is not doable for klend.

The nearest CVLR line is `cvlr-solana` 0.4.x, which requires `solana-program ^1.18`. A probe
build established that this works: klend moved to 1.18, with `cvlr-solana` 0.4.5 on the shared
`cvlr` 0.6.1 core and the Anchor and `fixed` forks, builds with platform tools v1.53. The plan, and
the probe, are in `docs/cvlr-solana-1-18-support.md`. All three of what the benchmark needed are now
in place:

1. **A 1.18 generation in AutoProver** (G1–G5, G7 there), on `cvlr-solana` 0.4.6.
2. **A compile gate that can compile klend** (G6). No host toolchain can: from rustc 1.77 on, the
   `farms` dependency's account-size assertions fail on x86_64's `u128` alignment, and klend's own
   1.74.1 predates the lockfile format current cargo writes. The gate now checks the SBF target.
3. **A 1.17 → 1.18 move of the input.** A 1.17 program cannot be built with v1.53 at all
   (`solana-frozen-abi` 1.17 pins an `ahash` that current rustc rejects). This is a
   build-infrastructure change, not spec authoring. It is applied by hand as one labelled commit,
   and the results report that AutoProver was given it. The same commit takes out of the workspace
   a member that is not part of the program and depends on a git repository the public cannot
   read.

Whether the platform move is in scope for AutoProver, or a precondition given to it, makes these
different experiments, like stake's bincode question. **Decided: a precondition.**

**The 1.18 line has no SPL Token CPI mocks.** A token CPI left alone reaches
`invoke_signed_unchecked`, which the core summaries make opaque. Every property in the answer key is
about klend's own accounting, so that does not affect parity. A generated property about token
balances needs a munge that calls `cvlr-solana` 0.4's own token summaries in place of the CPI, and
it is triaged with the other properties outside the answer key.

## Run 1 (2026-10-22): the budget ran out before the answer key's ground

**Not gradable for parity.** No unit that covers P-01 to P-10 was authored. What the run did
produce, and why it stopped there, is below; the grading in the next section waits for a run that
reaches those units.

**Configuration.** `console-solana` on the input above (with the 1.18 precondition commit), the
design document as `system_doc`, a $600 run budget (`--budget-total 600`, no per-phase caps), a
cache namespace so the run can be resumed, and the defaults otherwise: 4 concurrent agents,
confined builds, both CVLR corpora.

**What it cost.** 8h49m wall clock. The run's own accounting reached the $600 limit; the per-call
log lines price to about $537, so they read about 10% low here.

| Phase | Wall clock | Spend (from the logs) |
|---|---|---|
| Start-up: two cold `cargo metadata` reads | ~10 min | — |
| System analysis | 20m | $7 |
| Property extraction, 13 components | ~2h | $145 |
| Property hoisting | 7m | (in extraction) |
| Formalization, 14 units | ~6.5h | ~$385 |

Analysis split the program into 13 components: market and reserve administration, fees, reserve
liquidity, refresh and oracle pricing, obligation lifecycle, collateral, borrowing, liquidations,
flash loans, fixed-rate orders and rollover, the withdrawal queue, and obligation self-service.
Extraction stated 196 properties. Hoisting moved 138 of them into a protocol-wide unit as 36
properties, 17 of them new. Preflight selected the 1.18 generation, scaffolded both forks, and
passed the SBF compile gate in 27s.

**What it produced.**

| Unit | Properties | Outcome | Rules |
|---|---|---|---|
| Protocol & Referral Fees | 12 | delivered | 15 |
| Reserve Admin & Lifecycle | 21 | delivered | 22 |
| Market Admin & Configuration | 15 | partial, unverified | 22 |
| Protocol invariants | 36 | partial, unverified | 16 |
| Reserve Liquidity Deposits & Withdrawals | 11 | partial, unverified | 4 |
| Reserve Refresh / Oracle Pricing | 9 | partial, unverified | 2 |
| The other 8 units, among them obligation lifecycle, collateral, borrowing and liquidations | 92 | started after the budget was spent | 0 |

The nearest the run came to the answer key is the protocol-wide unit's partial harness: deposit and
redeem accounting, exchange-rate preservation across fee withdrawals, flash-loan supply neutrality.
That is P-04 to P-06 territory, but unverified, so it is not graded.

**Why the budget ran out.**

- **Units were slow and expensive.** The four that ran first took 3.75 to 6 hours and $55 to $126
  each, against under an hour per unit on the vault tutorial. Prover jobs on klend often ran 20
  minutes or more.
- **The Prover crashed on 10 of 56 jobs**, each failing every rule the job carried. Eight were
  `TAC translation error: TACHeapAllocator ran out of memory of 32768 bytes` (two units), and two
  were `PointerDomain error: TODO(5): support sol_alloc_free` (two others). Both are internal
  Prover errors, reported to the author with the alert text, and each cost the author rounds
  routing around a code path rather than specifying it. What they are is below.
- **The queue is first-in, first-out, four at a time.** Formalization starts units in component
  order (the protocol-wide unit first) and starts the next only when one finishes. The answer-key
  units were seventh to tenth. They started after the pool was spent and ended at once, about $1
  each. A per-unit share of the budget, or an order the run can be given, would have spent the
  money where the measurement is.

**Also seen.** The Prover reported Anchor's account validation (`AccountLoader::try_accounts`,
`Signer::try_accounts`, `Sysvar::from_account_info`) as neither inlined nor summarized, so treated as
external. A rule that passes over a handler does not, by that, cover klend's account checks, and
grading a handler-level property has to say whether its answer depends on them.

**Infrastructure this run needed.** Cold `cargo metadata` of klend downloads about 1.5 GB (git
dependencies dominate) and took 435s, over the 300s limit preflight then had; the limit is now
900s. A confined run reads into a fresh per-run cargo home, so each run pays this download two or
three times at start-up.

### What the failures turned out to be (2026-10-23)

Investigated in the Prover's source, and recorded as upstream defects P16 to P19 and T9
(`docs/upstream-defects.md`).

- **The heap crash is a translation-time limit, not program memory.** The Prover gives each rule a
  32 KB bump allocator over allocation *sites* in the inlined program, frees nothing, and charges
  512 bytes for an allocation of unknown size. Every `msg!` or `xmsg!` with arguments is one of
  those, and klend's program has 435 logging calls, many of them formatted. One crashed job's sources, rebuilt and resubmitted, failed
  as submitted and succeeded with `-solanaHeapSize 262144`, in 3.5 minutes (P17).
  Since [EVMVerifier#8773](https://github.com/Certora/EVMVerifier/pull/8773), on the Prover's master
  branch, the overflowing rule's error names the option and a size to pass.
- **One rule's crash failed the whole job.** The translator's internal errors escape the per-rule
  error handling, so a single overflowing rule discarded every verdict in its unit (P16). That,
  more than the crash itself, is what made each failure expensive. Fixed on the Prover's master
  branch, which AutoProver's jobs run, by [EVMVerifier#8771](https://github.com/Certora/EVMVerifier/pull/8771).
- **`sol_alloc_free` is the allocator on a current toolchain.** rustc 1.89 renames the allocator
  shims under `__rustc::`, the Prover does not recognize the realloc one, and AutoProver's starting
  inlining file matches none of them. The exact trigger is not pinned (P18, P19, T9). The Prover's
  master branch models the syscall and recognizes the renamed shims
  ([EVMVerifier#8776](https://github.com/Certora/EVMVerifier/pull/8776),
  [EVMVerifier#8777](https://github.com/Certora/EVMVerifier/pull/8777)), and the inlining file now
  accepts the prefix.
- **With the heap fixed, the next walls are visible.** The resubmitted job's rules ran: 16 verified,
  7 violated (3 of them loop-unwinding checks at `loop_iter` 2), and 7 per-rule errors. Six of those
  are `[3001] access to an indeterminate stack location` in the `uint` crate under `Fraction`'s
  wide-integer arithmetic, and one asks for `-solanaStackSize 16384`.
- **The long jobs are probably AutoProver's own limits.** The submitted conf carries
  `global_timeout` 1500 and `smt_timeout` 6000, which the Prover turns into a 25-to-30-minute
  ceiling. Not yet investigated.

### What to try in AutoProver before the next run

Each of these is a change to AutoProver, not to the input, so the benchmark stays a measurement of
what AutoProver does with klend as published.

1. **Pass `-solanaHeapSize`** (262144 measured) in the backend's default prover args
   (`composer/spec/cvlr/conf.py`). It widens only the address range allocations are drawn from, so
   it costs no soundness, and it removed the crash outright. Done.
2. **Fix the allocator directives** in `cvlr_inlining_core.txt`: accept the `__rustc::` prefix and
   add `__rust_realloc` (T9). Done. The Prover's master branch keeps the analysis out of the System
   allocator by itself now, so the directives are a second line.
3. **Find out what the long jobs are.** Read the timed-out jobs' outputs for which rules hit the
   ceiling and why. Then decide whether the ceiling should move, whether those rules should be
   split, or whether the author should be told to restate them, before raising any limit. Now U40.
4. **Consider `-solanaStackSize 16384` as the default**, after checking it does not slow the vault
   and stake fixtures, since raising it changes the stack model for every target.
5. **Let a run order, or budget, its authoring units.** Formalization is first-in first-out, four at
   a time, and the pool is shared, so whatever comes first takes the budget. Either a per-unit share
   of the pool or an order the run can be given would put the money where the measurement is. For
   this benchmark the answer-key units would go first. That is a choice about where to spend, not a
   hint about what to find, so it does not touch what is measured. Now U39.
6. **Make logging free for the Prover where the author asks.** A verification-only edit that makes
   the program's logging macros expand to nothing removes every formatting allocation along with
   the strings it builds. With the heap raised it is no longer needed to avoid the crash, but it
   shrinks what the Prover translates, and it is a munge the editor can already make. Worth a
   recipe if the heap change alone leaves translation slow. Run 2b showed it is: now U38.
8. **Share the dependency cache between runs.** Every confined run downloads about 1.5 GB of
   klend's dependencies up to three times, roughly 7 minutes each time: package selection,
   preflight and the shared build tree each have their own cargo home. One home per run would
   remove two of those reads, and a cache shared between runs most of the third. Recorded as U35
   in [cvlr-todo.md](./cvlr-todo.md).

**Not on this list: the `Fraction` abstraction.** The `[3001]` errors are in exactly the arithmetic
the published report approximates with `FixedU64<14>`. Telling AutoProver to do that would hand it
the answer to grading criterion 4, whether it finds the seams the report names. If the next run
stalls on `[3001]`, that is the measurement, and it gets reported as one.

**Then: a second run, not a resumption of run 1.** The formalization phase has changed a great
deal since run 1, and a resume would restore run 1's partial drafts into the new harness layout. The
cache key does not see code changes, so nothing would refuse it. Instead, run 1's analysis and
extraction are written out with `--pin-to` (replayed from its cache, at no cost) and run 2 starts
at formalization from that file with `--properties`, on a fresh copy of the input and a new cache
namespace. The file keeps only the components the answer key's properties live in: obligation
lifecycle, collateral, borrowing and liquidations (P-01 to P-03, P-06 to P-10), and reserve
deposits and withdrawals (P-04, P-05). That is item 5 by selection rather than by a new option: it
chooses where to spend, not what to find. Hoisting runs again over those five, so the protocol-wide
unit is rebuilt from them.

## Run 2 (2026-10-28): stopped on a silent Prover gap

Started as planned above, with a $500 budget. Hoisting folded 59 of the five units' properties into
23 protocol-wide ones for about $1.50. The first four Prover jobs ran without the heap or allocator
crashes; the first finished in about two minutes. Each of the three that finished reported
`__lshrti3`, the u128 logical right shift, as neither inlined nor summarized. Its result is written through memory,
so the program's unsigned fixed-point arithmetic was being checked against values the call never
wrote, while the jobs succeeded (upstream defect P20). The run was stopped after about $47, before
any unit finished, because verdicts over that arithmetic would not have been gradable. P20 is fixed
on the Prover's master branch by
[EVMVerifier#8792](https://github.com/Certora/EVMVerifier/pull/8792). The next run is run 2 again,
with a new cache namespace.

## Run 2b (2026-10-29): stable, but not yet a measurement

The same plan, restarted after P20's fix. It ran 11h 50m and used the full $500.

- **The Prover held.** Of 87 jobs, 75 succeeded, 6 halted at the 30-minute ceiling, and 1 failed
  with no reason in its output. None crashed, against 10 of 56 crashes in run 1.
- **One unit of six was delivered**, reserve deposits and withdrawals: 16 rules, 13 verified, over a
  domain the author bounded (amounts below 2^32) because the full-width conversions timed out. Four
  units were cut by the budget as unverified partials. The liquidation unit started with $0.91, as the
  answer-key units did in run 1.
- **The delivered unit's three findings did not survive triage.** Each was a violated rule over a
  function below the handler, from a pre-state the program does not produce. None is a defect, and
  none matches a published one.
- **Prover time set the pace.** It came to 24 hours across 75 calls, and units spent most of their
  wall clock waiting.

The run was not resumed. More budget would buy more rules of the same shape. The next run waits on
what it showed to be missing, recorded in [cvlr-todo.md](./cvlr-todo.md):

- U36: checking a finding's pre-state for reachability;
- U37: a recipe for inductive invariants;
- U38: a switch that makes logging and error formatting inert;
- U39: per-unit budgets or a run order;
- U40: what the long Prover jobs are, with U32.

Nothing is graded against P-01 to P-10 yet.

## Run 3 pilot (2026-11-02): liquidations alone, delivered, but short of the answer key

Run 3 gives each answer-key unit a run of its own, with its own budget, rather than one shared pool
(the workaround for U39). The pilot is the liquidation unit, the one that started with about a
dollar in runs 1 and 2b. It replayed run 1's pinned analysis and extraction narrowed to that
component, on a fresh copy of the input, with a $150 budget. It was the first run with U32, U36,
U37 and the verdict classification of [#280](https://github.com/Certora/AutoProver/pull/280), and
the first on Claude Opus 5.5 rather than Opus 5.

- **Delivered.** 36 rules: 35 verified, and 1 marked as an expected failure. 22 of the 33 properties
  have rules; 11 were skipped with reasons. The judge accepted the unit after three rounds.
- **Cost.** 3h 52m wall clock and about $27 by the log's estimate, of which authoring took 3h 38m.
  Prover time was 2h 44m across 8 jobs of 9 to 25 minutes each, plus queue waits of up to 24
  minutes.
- **U32 at work.** One job reached the time limit. It returned the verdicts it had finished, and
  the author used them to plan a smaller next job.
- **U36 at work.** The one marked failure carries a pre-state the program can produce: reserve
  configurations that pass the program's own validation, then a price drop into the bad-debt
  region. Untriaged. In that region the liquidation bonus is not capped by the configured maximum
  bonus, which may be the design.
- **U42 found.** A skip recorded in the same step as a Prover run made that run's stamp stale, and
  the unchanged harness was submitted once more.

**None of P-07 to P-10 is covered.** Every skip that bears on them comes back to one place. The
functions that decide whether and how much an obligation can be liquidated timed out, even as rules
driving them alone in small jobs. The redeem path and the post-maturity ramp failed in translation
inside the program's 256-bit integer arithmetic. That is the wall U40 measured, and it is the one
the published report names its abstractions for: `calculate_liquidation` replaced by one that
returns arbitrary values, and a narrower `Fraction`. The next step is to tell the author when and
how to replace a whole subcomputation with a bounded stand-in, before the other answer-key units run.

## Run 3, liquidations again (2026-11-04): the stand-in guidance went unused

The same unit, input and budget as the pilot, run after the stand-in guidance (U43) landed. It
delivered again, and cost more.

| | Pilot (2026-11-02) | Rerun (2026-11-04) |
|---|---|---|
| Wall clock | 3h 52m | 5h 05m |
| Spend (log estimate) | about $27 | about $47 |
| Prover jobs | 8, 2h 44m | 15, 3h 11m |
| Rules | 36: 35 verified, 1 marked | 34, all verified |
| Properties skipped | 11 | 9 |

- **One more property proved.** The post-maturity ramp failed translation in the pilot. The author
  had the editor redirect the fixed-point helper it goes through to native integers in place of
  256-bit ones. By the author's account, the result is identical wherever the original returns.
- **Coverage is stated precisely.** For each property, the commentary separates what is proved, what
  was read from source and not proved, and what is assumed.
- **P-07 is still skipped.** The eligibility rules time out. The pilot's Prover statistics show why:
  the function inlines 25 copies of the 256-bit division, and four of its rules never left static
  analysis. The author guessed formatted logging instead, and spent an editor round trip on it (U38,
  U44). A stand-in cannot help here, because the decision is made from those divisions (U45).
- **P-08 and P-10 are still mostly skipped**, and this is where the guidance should have applied.
  The seized-versus-repaid bound is about `calculate_liquidation`'s own output, but the time goes to
  the eligibility function it calls first, whose result it only consumes. A stand-in for that callee
  was the move. The author read the callee's timeout as a reason to skip. The guidance now covers
  that case.
- **Handler-level rules were vacuous.** The Prover left the account validation of Anchor's
  `AccountLoader` external, so no `has_one`, signer or owner constraint in the unit is verified. The
  cause was ours: the inlining directive for `try_accounts` did not allow the numeric suffix the
  Prover gives a generic impl monomorphized more than once (U48). It is fixed.

The next liquidation run should wait for U44, and will be the first to exercise U48. P-07 waits on U45.

## Run 3, liquidations a third time (2026-11-05): faster and cheaper, with the same wall

The same unit, input and budget, run after U44 (where a timed-out rule stood), U42 (a skip no
longer stales a Prover stamp), U48 (account validation inlined) and the callee case of the stand-in
guidance. Counterexample analysis also worked for the first time on this benchmark: in the pilot
and the rerun, every analysis call failed on a malformed request.

| | Pilot (2026-11-02) | Rerun (2026-11-04) | Third (2026-11-05) |
|---|---|---|---|
| Wall clock | 3h 52m | 5h 05m | 2h 31m |
| Spend (log estimate) | about $27 | about $47 | about $30 |
| Prover jobs | 8, 2h 44m | 15, 3h 11m | 5, 1h 11m |
| Rules | 36: 35 verified, 1 marked | 34, all verified | 42: 40 verified, 2 marked |
| Properties skipped | 11 | 9 | 12 |

- **The stuck-rule lines were read.** The first job timed out on six rules, and the report said
  where each one stood: the deleveraging and close-factor rules spent 89 to 93% of their branching
  in the 256-bit division, and the three eligibility rules, stuck in static analysis in the pilot,
  reached the solver with path counts between 2^1063 and 2^1183. The author's skip reasons quote those figures. There was no editor round trip on
  logging, and the run needed a third of the rerun's Prover jobs.
- **A stand-in was tried where it applies, and replaced.** The floor on the liquidator's net
  proceeds only consumes the redeemed amount and the protocol fee. The author wrote `nondet()`
  stand-ins for both, constraining the fee only by the `max(fee, 1)` floor in its code. That did not
  clear the rule, because the 256-bit translation error sits in the caller itself, on both of its
  branches. The author then had the check extracted verbatim and proved it directly, which needs no
  stand-in. The delivered harness has three verbatim extractions and no stand-ins.
- **Two marked failures, both reachable, both untriaged.** The pilot's (in the bad-debt region the
  bonus is not capped by either reserve's maximum), and a new one: on the order path the bonus comes
  from the order's own range and is never capped by the reserves' maxima. The author notes that this
  property and the order-bonus property conflict on that path. Either may be the design.
- **Account validation now runs.** Two rules drive Anchor's `try_accounts` for the deleveraging and
  socialize-loss handlers and verify the owner and market bindings, which U48 had left external.
  The `has_one` binding on the liquidation handler's accounts hit a pointer-analysis error instead.
- **U42 did not come up.** No skip was recorded beside a Prover run, so all five runs submitted.

**P-07 to P-10 are where they were.** P-07 is skipped: the eligibility decision is made from the
divisions the stuck-rule lines point at. Of P-08, the debt write-down matching the reserve's
accounting and the floor on net proceeds are proved; that seized collateral stays within the
repaid value times one plus the bonus is not, because `calculate_liquidation` times out. Its
stuck-rule line puts 89% of the branching in the division and 7% in the close-factor computation,
not in one callee, so a callee stand-in would not have cleared it. The remaining liquidation
properties are blocked by the same division. That is U45, the narrower fixed-point type the
published report used, and it is the next lever for this unit.

## Runs 4 to 6 (2026-11-04 to 11-11): liquidations, prioritized and before/after

- **Run 4, the first prioritized run (U46).** The ranking chose the seized-collateral and bonus
  property. 15 rules, 13 verified and 2 marked as expected failures, both on the elevation-group
  bonus cap. About $34. Read from the code afterwards, both look like the design: the group's cap
  falls back to none when it exceeds either reserve's maximum, and the cap is then the larger of
  the two reserves' maxima. The author extracted `calculate_liquidation_amounts` into a function of its own
  rather than replace anything.
- **Runs 5 and 6: the recipes change (`docs/cvlr-prompt-recipes-plan.md` §8), before and after,
  twice.** In run 5 the after run delivered more (42 rules against 25), and in run 6 the two came
  out even (33 rules each). The author's system prompt shrank by about 30%, and recipes were pushed
  and fetched where their triggers occurred. Across the two pairs, the outcome difference is within
  the run-to-run spread. P-07 to P-10 stayed where run 3 left them.

## Runs 7 to 14 (2026-11-18 to 11-25): borrowing, and the arithmetic levers

These runs moved to the borrowing side, where P-01 and P-02 live, and were used to build and test
the editor kinds for klend's arithmetic. Each is written up where its lever is recorded, in
[cvlr-todo.md](./cvlr-todo.md): U45 for the narrow type, U60 for the rest.

- **Runs 7 and 8, the borrowing unit.** Run 7's `[3001]` translation errors turned out to be the
  program's own 256-bit integer, which the author had not redirected to a straight-line stand-in.
  Recipe K16 now says to; with it (run 8) the errors were gone and the rules timed out instead. The
  author declined `narrow_fixed` (K15) for the unit, because narrowing is unit-wide and would have
  voided its rounding-exact rules.
- **Runs 9 to 11, a valuation unit.** Narrowing `Fraction` did not help where the cost is in the
  program's `U256`, which works on the type's full-width encoding (run 9). Where it did help, the
  judge then rejected it: at 14 fractional bits the program's minimum position value reads as zero
  (run 10). No narrow width fits both that minimum and the program's largest price-ratio bound
  (run 11).
- **Runs 12 to 14: max LTV on borrow, at full precision.** Three new editor kinds made it
  tractable without narrowing: `exact_fixed` (the program's `Fraction`, with `*` and `/` each one
  exact native-integer operation, from `cvlr` 0.6.4), `native_muldiv` for the program's
  multiply-by-ratio helpers, and `mock_method` for single methods the rule only consumes. Run 14
  added a push of the lemma split (K17) on a timeout with few paths, and **verified the post-borrow
  maximum LTV for all three borrow sizes**, with no narrowing and no hand edits.

## Run 15 (2026-11-25): liquidations on all of it

The liquidation unit alone, with 23 properties from a fresh extraction, on everything above.
6h 06m, about $45 to $50, 10 Prover jobs. **53 rules: 49 verified, 4 marked as expected
failures.** 20 properties have rules, and all 20 name what their rules do not establish. 3 were
skipped. The author asked for `exact_fixed`, the `U256` redirect, `native_muldiv` on eight helpers
and one stand-in for a CPI. K17 was pushed, but the author split rules by case instead of into
lemmas. That symptom also fired on rules whose time was not in arithmetic, so the push now needs
nonlinear operations among the rule's paths
([#348](https://github.com/Certora/AutoProver/pull/348)).

- **P-07 is weaker, not absent.** Liquidation requires one of the enabled conditions: proved on
  the function that decides the liquidation reason and bonus, not on the handler. The
  order-execution reason is proved only with the other conditions disabled.
- **P-08 is weaker.** The books move by matching amounts (proved below the handler), and the
  protocol fee's bound and the liquidator's slippage bound are each proved in part. Token movements
  over CPIs are not modelled.
- **P-09 and P-10 are not established.** The bonus is proved at most one minus the no-borrow-factor
  LTV, below 99% LTV, which is the premise both need. Their core claims are about
  `calculate_liquidation`'s output, and it timed out at `2^104` to `2^183` paths with no function
  holding the time.
- **P-06 was stated and skipped.** The unit's own property (liquidity per cToken never decreases
  except on `socialize_loss`) covers every handler that writes a reserve, beyond one unit's reach.
- **Four marked failures, my triage.** One is likely the design: the bonus cap takes the larger
  of the two reserves' maxima, like the minimum bonus. One is real and low, and two are
  informational.

### `calculate_liquidation` by hand (2026-11-30 to 12-01)

Hand probes on the same input, run 15's edits, and the cloud Prover, to find what P-09 needs. The
published report replaced `calculate_liquidation` with one returning arbitrary values. Proving a
replacement that keeps P-09's meaning needs a lemma over the real function.

| Probe | Result |
|---|---|
| The lemma over the real function, its two parameter lookups stood in | `2^158`-`2^183` paths down to `2^20`; timed out, 0% proved; partial liquidation reachable |
| Value step: the debt's value scaled by one plus the bonus rounds down | verified, at full width and narrowed |
| Premise: the bonus bound implies debt times one plus the bonus is at most the collateral | verified |
| The amounts step: the program divides the value by the collateral's value, multiplies back, floors | timed out: at full width; with `narrow_fixed` (14 fractional bits); and with every amount below `2^25` |

The amounts step has 8 nonlinear operations on 24 paths and no memory traffic: the arithmetic
alone is the wall. The callee stand-ins and the split are now in K17. **P-09 and P-10 are a known
limit of this setup.**

## Run 16 (2026-12-01 to 12-02): the other answer-key units

Three units run in parallel from run 15's property set, each on its own $100 budget: reserve
deposits and redemptions (P-04, P-05), collateral (P-01 to P-03), and obligation management and
ownership transfer (P-02, P-03). On everything above, on Prover release 8.21.0: the Prover's master
branch failed every job on 2026-12-01, and the first attempt was discarded.

| | Supply | Collateral | Obligation |
|---|---|---|---|
| Wall clock | 5h 06m | 3h 56m | 9h 27m |
| Spend (log estimate) | about $25 to $30 | about $25 to $30 | about $45 to $50 |
| Prover jobs | 10 | 7 | 19 |
| Rules | 16: 15 verified, 1 marked | 31: 30 verified, 1 marked | 36: 35 verified, 1 marked |
| Properties with rules / skipped | 16 / 5 | 16 / 4 | 15 / 11 |

The obligation unit crashed once, when the author applied two of the editor's edits in one turn.
Each edit is a snapshot of the whole working tree, so the second would have undone the first. The
tools now refuse that ([#354](https://github.com/Certora/AutoProver/pull/354)), and the unit was
resumed.

- **Reserve solvency's rounding did not verify.** The rules that cToken minting rounds in the
  reserve's favour (`L·S ≥ c·T` on deposit, `p·S ≤ c·T` on redeem), and that the exchange rate never
  falls, timed out with the `U256` redirect and `native_muldiv` on the conversion helpers, and as
  lemmas over the pure conversion functions alone. What is proved is the recorded accounting: each
  deposit and redeem core moves the reserve's available liquidity and cToken supply by the amounts
  it charges and mints. The vault balances move over token CPIs, which are not modelled.
- **Collateral is proved below the handlers.** Withdrawal with debt needs the obligation within its
  maximum LTV beforehand; the deposit-and-withdraw flows do not raise LTV and stay below the
  liquidation LTV; no withdrawal leaves debt without collateral. Each is proved on the enforcement
  function, with the link to the handler's own values read from source. That the post-withdrawal
  debt stays within the remaining allowed value timed out. That only the owner can reduce
  collateral is enforced by Anchor account constraints, and was skipped.
- **Ownership transfer is proved in full for its own handlers.** Initiate, approve, accept and
  abort change only the owner, the pending owner and the transfer state, and the owner changes
  only by an approved acceptance. The other handlers that write an obligation were not reached:
  their cores need the program's 256-bit arithmetic. Every elevation-group property was skipped,
  because `request_elevation_group` stops the Prover with `[6002]` (a 4400-byte stack frame).
- **Three marked failures, my triage.** One is not a bug: the property over-generalized a check
  that only the combined deposit-and-withdraw flows need. One is the design, with a doc comment
  that says more than the code does. One is real, low to medium.

## Where it stands (2026-12-02)

Graded per property, as below. Every answer-key unit has now run since run 3.

| | property | grade | from |
|---|---|---|---|
| P-01 | A healthy account cannot become unhealthy by user operation | weaker: borrow, and withdraw below the handler | runs 12-14, 16 |
| P-02 | No collateral, no borrows | weaker: after borrow, and after withdraw below the handler | runs 12-13, 16 |
| P-03 | A healthy user cannot lose collateral | weaker: transfer handlers only; owner-only withdraw skipped | run 16 |
| P-04 | Vault solvency | weaker: recorded accounting, no vault balances | run 16 |
| P-05 | Reserve solvency | absent: rounding timed out | run 16 |
| P-06 | Supply/collateral ratio decreases only on `socialize_loss` | stated, skipped | run 15 |
| P-07 | Liquidating a healthy position reverts | weaker: below the handler | run 15 |
| P-08 | Integrity of the flow of funds in liquidation | weaker: no CPI token movements | run 15 |
| P-09 | Liquidation reduces LTV | absent: a known limit | run 15, probes |
| P-10 | Liquidation is profitable | absent: a known limit | run 15, probes |

**Abstractions (criterion 4).** The runs found all but one of the report's seams, by a different
route. Where the report narrowed `Fraction`, AutoProver keeps it at full width. Narrowing was tried and
refused because no width fits the program's constants. In its place, each `*` and `/` is one exact
native-integer operation, with the program's 256-bit integer redirected and its ratio helpers
computed natively. Run 15's loops run twice, as the report's do. Stand-ins replace single callees the
properties only consume. The one seam not found is replacing `calculate_liquidation` itself: no run
over-approximated it.

**Findings outside the answer key, by my triage.** Three are real, none above low to medium: one
at the edge of P-01 (runs 10 to 14), one in liquidation (run 15) and one in ownership transfer
(run 16). Their details are left out of this document.

**Next:** P-05's rounding and P-09 are the arithmetic wall, which none of the levers above moved.
The other gaps are reach rather than arithmetic: handlers whose cores need the 256-bit integer, the
token CPIs, `request_elevation_group`'s stack frame, and properties enforced by Anchor constraints.

## Grading it

Decided before the run, so the result stays falsifiable:

1. **Property coverage** against P-01 to P-10, scored per *property*, not per rule. The inductive
   properties expand into one rule per operation, so rule counts would let either spec win on
   bookkeeping. Each property gets one grade: **matched**, **weaker** (same intent, narrower: fewer
   operations, extra assumptions), **stronger**, or **absent**.
2. **Verdict agreement** on matched properties. The report records each one as verified, some
   after a fix. A generated counterexample on a matched property is a fixture or munge defect, a
   regression since February 2025, or an acknowledged finding. Triage says which.
3. **Non-vacuity.** Rules must clear `rule_sanity`. An abstraction whose contract is never checked
   counts against the generated spec, even if every rule over it passes.
4. **Abstractions.** Did the run find the seams the report names: narrowing or replacing
   `Fraction`, over-approximating `calculate_liquidation`, and bounding obligations and loops? Of
   everything here, this is the most informative measurement. It is stake's "does it find the
   bincode seam unprompted" question, on a target with a published answer.
5. **Properties outside the answer key**, including everything about the features added since
   February 2025. Triage each as real, vacuous, or wrong. They are neither credited nor penalized
   automatically. A real one with no counterpart in the answer key is the best result this
   benchmark can produce.
6. **Cost and wall-clock**, reported with the phase breakdown, as for stake.

The Crucible runs on klend (2026-08) are not a baseline. They used a different snapshot, a
different backend and a different design document.

## Public sources

- Kamino, [Formal Verification](https://kamino.com/docs/security/formal-verification) and
  [Security Audits](https://kamino.com/docs/security/audits).
- Certora, [Kamino Lending Security Assessment & Formal Verification Report](https://github.com/Kamino-Finance/audits/blob/main/kamino_lend_certora.pdf)
  (February 2025; also at [certora.com](https://certora.com/reports/kamino-lending-security-report)).
- Certora's later klend audit reports, `kamino_lend_certora_1.13.0.pdf` through `_1.17.0.pdf` in
  [`Kamino-Finance/audits`](https://github.com/Kamino-Finance/audits).
- Certora, [Securing Kamino Lending](https://www.certora.com/blog/securing-kamino-lending)
  (March 2025).
- klend's `security.txt` (`programs/klend/src/lib.rs`), which lists Certora among the auditors.
