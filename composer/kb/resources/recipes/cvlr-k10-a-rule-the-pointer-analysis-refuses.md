> Where this recipe and the Solana/CVLR manual or other Certora materials diverge, this recipe governs.

### K10. A rule the pointer analysis refuses `[SUMMARY]` `[EDIT]` `[RULE]` `[SKIP]`

**Trigger:** a rule ends in an error rather than a verdict, with `[3308]` illegal dereference of an
absolute address (most often a program's own `#[error_code]` enum formatting its `#[msg]` string) or
`[3006]` illegal store of a stack pointer, on a path the rule reaches. A `[3308]` whose trace is in
the program's account state rather than in formatting is recipe K11's case: first constrain the
account's `data_len()`, then see K11.

A `[3001]` access to an indeterminate stack location is not this recipe's: summaries do not clear
it. Read K16.

The pointer analysis reads every instruction the rule can reach before any loop is unrolled, and
stops at the first error, so another can be behind the one you remove. A loop bound or
`optimistic_loop` never clears one, and neither does a stand-in chosen at run time (a flag, a value
read from an account, a `static mut`, which starts arbitrary anyway): a branch the rule never takes
is still analysed. A stand-in hides code only when it is gated at compile time.

Work down these in order:

- **`summarize_for_prover(symbol_pattern, why, returns)`**, which tells the prover to replace that
  symbol with an unconstrained stand-in instead of analyzing it, at every call, including when it
  is one of your program's own functions. It invalidates the prover stamp. A directive matches
  *demangled symbols the build defines*, and `verify_rules` reports which of your directives
  matched **no symbol at all** — read that, it is the common failure. A small function of your
  program often has no symbol: the compiler inlined it into its callers, and no spelling of it
  exists to match. Aim at the nearest function out that still has one, often the library function
  one level out; the report names candidates. `returns` types what the function returns, `r0:num` for a scalar or a `Result`
  returned in the register.

  **Give up on this remedy after about three directives down one path.** If three directives that
  each matched a symbol have not moved the error, the code the prover objects to is most likely in
  a function the compiler inlined *into the handler itself*, and no summary short of the handler
  reaches it. Weaken or skip;
- **weaken the rule to a sub-property the prover can reach** — assume away the failing path if the
  program genuinely excludes it, or assert something strictly weaker, and say so;
- **skip the property** with the error code and what you tried.

A summary is the sharp tool here. The prover stops reasoning about what you summarize: the call
returns an unconstrained value and **writes nothing** beyond the locations its `returns` names —
every other store the real function makes, to its arguments, to account data, to anything
reachable, is dropped. Even a named location is written only when it is on the stack: a number the
summary types off the stack (in a `Box`, a heap struct, account data) keeps the value it had before
the call, so a rule over it reads the stale value. So summarizing the code a
property is *about* can give you a rule that passes having checked nothing, with no trace in the
harness: state the function should have changed keeps its old value, and an assertion that it is
unchanged, or still within bounds, holds trivially. Summarize the formatting path, never the
handler, never a function that writes state you assert over, and never one whose result you assert
over.

**Never summarize a function that returns an enum, a `Result` or an `Option`.** The type lines can
say only that a word is a number, never which number, so the discriminant the stand-in returns is
any value — and a `Result` often keeps its `Ok` in a spare value of the error's own tag. Measured on
an Anchor program: a summary of its `From<ErrorEnum> for anchor_lang::error::Error` cleared the
[3308], and an overflow then came back from the handler as `Ok` with the balance unchanged.

**For a program's `#[error_code]` enum, summarize `to_string`.** The generated
`From<Enum> for anchor_lang::error::Error` formats the message through the enum's `Display`, which
calls `to_string` (`^<T as alloc::string::SpecToString>::spec_to_string$`). That summary, with
the `String`'s words typed, cleared the [3308] with every rule verified on an
Anchor program. The enum's own `name()`, a `match` with one `to_string` per variant that Anchor
generates as a method on the enum wherever it is defined, is the other allocation. A summary
reaches it only where it kept a symbol: the compiler often inlines it at every error site, and
then no directive matches. When the report lists its symbol among the candidates, summarize it too,
under the enum's full path, which follows the module the enum is in, not a fixed `error` module:

```text
^my_program::errors::ErrorCode::name$
```

(`^my_program::ErrorCode::name$` for an enum in `lib.rs`).

**A `String` or `Vec` is three words, and their order depends on the toolchain:** a pointer, a
capacity and a length, as `{ptr, cap, len}` on older ones and `{cap, ptr, len}` on recent platform
tools. Type the pointer `ptr_heap`: on a recent toolchain, `(*i64)(r1+8):ptr_heap`.
`summarize_for_prover` takes that one location as its `returns`. Where you write the summaries
file yourself, you may also type the other two words `num`: `(*i64)(r1+0):num` and
`(*i64)(r1+16):num`. On platform tools v1.53 the `to_string` summary cleared the [3308] with the
pointer typed at either offset, so a summary that matched its symbol and cleared nothing is not
explained by the order alone.

**Other shapes of `[3308]`.**

* **At `sol_memcpy_` in `to_vec`, `to_owned` or `String::from`**, with address `1` or an address
  "unknown statically". An empty `Vec` holds a placeholder pointer, and the analysis refuses a copy
  through it when it cannot see the length is zero; or the source is one of more string constants
  than it tracks (the `name()` above). Find the caller from the last `from:` line. If it builds a
  value no rule reads (a name, a log line, CPI instruction data), summarize the caller. If its
  outcome matters but its decoding does not, such as a program function that reads the
  instructions sysvar through `load_instruction_at_checked`, a stand-in for that function that keeps
  its cheap checks and returns an arbitrary `Ok` or `Err` (K8) proves the property for every outcome
  of the real check and nothing about the check.
* **After a `Vec` grows**, with the growth step (`alloc::raw_vec::RawVec<T,A>::grow_one`,
  `RawVecInner<A>::reserve::do_reserve_and_handle`) among the functions treated as external.
  The buffer keeps the empty `Vec`'s placeholder pointer. The starting summaries already type the
  pointer for `RawVec<T,A>::grow_one`, `RawVecInner<A>::grow_one` and
  `RawVecInner<A>::reserve::do_reserve_and_handle`. A `RawVec` is `{cap, ptr}`, so the pointer is
  `(*i64)(r1+8)`. A growth step the job still lists as external has another name in your build:
  summarize that name the same way. Type only the pointer. For a `Vec` on the stack the summary is
  a post-state: after the call returns it replaces that word with a fresh heap pointer. It does not
  check the old pointer and it does not copy the old buffer, and the capacity keeps the value it had
  on entry. For a `Vec` held off the stack (inside a `Box`, a heap struct, account data) it does
  not replace the word: it assumes the word already holds the fresh heap address. An empty `Vec`'s
  placeholder pointer never does, so every path that grows it is infeasible and the rule is
  vacuous. Pre-size such a `Vec`, as the end of this item says. Typing
  the capacity, at `(*i64)(r1+0)`, havocs it for a `Vec` on the stack, and that includes the
  sentinel `0x8000000000000000`. Off the stack it leaves the capacity as it was.
  `Result<Vec<_>, _>` and `Option<Vec<_>>` use that sentinel in the capacity word as the `Err` or
  `None` tag; the payload sits at offset 8. A havoced capacity can make a correct result read back
  as `Err`. Assert on the contents only. A rule that reads `capacity()` sees the pre-grow value.
  Or have the `Vec` pre-sized where it is built (`Vec::with_capacity` of a bound the code never
  exceeds) so the growth step is never reached, which is exact.
* **"Unknown statically" at a load from a constant table** (`TABLE[i]` in read-only data, such as a
  decimal library's powers of ten). The analysis types the computed address as a number. No summary
  or setting clears it: the operations that index the table need an exact replacement over
  `NativeInt` (K16's shape), or skip.

**Shapes of `[3006]`.** The analysis forbids a pointer from the heap into the stack.

* **A generated CPI client builder** (`*CpiBuilder::new` and its setters box references to
  `AccountInfo`s held on the stack). Take the CPI out from under the handler with a recording
  stand-in for the program function that builds and invokes it (K6): properties about the CPI's
  arguments stay checkable, its effects are not modelled either way.
* **`filter().collect::<Vec<&T>>()` over data the rule built on the stack** (`stack is escaping ...
  into Heap`). Pass what the program passes: load the account it loads, constrain its fields, and
  call with a slice of the account's own data.
* **A rule that moves into a `Box` a value holding references to its own stack locals** (an accounts
  struct). Keep that value on the stack.
