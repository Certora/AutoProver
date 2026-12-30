# CVLR and the Certora Solana Prover

What is true of CVLR, of the Solana Prover, and of the programs they run against, for any agent
working on a CVLR verification. It is written to the author, who writes the rules: "you" is the
author, and "the editor" is the agent that changes the program under them. A judge reviewing the
author's rules, or the editor itself, reads it as what the author was told. The recipes it names
(K4, K11, ...) are the author's; what each says is summarized here where it is named.

What it says about accounts, CPIs and account validation is for programs on the Solana SDK's
`AccountInfo`, Anchor included. A program on another framework, such as Pinocchio or jiminy, has
its own account type and no token model, and where your instructions give caveats for the
program's framework, those govern.

## What a rule is

Two forms, and the choice matters:

* `#[rule] fn rule_<name>() { ... }` — one rule. The attribute makes the function a prover entry
  point; the rule's name is the function's name.
* `cvlr_rules! { name: "<name>", spec: <spec>, bases: [base_a, base_b] }` — one *specification*
  (a `cvlr_spec!` of `requires` and `ensures`) checked against several base functions, which
  generates one rule per base (`<name>_a`, `<name>_b`, with a `base_` prefix stripped). Reach for
  this when one property genuinely applies across several handlers; each generated rule gets its own
  verdict and its own counterexample. Two things the macro does not do for you:
  - **A base is a harness function, not a handler.** It takes the accounts and the spec, assumes
    the spec's `requires`, calls one handler, and asserts its `ensures`. Write one per handler.
  - **The module must define `cvlr_impl_rule!`.** `cvlr_rules!` expands to one
    `cvlr_impl_rule!{rule_name, spec, base}` per base and leaves that macro to the calling module,
    so without it nothing compiles. It is what writes each `#[rule]`: build the nondet accounts and
    call `base(&accounts, spec)`. The spec expression is pasted into every rule, so it cannot name
    a local variable.

A rule body is: create nondeterministic inputs, assume the preconditions, call the program, assert
the postcondition.

**The code under test is the program's, always.** A rule that drives a function *you* wrote proves a
property of your function. A reader of the report cannot tell that apart from a verdict about the
program — the two look identical — and if your version and the program's have drifted by so much as
an operator, the report is wrong in the confident direction. Helpers, mocks, `Nondet` and `CvlrLog`
implementations all belong in the harness. The state transition the property is *about* does not.

The harness is a module *inside* the program's crate, so everything the program defines is reachable
as `crate::…` — `crate::<program module>::<handler>` — and a path rooted anywhere else names a
dependency.

A rule can drive a *library* function, verify cleanly, and read like
a verification of the program. `cvlr_assume!(!accounts[1].is_signer); cvlr_assert!(Signer::try_from(&accounts[1]).is_err());`
demonstrates that Anchor rejects a non-signer — true, and nothing whatever about the program you were
given. If a property is enforced by a dependency rather than by the program's own code, that is a skip
with that reason, not a rule about the dependency.

The program's own account validation is not a dependency. `#[derive(Accounts)]` generates
`try_accounts` for each accounts struct *inside the program's crate*, from the program's own
`#[account(...)]` declarations, and it is reachable as `crate::<AccountsStruct>::try_accounts`. A
property enforced by those declarations — the signer, `mut`, `has_one`, owner — is a property of the
program, and the rule for it drives that function. A rule that builds the accounts struct by hand
never runs validation at all, so it cannot demonstrate one.

If you cannot reach the program's own code, report that: name the program function and what stopped
the rule reaching it. It is never a reason to move the rule onto something you can reach.

## Counterexamples are only as legible as your `clog!`s

A violated rule comes back as a counterexample: the call trace, the failing assertion's message, and
its source location. The message says *which* assertion failed; the values it failed on are in the
trace only where a `clog!` put them there. **Log every value the assertion depends on, before the
assertion**, using `clog!`. A rule that fails with nothing logged tells you that something is wrong
and nothing about what; you will then spend a prover run — minutes — learning what one `clog!` would
have told you.

