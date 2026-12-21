> Where this recipe and the Solana/CVLR manual or other Certora materials diverge, this recipe governs.

### K20. Byte comparisons: `[3003]` at a compare, byte-range equality, and the order of keys `[RULE]` `[EDIT]` `[SKIP]`

**Trigger:** a rule ends in `[3003] dereference of a register (pointer) with unknown provenance` in
`slice/cmp.rs`; a VIOLATED "these bytes are unchanged" rule over bytes the code does not write; a
VERIFIED equality of two byte ranges whose length is not a multiple of 8, or that the program writes
with stores narrower than 8 bytes; or a counterexample in which code that orders `[u8; N]`, `Pubkey`
or `&[u8]` keys (`<`, `cmp`, `binary_search`, `sort`) breaks its own order; or a rule asserting the
order a `sort` produced times out. A `[3003]` with `alloc/src/rc.rs` in the trace is K6's.

**Why.** The Prover's encoding of a byte compare is narrower than the compare:

| operands | what the Prover checks |
|---|---|
| two stack copies at a symbolic index | nothing it can track: `[3003]` |
| any operands, length not constant | an arbitrary result |
| on the stack, length not a multiple of 8 | an arbitrary result |
| off the stack (heap, account data) | the 8-byte words at offsets 0, 8, 16, … only. The last `len % 8` bytes are ignored, so a range shorter than 8 bytes compares nothing and is always "equal". Each word sees only an 8-byte store at its own address, so a narrower or unaligned write inside it is missed |
| an ordering compare through `memcmp` (a `&[u8]`, or a `[u8; N]` longer than 32 bytes) | the rows above, applied to its operands: an arbitrary order where they say arbitrary, otherwise only equal or not equal, with every unequal pair comparing as greater |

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

**Order.** `<`, `cmp`, `sort` and `binary_search` on `Pubkey` keys, and on `[u8; N]` keys whose
length is a multiple of 8 up to 32, compile to 8-byte loads and byte swaps, which the Prover models
exactly, in the rule and in the program alike. Write the rule's sortedness assumptions on such keys
with `<`. A counterexample in which code ordering them breaks its own order is not explained by the
compare. The order of any other byte key is not checked. A `&[u8]` and a `[u8; N]` longer than 32
bytes compare through `memcmp` (the last row above), and another length up to 32 compiles to
narrower or overlapping loads the Prover does not track. A call to `memcmp` does not appear in a
counterexample's trace, so tell these cases apart by the key's type.

Compare those other keys through a comparator of 8-byte words: read each aligned 8-byte chunk with
`u64::from_be_bytes` and compare the chunks in order. It is the same lexicographic order, and it
compiles to the byte swaps the Prover models exactly. It is validated on standalone 64-byte keys,
not yet inside a program's own search, and not for a length that is not a multiple of 8. Where the
program's search or sort uses the compare, the same comparator has to replace it under your unit's
feature, which is an edit: describe it to `code_editor`.

Comparing two keys is cheap. Asserting the order a program's own `sort` produced is not: on one
handler that sorts two `Pubkey` keys, that assertion took the Prover 30 to 60 minutes, past what a
unit's job allows, while checking that the same output is a permutation of the input took about a
minute. Assert the order in a rule of its own, over the fewest elements that show it. If it still
times out, that is K8's timeout, and a `record_skip` should say so, not that the compare is
imprecise. A `sort` of more than 20 elements is not inlined and leaves the slice arbitrary, so its
order is not checked at all.
