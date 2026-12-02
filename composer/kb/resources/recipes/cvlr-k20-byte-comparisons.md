> Where this recipe and the Solana/CVLR manual or other Certora materials diverge, this recipe governs.

### K20. Byte comparisons: `[3003]` at a compare, byte-range equality, and the order of keys `[RULE]` `[EDIT]`

**Trigger:** a rule ends in `[3003] dereference of a register (pointer) with unknown provenance` in
`slice/cmp.rs`; a VIOLATED "these bytes are unchanged" rule over bytes the code does not write; a
VERIFIED equality of two byte ranges whose length is not a multiple of 8; or a counterexample in
which code that orders `[u8; N]`, `Pubkey` or `&[u8]` keys (`<`, `cmp`, `binary_search`, `sort`, a
`BTreeMap`) breaks its own order. A `[3003]` with `alloc/src/rc.rs` in the trace is K6's.

**Why.** The Prover's encoding of a byte compare is narrower than the compare:

| operands | what the Prover checks |
|---|---|
| two stack copies at a symbolic index | nothing it can track: `[3003]` |
| on the stack, length not a multiple of 8, or not constant | an arbitrary result |
| off the stack (heap, account data) | `len / 8` whole words: the last `len % 8` bytes are ignored, and a range shorter than 8 bytes compares nothing and is always "equal" |
| an ordering compare (`<`, `cmp`) | byte swaps the Prover leaves unconstrained, and a `memcmp` it does not expand returns only equal or not equal |

`==` on keys is unaffected. The off-stack tail and the unmasked narrow loads are Prover soundness
bugs, reported upstream, and both can produce a false VERIFIED.

**Equality of byte ranges.** Snapshot the pre-state to the heap (`data[a..b].to_vec()` of the
account's bytes) and compare it with the account's data after the call, so neither operand is on
the stack. Compare in fixed-size arrays whose length is a multiple of 8, then the remaining bytes
one at a time. A symbolic index is fine in that form. Never compare structs held by value;
field-by-field equality is the other exact form. Re-check any VERIFIED equality of two ranges whose
length is not a multiple of 8 and whose tail was not compared on its own: it checked all but the
tail.

**Order.** Compare through a comparator without byte swaps: build each 8-byte big-endian word from
one-byte `core::ptr::read_volatile` reads (`w = w.wrapping_mul(256) + byte as u64`) and compare the
words in order. Use it for the rule's own sortedness assumptions. Where the program's search or sort
uses the compare, the same comparator has to replace it under your unit's feature, which is an edit:
describe it to `code_editor`. It is the same lexicographic order, so exact; it is validated on a
standalone program, not yet inside a program's own search.