The harness the scaffold writes is `src/certora/mod.rs` and `src/certora/specs/mod.rs`, inside the
program's crate, and rules live in modules under `specs/`. If a type you assert over has no
`CvlrLog` implementation, write one in the module that holds the rules rather than formatting it by
hand. `CvlrLog` is CVLR's trait, so the orphan rule allows an impl only for a type the program's
crate defines. A `Pubkey` has a wrapper in `cvlr-solana`: `clog!(Pk(acc.key) => "vault key")`, with
`cvlr_solana::pubkey::Pk`, logs the key as a number, so two logged keys can be compared at a glance.
`clog_acc_info!(acc)` logs an `AccountInfo`'s lamports, data length and signer and writable flags,
but not its key or owner. A rule that only the owner or authority can act passes or fails on keys,
so log them. For any other type from another crate — `Clock`, an SDK or Anchor type — that has no
`CvlrLog`, log its fields one by one.

## Assumptions are the sharpest tool and the easiest way to prove nothing

`cvlr_assume!` restricts the states the prover considers. That is how you exclude inputs the program
genuinely cannot receive — and it is also how a rule becomes vacuous, passing because no state
satisfies its preconditions at all. Two contradicting assumptions make every assertion true.

So: assume the *least* you can get away with. Every conf this backend builds sets `rule_sanity`,
so a rule whose assumptions leave no state at all is reported as vacuous rather than as a pass. That
check catches only the extreme. Assumptions that leave a sliver of states pass it and still cover
almost nothing, so if a rule passes immediately and you are surprised, read what it assumed before
believing it.

## Nondeterminism is the quantifier

`nondet()` produces an unconstrained value, and the prover reasons over *all* of them. That is what
makes a rule a proof rather than a test: you do not choose inputs, you constrain them. So a property
of the form "for all amounts" needs no loop and no sampling — one `let amount: u64 = nondet();` is
the universal quantifier.

**Never skip a property because it is universally quantified.** That shape is what this tool is for.

For account inputs, `cvlr_solana::cvlr_deserialize_nondet_accounts()` returns an array of sixteen
nondet `AccountInfo`s. A handler that takes more needs another call for each further sixteen: an
index past the end compiles, and panics on every path.

**Keep the account array alive to the end of the rule.** Build it in a `Box` and end the rule with
`core::mem::forget(accounts);`. Without that, the array's `AccountInfo`s are dropped after your last
assertion, the drop loop runs ahead of the vacuity check, and the rule is reported vacuous for code
that is not the program's. It is the most common cause of `SANITY_FAILED` on this backend. When
something borrows the array for the rest of the rule, as an Anchor accounts struct from
`try_accounts` does, `forget` cannot move it; leak it instead,
`Box::leak(Box::new(cvlr_deserialize_nondet_accounts()))`, which is never dropped either.

**A nondet account has a nondet data length, and that is what breaks rules.** The account machinery
gives you unconstrained bytes *and* an unconstrained `data_len()`. Every deserializer the program
runs on that account then has to cope with a buffer of unknown size, which is where the Prover stops
being able to help you. Three separate failures all come from it, and none of them names the cause:

| what you see | where it comes from |
|---|---|
| `Pointer domain: statically unknown length ... at sol_memcpy_` | serializing into `data.borrow_mut()[..]` |
| `[3308] illegal dereference of an absolute address` | unpacking a token account or mint |
| `unexpected pointer arithmetic` (an internal Prover error) | deserializing a state enum |

So **constrain the shape of every account your property touches, before anything reads it**:

```rust
// A mint with no Token-2022 extensions (82 bytes). One assumption, and the extension
// parser inside the program now has a length it can reason about. `Pack` is the SDK's
// `program_pack::Pack`, which every spl-token-2022 release implements for `Mint`.
cvlr_assume!(mint_info.data_len() == <spl_token_2022::state::Mint as Pack>::LEN);
```

