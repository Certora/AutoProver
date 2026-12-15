> Where this recipe and the Solana/CVLR manual or other Certora materials diverge, this recipe governs.

### K21. A recursive function `[CONF]` `[RULE]`

**Trigger:** the external-functions note lists a function as recursive, or a rule stops on the
assertion *"Recursion bound reached"*: a VIOLATED with the recursive call in its trace, or a vacuous
rule whose every path runs through one. Typical code: a balanced tree's lookup, insert, or remove,
recursive descent over nested data.

The conf starts with a recursion bound of 0. The prover then inlines no recursive call: it treats
the call as external, so the result is arbitrary and the call may write whatever its pointer
arguments reach. A rule over what a tree operation computes either fails on those arbitrary values
or proves nothing about the tree.

`adjust_prover_config(recursion_bound=N)` inlines a recursive function until it has `N` activations
on one call chain: 1 allows no recursive call, 2 allows one level of recursion. Start at 2 or 3.
Each level inlines another copy of the function, so cost grows quickly with `N`.

With a positive bound, the next recursive call is an assertion, like the loop bound in K4. A rule
that stops on *"Recursion bound reached: f is called recursively deeper than the bound (N)"* never
reached its property. That is a real result: the prover cannot account for the deeper calls. Work
down this list in order:

1. **Constrain what sets the depth.** Recursion over data the rule leaves arbitrary, such as a tree
   in an account, goes as deep as that data. Where the rule can bound it, `cvlr_assume!` the bound
   (the number of nodes, or the path from the root) and say so in the commentary. The rule then
   proves its property for trees up to that size.
2. **Raise the bound**, to the smallest value the property needs. Say in the `why` what you
   bounded first. A rule stopping at *"the Solana call depth limit (64 frames)"* will not finish at
   any bound: the chain is deeper than the program can run.
3. **Assume it, having established that no bound will do.** `optimistic_recursion=true` drops every
   path that recurses deeper than the bound instead of failing it. It is unsound in the same way as
   `optimistic_loop`: **every rule in the unit's next submission is verified under it**, and the
   judge sees the setting and your `why`. The prover reports which functions it cut off.

Do not summarize a recursive function to make it go away. A summary drops what the recursion
computes, which is usually what the property is about, and the function leaves the
external-functions note, so nothing then says what the rule no longer checks. A `#[force]` summary
of a tree's index lookup once hid exactly that recursion. Without the summary, and with the lookup
inlined, the rules over the tree verified.
