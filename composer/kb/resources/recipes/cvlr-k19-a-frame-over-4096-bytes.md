> Where this recipe and the Solana/CVLR manual or other Certora materials diverge, this recipe governs.

### K19. A function that uses more stack than its 4096-byte frame: `[6002]`, `[6003]`, `[6000]` `[RULE]` `[EDIT]` `[SKIP]`

**Trigger:** `[6002] Function "<symbol>" uses at least N bytes of stack, more than the 4096-byte
frame it was compiled for, and it passes arguments on the stack`. The build log says it first, for
free: `overflows the maximum allowed frame space` and `A function call in method ... overwrites
values in the frame`, on the same symbol. The function can be any of the program's own (klend's
`request_elevation_group` uses 4400 bytes) or an accounts struct's generated `try_accounts`.

Or the same message without the last clause, as `[6003]`: the function passes no arguments on the
stack. A Prover with EVMVerifier #8891, which is newer than release 8.21.0, gives it only when the
run's stack is larger than 4096 bytes, as this run's is, and only as a warning, with every rule
still checked. Nothing is overwritten. Only the
caveat about the private stack, below, applies: say it in the report next to the rules that reach
the function, and act on the frame only as the rest of this recipe says.

Or a rule ends in `[6000] Current stack size is 8192 and stack offset exceeded max offset by N`: a
function uses more stack than even the run's 8192 bytes, and the rule was not encoded. Its help
suggests a larger `-solanaStackSize`; that setting is not one of yours. The remedies are the ones
at the end of this recipe: start below the function, split it, or skip, citing the `[6000]`.

**Why.** A call with more than five arguments stores the extra ones at the bottom of the compiled
frame, from `r10 - 4096` up. A function whose locals reach below that overwrites some of them with
those arguments. That is undefined behaviour on chain as well, so it belongs in the report.

**Which Prover you have decides what `[6002]` does.** It arrives one of two ways:

* **As a warning, for the job as a whole, with every rule still checked.** This is a Prover with
  EVMVerifier #8878, which is newer than release 8.21.0. The run's configuration already sets a
  stack of 8192 bytes, so a frame up to that size is analysed, and the overwritten locals are overwritten in the analysis as the compiled code does it.
  Read the verdicts as usual, with one caveat. The stack this function uses below `r10 - 4096` is
  private to it in the Prover, while on chain it is the caller's frame or unmapped, so a verdict that
  depends on those locals may not hold on chain. Say so in the report, next to the rules that reach
  the function. The frame is not the cause of a verdict by itself: a timeout or a `[3001]` after the
  warning has its own recipe.
* **As the rule's error, `ERROR` with `[6002]`.** This is release 8.21.0 and earlier, from
  EVMVerifier #8851, and the rule was not encoded at all. No stack-size setting changes that and no rule-side rewrite does.

**Act on the frame only when it breaks the analysis or the rule.** Under the warning, the overwritten
locals point at the frame when a rule that reaches the function then fails to encode, for example
with `PointerDomain error: cannot redirect nodes that might represent the program stack`, or fails in
a way the code does not explain. Under the error, every rule that reaches the function is blocked.
Either way, in this order:

* **Start the rule below the function (K7)**, at the program's own function that does the work,
  when the property does not need the large function's own code.
* **Split the function (the editor's extraction kind)**, so that the large locals live in a callee
  with a frame of its own. Moving them to the heap with `Box` does the same on chain, but it is not
  an edit kind.
* Otherwise `record_skip` the property, citing the code (`[6002]` or `[6000]`) and the symbol.

**When the function is `try_accounts`.** Certora's Anchor fork keeps Anchor's `Error` by value, so
every `Result<_, Error>` in the generated `try_accounts` is a large stack value, and a struct with
many fields passes 4096 bytes. The frame is the generated code's, so the editor cannot split it.
Instead:

* state the struct's properties per account, through each field's own `try_from`, asserting the
  struct's constraints on the fields; or
* descend below the handler to the program's own function (K7), outside the struct's validation.

A copy of the fork whose generated constraints panic where they fail (fail-fast), instead of building
and returning an `Error`, would shrink the frame. No published branch of the fork does this, and a
patched dependency is outside the editor's kinds. Under such a build, a struct with several token
accounts can still time out in `try_accounts`; that is K8, and a property stated success-implies is
the shape that finishes.