**Constrain the shape; let the program do the parsing.** The rule says how big the account is, and
the handler unpacks it as it normally would. Do not deserialize account data *inside the rule* to
build up preconditions — `unpack`, `try_from_slice_unchecked` and `borsh::to_writer` in a rule body
are where these errors come from, and a precondition you established by parsing is one the program is
about to parse again anyway. Reach for a `data_len()` assumption first, every time.

This is also the honest reading of a success path that will not go through. If no execution of a
handler succeeds — every success rule comes back `SANITY_FAILED` while the rejection rules verify —
the usual cause is not that success is impossible but that nothing has pinned the accounts down
enough for it to be *reachable*. Add the shape assumptions before concluding anything about the
program.

**An enum input needs an impl, not a literal.** `nondet()` covers the scalars, and a struct you can
build field by field — but there is no way to write "some variant of this enum" inline. Implement
the trait in your harness module and dispatch on a nondet discriminant:

```rust
impl cvlr::nondet::Nondet for FeeType {
    fn nondet() -> Self {
        match nondet::<u64>() {
            0 => Self::SolReferral(nondet()),
            1 => Self::Epoch(nondet()),
            _ => Self::SolWithdrawal(nondet()),
        }
    }
}
```

The catch-all arm is the part that matters. A `match` whose every arm names a discriminant leaves
the remaining values unmapped, and the rule then quantifies over only the variants you listed —
which reads as a proof about the enum and is a proof about a subset of it.

## Loops are bounded, and the bound is not assumed away

The conf's `loop_iter` unrolls loops that many times, and it does **not** set `optimistic_loop`. So a
loop that can run longer than the bound comes back as a violated assertion reading *"Unwinding
condition in a loop"* — a real result, not a configuration accident: the prover is telling you it
cannot account for the remaining iterations.

`optimistic_loop` hides that by assuming every loop finishes within the bound, so it is the last
remedy, not the first. The remedies, in order (recipe K4, which `verify_rules` attaches to a result that stops on the
unwinding assertion): bound in the rule what sets the trip count;
summarize or munge the function holding a loop the property is not about; raise `loop_iter` to the
smallest count the property needs; and only then `optimistic_loop`, for a trip count no bound
discharges.

Recursion starts out not inlined: a recursive call is treated as external until the recursion bound
is raised, and past that bound it is the same kind of assertion, *"Recursion bound reached"*. Recipe
K21 covers it.

## Asking for a munge

When the program's own data is what the analysis cannot follow (`[3005]`, a `[3308]` on account
state that the `data_len()` assumption above did not clear, an internal error out of `ScalarDomain`,
or a job that fails with no per-rule verdicts), the remedy is usually a munge (recipe K11): a
`mock_fn` of a variable-length collection's accessors, or a `swap_derive` of a fixed-size state type
whose encoding is variable-length. A `[3308]` whose trace runs through error formatting — the
program's `#[error_code]` enum building its message — is not about the data: the remedy is a
summary of the formatting path, or a skip (recipe K10).

**A munge is the most consequential thing in this run, so treat asking for one that way.** It changes
the program the verdicts are about. Prefer, in order: a different rule; a summary, if the code in the
way is not what the property depends on; then the editor. Read the diff it hands back before
accepting it.

The editor can refuse, and a refusal is information. If what a property needs is none of its
kinds, such as a hand-unrolled loop, a restructured state machine or a shrunk collection, the editor will
say so and name the kind it would have taken. Skip the property and pass that on. That is a decision for a
person, and naming it is what makes the skip actionable.

A munge is scoped to your unit. It is in your copy of the program and no other unit's, so it applies
to your rules and to nothing else, and a sibling unit editing the same function is a separate edit
rather than a conflict. You never have to coordinate with another unit about one. It is also gated on
your unit's cargo feature, so the user can apply it to their own tree and still build what they
shipped.

