> Where this recipe and the Solana/CVLR manual or other Certora materials diverge, this recipe governs.

### K13. Acceptance through a `seeds` constraint, and `init` `[SKIP]`

**Trigger:** an acceptance property whose validation runs through `seeds`; a rejection property of
the form "a non-canonical X is refused"; a property about an account `init` creates.

Acceptance through account validation can be out of reach even when the failure path is
observable: **a `seeds` constraint's verdict is unconstrained.** Anchor checks it by deriving the
address with `Pubkey::find_program_address` or `create_program_address`, and the starting
configuration summarizes both, so each call returns an unconstrained address, independent of every
other call. Deriving twice from the same seeds does not give the same address. The address your rule
derives and the one Anchor derives to check against are unrelated values, and nothing a rule assumes
constrains the one Anchor checks against, so the constraint may accept or refuse any account. Two
kinds of property follow from that and cannot be stated: acceptance of every valid input by
validation that runs through a `seeds` constraint, and rejection *by the `seeds` constraint itself*
("a non-canonical vault is refused"). For either, `record_skip` naming the PDA summary as the
reason, without spending a run to find it out.

The success path itself is reachable. `try_accounts` on a struct whose only PDA constraint is
`seeds` does reach `Ok`, on the paths where the unconstrained derivation happens to match the
account. So a property asserted on every execution validation accepts can be stated through
`seeds`, and so can rejection by the struct's other constraints (the signer, `mut`, `has_one`): an
input one of those refuses is refused whatever the derivation returned. A reached success through
`seeds` is no witness that a real input is accepted: the summarized derivation can match an
account the real derivation never would. An *unreachable* success through `seeds` is not explained by the summary:
look for the cause elsewhere.

**`init` is different.** It creates the account with a System Program CPI, and the model gives that
CPI no effect: after `init`, the account's owner, length and lamports are still what the rule
assumed before the call. A property about the account `init` creates cannot be stated, and the path
through `init` may not reach success at all. Skip such a property, naming the unmodeled CPI, and
do not spend runs building a success path through `init`. A reachability probe that does not reach
success through `init` is a prover limitation, not a finding about availability.
