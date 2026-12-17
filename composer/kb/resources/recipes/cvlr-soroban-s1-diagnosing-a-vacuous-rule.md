> Where this recipe and the CVLR manual or other Certora materials diverge, this recipe governs.

### S1. Diagnosing a vacuous rule `[RULE]`

**Trigger:** a rule reported `SANITY_FAILED`: no execution reaches its end, so whatever it asserts,
it has shown nothing. The verdict is real, and the cause is nearly always in the rule, where you can
fix it. It is not a finding about the contract, so `expect_rule_failure` does not account for it.

**Read the rule first; that costs no prover run.** Read it as the prover does: every path that
panics, returns an error or fails a host call ends there and is pruned. The contradiction is usually
in one of four places. Work through them in order:

1. **The assumptions against each other.** Two bounds on one value with no overlap, `from != to`
   together with storage that forces them equal, a `has` and a `!has` of one key.
2. **The assumptions against the call.** The rule's preconditions leave only inputs the contract
   rejects, so every path ends inside the call and none reaches the assertion. The classic is a
   rejection property spelled as assume-violated, call, `cvlr_assert!(false)`: every surviving path
   ends inside the failing call, so the rule has no reachable end by construction. State it as
   "record the condition, call, assert the condition held" instead.
3. **The storage shape.** One key read through two differently spelled values, or an entry assumed
   absent that the call's own path requires present. The contract's initialization guard is a
   frequent case: a function that requires an initialized contract, in a rule whose storage
   assumptions exclude the initialized state.
4. **A loop between the assertion and the end of the rule.** The vacuity check sits at the very end
   of the rule, so code after the assertion that the loop bound does not finish makes the rule
   vacuous even though the assertion itself is reachable. Recipe S2 is about that loop.

**If reading does not find it, call `explain_vacuity(rule)`.** It reruns that one rule with the
vacuity check off and unsat cores on, which takes about as long as an ordinary run. With the check
off a vacuous rule verifies, and the core is the set of constraints that proof rests on. The answer
starts with whether the rule's own assertion is in the core:

- **Not in the core.** The constraints in the core are unsatisfiable without the assertion, so they
  cut off every path to it. The analysis names them. Say which side each comes from, your assumption
  or the contract's guard it fights, and change the assumption.
- **In the core.** The proof needed the assertion, so the path to it is live and weakening your
  assumptions will not help. The cause is after the assertion: case 4 above.
- **No core was written.** The prover settled the rule without a solver, which happens when
  assumptions contradict each other directly, such as two bounds on one value. That is case 1, so
  read the assumptions again.

The analyst behind `explain_vacuity` was written against Solana programs. Take from it which
constraints are in the core and where they sit in your rule and in the contract. Disregard anything
it says about an account array or `core::mem::forget`: neither exists in a Soroban harness.

**To go further, bisect with a copy of the rule.** Copy the rule under a new name, replace its final
assertion with `cvlr_assert!(false)`, and `clog!` the values the assertion reads. VIOLATED on `false`
means the path is live, and the trace is one concrete execution to that point. Any other verdict
means the `false` was never reached: remove the copy's assumptions one at a time, and the one whose
removal makes the copy fail on `false` is half of the contradiction. Delete the copy before you
publish.

**What the check does not see.** It runs on the rule after optimization. When the optimizer resolves
a contradiction by itself, such as `v > 0` then `v < 0` on one variable, the contradiction is gone
from what the check sees, and the rule is reported verified although it is vacuous. So a
`SANITY_FAILED` is real, but its absence is weaker evidence than it looks. When a rule verifies at
once and that surprises you, write a rule with the same assumptions and the same call that ends in
`cvlr_satisfy!(true)`: if that one fails, nothing reaches the end, and the first rule proved nothing.