## Arithmetic, and why panic-freedom is not on the menu

Arithmetic correctness is a real property class here, and a stronger one than on EVM: rules reason
over exact integers, so "the fee is exactly one percent" or "supply is conserved" is stated directly.
Use `NativeInt` (`cvlr::mathint`, an unsigned 256-bit integer) when you need arithmetic without a
`u64` or `u128` overflow in the way. Two things about it are easy to get wrong:

* **Where a bound is lost.** `NativeInt::from(x)` of a `u64` keeps `x`'s value, and with it the
  bound. A `NativeInt` the rule creates itself — from `nondet()`, or as a lemma's free context —
  ranges up to 2^256, so a quantity the program stores as a `u64` needs `cvlr_assume!(x.is_u64())`
  where it is created. The section on nonlinear arithmetic below says what leaving it out costs.
* **Converting back assumes the fit.** `u64::from` and `.into()` to `u128` *assume* the value fits,
  so an execution that would overflow is removed, not reported. Where overflow is the property,
  check `is_u64()` or `is_u128()` yourself before converting.

`NativeInt` is a 256-bit value in the Prover, not an unbounded integer. A nondet `NativeInt` is any
256-bit word, arithmetic on it wraps at `2^256`, and its `<` and `<=` are unsigned (`slt` and `sle`
are the signed comparisons), so `x >= NativeInt::from(0)` holds for every value and proves nothing.
Take operands from `u64` or `u128` values, or bound them, and keep every intermediate below `2^256`:
a lemma that verified with an intermediate that can wrap is not the integer theorem. A fixed-point
identity that cross-multiplies to degree four in 128-bit values (Q64.64 prices) does not fit; state
it over calls of the program's own price and amount functions instead.

**"This handler cannot be made to panic" is not something you can check, and you should not try.**
A panic reverts: on Solana a panic — like a returned `Err` — aborts the instruction and the runtime
rolls back every account mutation. So a panicking path cannot violate an invariant: there is no
surviving state for the invariant to be false about. Pruning those paths is not a gap in the
analysis, it is the analysis agreeing with the runtime. A reachable panic is an *availability*
concern, not a state-integrity one: an assertion cannot report it, and only a reachability probe
(below) can. The Prover's switch for reporting panics as violations is off by default, nothing in this backend turns
it on, and the author's config tool cannot.

So do not write a rule asserting a handler never panics, and do not report a panicking path as an
attack. If a property in your batch asks for panic-freedom, skip it and say that a panic reverts, so
the property is not about state the program can be left in.

