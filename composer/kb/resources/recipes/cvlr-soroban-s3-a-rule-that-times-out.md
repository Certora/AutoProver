> Where this recipe and the CVLR manual or other Certora materials diverge, this recipe governs.

### S3. A rule that times out, or a job that halts `[RULE]` `[SKIP]`

**Trigger:** a rule comes back `TIMEOUT`, or the job reaches its own time limit, with no verdicts or
with its unfinished rules cut off as `TIMEOUT`.

A timeout says nothing about the property in either direction, so `expect_rule_failure` does not
account for it. Neither setting you hold shortens a rule. A higher `loop_iter` makes every rule in
the unit longer, and `optimistic_loop` is not there to make a rule faster: it changes what every
verdict in the unit means. You have no tool that replaces a function with a stand-in and none that
edits the contract. What you can change is the rule, so work through these in order:

1. **Find the rule.** When the job halted, the next submission is the same draft without the rule you
   added last, or that rule alone. Resubmitting the halted draft unchanged halts again. Change nothing
   else until a submission says which rule it was.

2. **Do not restate it.** Renaming the rule, reordering its assertions or dropping a conjunct leaves
   it running over the same contract code, and the next run costs the same time.

3. **Narrow what the rule ranges over, and say so.**
   - A rule over an enum argument, or over a function with several branches, becomes one rule for
     each case, each with a `cvlr_assume!` that selects its case. Together they cover the property
     only if the cases are exhaustive, so list them in the commentary.
   - Multiplying or dividing two values that are both arbitrary is where the solver stops being
     complete. Bound the operands by what the contract itself guarantees, and `clog!` the bounds.
   - A collection the rule left arbitrary gets a stated length (recipe S2, case 1).
   - If you raised `loop_iter` earlier, check whether the unit still needs it that high.

4. **Descend below the entry point.** When the timeouts follow a function and not a property, the
   rules are not the cause. Measured: on one soroban-sdk 25 contract, every rule that called either
   of two entry points timed out, 12 rules of 15, whatever the rule asserted. State the property on
   the contract's own function below that entry point, the one that does the accounting, call it as
   `crate::...`, and name it as the rule's subject. Say in the commentary what that leaves
   unchecked: the entry point's authorization and its argument checks. The function must be the
   contract's. A copy of it written in the harness gives a verdict about your code. A private
   function in a module the harness cannot reach is not available to you, and that is a skip that
   names the function.

5. **Skip, and cite the timeouts.** `record_skip` naming the rule, what you narrowed, and the
   function the timeouts followed. That tells a reviewer where the prover stopped, which a rule
   reworded until it passed does not.
