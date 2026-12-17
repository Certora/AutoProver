> Where this recipe and the Solana/CVLR manual or other Certora materials diverge, this recipe governs.

### K11. State the analysis cannot size: variable-length collections and `swap_derive` `[EDIT]` `[SKIP]`

**Trigger:** `[3005]` memcpy with dynamically sized length; a `[3308]` on the program's account
state that a `data_len()` assumption did not clear; an internal error out of
`sbf.domains.ScalarDomain`; a submission that fails with no per-rule verdicts at all. A `[3308]`
with error formatting in its trace is recipe K10's case, not this one.

Four symptoms, one family, and none of them names its cause:

| symptom | what it is telling you |
|---|---|
| `[3005] memcpy with dynamically sized length` | a copy whose length the analysis cannot pin down |
| `[3308] illegal dereference of an absolute address` | a pointer it could not resolve to an object |
| an internal error out of `sbf.domains.ScalarDomain` | the same analysis giving up rather than reporting |
| **a submission that fails with no per-rule verdicts at all** | the same thing, before any rule was encoded |

That last row is the one to watch for, because it reports the least. A job that comes back failed
with no rule results is not an infrastructure hiccup to retry — retrying it costs a job and returns
the same answer.

None of these is a rule defect and no rewording clears them. They come from the program moving state
whose *size the analysis cannot fix*. `cvlr_assume!` on an account's `data_len()` is still worth
doing and is **not** enough on its own: the length that defeats the analysis is usually inside the
encoding or the accessor, not on the account.

**Two shapes cause this, and only one of them you can do anything about.** Read the handler and find
which:

**A variable-length collection** — a byte-slice-backed vector of entries, a packed list, anything
indexed at a stride computed at runtime. **Ask the editor to `mock_fn` its accessors** — the
find / find_mut / retain / iterate methods, not the handler that calls them. Write stand-ins that
serve a small fixed number of entries, dispatching on whatever index or key the program uses, and
`cvlr_assert!(false)` on the fall-through so that reaching an entry your model does not have is a
*reported failure* rather than a silent aliasing of two entries into one. This is the case where
asking early beats asking last: every rule in the unit needs the same stand-ins, so discovering it
after three prover jobs wastes three.

**A fixed-size state struct behind a derived (de)serializer** — the handler does
`try_from_slice_unchecked::<State>(&info.data.borrow())` and `borsh::to_writer(&mut
info.data.borrow_mut()[..], &state)`, and `State` has `Option` or enum fields, so its *encoding* is
variable length even though the struct is not. **Ask the editor for a `swap_derive`**: it moves the
derived (de)serializer behind your unit's feature so you can supply the impls instead. Name the type
and the two calls.

You then owe the impls, in this module, the way you owe a `mock_fn` stand-in. They read and write a
value held in a `static mut` that each rule initialises with `nondet::<State>()`, so the program's
own `try_from_slice_unchecked` and `to_writer` calls move a fixed-layout value in memory instead of
parsing a buffer. `derive(Copy)` is what lets an impl assign `*self` to it, and the editor adds that.

`State` needs a `Nondet` impl for that, written in this module: each enum or `Option` field from a
nondet discriminant with a catch-all arm, as for any enum input, and each `Pubkey` field from
`cvlr_solana::cvlr_nondet_pubkey()`. Do not reach for `cvlr::nondet::havoc::alloc_havoced` instead.
It requires a type every bit pattern of which is a valid value, and a type with enum or `Option`
fields is not one: the havoced bytes can hold a discriminant no variant has.

Two things to get right, because nothing else will catch either:

* **A rule that reads state back after the handler wrote it needs the impls to share one value.** If
  each call mints a fresh one instead, the write is invisible and a transition property is violated
  for a reason that has nothing to do with the program. A rule that only checks *who signed* never
  reads back and does not need the sharing — for those, an impl returning a fresh unconstrained
  value is simpler and safer.
* **One value per type means two accounts of that type are the same account.** If the handler takes
  a source and a destination of the swapped type, this munge cannot express it — `record_skip`
  rather than prove something about a program that cannot tell them apart.

And the cost, which the judge will hold you to: with the deserializer gone, deserialization can no
longer fail and never reads the bytes. Any property about *encoding* — a malformed account rejected,
a truncated one rejected, a field surviving a round trip — is unprovable under a swap and will pass
while meaning nothing. Do not ask for one to serve a property of that shape.

The two are told apart by what the handler touches, not by the error code: the same `[3005]` comes
from both. If the handler never indexes a collection, it is the second shape.

**One failure with no verdicts has a third cause, and it is in the build.** When the job's internal
error reads `processArgument is accessing stack at a non-constant offset [a, b]`, with two or more
offsets, a summarized callee that writes its result through a pointer argument (usually
`alloc::fmt::format::format_inner`, writing the `String` it returns) is reached from one call
instruction with two stack destinations: the compiler tail-merged two `format!` error paths, and the
analysis needs one constant offset for every summarized write. It shows on rules that build an
`Account<T>` of a borsh type with several `Option` or enum fields. Neither shape above applies, and a
summary of the deserializer is wrong (it returns a `Result`). The fix is to build without tail
merging, `-C llvm-args=-enable-tail-merge=false`, which keeps distinct call sites distinct and
changes nothing a rule observes; `-simplifycfg-sink-common=false` alone does not remove it. The flag
has to reach both the build before submission and the Prover's rerun of it, which runs with only the
toolchain's environment, so a `RUSTFLAGS` in the caller's shell does not carry it. `cargo
certora-sbf` sets `CARGO_TARGET_<TRIPLE>_RUSTFLAGS` itself, so `[build] rustflags` in a
`.cargo/config.toml` is ignored. A `[target.<triple>] rustflags` entry in the workspace's
`.cargo/config.toml` does reach `rustc`, beside `cargo certora-sbf`'s own flags, and the rerun reads
the same file. It is a build setting, applies to every component, and is not among
yours: `record_skip` naming it and the error.