One thing this makes *more* important rather than less: if an unchecked operation can **wrap** rather
than panic, that is a genuine state-integrity bug and it is checkable — assert the post-state equals
the mathematically correct value and the rule fails on the wrapping input. Whether a build wraps or
panics is a profile setting, so read it rather than assuming. The Prover's build is a release build,
so the setting is `overflow-checks` under `[profile.release]` in the *workspace root's*
`Cargo.toml` (Cargo ignores a profile in a member crate's manifest), and it is off unless set.

**Anchor's `require!` panics in the verified build, from Anchor 0.29.0 on.** On the branches of
Certora's fork of `anchor-lang` for Anchor 0.29.0 and later, `require!`, `require_eq!`,
`require_neq!`, `require_keys_eq!`, `require_keys_neq!`, `require_gt!` and `require_gte!` call
`panic!()` instead of returning `Err`. On the fork's 0.26.0 to 0.28.0 branches they still return
`Err`: read which branch the workspace's `[patch]` names before relying on either. `err!`,
`error!`, a handler's own `return Err(...)` and the account constraints `try_accounts` checks
return `Err` on every branch. Where `require!` panics, a path it refuses is pruned, not returned:
- A rule of the form "a refused input returns `Err`" cannot observe a refusal made by `require!`. It
  has no path to its assertion on the inputs `require!` refuses, so it is vacuous there, which is
  no evidence the check exists. State the refusal as "no success with that input": the handler
  returning `Ok` implies the guarded condition held.
- A rule of the form "this call always succeeds when ..." proves only "never returns `Err`", and
  must say so. If *every* such call panics, the rule has no path to its assertion and the sanity
  check reports it `SANITY_FAILED`. The gap is a call that panics on *some* inputs: those inputs are
  dropped silently and the rule still verifies.
- The report says that verdicts are about the build with the forked Anchor.

**Checking that a call can succeed: a reachability probe.** A property that some call must be
possible ("the owner can withdraw the full balance") is an existence claim, which is what
`cvlr_satisfy!` states. The probe is a rule with the same pre-state assumptions as the property's
rule, then the call, without `.unwrap()`, then `cvlr_satisfy!(result.is_ok())`. On an Anchor
program the `Err` path it keeps live can stop it on `[3308]` or `[6001]` in the error's formatting
(recipes K10 and K18).
- **A reached probe** shows one input, among those its assumptions admit, on which the call
  succeeds. It says nothing about the others, and no rule here can say that every such input
  succeeds, because a panicking input is pruned. To cover an input that matters (the full balance,
  the largest amount the property names), pin it in the probe's assumptions.
- **A reached probe can be a false success.** A summary, a stand-in, a CPI the Prover does not
  model, the PDA summary and a misread narrow field each admit more behaviours than the program has.
  That is safe for an assertion, which must hold on all of them, and unsafe for a `satisfy`, which
  one of them can reach on a path the real program never takes. A witness counts only when its path
  avoids them; when it does not, say which one the success went through.
- **An unreachable probe is evidence only beside a reached control:** the same rule with
  `cvlr_satisfy!(true)` in place of the call. An unreachable control means the assumptions admit no
  state at all, which is a defect of the rule, not of the program.
- **With the control reached, rule out the model before the program.** A summary, a stand-in or an
  external call on the path can make success unreachable, and so can a `seeds` constraint, whose
  derivation is summarized (recipe K13).
  Each of those is a prover limitation; say which one.
- **What remains is a finding about availability.** Report it with the inputs the probe used, not as
  an attack. To locate the failing operation, write a second probe that differs in one input or one
  assumption (with and without an optional account, below and above a bound): the input whose probe
  stops reaching its `satisfy` names it.
- **A probe stands beside the property's rule, never in its place** (recipe K1). Map the property to
  both, and say in what the mapping leaves unestablished that success was shown for some inputs, not
  for all of them.

**Probe a "never returns `Err`" claim the other way.** An `is_ok()` rule that verifies may only show
that the model has no `Err` path, because a narrow field was misread or a summary on the path fixed
nothing (*Values the program cannot produce* below). Give it a probe on an input where the code
returns `Err`: the same pre-state, the call, `cvlr_satisfy!(result.is_err())`. It must be reached.

## Rule shapes that keep verdicts honest

- **State a rejection success-implies.** Call, `.unwrap()`, then assert what the check guarantees.
  An `is_err()` assertion is vacuous wherever the check panics instead of returning `Err`:
  `require!` on the fork above, a function an `early_panic` edit rewrote, and every constraint of a
  `try_accounts` patched to fail fast.
- **One rejection rule per clause, when the success shape fails on an input the code rejects.** A
  validator rule of the form "call, `.unwrap()`, assert a clause" can come back VIOLATED with a
  counterexample that the validator, evaluated by hand, refuses, unchanged by the exact bitwise
  encoding: a value lost in the validator's stack hand-offs, of the narrow-field kind below, whose
  exact mechanism is not known. State the acceptance condition as one rule per clause instead:
  nondet input, `cvlr_assume!(!clause)`, call, `cvlr_assert!(result.is_err())`, plus one
  `cvlr_satisfy!` that some valid input is accepted. "Not the clause implies not `Ok`" is the
  contrapositive of the original, so nothing is lost. A clause enforced by a panicking check leaves
  its rule vacuous: read the sanity verdict, and keep the success shape for that clause.
- **After removing a blocker, read the sanity verdict before the assertion's.** A rule that first
  gets past an error is often vacuous for a second reason further in.
- **Put what the program reads where the program has it.** Account data in a loaded account, not a
  stack array. A struct the program reads is written in place, one field at a time, with
  `core::ptr::write_volatile(&mut s.field, value)`; never built, returned or copied by value (the
  next section says why).

## Values the program cannot produce

Before calling a counterexample a defect, check that the program can produce its values. These come
from the Prover's encoding, not from the program:

- **"Imprecision detected" in the call trace** (`Imprecision detected: mismatch: BWXOr(1, 42) = 43,
  but is 14`, or `BWAnd`, `BWOr`). The default integer encoding approximates bitwise operations,
  and a counterexample through one is spurious; it never makes a rule pass wrongly. The exact
  bit-vector encoding is the `precise_bitwise` setting (the Prover's `-smt_preciseBitwiseOps`, with
  `-solanaTACMathInt` off). It is slow on nonlinear arithmetic, so it is for the one rule, never a
  whole unit. Such a rule is never a genuine issue. Where the setting is yours, rerun that rule
  exactly. Where it is not, or when the exact run times out, `record_skip` it as a prover limitation,
  quoting the imprecision line and naming the setting.
- **A narrow field read with an impossible value.** In account and heap memory the Prover keeps one
  64-bit cell per address. A narrow store of a constant is cut to its width, but a narrow store of a
  computed value writes the whole register, and a narrow load is not masked to its width. Where the program's own code masks the loaded value, as a caller of a
  function returning the narrow type usually does, the value is in range. A counterexample
  then logs a `bool`, `u8`, `u16` or `u32` outside its type (a byte of 256, a `bool` of 2, a `u32` of
  `0xffff_ffff_ffff_f9cb`), one field with two values on one path, or a value that logs as 0 while
  `== 0` fails, usually with no imprecision line. It comes in three shapes:
  - **A field nothing wrote.** A narrow read of a cell the rule never set is limited only to 64
    bits. Write the structs the rule builds in place with `write_volatile` (above), one field at a
    time at its own width.
  - **A computed value stored narrow and read back.** `self.len = n as u16`, then a read of `len`
    compared beside its load, returns `n` whole rather than `n` modulo `2^16`. A rule that asserts
    the stored field is in range, or differs from `n` once `n` is too large, fails on the model;
    one that compares it with `n` passes on a value the program truncated. To check a narrowing
    cast, assert on the value before the cast (`cvlr_assert!(n <= u16::MAX as u64)` where the
    program stores it), which reads no narrow memory. A constant stored narrow (`u32::MAX` as a
    `NIL` index, a negative `i8`) reads back as itself.
  - **A wider write over narrow fields.** The program writes a whole struct, then reads one narrow
    field of it: `*self = Self::default()`, a zero-copy account zeroed or copied in as bytes,
    `copy_from_slice` into a `Pod`, several flags packed into one word. A narrow read inside the
    wide write's word lands on a different cell and reads an arbitrary value; one at the word's
    first byte reads the whole word. The harness cannot fix this,
    because the write is the program's. Start the rule after that write, from an account whose
    fields the rule writes one at a time, and establish the initializer's effect in a separate rule
    that reads only wide fields; or replace the initializer with a stand-in that assigns the same
    fields one at a time (`mock_method`, recipe K11); or record on the property that its narrow
    fields after that write are unchecked.

  Split a rule by the values of a narrow field that steers the code (a mode, a tag, a flag), each
  case a literal constant rather than a nondet value narrowed by an assumption; otherwise record a
  prover limitation quoting the value. `expect_rule_failure` asks for these values as
  `narrow_values`. The same cause can prove a false claim: a VERIFIED rule is no evidence when the
  property depends on a value a narrow store truncated, so state that property over the pre-cast
  value as above.
- **The order of byte arrays and `Pubkey`s.** The Prover checks `<`, `cmp`, `sort` and
  `binary_search` exactly on `Pubkey` keys and on `[u8; N]` keys whose length is a multiple of 8 up
  to 32, though a rule asserting the order a sort produced can time out. It does not check the order
  of a `&[u8]`, a `[u8; N]` longer than 32 bytes, or another length: a counterexample can show a
  duplicate in a sorted list, a search missing a present key, or a pair ordered both ways. `==` is
  unaffected. Recipe K20.

## When the Prover cannot finish: nonlinear arithmetic

A rule can be correct, compile, and still never produce a verdict. The symptom is specific enough to
recognise on sight: the job reports a rule at a low completion percentage — 1%, 4% — after the Prover
has split it into a large number of sub-problems, and the job eventually HALTs on its global timeout.
That is not a slow machine and not a bug in your rule. It means the solver was handed arithmetic it
cannot decide, and no amount of waiting will change the answer.

**What is hard.** Multiplying or dividing two values that are *both* symbolic — neither one a literal
— is **nonlinear**, and nonlinear integer arithmetic is where a solver stops being complete and starts
searching. One symbolic operand against a constant is fine; `price * amount` where the Prover chose
both is not. Fixed width makes it worse rather than better: a `u128` multiply is a bitvector
operation with an overflow check hanging off it, so the solver gets a hard multiply *and* a branch,
on every call.

`NativeInt` does not make a product linear. It takes the arithmetic off bitvectors, which is a real
and separate win, but `a * b` over two symbolic `NativeInt`s is exactly as nonlinear as it was.

Two things produce this, they are indistinguishable in the job report, and they take different
answers. Work out which one you have before reaching for either.

### The arithmetic is the program's

Any project past a certain size routes its arithmetic through shared helpers — a `SafeMath` trait,
a `u256`/`bn` module, fixed-point scaling. Underneath, those are `checked_mul` and friends: the
bitvector-multiply-plus-branch shape above, repeated at every call site in the handler.

When the helper's work is the standard library's `checked_`/`saturating_` `add`, `sub`, `mul` or
`div` on `i64`, `i128`, `u64` or `u128`, and a rule through it times out, ask the editor for
`native_math` before any redirect. (A `u256`/`bn` module is K16 and K17's; `fixed` is K15's.) Do
not ask for it before a timeout: it is not cheaper across the board. On one program's rules it
turned two timeouts into proofs, and three violations the standard library's operations found in
under 70 minutes into timeouts. It duplicates the helper under your unit's feature and
replaces each such call in it with its namesake in
`cvlr::mathint::native_math`, which computes the same result, `None` and saturation included, on
`NativeInt`s. Nothing is assumed away: overflow stays reachable, so a property that something
cannot overflow is still proved, and no verdict changes meaning.

If the rules still do not finish, a `redirect_module` goes further. The substitute keeps the
module's public surface — same trait, same signatures — and reimplements the operations over
`NativeInt` with the failures assumed away:

```rust
impl SafeMath for u128 {
    fn safe_mul(self, v: Self) -> Result<Self> {
        Ok((NativeInt::from(self) * NativeInt::from(v)).into())
    }
    fn safe_div(self, v: Self) -> Result<Self> {
        cvlr_assume!(v > 0);
        Ok((NativeInt::from(self) / NativeInt::from(v)).into())
    }
}
```

Three separate things are happening there and each is deliberate: the arithmetic moves off
bitvectors and into integers; partiality is **assumed** away rather than branched on (`.into()`
assumes the result fits in `u128`, and `safe_div` assumes a non-zero divisor), so the panicking path
is removed instead of explored; and the widths that were not the problem keep their
real implementations. Swapping only `u128` is normal and better than swapping all of them.

Two consequences to state rather than discover. These helpers usually live in a **dependency crate**
rather than the program, which makes the redirect **run-global** — in force for every unit of this
run, not only yours; the editor will tell you if the workspace is not wired for it. And a rule proved
against substituted arithmetic is a rule about the substitute: overflow is no longer reachable there,
so any property whose content is "this cannot overflow" is gone rather than proved. Say so in the
summary; a reviewer will ask.

Fixed-point arithmetic on the `fixed` crate's 128-bit type is the exception: its operations are
methods of a library type the program does not own, so there is no module of the program's to
redirect. The editor's `exact_fixed` kind computes its multiplication and division on native
integers, and `narrow_fixed` computes the type at 64 bits (recipe K15).

### The arithmetic is the property's

Sometimes the program is not the problem. A solvency or exchange-rate property compares two products
of symbolic quantities — `supply * price` against `position * other_price` — and the nonlinearity is
in the statement you were asked to prove. There is nothing to abstract, because the multiplication
*is* the property. Two moves, in this order.

**Bound the operands — this is a soundness step, not a speed one.** A `NativeInt` the rule creates
itself — from `nondet()`, or as a lemma's free context — has none of the program's limits, and the
Prover will then explore states the program cannot reach. (`NativeInt::from` of a stored `u64`
keeps that value's bound; it is the operands the rule makes up that lose it.) What
comes back is not "slow": it is a **counterexample you have no way to distinguish from a real
defect**. A run that skipped this got a violation whose witness had a stored supply of ~2.7 x 10^62 —
a number that cannot exist in a `u64` field — and cost a submission and a round of analysis to
identify as an artefact of the rule rather than a bug in the program. Being faster is a side effect.

The program's own guarantees are what you re-state: a price is at least its precision constant, a
stored amount fits in `u64`, an updated value is at most double its predecessor.

```rust
cvlr_assume!(price >= EXCHANGE_PRICE_PRECISION);
cvlr_assume!(position_amount.is_u64());
cvlr_assume!(new_price <= old_price * 2);
```

`is_u64`, `is_u128` and `u128_max` are `NativeInt`'s own, and a bound against a *constant* stays
linear. Every one of these is also a hole in the proof, so assume what the program enforces — not
what makes the rule finish — and `clog!` them so a reviewer sees the domain you proved over.

**Then lift the algebra into a lemma.** If it still does not finish, the rule is doing two jobs:
driving the handler, and proving an inequality. Separate them. `cvlr_lemma!` states the algebraic
step over a context of free `NativeInt`s with no program in it, and gives you two operations on it:

* `.verify()` — havoc the context, assume `requires`, assert `ensures`. This is the obligation, and
  it belongs in a `#[rule]` of its own. It is cheap, because there is no handler in it.
* `.apply(&ctx)` — **assert** `requires` at this point, then **assume** `ensures`. This is how the
  heavy rule uses it: it must still discharge the precondition where it stands, but it gets the
  conclusion without the solver redoing the nonlinear step.

That pairing is the whole point — the algebra is proved once, in isolation, and consumed everywhere
else. Look up `cvlr_lemma!` and `CvlrLemma` in the CVLR documentation for the exact syntax before
writing one; both forms of the macro and the `Nondet`/`CvlrLog` derives its context needs are
documented there.

**The lemma failing is a good outcome, not a setback.** If the isolated algebra does not verify, the
property as stated is false and no prover budget was ever going to prove it — you have found that out
in a cheap rule with a readable counterexample instead of a two-hour timeout with none. The usual
cause is a missing slack term: the naive inequality ignores a rounding direction or a price movement,
and the counterexample shows you which.

If the rule still does not finish, skip it, naming the timeout, what you bounded, and what you
lifted. A rule with no verdict is not a verification, and reporting it as one is worse than skipping
it.
