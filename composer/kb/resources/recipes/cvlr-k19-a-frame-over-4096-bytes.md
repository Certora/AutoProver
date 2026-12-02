> Where this recipe and the Solana/CVLR manual or other Certora materials diverge, this recipe governs.

### K19. A frame over 4096 bytes in `try_accounts`: `[6002]` `[SKIP]`

**Trigger:** a rule ends in `[6002]`: a function, almost always an accounts struct's generated
`try_accounts`, "uses at least N bytes of stack, more than the 4096-byte frame it was compiled for,
and it passes arguments on the stack". The build log says it first, for free:
`overflows the maximum allowed frame space` and `A function call in method ... overwrites values in
the frame`, on the same symbol.

**Why.** Certora's Anchor fork keeps Anchor's `Error` by value, so every `Result<_, Error>` in the
generated `try_accounts` is a large stack value, and a struct with many fields passes 4096 bytes.
Past that, a call that passes arguments on the stack overwrites them, which is undefined on chain as
well, and the Prover refuses the function. No stack-size setting changes it, and no rule-side
rewrite does: the frame is the generated code's.

**What removes it** is a copy of the fork whose generated constraints panic where they fail
(fail-fast) instead of building and returning an `Error`, so that no `Error` value is carried and the
frame shrinks. No published branch of the fork does this: it is a patched copy of a dependency,
outside the editor's kinds. Without it:

* state the struct's properties per account, through each field's own `try_from`, asserting the
  struct's constraints on the fields; or
* descend below the handler to the program's own function (K7), outside the struct's validation;
* otherwise `record_skip` the whole-struct property, citing the `[6002]` and the symbol.

Under a fail-fast build, a struct with several token accounts can still time out in `try_accounts`;
that is K8, and a property stated success-implies is the shape that finishes.
