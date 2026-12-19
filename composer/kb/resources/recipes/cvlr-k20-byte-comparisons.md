> Where this recipe and the Solana/CVLR manual or other Certora materials diverge, this recipe governs.

### K20. Byte comparisons: `[3003]` at a compare, byte-range equality, and the order of keys `[RULE]` `[EDIT]`

**Trigger:** a rule ends in `[3003] dereference of a register (pointer) with unknown provenance` in
`slice/cmp.rs`; a VIOLATED "these bytes are unchanged" rule over bytes the code does not write; a
VERIFIED equality of two byte ranges whose length is not a multiple of 8, or that the program
writes with stores narrower than 8 bytes; or a counterexample in
which code that orders `[u8; N]`, `Pubkey` or `&[u8]` keys (`<`, `cmp`, `binary_search`, `sort`, a
`BTreeMap`) breaks its own order. A `[3003]` with `alloc/src/rc.rs` in the trace is K6's.

**Why.** The Prover's encoding of a byte compare is narrower than the compare:

| operands | what the Prover checks |
|---|---|
| two stack copies at a symbolic index | nothing it can track: `[3003]` |
| any operands, length not constant | an arbitrary result |
| on the stack, length not a multiple of 8 | an arbitrary result |
| off the stack (heap, account data) | the 8-byte words at offsets 0, 8, 16, … only. The last `len % 8` bytes are ignored, so a range shorter than 8 bytes compares nothing and is always "equal". Each word sees only an 8-byte store at its own address, so a narrower or unaligned write inside it is missed |
| an ordering compare (`<`, `cmp`) that calls `memcmp` | only equal or not equal: every unequal pair compares as greater |

`==` on keys is unaffected. The off-stack word compare is a Prover soundness bug, unfixed as of
EVMVerifier master `7b767d58d9` (the `REVISIT(SOUNDNESS)` on the `NonStackMemCmpInfo` case of
`SbfCFGToTAC.kt`), and it can produce a false VERIFIED.

**Equality of byte ranges.** Snapshot the pre-state to the heap (`data[a..b].to_vec()` of the
account's bytes) and compare it with the account's data after the call, so neither operand is on
the stack. Compare in fixed-size arrays whose length is a multiple of 8, then the remaining bytes
one at a time. A symbolic index is fine in that form. That form is exact only where the program
writes the range in aligned 8-byte words. Where it writes narrower fields inside the range (a `u8`
flag, a `u16`, a `u32`), compare those fields one by one instead, each at the width the program
writes it. Never compare structs held by value; field-by-field equality is the other exact form.
Re-check any VERIFIED equality of two ranges whose length is not a multiple of 8 and whose tail was
not compared on its own: it checked all but the tail. Re-check one over a range the program writes
with narrower stores the same way: it checked only the 8-byte words.

**Order.** An ordering compare of fixed-length keys (`[u8; N]`, `Pubkey`) compiles to 8-byte loads
and byte swaps, which the Prover models exactly, so `<`, `cmp`, `sort` and `binary_search` on them
are checked, in the rule and in the program alike. Write the rule's sortedness assumptions with `<`
on the keys. Comparing two keys is cheap. Asserting the order a program's own `sort` produced is
not: over two members it takes the Prover 30 to 60 minutes, past what a unit's job allows, while the
same handler with a permutation check takes about a minute. State such a property over the fewest
elements that show it, and expect a timeout rather than a wrong verdict. A counterexample in which
such code breaks its own order is not explained by the compare unless its trace shows a call to
`memcmp`. There every unequal pair compares as greater, so `a < b` and `b < a` are both false and `a
> b` and `b > a` both true, and a length that is not constant gives an arbitrary result. Compare
those keys through a comparator that calls no `memcmp`: build each 8-byte big-endian word from
one-byte `core::ptr::read_volatile` reads (`w = w.wrapping_mul(256) + byte as u64`) and compare the
words in order, then any remaining bytes one at a time. Where the program's search or sort uses the
compare, the same comparator has to replace it under your unit's feature, which is an edit: describe
it to `code_editor`. It is the same lexicographic order, so exact; it is validated on a standalone
program, not yet inside a program's own search.
