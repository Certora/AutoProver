> Where this recipe and the Solana/CVLR manual or other Certora materials diverge, this recipe governs.

### K18. The heap bound: `[6001]` `[SUMMARY]` `[CONF]`

**Trigger:** a rule ends in `[6001] Heap allocations in this rule reached N bytes, exceeding the
bound`. It comes most often on a rule that keeps an `Err` path live (an `is_ok()` assertion, a
`cvlr_satisfy!(result.is_err())` probe, a `Result` not unwrapped) or drives a long handler.

**Why.** The Prover gives the heap a fixed size and charges every allocation site of the inlined
rule against it, freeing nothing; a site whose size the analysis does not know costs 512 bytes. On
an Anchor program the error construction dominates: the `#[error_code]` enum's `name()` is a `match`
with one `to_string` per variant, inlined at every error site of the handler. On one program, 510 of
the charged sites were its arms.

**In order:**

1. **Summarize the string builders no rule reads**, as K10 says: `to_string`, and the error enum's
   `name()` where it kept a symbol. That removes their allocation sites.
2. **When the error stays,** the allocations are in code the compiler inlined, such as `name()` at
   every error site or the generated `From<Enum> for Error`, which must not be summarized because it
   returns an enum. The remedy is a larger heap, the `heap_size` setting (`-solanaHeapSize`). The
   size in the message is a lower bound, because translation stops at the first allocation past the
   bound: use the size the error's help names (the next power of two), and expect that the rule may
   need another round. The conf this backend builds already sets 1 MB for every unit. It is sound: only the heap's address range
   grows, and a rule over the bound gets this error rather than a weaker proof. A larger heap makes
   the rule slower, so raise it for the rules that need it. The setting is not one of yours:
   `record_skip` naming it and the size the help named.

Do not reshape the rule to dodge the bound. An `is_ok()` rule restated with `.unwrap()` is a
different property (K1, and the shape rules in *CVLR and the Certora Solana Prover*).
