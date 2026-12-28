> Where this recipe and the Solana/CVLR manual or other Certora materials diverge, this recipe governs.

### K13. Acceptance through a `seeds` constraint, and the account `init` creates `[RULE]` `[SKIP]`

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

**`init` creates the account.** Certora's Anchor fork applies the System Program's effect in the
helpers `init` calls (`create_account`, or `transfer`, `allocate` and `assign` for an account that
already holds lamports) instead of issuing a CPI. After a successful `init`, the account is owned by
the program, its data is `space` bytes long, and the lamports that fund it have moved from the
payer. The helpers fail where the System Program fails: `init` refuses an account that already has
data or another owner, and one it would grow by more than a CPI may grow an account (10 KiB). So a
property about the account `init` creates is stated through `try_accounts`, and so is "an account
already in use cannot be initialized".

The fork does this only under its `certora` feature, which setup adds to the program's own `certora`
feature as `anchor-lang/certora`. If that entry is missing from the program's `Cargo.toml`, the
helpers issue a real CPI, and the new account's owner, length and lamports stay as they were before
the call.

Two limits remain. The helpers make no signer checks, PDA signer seeds included, so a creation the
System Program would refuse for a missing signature succeeds. A property that the accounts struct
requires a signer is unaffected: the struct's own signer constraint is checked. And on an `init`
with `seeds`, the PDA summary above still applies: success through it is reachable, but it is no
witness that a real address is accepted.
