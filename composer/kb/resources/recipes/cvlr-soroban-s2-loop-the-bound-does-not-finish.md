> Where this recipe and the CVLR manual or other Certora materials diverge, this recipe governs.

### S2. A loop the bound does not finish `[RULE]` `[CONF]` `[SKIP]`

**Trigger:** a rule stops on the assertion *"Unwinding condition in a loop"*. The conf unrolls each
loop `loop_iter` times, 2 unless you changed it, and `optimistic_loop` is off, so the prover asserts
the loop has finished. The rule never reached its own assertion, so the verdict says nothing about
the property, and `expect_rule_failure` does not account for it.

**Find whose loop it is before changing anything.** The counterexample's trace shows the loop. The
remedy depends on what sets its trip count, and there are three cases on this backend:

1. **The contract's own loop, over data the rule left arbitrary.** Usually it walks a `Vec` or `Map`
   argument, or one read from storage. `cvlr_assume!` a bound on that length in the rule, no larger
   than `loop_iter`, and say in the rule's commentary that the property is proved for collections up
   to that length. This is the honest fix: the rule states the bound it proves under.

2. **The scaffold's collection helpers.** `nondet_vec_internal` and `nondet_map_internal` fill the
   collection in a loop of up to five iterations, and they pick the length inside the helper. An
   assumption on the collection's length after the call comes too late, because the unwinding
   assertion sits inside the loop. You cannot edit the helper. Build the collection in the rule
   instead, with no loop, to a length the rule states:

   ```rust
   let mut owners: Vec<Address> = Vec::new(&e);
   let n: u32 = cvlr::nondet::nondet();
   cvlr_assume!(n <= 2);
   if n >= 1 { owners.push_back(nondet_address()); }
   if n >= 2 { owners.push_back(nondet_address()); }
   ```

   The alternative is `loop_iter` 5, which finishes the helper's loop and makes every other loop in
   the unit cost five unrollings too.

3. **A loop in the SDK whose trip count is a constant of the code.** No assumption reaches it,
   because nothing in the rule sets the count. Measured: on soroban-sdk 25, a call through the
   contract's token client marshals its arguments in a loop, one iteration for each argument. With
   `loop_iter` 2, three rules that reached `TokenClient::transfer`, which takes three arguments,
   stopped on the unwinding assertion there. Publishing an event marshals its values through the
   same loop. For such a loop, raising the bound to the count is exact: `loop_iter` 3 finishes a
   three-argument call, the bound stays asserted, and no verdict becomes conditional.

**Raising the bound.** `adjust_prover_config(loop_iter=<count>, why=...)`. Raise it to the smallest
count the loop needs, and say in `why` which loop and how you counted. Every loop in every rule of
the unit is then unrolled that many times, so each rule costs more; a rule that timed out at 2 will
not finish at 5. Name only the settings you are changing. Measured: a call with `loop_iter: 3,
optimistic_loop: true`, made when `optimistic_loop` was already on, was refused whole, and the
`loop_iter` change was lost with it.

**`optimistic_loop` is the last rung.** It makes the prover *assume* every loop finishes within the
bound, which hides any violation that needs more iterations to reach, in every rule of the unit and
not only the one you were fighting. It is for a loop no bound finishes: you raised the bound, and the
iteration the prover reports rose with it. Establish that first by moving the bound and reading what
comes back, because a loop that is finished at 3 does not need it. A rule whose property is about the
loop's later iterations proves nothing under the assumption; for that rule, `record_skip` and name
the loop.

**When none of these fits,** `record_skip` with the count the property needs against the count you
could afford, and name the loop. That is a result a reviewer can act on.
