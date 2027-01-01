# Landing the CVLR backend

`eric/solanaProver` is 128 commits over 165 files — about 95,000 inserted lines, of which one
recorded tape is 51,000 and one pinned fixture is 4,200. It cannot be reviewed as a branch. This
document breaks it into pull requests that each stand on their own, ordered so that the work with
no CVLR dependency lands first.

It is a decomposition, not a schedule. Nothing here says who does the work or when, and the sizes
are the argument for the split rather than an estimate of effort.

**Two branches carry the work, and the PRs are cut from `eric/solana-staging`.** `feature/solana`,
from 2026-10-14, is where the end-to-end runs and the alpha are prepared. It was cut from
`eric/solanaProverRebase`, the line rebased onto master after #258. `eric/solanaProver` carried
parallel work, and was merged into `feature/solana` on 2026-10-15 (`a7e0251d`).
`eric/solana-staging` is where the slices are shaped for review, and where review changes come
back. How the two stay in step with each other and with master is in
[Keeping the branches in step](#keeping-the-branches-in-step). Every `git checkout <branch> --
<paths>` below names `eric/solana-staging`, and the counts in the next two paragraphs describe
`eric/solanaProver` and the rebased line as they were then.

New work on either branch rides the slice that owns the files it changes, under rule 5: the
first unlanded PR whose capability it extends. Work on files a merged PR owns is a follow-up PR to
master. Work that needs a new file names its slice in the appendix in the same commit. What the
merge brought, and the work since, is assigned in
[What the merge and later work carry](#what-the-merge-and-later-work-carry).

**Re-cut 2026-09-18.** The first draft split the branch along its module DAG — leaves first, wiring
last. [#243](https://github.com/Certora/AutoProver/pull/243) is what that produces: `composer/cargo/`,
1,242 lines, eight new files, no caller anywhere in the diff. The review feedback was that it cannot
be evaluated out of the context of its usage, and that is a correct reading of the partition rather
than of the PR — the same draft asked for three more like it, and made every one of twelve backend
PRs unreachable until the last. Wave 2 is re-cut below so that each feature arrives in the first PR
that uses it. Rule 5 states the criterion; the [old-name map](#appendix-the-old-partition-and-where-it-went)
is the last appendix. The rules, the deferrals and the drops are otherwise unchanged.

**Where it stands, 2026-11-05.** Wave 1 is finished: S4 was closed and folded into P7. Of wave 2,
**P1, P2, P3a1, P3b1, P3b2a and P3b2b have merged**: P1 as [#248](https://github.com/Certora/AutoProver/pull/248)
(`2eb4a391`), P2 as [#258](https://github.com/Certora/AutoProver/pull/258) (`b999c306`), P3a1,
the working tree, as [#260](https://github.com/Certora/AutoProver/pull/260) (`68f60985`), and P3b1,
submitting a generated draft, as [#267](https://github.com/Certora/AutoProver/pull/267)
(`9068e362`), P3b2a, what a verdict depends on, as
[#268](https://github.com/Certora/AutoProver/pull/268) (`70f5850a`), and P3b2b, what a verdict
means, as [#280](https://github.com/Certora/AutoProver/pull/280) (`b45e74b1`). The corpus half of P6
merged ahead of all six as
[#244](https://github.com/Certora/AutoProver/pull/244). **P3a2 is dropped.** The branch replaced the
munge records with text edits ([who-edits-the-program.md](./who-edits-the-program.md) §18), so there is no
munge vocabulary left to land; see [P3a](#p3a--the-working-copy-and-what-may-be-changed-in-it).
`feature/solana` took master after #260 by merge (`899981fd`). On 2026-10-27 the two branches were
brought into step: `eric/solana-staging` merged `feature/solana` (`068ab6d4`) and then master after
#268 (`5e2f7470`), and `feature/solana` fast-forwarded to it. Since then the two sync only by merge.
On 2026-10-30 `eric/solana-staging` merged master after #280 (`42f0507c`), porting the branch's later
work onto #280's design; see [P3b2b](#p3b2b--what-a-verdict-means). **P3b3**, the vacuity diagnostic, is
open as [#295](https://github.com/Certora/AutoProver/pull/295), a draft on `eric/cvlr-vacuity`
opened 2026-11-02. Its review changes are not on `eric/solana-staging` yet; see
[P3b3](#p3b3--why-a-rule-passed-vacuously). Only P6 needs it, so **K1** and **P1b** (SDK 3 targets,
a follow-up to master that the merge of `eric/solanaProver` made necessary) were cut alongside it on
2026-11-05, as drafts [#298](https://github.com/Certora/AutoProver/pull/298) (`eric/cvlr-kb-bundle`) and [#299](https://github.com/Certora/AutoProver/pull/299) (`eric/cvlr-sdk3`); see
[Order, and what is forced](#order-and-what-is-forced). P3b2 was split
in two on 2026-10-23, after its rebase onto master. P3b had grown to about +3,250 code and +1,530 tests, and on
2026-10-16 it was split into three: P3b1, submitting a generated draft; P3b2, the rest of what a
verdict depends on; and P3b3, the vacuity diagnostic. See [P3b](#p3b--a-generated-harness-and-what-its-verdict-means).

**Where it stands, 2026-11-15.** #299 (P1b) is out of draft and in review. #295 and #298 are still
drafts. The review commits of all three are not on `eric/solana-staging` yet: #295's `c3ac6e31`,
`bdcf1a1d` and `8663371d`; #298's `546500c2`, `ba9534dd` and `ba4611a5`; and #299's `ccbe963c`,
`fcf028f5`, `802414bf` and `231ef2bb`. Each comes back by merge when its PR lands, after the slice
check. Two report changes were backported from the branch to master: the property ranking in
report.json merged as #306 (`f720b977`), and a report for a run that ends without one is open as
#305. On 2026-11-15 `eric/solana-staging` took `feature/solana` through #309, the Pinocchio and
jiminy support (`e8bb7ccd`), and then master through #308 (`489f8423`), which brought in #273's
predefined property sets. Work since 2026-11-02 is assigned in
[Work since 2026-11-02](#work-since-2026-11-02).

**Where it stands, 2026-11-16.** **P1b merged** as [#299](https://github.com/Certora/AutoProver/pull/299)
(`fa53f242`): +837 −203 code, +1,031 −188 tests and 91 of fixtures. Beyond the four review commits
listed above, it took a second review (`23e2a64f`) and the `cvlr-solana` 0.4.7, 0.5.2 and 0.6.1 pins
(`87277a65`); see [What the merge and later work carry](#what-the-merge-and-later-work-carry).
`eric/solana-staging` merged master after #299 the same day (`72ffb12d`), resolving the P1b files
against #299's first cut (`b5033eb0`) as the base, so that only the review and the branch's later
work met. It keeps the held `BASE_CONF` settings that `ccbe963c` took out of #299, and master's
report schema 3.4 (`false_witness`, #310) is 4.1 here. **P1c**, the Pinocchio and jiminy program
kinds, was then cut as [#311](https://github.com/Certora/AutoProver/pull/311), a draft; see
[P1c](#p1c--pinocchio-and-jiminy-programs). C7b and the forks follow-up are unblocked. #295 and
#298 are still drafts. #298 then merged master after #299 (`fc2c9224`) and took recipes K4 to K14
(`1c8af28f`), without the push; see [K1](#k1--a-knowledge-bundle-its-second-instance-and-the-cvlr-recipes).
**C7b** was cut the same day as [#312](https://github.com/Certora/AutoProver/pull/312), a draft; see
[C7b](#c7b--the-cvlr-api-corpus).

**2026-11-17.** **P1c merged** as [#311](https://github.com/Certora/AutoProver/pull/311)
(`fb080f41`): +595 −114 code, 393 lines of harness templates and +497 −10 tests. Its review gave
Pinocchio 0.8 a generation of its own beside 0.9 and made a framework's generation match only a
package that declares the framework; see [P1c](#p1c--pinocchio-and-jiminy-programs).
`eric/solana-staging` merged master after #311 the same day (`87d55da1`), resolving the P1c files
against #311's first cut (`1480af33`) as the base. #312 then merged master after #311
(`f656245a`) and took the `binding` rename (`02a07060`). Later that day the run-failure report
**merged** as [#305](https://github.com/Certora/AutoProver/pull/305) (`8eb2faeb`), with #313, #314
and #315 ahead of it. Staging merged master through #305 (`f06aba76`), resolving #305's files
against its first cut (`b827fcf6`) so that only its review commit (`8952becd`) met staging's later
work. The review moved the failure report inside `cli_pipeline`, into the awaited run, so the CVLR
entry point now covers only setup with it. Staging keeps schema 3.9 for `run_failure` and takes
#314's `ConfCoverage.runs` as 4.2.

**Where it stands, 2026-12-31 (latest).** **P7d and P7e are both ready for review**, as
[#427](https://github.com/Certora/AutoProver/pull/427) and
[#428](https://github.com/Certora/AutoProver/pull/428), which is stacked on it. Grok and
Antigravity have reviewed both. With them, every part of P7 is merged or in review. P7e is the run
modes and `--withhold-crate`, as schema 3.15. A live prioritized run on the vault example pursued 5
of 22 properties and verified 18 rules of 19; the other fails on a low-severity fault in the
example. That run came before the review fixes. `property_generation` and `--withhold-crate` have
not been run live.

**Where it stands, 2026-12-31, after P7d opened.** **P7d is open** as a draft,
[#427](https://github.com/Certora/AutoProver/pull/427): design-property extraction and the
hoist, as schema 3.14. The run modes moved to a new last part, **P7e**. A live run on the vault
example merged 11 of the components' 17 properties into 4 shared ones and delivered every component.
40 rules of 42 verified, and the two violations are real faults in the example.

**Where it stands, 2026-12-31, after P7c.** **P7c merged** as
[#425](https://github.com/Certora/AutoProver/pull/425) (`72a185aa`), after reviews by Grok,
Antigravity and chandrakananandi. A live run on the vault example delivered three components, and
the confs it delivered verified again on the Prover, 43 rules of 43. Staging takes it in the
twenty-third sync, whose gate passed 4/4. The report schema is 3.13 on master and stays 4.12 on
staging. P7d was the next slice.

**Where it stands, 2026-12-30, after P7b.** **P7a and P7b merged**: the pipeline and the commands as
[#421](https://github.com/Certora/AutoProver/pull/421) (`80f9bc7a`), and the report as
[#422](https://github.com/Certora/AutoProver/pull/422) (`3f1ec10c`). `console-solana` runs on master. A
sandbox change to shared code merged beside them as
[#424](https://github.com/Certora/AutoProver/pull/424) (`87f78668`); see
[P7](#p7--the-backend-the-pipeline-and-the-cli). Staging takes all three in the twenty-second sync,
whose gate passed 4/4 on the merge (`c93546ce`). The report schema is 4.12
on staging and 3.12 on master. P7c, the deliverables, was the next slice.

**Where it stands, 2026-12-30, after P6.** **P6 merged** as
[#420](https://github.com/Certora/AutoProver/pull/420) (`5dfab9a8`), after reviews by Grok,
Antigravity and chandrakananandi. Its code has had no live run on master, which has no pipeline to
call it yet. Staging takes it in the twenty-first sync, whose taped gate is the first live run of the
reviewed code. What P6 left for later, and what its reviews changed, is in
[P6](#p6--the-authoring-loop). P7 was the next slice.

**Where it stands, 2026-12-29 (later).** **The P3b follow-ups merged**, as three PRs. Each was
reviewed by Grok, Antigravity and chandrakananandi, and the reviews changed all three:

| PR | Commit | What |
|---|---|---|
| [#415](https://github.com/Certora/AutoProver/pull/415) | `d0a75c52` | Every added summary is forced (#323). Review added the check on its pattern and stricter types. It also put a unit's summaries before the starting ones, since the Prover uses the first that matches, and let a repeated pattern replace the earlier directive |
| [#416](https://github.com/Certora/AutoProver/pull/416) | `8936b9d1` | External functions are grouped by what they leave out (#373). Review gave panics a group of their own |
| [#417](https://github.com/Certora/AutoProver/pull/417) | `e3d66268` | `expect_rule_failure` asks for the evidence a finding needs (#363, #358). Review had `verify_rules` ask the author to check a marked rule's counterexample |

Staging takes them in the twentieth sync, with its held work (`#[reads_only]`, the havoc wording,
recursion) kept on top.

**Where it stands, 2026-12-29 (earlier).** **P5 merged** as
[#402](https://github.com/Certora/AutoProver/pull/402) (`2f6933d8`), and seven follow-ups merged
with it:

| PR | Commit | What |
|---|---|---|
| [#403](https://github.com/Certora/AutoProver/pull/403) | `27849e8b` | An edit's id covers its paths, not only its text. Split out of P5, because it changes the EVM editor too |
| [#404](https://github.com/Certora/AutoProver/pull/404) | `662fd133` | The pin follow-up: cvlr 0.6.6, with `cvlr-fixed` declared for a program on `fixed` |
| [#405](https://github.com/Certora/AutoProver/pull/405) | `ecf9ea9a` | A statically decided rule keeps its verdict |
| [#406](https://github.com/Certora/AutoProver/pull/406) | `ba2422cc` | A counterexample analysis answers the tool calls made beside the Prover's |
| [#407](https://github.com/Certora/AutoProver/pull/407) | `20fc265a` | The P1c follow-up: the shims' `extern` block is `unsafe` |
| [#408](https://github.com/Certora/AutoProver/pull/408) | `365dd8aa` | The P1 and P3a1 follow-ups: a dangling symlink survives, and the program is checked by its manifest |
| [#409](https://github.com/Certora/AutoProver/pull/409) | `21bb5dbc` | The forks follow-up: a crate's copies are judged by what the target links |

Staging took all eight in the nineteenth sync (`2717fb59`). Everything P6 needs has merged.

**Prover 8.22.0 (2026-12-15) has part of the Prover-master bundle.** It has
`-solanaHavocUnresolvedCalls` (EVMVerifier #8915) but not the recursion bound (#8932) or the exact
byte swaps (#8935). So the bundle no longer has to wait for one release. See
[Deferred: what needs the Prover's master branch](#deferred-what-needs-the-provers-master-branch).

**Where it stands, 2026-12-18 (third update).** **P4 is folded into P6.** It was cut as draft
[#401](https://github.com/Certora/AutoProver/pull/401) and closed the same day. The worked example
has one reader, the author agent, so on its own `anchor_surface` and `worked_example` could not be
judged against how they are used. A template split had given P4 a renderer but still no caller.
That split stays on staging: the Anchor block of the author's prompt is `cvlr/anchor_handler_shape.j2`,
rendered by `anchor_handler_shape()`, and the prompt takes the result as `anchor_shape`. It lands
with P6. See [P4](#p4--the-anchor-surface-and-the-worked-example--folded-into-p6). **P5 is cut**
on `eric/cvlr-munge-editor`, from master, and is not yet a PR. It has the same shape P4 had: the
editor's only caller is P6's author. It was cut as planned anyway, since the editor has a full
offline test suite of its own and the lift it rests on changes the EVM editor, which those tests
also exercise. See [P5](#p5--the-munge-editor) for what moved out of it.

**Where it stands, 2026-12-18 (later).** **P3b3 merged** as
[#295](https://github.com/Certora/AutoProver/pull/295) (`53f233c0`). It came out of draft
after merging master (`39336bf0`) and went through three review rounds, two from Antigravity and
one jtoman-style. The last round, from GitHub, added three things. `explain_vacuity` now refuses
unless the last `verify_rules` run of the current draft and settings reported the rule
`SANITY_FAILED`. The in-core guidance names `Box::leak` as the fix when something borrows the
account array. The diagnostic job now has its own `msg`. Staging took #295 in the seventeenth sync (`39ff8850`); both branches were
pushed there without the taped gate, since no tape calls `explain_vacuity`. A follow-up on staging
then dropped what #295's review had dropped and the sync had kept: `_DiagnosticAccounting` and
`RunAccounting._record_link`, and the two unsat-core template fragments, with
`sanity_tool_prompt.j2` back to master's text. **No CVLR slice is open against master.** P4 is
next, then P5. The Prover-master bundle still waits for a release after 8.21.0.

**Where it stands, 2026-12-18.** **C7b merged** as [#312](https://github.com/Certora/AutoProver/pull/312)
(`e4b6f4eb`). Staging took it in the sixteenth sync (`c5fa44e3`). Staging keeps its own pin
(cvlr 0.6.6), takes the reference set's `documented()` crates, and has its committed
`cvlr_api.sqlite` rebuilt. The gate passed 4/4, and both branches are at `c5fa44e3`. One slice
is still open, **P3b3 (#295)**.

One incremental slice has been added to the Prover-master bundle: **K20's order text**,
[#400](https://github.com/Certora/AutoProver/pull/400) on `feature/solana`. EVMVerifier #8935
models SBF byte swaps exactly under `-solanaTACSoundSignedMath`. With it, ordering on `[u8; N]`
and `Pubkey` keys is checked. #400 rewrites what #298 put on master, so its master half is
a follow-up to K1. It cannot go ahead of the bundle, because master runs 8.21.0 without sound signed
math, and there the old text is still the true one. See
[Deferred: what needs the Prover's master branch](#deferred-what-needs-the-provers-master-branch).

**Where it stands, 2026-12-17.** **K1 merged** as [#298](https://github.com/Certora/AutoProver/pull/298)
(`56c9c4e5`), after one more review round (`bf83053d`). Staging took it the same day in the
fifteenth sync: master through #298 and #386 (`db9e9c43`), then `feature/solana` through #398
(`5ceedeaf`). The gate passed 4/4, and both branches are at `5ceedeaf`. Staging now uses #298's
names (`CVLR_SOLANA_*`, the SUMMARY channel, `recipes_pushed_on(recipes, symptoms)`), its
graphcore is master's graphcore#44 pin, and the author's system prompt carries the harness-file
advice the facts gave up. Two slices are still open: **C7b (#312)**, a draft that now conflicts
with master, and **P3b3 (#295)**. P4 and P5 can be cut.

**Where it stands, 2026-12-16.** **Nothing has landed since #305.** The three open slices are
still drafts, and none has a review on GitHub:

* **#295 (P3b3)** has not moved since 2026-11-02. It is 57 commits behind master, and the branch
  has since changed its prompts (#392).
* **#298 (K1)** merged master through #379 on 2026-12-11 (`813c68a3`). It then took staging's
  K15 to K20 and the recipes' `pushed_on` (`4043a00e`).
* **#312 (C7b)** merged master through #379 the same day (`4407179e`), and moved `cvlr_api_kb`
  onto #307's SQLite storage.

Both #298 and #312 carry review changes that staging has not taken. On #298 these are the 23 `kb:`
commits of 2026-11-16 and 11-17, including the `CVLR_SOLANA_*` names and the MOCK → SUMMARY
channel. On #312 they are `d733bb73` and `b516fe51`. The typed rustdoc in `d733bb73` replaced
the 19,751 lines of fixtures and reworked `cvlr_api_docs.py`, which now differs from staging's
copy by about 1,150 lines.

Meanwhile `feature/solana` took 36 PRs, #321 to #392. They came from the klend, Squads and
Kamino benchmarks and from the Solana skill. Staging took them in six merges, the last
`11a704a0` (through #391), and took master through #365 (`eef073e6`). Still outside staging:
master's #386, which moves graphcore onto graphcore#44 (see the graphcore re-pin row of
[Work since 2026-11-17](#work-since-2026-11-17)), and `feature/solana`'s #387. Staging's report
schema is 4.11 and master's is 3.11.

Two things changed the plan's shape:

* **Much of the new authoring work runs only on the Prover's master branch.** This covers
  EVMVerifier #8915 (`-solanaHavocUnresolvedCalls`, #382) and #8932 (the recursion bound,
  #392), both merged after 8.21.0. So the deferred `BASE_CONF` follow-up is now a bundle gated
  on the next Prover release. See
  [Deferred: what needs the Prover's master branch](#deferred-what-needs-the-provers-master-branch).
* **A tuning directive reached master from outside the branch** (#381, `Interface<T>::try_from`).
  The held directives therefore no longer travel as the only route. See
  [Deferred: the starting tuning directives](#deferred-the-starting-tuning-directives).

The work since 2026-11-17 is assigned in [Work since 2026-11-17](#work-since-2026-11-17).

The branch was rebased onto master after #258 (`709293a9`): 291 commits, 195 files, about 100,000
inserted lines. P1 changed a lot in review, and the branch carries 727 lines of later work on files
P1 now owns. The [list below](#what-the-branch-carries-on-top-of-p1s-files) assigns each of those to
the PR it rides.

**Revised 2026-10-12 for the API-documentation work.** Between 2026-09-24 and 2026-09-30 the branch
carried out [cvlr-api-docs-plan.md](./cvlr-api-docs-plan.md). This plan had not been revised for it,
and it changed four of its slices:

* **The CVLR source mount is gone** (`5b2afeff`). `crate_mount.py`, `source_tools.py` and
  `cvlr_source_tools.j2` no longer exist, so P6 cannot carry them. The author and the judge reach
  CVLR through a research sub-agent, `cvlr_research`, which now rides **P6** in their place.
* **The crate reference is produced here.** `composer/scripts/cvlr_api_docs.py` generates it from
  rustdoc into a second corpus, `cvlr_api_kb` (`1aa9f5a9`). C7b had been held back until that
  producer was reworked. The rework has happened, and C7b is now the producer, the corpus and its
  tools. It moves into wave 2 ahead of P6, which reads it. See
  [C7b](#c7b--the-cvlr-api-corpus).
* **`cvlr_kb` is now the manual and nothing else** (`26f7b9c9`). The practice entries C7c existed to
  disclose are no longer corpus content, so C7c is dropped. See
  [Dropped: the practice manifest](#dropped-the-practice-manifest).
* **The branch re-registered the corpora by tag.** It did this for both corpora, which goes against
  [Dropped: naming the CVLR corpus by tag](#dropped-naming-the-cvlr-corpus-by-tag). This plan keeps
  the drop. The branch has since been reworked to match (`008a7397`); see
  [decision 8](#decisions-to-make-before-starting).

---

## Five rules, two of them learned the expensive way

**1. Check master for an existing PR before writing one.** On 2026-09-16 a PR was opened here for a
bounded retry around the cloud results fetch — [#238](https://github.com/Certora/AutoProver/pull/238).
[#223](https://github.com/Certora/AutoProver/pull/223) had been open since 2026-09-08 doing the same
thing: the same two files, the same new function name, the same constants. Nobody looked. Every PR
below touches shared code that somebody else may also be fixing, so the first step of each is
`gh pr list --state open` and a search for the paths it touches.

**2. Assemble by file-set, not by commit range.** The branch's history interleaves shared-code edits
with CVLR ones — a single commit routinely does both, because that is how the work was done. So a
PR is built by branching from `origin/master`, `git checkout eric/solana-staging -- <paths>`, and
committing once with a message written for a reader who has no Solana context. Cherry-picking the
branch's commits does not produce these PRs and will fight you.

**3. Each PR must pass on master alone.** `uv run --no-sync pytest tests/ -m "not expensive" -q` and
`uv run --no-sync pyright`, on a branch off `origin/master` with only that PR applied. The structural
half of the same rule: nothing outside `composer/spec/cvlr/` may import from it. Where a shared seam
needs to know about CVLR, it takes a parameter or a registry entry instead — that is why the seams in
wave 1 look the way they do.

**4. Shared-code work goes to master directly.** The rough-draft gate fix
([#233](https://github.com/Certora/AutoProver/pull/233)) was written on this branch and landed on
master as its own PR, and the branch, rebased in those days, then dropped it at no cost. Landing
shared fixes on master first is the pattern; a merge drops them as cheaply.
Every shared fix that instead waits on this branch is a merge conflict being saved up. The
exception rule 5 carves out is a *refactor* with no second user, which is not a fix.

**Both branches take changes by merge, never by rebase or cherry-pick.** The full procedure is
[Keeping the branches in step](#keeping-the-branches-in-step).

The history below is from the rebase era, before `feature/solana`. Its one lesson still applies: a
file's conflict resolution must start from history that has merged.

The rebase is free only when the PR lands as it was cut. #240 and #248 did not: #248 merged after
61 review commits. Replaying the branch's own history of those files onto the reviewed versions
conflicts on every commit, and the conflicts mean nothing. What worked on 2026-10-01: replay every
commit *without* its changes to files both sides touched, then bring those files up to date in one
reconciling commit. For each file that commit is a three-way merge of master and the branch tip,
based on whichever earlier version of the file is closest to the branch's copy. **Choose the base
only from history that has merged.** One file's closest match was a commit on the still-open #241.
Taking it as the base made the branch's S4 work look like history master had moved past, and the
merge quietly dropped it.

**5. A PR contains the usage that justifies it.** This is the one the review taught. A module lands
in the first PR that calls it, and a PR that adds a seam, a parameter or an abstraction ships the
caller that makes it the right seam. The test is not "does it have a caller somewhere on the
branch" — everything does — it is: **can a reviewer decide whether this code is right without
reading a PR that does not exist yet?**

Three corollaries, because the rule is easy to over-apply:

* *A test can be the usage,* if it drives the real API the way production will. What does not count
  is a test that only asserts the module's internals back to itself.
* *It applies per file, not per PR.* A capability whose tools are usable today can land while the
  one template that only a future prompt includes waits for that prompt — see **P6**.
* *It has a floor.* A fifteen-line defensive parse called from the function above it does not get
  held back for the caller that will exercise its new branch. `job_input` was planned as that case
  in **S4**. Since #232 it has no caller on master at all (wave 1, below), so it waited for P3b3,
  and #295 dropped it in review.

## Keeping the branches in step

Two workstreams run at once: slicing PRs out of `eric/solana-staging` and taking their review back,
and end-to-end testing on `feature/solana`. Changes move between the branches and master only by
merge:

```
master ──merge──▶ eric/solana-staging ◀──merge──▶ feature/solana
   ▲                     │
   └──── slice PRs ──────┘
```

* **Master reaches the branches only through `eric/solana-staging`.** After a slice merges, merge
  `origin/master` into `eric/solana-staging`. `feature/solana` gets master by merging staging, so
  a squashed PR is reconciled once, by whoever cut it.
* **Check the slice before that merge.** A slice lands as a squash commit, so nothing ties it to
  the branch's commits, and a merge resolved as "keep the branch" drops every review change that
  was not taken back. List the lines the squash adds that the branch lacks, file by file, and
  account for each: taken back, superseded by later work, or deliberately held. #267's check on
  2026-10-27 found the `certora_unit_` prefix, the deliverable directories in `gen_types`, the
  simpler `.cvlr_rules` reader and the derived `HarnessTarget.module_path` never taken back.
  Where a review change can be written on staging first and cherry-picked onto the PR branch, do
  that. The PR branch is squashed away, so copying in that direction costs nothing.
* **`eric/solana-staging` and `feature/solana` merge each other in both directions, and never
  cherry-pick.** Each merge moves the merge base, so the next one conflicts only on what changed
  since. A fix found in an end-to-end run is committed on `feature/solana` and reaches staging by
  merge, often. Staging reaches `feature/solana` when the alpha side chooses, after the fast
  suite and a tape replay pass.
* **Neither branch is rebased.** A rebase rewrites the merge base the other branch depends on, and
  AIAutoProver's `feature/solana` pins `feature/solana` commits by SHA. PR branches cut from
  staging can be rebased freely.
* **An alpha freeze is a release branch** cut from `feature/solana`. Fixes are cherry-picked into
  it, which is safe because it never merges back.
* **Everything on either branch reaches the other, so material that is not public stays out of
  the repository.** AutoProver is public. Slices are cut by hand, so alpha-only documents on
  staging do not reach master, but they are published by being pushed.

When a merge brings a slice back, resolve each conflict to master's reviewed version plus what the
branch has added to that file since. Two things a clean merge does not show: a definition both
sides added in different places merges as two definitions (`conf.py`'s `SettingsEdit` did), and
rerere can replay a resolution recorded for a different merge (it did for `uv.lock`). Run the fast
suite and pyright after every merge, and sync a worktree's venv in full when the merge brings a
new dependency.

## Wave 1 — shared code, no CVLR dependency

These are reviewable by anyone who knows the subsystem, and none of them mentions Solana except in
motivation. Sizes are insertions/deletions against master.

| PR | Files | Size | What it is |
|----|-------|------|------------|
| **S1** Confined builds: one scratch directory, a readable git config, an unreadable output — [#239](https://github.com/Certora/AutoProver/pull/239), **merged** `27f2fe93` | 10 | +247 −37 | Three findings from making Rust builds run under the sandbox, and one story. `composer/layout.py` declares `CERTORA_DIR` / `INTERNAL_DIR` where `composer.sandbox` can name them without importing pydantic, which that package stays free of. The sandbox's scratch (`CARGO_HOME`, tmp) moves under `INTERNAL_DIR`; `RUST_FORBIDDEN_READ` withholds that directory — and the entry itself, so graphcore prunes the subtree instead of rejecting a 730 MB registry file by file — wherever it sits; and the rule is read off the ecosystem `cli_pipeline` is handed rather than passed beside it, so the two cannot disagree. And `git_config_ro_paths` grants the global git config, without which libgit2 refuses to open a fully warm cached git dependency and reports it as an offline-mode *network* error. |
| **S3** The prover layer learns there is more than one chain — [#240](https://github.com/Certora/AutoProver/pull/240), **merged** `568ba02d` | 28 | +703 −164 | Three parts, two of them one seam. *Which CLI:* `ProverApp` names the three entry points `certora_cli` ships, `import_prover_entry` resolves one honouring `$CERTORA`, and `prover_app` narrows an untrusted string at the single boundary where one arrives. *Which frames:* a counterexample stops being a rendered string and becomes data — trace, assertion, source span — so `classify_violation` can decide whether a violation says anything about the program; `TraceShape` then says which frames of a chain's trace survive rendering. Between those two points nothing learns which chain ran, which is the claim `tests/data/solana_cex` measures. *How a run is configured:* `ProverOptions` carries the app, the server and the Prover's budget as fields, instead of a `list[str]` of CLI flags it read its own meaning back out of, and one `ProverOptions` reaches the codegen tool rather than being reassembled from parts. That part grew out of the review, and is most of the difference between the size this PR opened at and its size now. |
| **S4** Report: what a component gave up on — [#241](https://github.com/Certora/AutoProver/pull/241), **closed**, folded into P7 | 6 | +160 −32 | `Abandoned` replacing a `None` that discarded the reason, and `GaveUpComponent.reason` where it lands — the only change in wave 1 that alters an EVM run's output. Plus `make_prover_fetcher` typed at `ReportableResult` rather than at CVL, and `job_input`, the one part of the PR with no caller on master: POU cannot parse a Solana job link, and the best-effort fetch turns that into every rule UNKNOWN. |

**Where the wave stands.** S1 and S3 merged on 2026-09-17, in that order, half an hour apart. S3
answered a changes-requested review by absorbing the `ProverOptions` rework rather than by argument,
which is most of why it nearly doubled between opening and merging. S2 is dropped (below). S4 was closed
unreviewed on 2026-10-01, and its parts went to P3b3 and P7 (below). S5 is gone: its mount is
dropped (below), its one live function folds into P6, and its docstring fix goes to master on its
own. Wave 1 is therefore finished.

Dependencies inside the wave: none — the one that remained was the CLI seam before the trace
parser, and they were one PR. Merging the sandbox work into
one PR removed the wave's other ordering constraint, which had been an artefact of the split rather
than of the code: the forbidden-read test imports the sandbox's own scratch-directory constants, so
the two could never have been reviewed apart.

**Why S4 was folded rather than rebuilt.** By the time P1 merged, #241 conflicted with master in
`report_prover.py`. The cause was [#232](https://github.com/Certora/AutoProver/pull/232), merged
2026-09-20. #232 changed the CVL verdict fetch to read every run that covers a component's spec
(`GeneratedCVL.run_link_specs`), and to rewrite a `/jobStatus/` link to its `/output/` view before
calling POU. That left each of S4's three parts somewhere else:

* *`job_input`* is no longer needed on the verdict path. POU's `extract_job_id` rejects the raw
  Solana link but parses the `/output/` form #232 produces; this was checked against the installed
  POU. Its remaining caller was the unsat-core fetch behind `explain_vacuity`, which took the link
  as given. In review of **P3b3** ([#295](https://github.com/Certora/AutoProver/pull/295)) that
  fetch moved to the `/output/` view too, and `job_input` was dropped.
* *Retyping `make_prover_fetcher`* is no longer possible. The CVL fetcher now reads a field only
  `GeneratedCVL` has. The rebased branch keeps it and adds `make_run_link_fetcher`. Its only caller
  is `CvlrFormalizer`, so it lands in **P7**.
* *`Abandoned` and `GaveUpComponent.reason`* merge cleanly, and master already has the callers that
  would use them. The CVL author, foundry and the Rust wheel all return `GaveUp(reason=…)`, and
  `pipeline/core.py` discards it. This part could have gone to master alone. It rides **P7**
  instead, as a decision about review cost rather than a consequence of rule 5. P7 is where the
  CVLR backend's own give-up first reaches a report. The cost is that a shared report-schema
  change and an EVM-visible behaviour change sit inside the largest CVLR PR, and P7's body has to
  say so. Meanwhile, the report package keeps moving under it ([#185](https://github.com/Certora/AutoProver/pull/185)
  is open there).

The rebased branch shows the resolved shape of all three.

Two unrelated fixes and two annotation tightenings are still unlanded. They now live in
[Miscellaneous](#miscellaneous-shared-changes-master-could-take), along with the other shared
changes the branch has picked up since.

**S6 has moved.** It was here on the reasoning that a `KnowledgeBundle` refactor is shared code with
no CVLR dependency, which is true and is exactly what rule 5 now disqualifies: it would land a
generic mechanism with one instance and no second reader. It merges with **K1** in wave 2, where the
second instance is in the same diff.

---

## Wave 2 — the backend, in capability slices

Every PR here is a thing the backend can *do*, carrying the modules that first do it. The order is
still forced by the DAG, but the unit is no longer a DAG layer: it is a sentence of the form "point
it at a Solana project and it …", and the PR contains both halves of that sentence.

Sizes are insertions against master, code and tests counted separately, because the ratio is part of
the argument: a slice whose tests are a third of it is exercised, and one whose tests are a tenth of
it is not.

| PR | Code | Tests | What it can do when it lands |
|----|------|-------|------------------------------|
| **P1** Resolve the project — [#248](https://github.com/Certora/AutoProver/pull/248), **merged** `2eb4a391` | +3,697 | +2,391 | Point it at a Cargo workspace: it names the package under verification, resolves which `cvlr` / `cvlr-solana` the build gets, writes the prover conf, and scaffolds a CVLR workspace into a project that has none. |
| **P2** A hand-written rule in, verdicts out — [#258](https://github.com/Certora/AutoProver/pull/258), **merged** `b999c306` | +639 | +624 | Build a CVLR harness for SBF and submit it, and read the verdicts back. The deterministic submission path, end to end, with no agent in it. |
| **P3a1** The working copy — [#260](https://github.com/Certora/AutoProver/pull/260), **merged** `68f60985` | +388 | +535 | Materialize a fresh working tree over the project for each run, holding every unit's harness draft and the staging unit's edits to the program, and refuse an edit outside the project's own crates. |
| ~~**P3a2** Module redirects~~ — **dropped** | — | — | Nothing to land: the munge records are gone, and a module redirect is now a text edit the editor gates on the unit's feature (P5). |
| **P3b1** Submit a generated harness draft — [#267](https://github.com/Certora/AutoProver/pull/267), **merged** `9068e362` | +847 | +616 | Declare each unit's harness module behind its own feature, stage the draft into the shared tree, build it, read the rules the build lists from the `.so`, submit those, and stamp the draft when every one of them verified. |
| **P3b2a** A verdict depends on more than the draft — [#268](https://github.com/Certora/AutoProver/pull/268), **merged** `70f5850a` | +661 | +562 | Stage the unit's summaries, edits and prover settings with the draft and stamp them with it; let the author add summaries and move the two prover settings; and say which summaries matched nothing. |
| **P3b2b** What a verdict means — [#280](https://github.com/Certora/AutoProver/pull/280), **merged** `b45e74b1` | +819 | +634, and 573 of fixtures | Stamp when every rule is accounted for rather than verified: classify each violation by the Prover's `assertOrigin`, let the author mark expected failures, judge the last run again under the current markings, and report incomplete checks, rules with no verdict, and the functions the Prover treated as external. |
| **P3b3** Why a rule passed vacuously — [#295](https://github.com/Certora/AutoProver/pull/295), **merged** `53f233c0` | +706 (as cut) | +406, and 163 of fixtures (as cut) | Rerun a rule reported vacuous with its unsat core collected, decide whether that proof needed the rule's own assertion, and have an analyst read the core against the harness and the program. |
| **K1** A knowledge bundle, its second instance, and the CVLR recipes — [#298](https://github.com/Certora/AutoProver/pull/298), **merged** `56c9c4e5` | +2,263 −118 (2026-12-11, with K15–K20) | +213 | Hold two corpora behind one context mechanism instead of a fork of it, carry the run-invariant CVLR fact the author's prompt would otherwise restate, and index the recipes an author retrieves when stuck. |
| ~~**P4** The Anchor surface and the worked example~~ — **folded into P6** ([#401](https://github.com/Certora/AutoProver/pull/401), closed) | — | — | Nothing to land on its own: its one reader is P6's author. P6 carries it. |
| **P5** The munge editor — [#402](https://github.com/Certora/AutoProver/pull/402), **merged** `2f6933d8` | +2,029 −211 | +770 | Ask an agent to edit the program as text in the unit's own overlay, gated on the unit's feature, and have a second one accept or reject it; the judge sees the edits and the report gives one patch per unit. |
| **P1b** SDK 3 targets, a follow-up to master — [#299](https://github.com/Certora/AutoProver/pull/299), **merged** `fa53f242` | +837 | +1,031, and 91 of fixtures | Point preflight at a workspace on the split `solana-*` 3.x crates, or on `solana-program` 1.18, and it picks that platform generation, scaffolds the `cvlr-solana` release for it, checks the harness for the SBF target, and builds with platform-tools v1.53 under one host toolchain. See [What the merge and later work carry](#what-the-merge-and-later-work-carry). |
| **P1c** Pinocchio and jiminy programs, a follow-up to master — [#311](https://github.com/Certora/AutoProver/pull/311), **merged** `fb080f41` | +595 −114, and 393 of harness templates | +497 | Point preflight at a program on jiminy or on Pinocchio 0.8–0.12 and it picks that platform generation, writes the harness module that binds the CVLR core to the framework's account type, and turns off a `no_std` program's own panic handler under the `certora` feature. See [P1c](#p1c--pinocchio-and-jiminy-programs). |
| **C7b** The CVLR API corpus — [#312](https://github.com/Certora/AutoProver/pull/312), **merged** `e4b6f4eb` | +2,780 −15 (2026-12-11, on SQLite) | +1,200; the fixtures went in review | Generate the CVLR API reference from the pinned crates' rustdoc, ingest it as `cvlr_api_kb`, and search it with three tools that say they outrank the manual. |
| **P6** The authoring loop, with the Anchor surface and the worked example (was P4) — [#420](https://github.com/Certora/AutoProver/pull/420), **merged** `5dfab9a8` | +4,859 −154, prompts included | +3,364 −54 | Give the author a program and get CVLR rules, judged, with a research sub-agent over both CVLR corpora behind the author and the judge, and a worked example rendered against the program's own Anchor handler. |
| **P7a** The pipeline and the commands — [#421](https://github.com/Certora/AutoProver/pull/421), **merged** `80f9bc7a` | +1,424 −62 | +1,129 | `console-solana` / `tui-solana` on a real target, comprehensive runs only. |
| **P7b** The report — [#422](https://github.com/Certora/AutoProver/pull/422), **merged** `3f1ec10c` | +426 −79 | +406 | Every backend's report says what a verdict leaves out: the part of a property its rules do not establish, a rule on a stand-in or a lemma, and why a component gave up. |
| **P7c** The deliverables — [#425](https://github.com/Certora/AutoProver/pull/425), **merged** `72a185aa` | +932 −120 | +933 −16 | Each component gets a patch that applies to the project as it was before AutoProver changed it, and a delivered one gets a conf that reruns its rules. |
| **P7d** Design-property extraction and the hoist — [#427](https://github.com/Certora/AutoProver/pull/427), in review | +1,051 −49 | +758 −7 | Extraction asks for what every correct protocol of the kind guarantees, over every instruction that writes the state; a property several components state is formalized once, in a shared unit. |
| **P7e** The run modes — [#428](https://github.com/Certora/AutoProver/pull/428), in review, stacked on #427 | +743 −211 | +860 −39 | A run can formalize one component, or stop at the properties. The report says which properties were checked only in part. `--withhold-crate` keeps CVLR's model of a program out when that program is the target. |

### P1 — Resolve the project

**Merged 2026-10-01 as [#248](https://github.com/Certora/AutoProver/pull/248), `2eb4a391`:** 36
files, +6,088 −41, after 61 review commits. It differs from the description below in five ways:

* `cvlr_reference.py` became `composer/spec/cvlr/reference.py`. Its vocabulary changed too:
  `chain` became `chain_crate`, and `PlatformGeneration.crates` became `sdk_crates`.
* Two `composer/cargo/` modules were added. `manifest.py` validates `Cargo.toml` with pydantic,
  and `features.py` names a feature as `CargoFeature`. `metadata.py` now validates
  `cargo metadata` with pydantic as well. A workspace is read with `Workspace.read`, and the crates
  are resolved with `CvlrSources.of`.
* `ProverSettings` became `TunableConf`, and `with_rules` became `RuleSelection.apply_to`.
* The scaffold writes its harness files from templates (`cvlr/harness_files/`). The empty Anchor
  summaries layer was dropped, and so was the nonlinear solver portfolio.
* `tests/data/vault_sbf_symbols.txt` came with it, so P3b no longer carries it.

What did not land: the `cvlr-preflight` console script (which nobody has written yet) and the
`entry.py` hunks. Both move to **P7**, which is where `entry.py` gets its first caller. Until then,
`preflight` on master is reached only from its tests.

As planned, P1 carried these files:

`composer/cargo/{metadata,session}.py`, `composer/spec/cvlr_reference.py`, and
`composer/spec/cvlr/{conf,crates,env_paths,forks,scaffold,preflight}.py` with the starting inlining
and summary layers under `envs/`. It also carries the env half of `tuning.py` — the layer families
and `compose_env`, which the scaffold writes composites with — and **P3b2a** appends the summaries the
authoring loop adds.

And `composer/prover/conf.py`: writing a prover conf and scoping it to a rule selection, shared with
the CVL side rather than written a second time in `cvlr/conf.py`. Its CVL callers (`source/prover.py`,
`source/author.py`, `source/artifacts.py`, `natspec/task_description.py`) move onto it in the same PR.
That is the one part of P1 that edits existing files; the settings a CVL conf carries are unchanged.

This is the whole of the old **C1a** and **C1c**, plus the half of **R1** they call. Nothing in it
is there for a later reader: `crates` and `env_paths` exist to consume `cargo metadata`, `scaffold`
consumes `conf`, `env_paths` and `cvlr_reference`, and `preflight` consumes all of them. A reviewer
who starts at `preflight.select` reaches every module in the PR. (A `refresh_cvlr_envs.py` that
re-vendored the env files from the template was on this list; the files are maintained here now, and
the script is gone.)

It carries ~40 lines of new work that no wave-3 PR needed: a `cvlr-preflight` console script that
runs preflight and prints what it found. That is what makes the slice *runnable* rather than merely
imported, it is the natural first user of `preflight`, and it stays afterwards as the way to debug a
target that the pipeline then mis-selects. `entry.py`'s argument parser, confinement construction
and `parse_main_program` land with it; `cvlr_executor` and `_entry_point`, which need the pipeline,
wait for P7. #248 as opened carries neither the script nor the `entry.py` hunks, so both are still
to add, or to move to P7.

The test splits are done. `tests/test_cvlr_scaffold.py` and the P1 half of
`tests/test_cvlr_plumbing.py` are on master. The plumbing file's P2, P3b1 and P3b2 cases remain on the
branch, appended to master's half.

#### What the branch carries on top of P1's files

That is +727 −54 across 14 files P1 now owns. Before the rebase, these were edits to the branch's
own copies of those files. After it they are edits to master's, made in the reconciling commit
`69e20da0`. The commits that first made them are still on the branch, minus those hunks. Each one
rides the first PR that uses it:

| Change | Files | Rides |
|---|---|---|
| Name the package to build by its manifest (`2c852922`) | `preflight.py` | **Merged** as #408 (below) |
| `CvlrSources.roots()` removed, along with the CVLR source mount | `crates.py` | **Merged** as #408, with the fix above |
| `OptimisticLoop` (the author's reason for switching it on) | `conf.py` | **P6**, with the judge briefing that reads the reason. #268 (P3b2a) landed `optimistic_loop` as a plain bool and stores no reason |
| The submission purpose: `CheckVerdicts \| CollectUnsatCore`, and `RunOverlay.purpose` | `conf.py` | **P3b3**: only the unsat-core run sets it |
| `SummaryDirective`, `TuningFiles`, and the rest of the tuning layer | `tuning.py` | **P3b2a** |
| Starting-directive additions: Anchor account validation, `system_program::transfer`, `try_borrow_lamports`, and `realloc` moved from summarized to inlined | `envs/*.txt`, `tests/test_cvlr_env_paths.py` | **Held** on the branch, and submitted together later (see *Deferred: the starting tuning directives*) |
| `ProgramModel`, `models` / `companions` replacing `specializations`, and `withholding` (`67f2215e`, `eb18bc80`) | `reference.py`, `tests/test_cvlr_reference.py` | **P7**: `entry.py`'s `--withhold-crate` is the caller |
| The build, conf and submission cases | `tests/test_cvlr_plumbing.py` | **P2**, **P3b1** (the prover accounting) and **P3b2a** (the `optimistic_loop` conf case) |

**The manifest-path fix landed as #408.** `2c852922` stops the compile checks naming their package
with a bare `--package <name>`. Cargo refuses that whenever the name is ambiguous. It is ambiguous
whenever the program under verification is *also* a published crate that one of its own
dev-dependencies pulls back in: the local and published copies then share a name at two versions.
It was found by pointing preflight at the Solana stake program (`docs/stake-benchmark.md`). Review
found that `--manifest-path` alone is not enough either. When the package is the workspace root,
cargo checks the workspace's `default-members` instead. So `CargoSession.check` asks `cargo pkgid`
for the manifest's package and passes that full id to `--package`. Tests cover both cases.

#### Later work on merged files: the toolchains, and the Prover's signed math

**The toolchain rows are superseded by P1b ([#299](https://github.com/Certora/AutoProver/pull/299), merged).**
The table below is the plan before P1b existed. Its first two rows ride P1b rather than a
*Toolchains* PR; see [What the merge and later work carry](#what-the-merge-and-later-work-carry).
The signed-math row is still held; see [Deferred: what needs the Prover's master branch](#deferred-what-needs-the-provers-master-branch).

Three commits from 2026-10-12 and 2026-10-13 change `conf.py` and other files that P1, P2 and S1
own. They came from pointing the backend at SDK 3 targets and running it in the Solana image.

| Change | Files | Rides |
|---|---|---|
| Build with platform-tools v1.53 (`f5179ae0`). v1.43's cargo 1.79 cannot parse the edition-2024 manifests an SDK 3 lockfile is full of | `conf.py` *(`PLATFORM_TOOLS_VERSION`)*, `tests/data/vault_sbf_symbols.txt` *(regenerated)*, `tests/test_cvlr_env_paths.py` *(the coverage counts)* | **master now**, as *Toolchains* (below) |
| Run every cargo command with one host Rust, `HOST_RUST_TOOLCHAIN`, rather than the target's `rust-toolchain.toml` pin (`2f2c8ecc`). The image's rustup home is read-only to the runtime user, so a pinned toolchain the image lacks cannot be installed | `conf.py` *(`HOST_RUST_TOOLCHAIN`)*, `composer/cargo/{metadata,sbf,sbf_build_script,session}.py`, `composer/sandbox/{config,recipes}.py`, `preflight.py`, and hunks in `tests/test_cvlr_{plumbing,scaffold}.py` and `tests/test_sandbox_config.py` | **master now**, as *Toolchains*. The `pipeline.py` and `tests/test_cvlr_entry.py` hunks ride **P7**; `Dockerfile.solana` and `tests/test_cvlr_image.py` ride **R3** |
| `-solanaTACSoundSignedMath`, and `prover_version: master` until the Prover releases what the flag needs (`91f4261d`) | `conf.py` *(`BASE_CONF`)*, `tests/test_cvlr_plumbing.py` *(hunk)* | **Held** (see *Deferred: what needs the Prover's master branch*) |

**Toolchains is one follow-up PR to master, about +200 lines.** Both commits are about the build a
real target gets: which platform-tools release compiles the program, and which host Rust runs
cargo around it. Their tests run without a toolchain or the image. One overlap to cut by hand:
the held starting directives also change counts in `tests/test_cvlr_env_paths.py`, so its v1.53
lines have to be separated from theirs. The loop-bound test's v1.53 disassembly stays on the
branch with that test, which #258's review took out.

### P2 — A hand-written rule in, verdicts out

**Merged 2026-10-02 as [#258](https://github.com/Certora/AutoProver/pull/258), `b999c306`:** 10
files, +1,269 −8. What review changed is below. The last change came after the branch had stacked on
#258. The build script, its command file and the conf moved out of the working tree, into an `into`
directory the caller supplies (`write_build_script` refuses one the confined build can write). The
Prover runs that script unconfined, and the script reads its confinement from the command file, so a
`build.rs` that could rewrite either one could make the Prover's rebuild run unconfined. The
branch's reconcile (`fc61b4b6`) supplies `.cvlr_work/submissions`, a sibling of the shared tree. It
rides **P3b1** (`VerifyDeps.submissions`) and **P7** (`SUBMISSIONS_DIR`, created in
`CvlrStagedFormalizer.begin`). `tests/test_cvlr_end_to_end.py` passed on the rebased branch.

`composer/cargo/sbf.py`, `composer/spec/cvlr/{prover,rules}.py`, and
`tests/test_cvlr_end_to_end.py`.

This is the slice with the best exit criterion in the whole plan, and it was invisible in the old
partition because `sbf` was in **R1**, `prover` was in **C5a** and `rules` was in **C4a1** — three
PRs in two waves. `test_cvlr_end_to_end.py` already states the criterion: clone
`Certora/SolanaExamples`, build its two minimal CVLR projects, submit them, and compare against the
expected-verdict files their own CI compares against — including the rule that is meant to fail and
the one that is meant to fail sanity. It imports exactly `cargo.sbf`, `cargo.session`, `cvlr.conf`
and `cvlr.prover`, which is to say: exactly P1 and P2 and nothing else.

`rules.py` (reading declared rule names out of harness source) was planned to join them, because
`test_cvlr_loop_bound.py` needed it. That test built a probe, submitted it, and measured what a
loop bound actually does. Review on #258 removed both. The test's scenario is not in this tree,
and what it checks belongs to the authoring loop. Without it, `rules.py` has no caller in P2, so
it moved to **P3b1**, where `verify` read it. P3b1 then stopped reading names from the draft: the
gate reads the names the build lists in the `.so`'s `.cvlr_rules` section (`cvlr/manifest.py`). So
`rules.py` has no caller in P3b1 either. The branch then deleted it (`02db8db0`): the publish gate
and the judge read the list the verifying build stored, so nothing parses names from source.

Review also took `UnanalyzedCexHandler` out. `run_submission` now requires its caller to choose a
counterexample handler instead of defaulting to one that skips analysis. The end-to-end test,
which reads only verdicts, passes a local stub. The handler's first production caller is P3b1's
`verify_rules`, which uses it when the unit has no counterexample analysis, so it lands there. P3b3's
unsat-core diagnostic run is the second. P2 no longer changes `composer/prover/`.

The tuning-directive additions came out as well. Nothing in P2 reads the starting tuning files: they
reach a build only through the scaffold, and nothing in P2 scaffolds. They are held instead (see
*Deferred: the starting tuning directives*).

Marked `expensive` and skipping, named, when there is no toolchain — so the routine gate still
passes on a machine without one.

### P3a — The working copy and what may be changed in it

Planned as two PRs: **P3a1**, the working tree with the munge kinds it replays, and **P3a2**, module
redirects. On 2026-10-14 the branch replaced the munge records with text edits
([who-edits-the-program.md](./who-edits-the-program.md) §18): the editor writes whole files into the unit's
own overlay and writes the `cfg` gate on the unit's feature itself, as EVM does. `munge.py`, the
record-reading half of `rust_source.py`, the record replay in `tree.py` and their tests were
deleted. P3a1 shrank to the tree, and P3a2 was dropped.

#### P3a1 — The working copy

**Merged 2026-10-16 as [#260](https://github.com/Certora/AutoProver/pull/260), `68f60985`:** 8 files, +923 −9.

- `composer/spec/cvlr/tree.py`: `SharedTree`, the run's one working copy, derived from state as
  the project, every unit's draft, and the staging unit's edits. `ProjectSource`, the allowlist an
  edit may write: the source directories and manifests of the project's own path crates, as
  `cargo metadata` resolves them. `check_edit` returns the key an edit writes, or why it may not.
- `composer/layout.py` (`RUST_BUILD_DIRS`) and `composer/pipeline/ecosystem.py`: one list of the Rust
  build directories, for the agent's source tools and the tree.
- `composer/spec/cvlr/preflight.py` *(hunk)*: `CvlrPreflight.source`.
- The graphcore pin, `85be3db` → `9f4e9fc` (graphcore #39, `PersistentMaterializer`).
- `tests/test_cvlr_tree.py`, less its harness cases, and a `tests/test_fs_forbidden_read.py` hunk.

What review changed: an overlay is keyed by the project-relative path it writes, so a path with `..`
(`NotProjectRelative`) or a second spelling of one file is refused, and a symlinked path must be
editable at both ends. A tree that overlaps the project is refused when it is constructed. A staged
draft is a `_UnitDraft` rather than a tuple.

Nothing in production calls the tree until P3b1.

#### What the branch carries on top of #260's files

| Change | Files | Rides |
|---|---|---|
| The harness case: unit-feature gating | `tests/test_cvlr_tree.py` | **P3b1**, appended to master's file. It imports `harness`. The build-permit cases were dropped; `tests/test_cvlr_verify.py` covers the permit in **P3b1** |
| `.cvlr_work` out of `NOT_PROJECT_SOURCE`, and `materialize`'s docstring (`f1dd37fc`) | `tree.py` | **Merged** as #408. #260 already refused a tree inside the project |
| The editor's write filter and submit gate, on `check_edit` | `editor.py` | **P5** |

#### ~~P3a2 — Module redirects~~

Dropped 2026-10-14. There is no munge vocabulary to land on its own. A module redirect is now one of
the shapes the editor's charter describes and writes as text (P5), and
`tests/test_cvlr_module_redirect.py` is deleted.

### P3b — A generated harness, and what its verdict means

**Split 2026-10-16 into three, and re-cut the same day.** Measured against master, P3b had become
about +3,250 code and +1,530 tests, not the +1,919 and +1,180 planned; `verify.py` alone was 1,251
lines. The vacuity diagnostic came away first, by moving files rather than cutting them: it is the
second half of the slice's own sentence, a rule that passed for a reason that says nothing about the
program. That became **P3b3**.

The rest was first cut into writing the harness and verifying it. That put the author's state and
tools in one PR and the gate in the next, so the first landed tools with nothing to call them. It
was re-cut along a different line: **what a stamp depends on**. P3b1 submits a draft and stamps it on
its verdicts alone. P3b2 adds everything else a verdict depends on, so each PR's code is reached by
its own `verify_rules`. The re-cut also simplified the records: `rule_names` returns names, one
`RuleSubject` replaces two variants, `adjust_prover_config` takes its two settings as fields, and
`declare_modules` writes only the gated `mod.rs` (`9ac302ae`, `615b80a1`).

The **publish gate** left the slice in the re-cut. `state.py`'s property-to-rule mapping,
`RuleSubject`, `validate_property_rules`, `validate_rule_subjects`, `check_cvlr_completion`,
`HarnessAssumptions`, `CVLR_JUDGE_KEY` and `CvlrGenerationInput`, and `GeneratedHarness`'s published
fields (the skip list and the job link), are read only by `author.py`, and ride **P6**. The `AppliedEdit` they name rides P5, with the lift. The
`CvlrGeneration` and `CvlrJudge` cache markers ride **P5**, whose `editor.py` imports them first.

The **anchor-reach probe** (`tests/test_cvlr_anchor_reach.py` and `tests/data/anchor_reach_probe.rs`,
+260) left the slice too. It is an expensive instrument for one question, whether a rule can reach
an Anchor handler's own code, rather than a test of anything P3b adds. It stays on the branch and
may never go to master.

#### P3b1 — Submit a generated harness draft

**Merged 2026-10-23 as [#267](https://github.com/Certora/AutoProver/pull/267), `9068e362`:** 27
files, +847 −69 code and +616 −60 tests, planned at +750 and +503.

Master submits the CVLR program already in the crate (P2). A generated harness arrives as a draft,
so P3b1 declares each unit's module behind its own cargo feature (`harness.py`), writes the draft
into the shared tree (P3a1), builds it, reads the rules the build lists from the `.so`'s
`.cvlr_rules` section (`cvlr/manifest.py`), and submits those. The draft stamps when every one of them
verified.

Its usage is `verify_rules`, driven through `gate_tools` by `tests/test_cvlr_verify.py`. What that
tool does not reach waits for the slice whose code does, under rule 5:

* `verify.py`: `BuildPermit`, `HarnessTarget.stage`, `CargoCheck` and `VerifyRules`, with the prover
  accounting (`_RunAccounting`). `VerifyRules` always runs `UnanalyzedCexHandler`. Counterexample
  analysis rides **P6** (`AuthorModel`, `CexAnalysis`, the store capture), and the record of
  incomplete checks rode **P3b2b**, whose report first reads it. `_stage_and_submit` takes a
  required `choose`, which sees the section's names and returns the submission to write;
  `verify_rules` and P3b3's rerun each pass their own. A build that lists no rules is refused
  rather than submitted. On the branch, a draft with no rules stamps when every property is skipped
  (`VerifyRules._nothing_to_submit`); skips are the author's, so that path rides **P6**.
* `cvlr/manifest.py`: `rule_names_in_elf`, with `pyelftools`, a new dependency.
* `harness.py`: `HarnessModule`, and `CvlrArtifactStore` with `declare_modules`. `GeneratedHarness`
  carries only what the store writes; its published fields ride **P6**, and the store's
  `_job_info_payload` rides **P7**, whose `entry.py` writes `job_info.json`.
* `state.py`: only what the gate reads, `PROVER_VALIDATION_KEY` and the generation state.
  `LastVerdicts` rode **P3b2b**.
* `composer/prover/core.py`: `UnanalyzedCexHandler`.
* Tests: `tests/test_cvlr_verify.py` and `tests/test_cvlr_manifest.py`, new in the PR; the
  feature-gating case in `tests/test_cvlr_tree.py`; the accounting case in
  `tests/test_cvlr_plumbing.py`.

**What review changed.** The run accounting left `verify.py`: `composer/prover/accounting.py` is
shared by CVL and CVLR, and takes the build permit when it is constructed. The per-unit prover lock
is gone; staging a draft goes through the build permit, and the build steps follow staging in one
session. The gate submits with no counterexample handler, so `UnanalyzedCexHandler` did not
land: `verify_rules` reports a violated rule itself, and its report leaves the counterexample out.
Counterexample analysis still rides **P6**. Unit features are prefixed `certora_unit_`, the conf
directory is `submission_dir`, the deliverables stay out of the working tree, and the unit
submission helpers (`submission_for`) are `VerifyDeps` methods. `rule_names_in_elf` refuses a
second `.cvlr_rules` section and leaves any other unreadable file to pyelftools: the ELF64 and
`SHT_NOBITS` checks went in review, since rustc produces neither.

**A follow-up the review asked for: choosing which rules to run.** `verify_rules` always submits
every rule the build lists, and the reviewer prefers that it take a selection. Postponed; see
[cvlr-todo.md](./cvlr-todo.md) U34, which also says what a selection needs from the stamp and the
conf.

**What P3b1 carries from #258's review.** `_stage_and_submit` (`cvlr/verify.py`) implements it,
tested by `tests/test_cvlr_verify.py`. Two submissions of one crate share its target
directory, so they also share the `.so`, and the Prover's local phase rebuilds and uploads it. A
sibling's build with other features could replace the `.so` before this job uploads it. #258
settled on one shared target directory; one directory per submission was tried and backed out, at a
cold dependency build and about 1 GB of disk per unit. So the permit is held from staging until
`on_prover_link` fires, or until `run_submission` returns if the CLI fails before uploading.
`prepare_submission`'s docstring states this contract. That serializes each submission's local
phase, a warm program-crate rebuild plus the upload, but not the cloud wait. P3b3's unsat-core run
goes through the same `_stage_and_submit`, so it takes the same permit.

#### P3b2 — A verdict depends on more than the draft, and what it means

Planned as one PR, +1,062 code and +577 tests, and opened as #268. Rebased onto master after #267 it
was about +1,180 code and +800 tests, and on 2026-10-23 it was split along a line the state already
drew: the inputs a verdict depends on, and how a verdict that is not `VERIFIED` is read. Each half's
code is reached by its own `verify_rules`.

##### P3b2a — A verdict depends on more than the draft

**Merged 2026-10-27 as [#268](https://github.com/Certora/AutoProver/pull/268), `70f5850a`:** 13
files, +661 −46 code and +562 −14 tests, planned at +668 and +520.

A summary, an edit to the program, or a prover setting changes what a green rule means, and none of
them is in the harness source. P3b2a stages them with the draft and puts them in the stamp
(`tuning_history`), so a change to any of them drops a stamp earned before it. The stamp's
predicate is still P3b1's: every listed rule verified.

* `author_tools.py` (moved out of `verify.py` on the branch, `487232d2`): `summarize_for_prover` and
  `adjust_prover_config`, which `gate_tools` binds next to `verify_rules`.
* `tuning.py`'s summary half (`SummaryDirective`, `TuningFiles`) and `conf.py`'s `OptimisticLoop`.
* `state.py`: summaries, `vfs`, `prover_settings`, `VersionedHistory`, and `tuning_history`.
* `verify.py`: `BuildPermit.stage` writes the summaries file and lays the unit's edits over the tree
  with the draft; `VerifyDeps.submission_for` takes the settings from state; the report names
  summary directives that matched nothing.
* `composer/cargo/symbols.py`: summary directives that match no symbol in the build. It reads symbols
  with `pyelftools`, which P3b1 added, and demangles with `rustfilt`, as the Prover does. `rustfilt`
  is a prerequisite of a run, listed in `README-solana.md`; master's `README.md` does not mention it.
* Tests: `tests/test_cvlr_tuning.py`, `tests/test_cvlr_symbols.py`,
  `tests/test_cvlr_prover_settings.py` (its cases came out of `tests/test_cvlr_author.py`, P7), the
  conf cases in `tests/test_cvlr_plumbing.py`, and additions to `tests/test_cvlr_verify.py`.

**What review changed.**

* **Prover settings.** `adjust_prover_config` writes a `SettingsEdit` holding only the fields it
  set, and the `prover_settings` reducer (`merge_settings`) applies it, so two calls in one graph
  step that set different fields both land (`a878f3a6`). Every `loop_iter` change needs a `why`,
  as does turning `optimistic_loop` on; turning it off alone does not (`2057128c`, `8c7dd422`). The
  tool's text says that under `optimistic_loop` the bound is assumed rather than checked, so it is
  part of what a verdict means.
* **`optimistic_loop` is a plain bool** (`8a6adfd4`). The `why` is required but not stored, because
  nothing on #268 read it back. The branch keeps `OptimisticLoop(why=…)`: the judge briefing
  (`HarnessAssumptions`, in `state.py`) reads the reason. The stored reason rides **P6** with that
  briefing.
* **No per-unit summaries file** (`8a6adfd4`). The unit's directives are rendered from state straight
  into the composite file the conf names.
* **Reading symbols** (`cb58abdb`, `16af7948`). `prover_function_names` counts undefined call
  targets as well as defined functions, as the Prover numbers both. `demangle` runs `rustfilt` as an
  async subprocess. A failed or short `rustfilt` run raises `RustfiltFailed` or `RustfiltMismatch`,
  and an unreadable symbol table is said in the `verify_rules` result rather than read as every
  directive matching. `nearest` ranks suggestions by `difflib` similarity to the pattern.
* **The inert-summaries note** is a typed template (`_InertSummaries`, `5ef4c53f`), so
  `template_manifest.json` gained its entry.

The commits cited are #268's own, squashed in the merge. `eric/solana-staging` took all of it back
(`70b009a7`, `c5fe4241`, `98c681ee`, and the merge of master, `5e2f7470`) except the plain bool, and
`feature/solana` has it through that merge.

##### P3b2b — What a verdict means

**Merged 2026-10-30 as [#280](https://github.com/Certora/AutoProver/pull/280), `b45e74b1`:** 47
files, +819 −165 code, +634 −88 tests and 573 lines of fixtures, planned at +514 and +279. Branch
`eric/cvlr-verdict-meaning`.

A rule that did not verify may expose a real defect, may have stopped on an assertion the Prover
generated, or may have no verdict at all. P3b2b tells those apart and stamps when every listed rule
is accounted for: an unmarked rule verified, and a rule marked with `expect_rule_failure` is
`VIOLATED` on its own assertion.

* `verify.py`: `unaccounted` and `accounted_for` decide the stamp; `_verdicts_note` renders the
  run's notes from one template, `composer/templates/cvlr/verdicts.j2`; `verify_rules` judges
  `LastVerdicts` again before submitting.
* `author_tools.py`: `expect_rule_failure` and `expect_rule_passage`, which only record the marking.
* `state.py`: `LastVerdicts`, `external_functions`, and `CheckingExtra` from `composer/authoring/state.py`.
* `externals.py`: `external_warnings`, the CVLR filter over the alert report.
* `composer/prover/ptypes.py`: `GeneratedKind`, the `AssertOrigin` union and `classify_violation`;
  `composer/prover/results.py`: `assert_origin`, `AlertReport | UnreadableAlertReport`,
  `FetchedResults`; `composer/prover/cloud.py`: `_fetch_alert_report`; `composer/prover/core.py`:
  `ProverReport.alerts`, `ProverReport.incomplete` keyed by `RulePath`, and `rule_outcomes`.
* `composer/authoring/state.py`: `make_verdict_stamper`, and `check_completion` taking each session's
  stampers. Every backend's gate changed with it: foundry's `forge_test`, rustapp's `validate`, and
  each CVL buffer's prover stamp now cover the names of the marked checks.
* Tests: `tests/test_assert_origin.py`, `tests/test_cvlr_expected_failures.py`,
  `tests/test_cvlr_externals.py`, `tests/test_prover_alert_report.py`, and additions to
  `tests/test_cvlr_verify.py` and `tests/test_solana_cex_trace.py`. The fixtures are unedited Prover
  output under `tests/data/solana_cex/assert_origin/`.

**What review changed.**

* **Violations are classified by `assertOrigin`, not by message prefix.** `LoopUnwound` and
  `OverflowUnproven` are gone. A Prover limit is an `IncompleteCheck` carrying its `GeneratedKind`;
  `panic` and `memcpyOverlap` check the program, so they stay property violations. A kind this
  version does not know is an incomplete check and is logged, so a new Prover limit cannot become a
  finding unnoticed. A missing key reads as the rule's own assertion. CVLR runs on Prover master;
  the release it pins before shipping must report `assertOrigin`.
* **A marking no longer re-decides the stamp in the tool.** The markings are part of every verdict
  stamp (`make_verdict_stamper`), so changing one invalidates the stamp the way an edit does.
  `verify_rules` then stamps without submitting when the last run is of the same draft and is
  accounted for under the current markings, as CVL's `collect_results` re-reads the prover history.
  `LastVerdicts.draft` is the draft digest without the markings. `_remarked`, `stamp_under` and
  `tests/test_cvlr_restamp.py` did not land.
* **A rule can be marked before it has run**, for a defect shown by tracing the program. A marked
  rule that verifies, or that stops on a Prover-generated assertion, blocks the stamp.
* **The alert report is generic.** `ProverReport.alerts` carries the whole report, fetched with the
  results client and parsed in memory rather than written to the results directory. Picking out the
  external-function warnings is CVLR's (`externals.py`). A report that could not be read is said as
  such, not reported as a run with no external functions.
* **The notes are one template**, `verdicts.j2`, in place of five. Its loop advice says a summary
  directive cannot name a loop.

**The merge back into `eric/solana-staging`** (`42f0507c`) took #280's design and ported the
branch's later work onto it:

* `LastVerdicts` keeps the branch's `rules`, the listing the publish gate and `GeneratedHarness`
  read (**P6**). `_nothing_to_submit` (**P6**) stamps with `PROVER_STAMPER`.
* `PROVER_STAMPER` and `FEEDBACK_STAMPER` live in `cvlr/state.py`, as foundry's do, and
  `check_cvlr_completion` (**P6**) passes both. On master the prover stamper is `verify.py`'s
  `_PROVER_STAMPER`; P6 moves it.
* `HarnessAssumptions.external_functions` (**P6**) is `ExternalWarnings | UnreadableAlertReport`,
  and the judge's briefing says when the report could not be read.
* `_CaptureCallbacks` (**P6**) classifies only a violation that has a counterexample.
* `verdicts.j2` keeps the branch's "bound once, then restate below the handler or skip" advice on
  `Cannot overflow` (`0accd84d`), which postdates #280's fork. It rides **P3b3**, the next PR to
  touch the gate. `external_functions.j2` keeps the extraction and `mock_fn` advice, which rides
  **P5** with the editor it names.
* The failed-job alert errors and the alert report share one fetch through `results_api`
  (`_alert_report_text`); the rename still rides **P3b3**.

#### P3b3 — Why a rule passed vacuously

+706 code, +406 tests and 163 of fixtures, planned at ≈ +630 and +299. Branch `eric/cvlr-vacuity`,
[#295](https://github.com/Certora/AutoProver/pull/295), opened 2026-11-02, **merged** 2026-12-18
as `53f233c0`.

`composer/spec/cvlr/vacuity.py` and its two prompts, and `explain_vacuity`, the tool in `verify.py`
that uses it: `VacuityDeps`, `ExplainVacuity`, and its entry in `gate_tools`.

The Prover writes a core for any check its solver proves, but a Solana vacuity check usually never
reaches the solver: the presolver reduces it to a no-op (the account-array drop loop). So the tool
reruns the one rule with the check off and cores on, under which a vacuous rule verifies, and reads
the core of that proof. Whether the core contains the rule's own assertion is decided without an
agent, and it decides what the author should do next; an analyst then reads the core against the
harness and the program.

Everything it needs on the way is its alone:

* The submission purpose in `conf.py`, `CheckVerdicts | CollectUnsatCore`, with
  `RunOverlay.purpose`, `Submission.purpose` in `prover.py`, and the case in `solana_conf` that turns
  `rule_sanity` off and `coverage_info` on. None of it is on master, so P3b1 has no single-variant
  union waiting for its second variant.
* The rerun's own `choose` for `_stage_and_submit`: it refuses a rule the build's section does not
  list, and returns the one-rule unsat-core submission. New work: the branch predates the section
  and checks the rule against `rule_names(draft)`.
* `fetch_unsat_cores` in `report_prover.py`, which hands POU the `/output/` view, as
  `fetch_run_verdicts` does.
* `results_api`, the public name for `cloud.py`'s `_results_api`. `verify` is the first reader
  outside `cloud.py`.
* `composer/spec/core_analysis.py`, `format_core_analysis`, which renders both CVL's
  `SanityAnalysisResult` and the new `VacuityAnalysis`.
* The `verdicts.j2` `Cannot overflow` advice and the `results_api` rename, carried from the merge
  of #280 (above).

**What the first review of #295 changed** (`c3ac6e31`, `bdcf1a1d`, `8663371d`):

* `core_finding` takes the rule's assertion to be the `[in UC]` `ASSERT` carrying
  `cvl.user.defined.assert` (Prover 8.20.0, EVMVerifier #8656). The Prover's own checks, and an
  unresolved CPI's assert, are `ASSERT`s too, and the CPI's carries the same `snippet.cmd := Assert`.
* `rule_core` reads the cores under a rule as alternative minimal cores of one check, and prefers
  one without the assertion. `fetch_unsat_cores` takes them in the order `unsat_core_map.json`
  lists them.
* `explain_vacuity` requires the report to name the rule `VERIFIED`, reports a failed build's
  diagnostics as `verify_rules` does, and gives one next step for an assertion in the core: the
  code after it, first a missing `core::mem::forget(accounts)`. The analyst prompt compares the
  drop loop with the conf's `loop_iter` rather than assuming 2.
* Dropped: `job_input` (see S4 in wave 1); the `_record_link` hook and `_DiagnosticAccounting`, so
  the rerun records its link like any other run and `accounting.py` is untouched; and the two
  unsat-core template fragments. The CVLR prompt describes the Solana core format on its own, and
  `sanity_tool_prompt.j2` keeps master's text.

**The refresh and the later reviews.** On 2026-12-18 #295 merged master (`39336bf0`) and came
out of draft. #392's recursion hunks stayed on the branch, and so did #374's test hunk, which went
with #374's own master row. Three more review rounds followed:

* `explain_vacuity` reports a core it cannot read, reads a local run's cores through
  `results_api_for`, and names every assertion in the core. The guidance says what to do when a
  later `cvlr_assert!` is missing from the core.
* The finding, the answer and the analyst's input are Jinja templates (`cvlr/vacuity_*.j2`). The
  in-core and not-in-core guidance is written once, and the tool, the answer and the analyst's
  system prompt all include it.
* `explain_vacuity` refuses unless the last `verify_rules` run reported the rule `SANITY_FAILED`
  under the current draft, summaries, edits and conf. The diagnostic job has its own `msg`. A
  harness that leaks its account array (`Box::leak`, K14) is not this cause, and the leak is the
  fix when something borrows the array.

The Prover-side report this was once meant to give way to (EVMVerifier #8803) is described in the
PR as a possible long-term improvement, not something planned around.

**On staging** (seventeenth sync, `39ff8850`, and the follow-up): the reviewed version replaced
staging's first cut. Staging keeps #392's recursion settings in the analyst's prompts and in
`VacuityMitigation`, `checks_digest` (its name for `draft_digest`), the
`gate_tools(target, …)` signature, `job_input` for its other callers, and `render_finding` for
`certora-cvlr vacuity`.

Nothing in P3b1 or P3b2 imports `vacuity`; its other importer is `author.py` (P6). `tests/test_cvlr_vacuity.py`
stubs the submission, the results API and the analyst, so it needs no toolchain, network or model.

### K1 — A knowledge bundle, its second instance, and the CVLR recipes

+1,386 −114 code and +177 tests, planned at +1,220 and +170; 526 lines of the code are
the recipes K4 to K14 that the branch added after the cut. Branch `eric/cvlr-kb-bundle`, [#298](https://github.com/Certora/AutoProver/pull/298), a
draft on master, opened 2026-11-05.

The old **S6**, **K1** and **K2** as one PR: `KnowledgeBundle`, a `KBRecipe` generic over its
channel vocabulary, `@cache`s keyed by bundle, `kb_tools(bundle)`, a `kb_index.j2` that does not
name CVL in prose a second corpus would inherit — *and* `CVLR_BUNDLE`, `CVLR_FACTS_BUNDLE`,
`with_cvlr_context`, `with_cvlr_facts`, `composer/kb/resources/cvlr_baseline_facts.md` (the ~400
lines of run-invariant CVLR and prover fact factored out of the author's system prompt), and the
CVLR recipes: `cvlr_recipes_index.yaml` and its fourteen bodies, K1 to K14. It was cut on
2026-11-05 with K1 to K3. On 2026-11-16 it merged master after #299 (`fc2c9224`) and took K4 to K14
from the branch (`1c8af28f`), resolved against its first cut (`6ff0dde8`) so its review fixes stayed.
The facts document's loop ladder and munge passages moved into K4 and K11 with them.

**2026-12-11: #298 brought up to staging.** It merged master through #379 (`813c68a3`). It then
took staging's kb in `4043a00e`, merged three ways against the staging commit it was cut from. So
#298's review changes met staging's later work:

* K15 to K20 came in. The review-era K15, nonlinear arithmetic, was dropped for staging's K15 and
  K17, and its NativeInt corrections moved into the facts' nonlinear section.
* The index now carries `pushed_on`. The bundle is generic over the recipe type, and
  `recipes_pushed_on` / `pushed_recipes` look a symptom up. `AnalysisErrorKind` came into
  `composer/prover/ptypes.py` with it.
* `recipe_index_document` and `recipe_bodies` are public.

The review's names (`CVLR_SOLANA_BUNDLE` and its siblings), the SUMMARY channel in place of MOCK,
`extra="forbid"` and the channel-legend check were kept. **Staging has none of these yet:** it
still says `CVLR_BUNDLE` and MOCK. K21, recursion (#392), came after the refresh and is not on
#298. It belongs to the held recursion work, not to K1.

**2026-12-17: merged** as `56c9c4e5`. The last review round (`bf83053d`) synced K21 and the
`native_math` passage from staging after all, so #298 carries the four `CONF` settings. It also
added `[6000]` to K19, made `KBRecipe` forbid unknown keys and repeated ids, and made
`recipes_pushed_on` / `pushed_recipes` take the recipe set. Staging took it in `db9e9c43` and
adopted the names; its own corrections (`76542414`) were already in #298.

**What K1 leaves on the branch.** The index declares `pushed_on`, but #298 has no reader of it
yet. Acting on a push is the `verify.py` and `verdicts.j2` hunks, which attach a recipe's body
to a result. Those need the typed prover failures, which are not on master. If #298 is still
open when the typed failures land, it takes those hunks. Otherwise they ride **P6**.

**The recipes are here because the bundle cannot be built without them.** `CVLR_BUNDLE` loads
`cvlr_recipes_index.yaml`, and `test_cvlr_bundle.py` checks that every recipe it indexes exists.
K2 was planned as content to land last, once the capture triage had settled what survived. The
triage is done: two of 27 candidate entries survived, K1 and K2. K3, sysvars read directly, came
from the stake benchmark. K4 to K14 came from moving the author's prompt passages into recipes and
from the benchmark runs since. What is left to add is whatever a run shows the author is missing,
which needs no slice of its own.

**This is the one PR that lands ahead of its reader on purpose, and the reason is the criterion
itself.** S6 alone is a refactor with one instance, which is the shape the feedback is about: a
reviewer is asked to judge a generalization against a future second user. S6 *with* `CVLR_BUNDLE` is
the generalization and its second instance in the same diff — `test_kb_bundle.py` renders a bundle
that is not CVL's, using the API the way production will. Its first reader in production code is
P5's munge reviewer, through `with_cvlr_facts`. The author's prompt tests in P6 render the bundle
beside the author's own prompt.

Splitting it the other way — bundle to master, CVLR content later — is rule 4's instinct and it is
wrong here: it produces exactly the caller-less abstraction this re-partition exists to stop.
Keeping them together also keeps the two review audiences in one diff, where the CVL owners can see
what their eight agents' context mechanism is being generalized *for*.

**What the cut changed.**

* Taken beyond the file map, so master still works: the two `kb_tools` callers on master
  (`composer/spec/services.py`, `composer/workflow/executor.py`) pass `CVL_BUNDLE`;
  `tool_display.py` takes only the `get_cvlr_recipe` display and its `kb_displays()` entry, since
  `kb_tools` looks a display up by tool name; `template_manifest.json` takes only the
  `index_template` hunk for `kb_index.j2`.
* Left for **P6**: the two `test_cvlr_bundle.py` cases that read the author's system prompt
  (`test_no_section_is_in_both_the_bundle_and_the_author_prompt`,
  `test_the_author_prompt_keeps_what_only_the_author_can_act_on`).
* K3's test is in `test_cvlr_bundle.py`, not a hunk of `test_cvlr_knowledge.py`, which is P6's and
  imports P4 and P6 modules. P6 drops `test_the_author_is_told_sysvars_are_read_directly` when it
  lands.
* CVL agents' rendered recipe index gains the channel legend and says "the recipe's id" rather than
  `Rnn`, so their cached prefix changes once. The PR says so.
* The CVLR facts name author tools that arrive with P5 and P6 (`put_harness`,
  `summarize_for_prover`, `code_editor`, `adjust_prover_config`, `record_skip`).

### P4 — The Anchor surface and the worked example — folded into P6

Cut as draft [#401](https://github.com/Certora/AutoProver/pull/401) on 2026-12-18 and closed the
same day. Its files land with **P6**.

`anchor_surface` reads an Anchor program's handlers and accounts structs from its source,
`rust_source` holds the scanner primitives it uses, and `example` builds the worked example from
what it read. The only reader of the example is the author agent. As first planned, P4 had nothing
that rendered what it built: 18 of its tests rendered P6's prompts. On staging, the Anchor branch of
"observe post-state" moved into `cvlr/anchor_handler_shape.j2`, rendered by
`anchor_handler_shape(example)`, and the author's prompt takes the result as `anchor_shape`
(`None` when a framework's shim section replaces it). The rendered prompt is byte-identical for no
example, a source example, a model example and each shim. That gave P4 a renderer, but still no
caller on master, which is the shape this plan's re-cut exists to refuse. So it folds into P6,
where `author.py` passes the rendered block into the prompt.

What the cut settled, and staging keeps:

* The tests of other prompt wording moved out of `test_cvlr_worked_example.py` into
  `test_cvlr_knowledge.py`: the arithmetic guidance, the conf, and the judge's lemma and stand-in
  checks.
* `test_a_declared_type_cannot_close_the_comment_it_is_rendered_in` had been reading the first
  ```` ```rust ```` block of the whole prompt, which is not the example's. It now checks the
  example's block, and that the escaped text stays inside the comment.
* `guidance.py` and `backend_guidance.j2` moved to **P7**, with their reader, `pipeline.py`.
* The docstrings no longer cite `docs/cvlr-backend-plan.md`, which master does not have.

### C7b — The CVLR API corpus

**Cut 2026-11-16 as [#312](https://github.com/Certora/AutoProver/pull/312)**, a draft on
`eric/cvlr-api-corpus` (`af6977b6`). It is +2,317 −17 code, +1,147 tests, 19,751 lines of
fixtures, and `docs/cvlr-api-docs-plan.md` (+392), which the code cites throughout. It differs from
the branch in four ways:

* **No `--replace`.** `populate_cvlr_rag.sh` ingests without it, because master's `ragbuild` and
  `rag_import` do not have it yet. The flag comes back with the corpus-rebuild fix, which goes to
  master on its own.
* **`test_cvlr_research.py` holds only the tool cases.** The corpora, tools and generations cases
  are in it. The cases that import `cvlr_research` or read its prompt ride P6.
* **`tests/test_cvlr_recipe_examples.py` came late.** It reads K1's recipe index, so it waited for
  #298 to merge, and landed with #312.
* **`binding`, after #311.** One test read `SOLANA_V3.chain_crate.version` as cut. #311 merged
  first, and #312 merged master after it (`f656245a`) and renamed it (`02a07060`).

The comments that named `cvlr_research`, `cvlr-knowledge-plan.md`, or the corpus's history now
describe only what is on master. No tool-display entries ride here; they come with the research
agent. #307, the SQLite corpora, conflicts with this PR's Postgres registration, and whichever
lands second moves `cvlr_api_kb` onto the other's storage.

**#307 merged first (`eb5c5b1a`), so #312 moves.** Staging took it in the master merge after #307:
`cvlr_api_kb` is now `composer/rag/corpora/cvlr_api.sqlite` (`CVLR_API_CORPUS`, registered in
`KNOWLEDGE_BASES`), committed beside `cvlr.sqlite`, and both are rebuilt by `populate_cvlr_rag.sh`,
which `refresh_rag.sh` now runs. The keyword tools take #307's `KeywordQuery`. The Postgres role,
the Solana image's `api-manifest` step, `setup-db`'s CVLR ingest and the `--replace` flag are gone.
#312 should take the same shape from staging.

**2026-12-11: #312 moved onto SQLite** (`4407179e`, merging master through #379).
`CVLR_API_CORPUS` is registered as `cvlr_api_kb` in `KNOWLEDGE_BASES`, which now maps a tag to a
`RagLocation`. `manual_headers` moved onto #307's `ComposerRAGDB`, and `populate_cvlr_rag.sh`
rebuilds corpus files. Unlike staging, #312 does not commit `cvlr_api.sqlite`, because master does
not commit `cvlr.sqlite`.

**#312 and staging have diverged.** #312's review commit `d733bb73` made these changes:

* The lookup tools find a row by header path, not by full-text search.
* The producer reads rustdoc through pydantic models, in a new `composer/cargo/rustdoc.py`.
* The shared header layout moved to a new `composer/rag/cvlr_api.py`.
* `--chain` is required.
* The trimmed rustdoc fixtures went, replaced by hand-written items and an expensive live test.

`b516fe51` dropped `docs/cvlr-api-docs-plan.md` from the PR. None of this is on staging. Staging
added two things #312 lacks:

* #391 gives every public module an entry. It is in `cvlr_api_docs.py` and `cvlr_api_rag.py`.
* The cvlr 0.6.5 and 0.6.6 pins (#385, #391) rebuilt `cvlr_api.sqlite`.

Before #312 leaves draft, one of two merges is due: staging takes #312's branch, or #312 takes
#391's producer change. `cvlr_api_docs.py` is the file where they conflict. Whichever way it goes,
the corpus has to be regenerated against the current pins.

`composer/scripts/cvlr_api_docs.py`, `composer/cargo/doctest.py` and `composer/tools/cvlr_api_rag.py`.
The first is the producer:
it runs `cargo rustdoc --output-format json` over the releases `reference.py` pins and writes a
manifest that `rag_import` ingests as `cvlr_api_kb`, with every compilable example in the crates'
doc comments compiled against the pin by the second. The third holds the three tools over that
corpus: `cvlr_api_search`, `cvlr_api_lookup` and `cvlr_api_surface`. The corpus registration comes
with them: a role and schema in `init-db.sql`, `CVLR_API_DEFAULT_CONNECTION`, and a
`KNOWLEDGE_BASES` entry. That entry is the one `rag_import` resolves a manifest's
`knowledge_base` through. `populate_cvlr_rag.sh` loses its manifest discovery, and generates and
ingests the API manifest beside the manual. `cvlr_rag.py`'s docstrings now say that `cvlr_kb` is
the manual, and point the question of whether an item exists at `cvlr_api_lookup`.

**It used to be wave 3, and it was held back for a reason that no longer applies.** The old C7b was
only the discovery seam: the manifest was produced in `certora-cvlr-kb`, and that producer was
expected to be reworked. It was reworked by moving it here, so the seam C7b would have landed has
been deleted, and the producer is now in this repo and in the test suite.

**What justifies it is the same thing that justified #244.** The producer, the ingest and the tools
together are a capability someone can run today: `populate_cvlr_rag.sh` builds the corpus, and the
tools answer from it. `test_cvlr_api_docs.py` drives the producer over trimmed payloads from a real
rustdoc run. The tool half of `test_cvlr_research.py` drives the tools against a corpus the
producer built. The agent that holds those tools arrives in P6, so this PR has to land before P6.
It also has to follow **P1b**. It builds one corpus per platform generation, so it imports
`reference.generations` and `reference.GitCommit`, which P1b lands and which replace
`reference.reference_for`, beside `crates.CVLR_PREFIX`, which is on master already.

**The fixtures are most of its size.** `tests/data/cvlr_rustdoc/` is 19,751 lines of JSON in five
files. They are trimmed from a real run rather than written by hand, because a hand-written payload
would encode the author's belief about rustdoc's schema, and that belief is the thing most likely to
be wrong. A reviewer should read the test, not the fixtures. Decision 2 asks the same question about
P9's tape, at a smaller scale.

Its one `KNOWLEDGE_BASES` entry is `cvlr_api_kb`, for `rag_import`; nothing registers a search
factory for it ([decision 8](#decisions-to-make-before-starting)).

The `PROVENANCE` stamp now has a reader, so it rides here. `populate_cvlr_rag.sh` prints it, which
is what the deferral in *Dropped: naming the CVLR corpus by tag* was waiting for.

### P5 — The munge editor

**Merged 2026-12-29 as [#402](https://github.com/Certora/AutoProver/pull/402), `2f6933d8`:** 20 files, +2,799 −212.

What review changed:

* **The compile gate checks every edited crate, not only the verified package.** cargo's
  `compiler-artifact` messages say which local crates the build compiled and with which features
  (`BuiltLibrary`). An edit in a crate built without the unit's feature is refused (`NotActivated`).
* **A submission also has to compile with the unit's feature off** (`check_without_the_unit`), which
  is the half the user ships.
* **A turn that calls `submit_edit` calls nothing else**, a second `submit_edit` included.
* **The editor sees the harness, and compiles its edits before a review** (`check_edits`).
* **`native_math` is held out of the editor's charter on master** (`a2a6fe41`). It is exact only
  under `-solanaTACSoundSignedMath`, which master's `BASE_CONF` does not pass. Staging keeps it.
  The PR that adds the flag to master reverts that commit's text.

The path-aware edit id went as [#403](https://github.com/Certora/AutoProver/pull/403). It changed the three `commit_edit` ids in the vault tape,
which the sync recomputed.

`composer/spec/cvlr/editor.py`, `composer/cargo/depinfo.py`, the two prompt templates, and the
editing core lifted out of the EVM editor (`8105adc4`): `composer/spec/source/munge/{edit_tools,
edit_store,munge_agent,vfs_diff}.py`, with `composer/spec/source/{author,live_explorer}.py` and
`composer/spec/cvl_generation.py` moved onto it. `AppliedEdit` moves into `edit_store.py` with the
lift. `context.py` gives it the `CvlrGeneration` and `CvlrJudge` markers, and `verify.py` its gate
hunk: `batched_with_a_change` and `VERIFY_TOOL`, so a gate batched with an edit is refused (#325,
#336). #354's refusal of a second `commit_edit` / `revert_to_edit` in one turn comes with the lifted
core. The tests are `tests/test_cvlr_editor.py`, `tests/test_cvlr_gate_batching.py` and
`tests/test_edit_tree_batching.py`.

**What the cut left out.** The report's `SourceEditRecord` is already on master, along with the
`source_edits` hook. `tests/test_cvlr_source_edits.py` tests `pipeline.py`'s collection of the
edits, so it rides **P7**. `who-edits-the-program.md` stays on staging, in **D**: it is mostly the
history of the record kinds the text editor replaced. The editor's docstrings no longer cite it.
The editor prompt names cvlr 0.6.3+ APIs (`narrow_lit!`, the fixed narrowing), as K15 and K17 do.
Master has them since the pin follow-up (#404). `cvlr/external_functions.j2`'s extraction
and `mock_fn` advice did not come along either. That change also regroups the warnings in
`state.py` and adds the recursion list, which is the bundle's, so it waits for P6's cut.

The lift changes the EVM editor, which keeps passing unchanged. It could go to master ahead of P5 on
its own, but it is then a refactor whose second caller is not in the diff.

`depinfo` — which sources a build actually compiled, from rustc's `.d` files — has exactly one
caller anywhere, and it is the editor: an edit to a file the `certora` feature gates out does not
reach the build, and the editor is what needs to know. In the old plan `depinfo` was in **R1** and
the editor was in **C3b**, wave 2 and wave 3.

First production reader of K1's bundle: the reviewer gets `with_cvlr_solana_facts`, the bundle without
the recipe index, since it holds no tool to retrieve a recipe. The editor gets no bundle.

### P6 — The authoring loop

**It carries what was P4**: `composer/spec/cvlr/{anchor_surface,example,rust_source}.py`,
`composer/templates/cvlr/anchor_handler_shape.j2`, `tests/test_cvlr_anchor_surface.py` and
`tests/test_cvlr_worked_example.py`, about +830 code and template and +610 tests. `author.py` is
their one caller: it reads the surface, picks the worked example, and passes
`anchor_handler_shape(...)` into the author's prompt. See
[P4](#p4--the-anchor-surface-and-the-worked-example--folded-into-p6).

**It also takes two things P3b1 left out.** Counterexample analysis: `verify.py`'s `AuthorModel`,
`CexAnalysis` and `_CaptureCallbacks` (less the incomplete-check record, which P3b2b landed), and
`VerifyDeps.analysis`. `author.py` binds the model, so a reviewer cannot judge it before then. The
source parse that `rules.py` did is gone (`02db8db0`). `author.py` and the publish gate in
`state.py` read the rule list the verifying build stored, as P3b1's gate does.

`composer/spec/cvlr/author.py`, the four authoring prompt templates, and
`composer/spec/cvlr_research.py` with its two templates.

**The author's CVLR channel is the research sub-agent.** The draft of this section gave P6 the
crate-source mount, `crate_mount` and `source_tools`. Those were deleted on the branch in `5b2afeff`,
after a corpus-only run showed the corpus could replace them. That run is recorded in
[cvlr-api-docs-plan.md](./cvlr-api-docs-plan.md) §8.1: 51 research calls, zero compile errors
in 2h47m. `cvlr_research` binds C7b's three API tools and `cvlr_kb`'s three manual tools, and is
told that the API corpus wins when the two disagree. It goes to the author and to the judge. Before
this change the judge had no CVLR knowledge channel at all, because it had the mount and no corpus.
The researcher lands here and not on its own: the author and the judge are its only callers, and
the prompt fragment that tells them about it, `cvlr_research.j2`, is included by their two system
prompts. The `cvlr_research` and `cvlr_api_*` entries in `tool_display.py` come with it.

**`cvlr_rag_tools.j2` should be deleted here, and that is new work.** #244 landed it for this PR's
prompt to include. That prompt now includes `cvlr_research.j2` instead, and the author no longer
holds the manual tools directly, so nothing would ever render it. The branch still carries it
unchanged, along with its case in `tests/test_cvlr_rag.py`, so the deletion has to be written. The
test's other half, that the three manual tools bind, stays.

**The corpus half has landed.** [#244](https://github.com/Certora/AutoProver/pull/244) merged on
2026-09-22 as `7d435150`, and it carried `cvlr_rag_tools.j2` despite the advice to hold the template
back for the prompt that includes it. That advice is moot now. The template is on master with no
renderer until this PR. #244 also landed the pieces this section used to list as P6 hunks:
`CVLR_DEFAULT_CONNECTION`, the `cvlr_rag` schema in `init-db.sql`, `ragbuild`'s `<blockquote>`
case, the manual half of `populate_cvlr_rag.sh`, and `tests/test_cvlr_rag.py`. #244 also added
two things the plan had not: `ragbuild --corpus {cvl,extended,cvlr}`, and one search-result
renderer, `composer/rag/render.py`, shared by every corpus. What remains on the branch in those
files is C7b's.

**What the cut left out** (#420, 2026-12-30):

* To **P7**, with the pipeline that uses them: focus mode and `checked_at`, `tool_display.py`'s
  display groups and its `cvlr_api_*` / manual entries, `unestablished_parts`, the
  `run_work_directory` case, the live loop-bound test (`tests/test_cvlr_loop_bound.py`,
  `tests/data/loop_bound_probe.rs`), and the cases that read the vault scenario.
* To the **typed-failures PR**: the recipes pushed from alerts and statistics, and the timeout streak.
* To the **Prover-master bundle**: recursion, summary effects, `native_math`, and the havoc wording.
  P6's prompts say an unresolved call writes nothing, as master's `BASE_CONF` has it.
* **Not going to master:** `tests/test_cvlr_build_permit.py` and most of
  `tests/test_cvlr_verify_report.py`, which master's `test_cvlr_verify.py` already covers. The
  latter's alert cases ride the typed-failures PR.

The shared `CacheKey` gains `survives_budget_pressure`, so P6 changes `composer/spec/context.py` too.
`TrivialFanoutCexHandler` takes the analysis template as `instructions`, with EVM's as the default.

**What the reviews changed.** Staging took all of it in the twenty-first sync:

* `batch_cvlr_generation` takes `reference: ChainReference` in place of `caveats` and `shim`, and reads
  the target from `verify`. `AuthorModel.bind` takes the cache marker with the model. Staging's
  pipeline followed: `CvlrDeps` holds the `reference`.
* `LastVerdicts` holds the job link and the external functions, and its `checked` digest leaves out
  the skips, so a reworded skip is stamped again without a submission.
* The judge is refused until `verify_rules` has stamped the draft.
* A marking that names no rule the build listed blocks the stamp, and `GeneratedHarness` publishes
  the expected failures.
* The judge's stamp covers the reasons it was shown, so rewording one goes back to the judge without
  another submission. Staging extends that to the reason for `optimistic_recursion`, and changing one
  setting's bound leaves the other setting's reason alone. The Prover-master bundle takes both.
* A rule's subject is never harness code. A path under `crate::certora::` is refused, and a rule that
  verifies a lemma names the program function whose proof uses it.
* A unit cut by its budget carries the draft its wrap-up alert found (`before_wrapup`) to the next
  run, in place of the one the author pruned. `LastCvlrAttempt` moved to `state.py`.
* The research cache is keyed by the corpora's content as well as the pins.
* The Anchor example leaks the account array and takes another array for each 16 accounts past the
  first 16. The Pinocchio examples copy an account with `clone()`.

### P7 — The backend, the pipeline and the CLI

**Split into four on 2026-12-30, and the last part in two on 2026-12-31.** One PR would have put the CLI, a change to every backend's report,
the deliverables and the hoist in front of one reviewer. A row elsewhere that says **P7** means the
part below that names its subject. They land in this order:

* **P7a, the pipeline and the commands** — [#421](https://github.com/Certora/AutoProver/pull/421),
  **merged** `80f9bc7a`. `pipeline.py`, `entry.py`, `guidance.py`, both CLIs, `make_run_link_fetcher`,
  `README-solana.md` and the two corpora. Comprehensive runs only. EVM runs do not change.
* **P7b, the report** — [#422](https://github.com/Certora/AutoProver/pull/422), **merged**
  `3f1ec10c`, as schema 3.12. `unestablished_parts`, rule families, stand-ins and lemmas, the
  give-up reason (`Abandoned`, `GaveUpComponent.reason`) and the build confinement. It changes every
  backend's report.
* **P7c, the deliverables** — [#425](https://github.com/Certora/AutoProver/pull/425),
  **merged** `72a185aa`, as schema 3.13. `deliverable.py`, `baseline.py`, one directory and conf per
  unit, and a curtailed unit's edits.
* **P7d, design-property extraction and the hoist** — [#427](https://github.com/Certora/AutoProver/pull/427),
  in review, as schema 3.14. `hoist.py`, `shared_unit`, `computations` and the narrowing casts. The two
  land together: the new prompts have each component state a program-wide property in full, so
  without the hoist it would be formalized once per component.
* **P7e, the run modes** — [#428](https://github.com/Certora/AutoProver/pull/428),
  in review, as schema 3.15, stacked on #427. Prioritized and `property_generation` runs,
  `run_scoped` (which reads the hoist's `entry_points`), the property set's target commit, and
  `--withhold-crate` with `ProgramModel`. One change reaches EVM: the give-up floor lifts once the
  budget orders a wrap-up.

Left out for want of a caller: the `cvlr-preflight` script, which was never written, and
`tool_display.py`'s CVLR groups.

**Beside the split: #424, a hardening of the command sandbox**
([#424](https://github.com/Certora/AutoProver/pull/424), **merged** `87f78668`). The cargo commands a
run issues before its first confined build now run in a directory outside the project, with a cargo
home of their own that holds the user's registry settings and not their credentials. A policy that
would grant a build write access to that home is refused.

**What the reviews changed, and what staging settled in the twenty-second sync:**

* A run takes the shared `DEFAULT_MAX_BUG_ROUNDS` (5); the branch hard-coded 3.
* `entry.py` resolves a relative `main_contract`. The shared `cli.py` is master's again, so EVM paths
  given relative to the current directory keep working.
* `--no-corpus` is gone. The corpora ship in the package.
* Each unit has its own part of the counterexample store, so two units may each have a rule of one
  name. The properties cache is keyed by the package and by whether builds are confined.
* Preflight compiles in a copy of the project that is deleted afterwards. Each run removes the
  rules, features and mappings an earlier one left.
* What an author says of a rule reaches the report through `GeneratedHarness.rule_notes()`. A
  subject the rule does not call is `Indirect`, with the kind `stand_in` or `lemma`; it was a bare
  `reason`. The report says a stand-in's verdict "is about harness code".
* A crashed component's report entry names the kind of exception and leaves its text to the log.
* Staging's report schema is **4.12**: 4.11 with `lemma`. It also loads master's 3.11 and 3.12.

**What the reviews of P7c changed, taken on staging in the twenty-third sync:**

* Preflight records the project's own files before the first write, in
  `.certora_internal/cvlr/baseline.json`, and what the run wrote. A later run takes in the user's
  changes and leaves AutoProver's out. It replaces staging's copied `baseline/` directory. A project
  scaffolded before the record existed gets a warning on every run until its files are restored.
* Patches are made from the project as it was when the units' shared tree was copied.
* Each edit records a digest of what it was made from. If the program has changed since, the patch
  is refused, and an unfinished draft's edits are not restored.
* A unit that skipped every property gets no conf.

**Where P7e differs from staging, to take in the sync after it merges:**

* `select` skips a property the run could check nowhere, so it does not decide the focus. `Reach`
  and `narrowed` replace `scope_to_unit`.
* A property is narrowed around the entry points of every component, including those that yielded
  no properties.
* `run_scoped` is built from the batches, and the HTML report shows it. A group with a narrowed
  property is at best PARTIAL, and coverage warns of it.
* The give-up floor lifts once the budget orders a wrap-up.
* `FinalProperties` and the property set keep a property's scope, as `RecordedProperty`.
* `--withhold-crate` also finds a crate declared under another name, for one target, or by a library
  of the project. Preflight refuses one that any dependency still links. Both are a `RunRefusal`.
* The properties cache key includes the withheld crates.

Telling the ranker the bonus that decides the pick (`13623ecc`) is not in #428, and goes to master
on its own.

P7e brings back the rest of what P7a leaves out: `run_mode.py`'s CVLR modes (P7a refuses
`AUTOPROVER_RUN_MODE`) and `withholding`. Beside
them, `findings_unwritten`, `grouping_fallback_reason` and #383's satisfy verdicts are still
staging's alone, and go to master as their own rows say.

The rest of this section was written for the single PR.

`composer/spec/cvlr/{pipeline,entry}.py` (the executor half), `composer/cli/console_solana.py`,
`composer/cli/tui_solana.py`, and the plumbing tests. The `CvlrJudge` / `CvlrGeneration` cache
markers were planned here; `editor.py` imports them first, so they ride P5. `tests/test_cvlr_source_edits.py`
comes here from P5: it tests the pipeline's collection of the editor's edits.

Still the PR that makes the backend a product, and still last in the wave — but it is now the PR
that *composes* seven working things rather than the PR that makes twelve dead ones reachable. The
pinned-run flags are gone from the branch; see *Dropped: pinned runs*.

It now also carries three things that were meant to land earlier: the `cvlr-preflight` script (still to
write) and `entry.py`'s parser, both of which P1 merged without; `make_run_link_fetcher`, which S4 can no longer
provide; and the reference set's `withholding`, which `--withhold-crate` is the only caller of.

And it carries S4's give-up reason (`Abandoned`, `GaveUpComponent.reason`, `schema_version` 3.2).
That one is not CVLR-specific: it changes every backend's report, EVM included, and P7's
description has to say so rather than leave a reviewer to find it.

`entry.py` is also where the two corpora are opened for the researcher, through P6's
`cvlr_research.corpus_tools`
([decision 8](#decisions-to-make-before-starting)).

### What the merge and later work carry

`eric/solanaProver` merged into `feature/solana` on 2026-10-15 (`a7e0251d`): SDK 3 support,
platform-tools v1.53, design-property extraction and the hoist. The alpha has added work since. Each
change rides the first unlanded PR whose capability it extends. A change to a file a merged PR owns
rides the first PR that reads it, or goes to master as a follow-up when master can exercise it
already. Changes inside unlanded slices' own files are not listed; they are part of those slices.

**One new slice: P1b, SDK 3 targets, a follow-up to master.** Point preflight at a workspace on the
split `solana-*` 3.x crates and it picks that platform generation, scaffolds `cvlr-solana` 0.6.0
for it (0.5.1 for `solana-program` 2.x), and builds with platform-tools v1.53 under one host
toolchain rather than the target's `rust-toolchain.toml`. Its files are P1's and P2's, all merged,
and master's tests reach them through `preflight.select`, the scaffold and the end-to-end test, so
it is a follow-up rather than a slice of its own capability. It has to land only ahead of its
first reader, C7b: `cvlr_api_docs.py` builds a corpus per platform generation
(`generations`, `GitCommit`), and `test_cvlr_research.py` reads both. P6
(`test_cvlr_loop_bound.py` reads `PLATFORM_TOOLS_ROOT`) and P7 (`entry.py`, `pipeline.py`) read it
too. P3b3, K1 and P5 read none of it, and pass on master without it. It changes no Prover
setting in `BASE_CONF`; those are held for a later PR (see
[Deferred: what needs the Prover's master branch](#deferred-what-needs-the-provers-master-branch)).

**Merged 2026-11-16 as [#299](https://github.com/Certora/AutoProver/pull/299), `fa53f242`:** +837
code, +1,031 tests and 91 of fixtures. Review added two commits after the four the 2026-11-15 status
lists, and neither is on `eric/solana-staging` until it merges master:

* `87277a65` pins `cvlr-solana` 0.4.7, 0.5.2 and 0.6.1, taken from the branch's `0b48cdb8`.
* `23e2a64f`, the second review:
  * `forks.py` lists every `certora-v` branch `Certora/anchor` publishes, 0.30.0 through 1.2.1,
    since a crates.io Anchor 1.x program selects the SDK 3 set and was refused as uncovered.
    `anchor-lang-error` joins the redirected crates;
  * `prepare_sandbox_cargo_home` creates the private cargo home and copies the shared cargo config
    into it, so preflight's first metadata read and the session's unconfined steps get mirrors,
    `[source]` replacement and `net.git-fetch-with-cli`. Credentials stay out (U59 is the
    consequence for private registries);
  * `composer/cargo/rustup.py` is new: `RUSTUP_AUTO_INSTALL=0` wherever `RUSTUP_TOOLCHAIN` is set,
    and a `ToolchainMissing` check before `cargo metadata`, so a machine without the host toolchain
    fails with the install command rather than installing on demand;
  * preflight says it is Solana only, and the realloc directive says the Prover models it
    (EVMVerifier#8777).

**Cut 2026-11-05**, `eric/cvlr-sdk3`, as a draft: +722 code, +902 tests and 91 of fixtures,
planned at under +904 and +1,031 and 48. What the cut changed:

* **Taken beyond the table below,** each because a P1b file or test needs it:
  * a third generation, `solana-program` 1.18 on `cvlr-solana` 0.4.6 (matched on major.minor),
    with `tests/data/solana_1_18_sbf_symbols.txt`; its `ChainReference.caveats` stay for P6;
  * the SBF compile check in the preflight gate (G6: `sbf_check`, `CrossCheck` / `HostCheck`,
    `CargoSession.check_with`, `SBF_TARGET`), which 1.18 targets need;
  * the allocator names under rustc 1.89 (`40bf83d7`): `cvlr_inlining_core.txt` accepts the
    `__rustc::` prefix and adds `__rust_realloc`, with the frame-dropping hunk in
    `composer/prover/results.py`. Without it v1.53 silently stops matching the allocator;
  * split-table editing in `composer/cargo/manifest.py` (`345a045c`), which the stake program's
    manifest needs; `METADATA_TIMEOUT_S` 300 → 900 (`15c3399f`); `Workspace.links` and
    `linked_into` (`cc38faf1`);
  * the cvlr 0.6.2 and `cvlr-solana` 0.5.1 bumps, `tests/conftest.py`'s `read_from_commit` and
    `CVLR_SOLANA_0_5_1_COMMIT`, and `tests/data/anchor_1_2_1_sbf_symbols.txt`.
* **Left on the branch:** `ProgramModel`, `models` / `companions` and `withholding` (**P7**), so
  master keeps `specializations`; every later slice's `conf.py` hunk (`caveats`, `OptimisticLoop`,
  the submission purpose, `delivered_conf`); the "master now" items (the `.cvlr_work` ignore,
  `roots()`, `manifest_dir=`); and `SBF_SUBCOMMAND_VERSION` (**R3**).
* **No `BASE_CONF` change.** The cut first took `-solanaTACSoundSignedMath` and the
  `prover_version: master` pin; `ccbe963c` took them back out, with their plumbing test. They and
  `-solanaHeapSize 262144` wait for a later PR (see
  [Deferred: what needs the Prover's master branch](#deferred-what-needs-the-provers-master-branch)).
* `test_cvlr_env_paths.py`'s counts are master's env files plus the allocator change; the held
  starting directives' counts stay on the branch.

| Change | Files | Rides |
|---|---|---|
| Platform generations picked per target (`a1a3bfba`, `f17fc6f1`, `5332f039`, `8d99f006`): SDK 3 and 2.x, and in the cut 1.18 as well | `reference.py`, `scaffold.py`, `preflight.py`, `crates.py`, `env_paths.py`, their tests, `tests/data/stake_sdk3_sbf_symbols.txt` | **P1b**. The `entry.py` and `pipeline.py` hunks ride P7, and the per-generation API corpus (`bf0406ac`, `ae33e379`) rides C7b |
| Platform-tools v1.53, one host toolchain, and the tools found at `$CERTORA_PLATFORM_TOOLS_ROOT` (`f5179ae0`, `2f2c8ecc`, `6e6c80c6`, `fd0f653d`) | `conf.py`, `composer/cargo/{metadata,sbf,sbf_build_script,session}.py`, `composer/sandbox/{config,recipes}.py`, `tests/test_sandbox_config.py`, `tests/test_cvlr_end_to_end.py` | **P1b**. The `Dockerfile.solana` hunks ride R3 |
| Top-bit `u64` constants modelled soundly, on Prover master (`91f4261d`) | `conf.py`, `tests/test_cvlr_plumbing.py` *(hunk)* | **Held** for a later `BASE_CONF` PR (see *Deferred: what needs the Prover's master branch*) |
| The TAC heap bound raised to 256 KB (`36a6fa27`) | `conf.py` *(`BASE_CONF`)*, `tests/test_cvlr_plumbing.py` *(hunk)* | **Held**, with the signed math |
| Preflight's cargo graph fetched into a home the run can write (`54dcfb49`) | `metadata.py`, `preflight.py`, their tests | **P1b**; the `entry.py` and `pipeline.py` hunks ride P7 |
| SDK 3 prompt and recipe text (`8477d18d`), rejection rules taught as their contrapositive (`57e33e67`) | the editor's, author's, judge's and vacuity prompts | **P5**, **P6** and **P3b**, by prompt |
| Recipe K3, sysvars read directly (`d129bacf`) | `composer/kb/resources/recipes/cvlr-k3-sysvars-read-directly.md`, `cvlr_recipes_index.yaml`, `tests/test_cvlr_knowledge.py` *(hunk)* | **K1** ([#298](https://github.com/Certora/AutoProver/pull/298)), whose test is in `test_cvlr_bundle.py` instead; P6 drops the `test_cvlr_knowledge.py` hunk |
| Design-property extraction: components carry `computations`, and the analysis and extraction prompts lead with the design (`9385d5a4`) | `composer/spec/solana/model.py`, `composer/templates/solana/*.j2`, `composer/pipeline/ecosystem.py` *(hunk)*, `tests/test_solana_components.py` | **P7**, with the hoist, whose shared unit carries the computations. Nothing on master runs the Solana analysis outside its tests. `guidance.py`'s hunk rides P7 |
| The hoist: protocol-wide properties formalized once, in a shared unit (`47430a55`, `8dbd78a4`), and the report saying what each stands for (schema 3.4, `2c423dec`) | `composer/spec/hoist.py`, `composer/templates/property_hoisting_{prompt,system}.j2`, `composer/pipeline/{core,keys}.py` *(hunks)*, the `shared_unit` lines in `composer/foundry/pipeline.py`, `composer/rustapp/adapter.py`, `composer/spec/source/pipeline.py` and both null backends, report hunks, `tests/test_hoist.py`, `tests/test_pipeline_{staged_formalizer,overlap}.py` *(hunks)* | **P7**. CVLR is the seam's only user; every other backend's `shared_unit` is `None`, so EVM and Crucible are unchanged. P7's description says so, as it does for the give-up reason |
| A corpus is rebuilt, not ingested on top of (`e669ec81`, `519a6998`) | `composer/rag/wipe.py`, `composer/scripts/{ragbuild,rag_import}.py` *(hunks)*, `scripts/wipe_rag.py`, `tests/test_rag_wipe.py`, `scripts/autoprove-entrypoint.sh` *(hunk: `setup-db`)* | **Superseded by #307**: a corpus file is rebuilt from scratch, so `wipe.py`, `wipe_rag.py` and `--replace` are deleted |
| A failed cloud job's alert errors reach the author (`26f7b796`, `fed133f7`) | `composer/prover/{cloud,core,results}.py` *(hunks)*, `tests/test_alert_errors.py`, `tests/test_cloud_results_fetch.py` *(hunk)* | **master now**, with the link row in Miscellaneous. It brings `ALERT_REPORT` and the read with it, which P3b would otherwise carry |
| "Cannot overflow" stops, and a halted rule isolated before its bound is raised (`c40ee1a7`, `0accd84d`, `557cd826`) | `composer/templates/cvlr/verdicts.j2`, the author's prompts | `ptypes`' classification landed in **P3b2b**, by `assertOrigin` rather than by prefix. The bound-once advice in `verdicts.j2` rides **P3b3**, the prompts **P6** |
| `llvm-readelf` in either platform-tools flavour (`c7519899`) | `composer/cargo/{symbols,sbf}.py`, `tests/test_cvlr_symbols.py` | **P3b** |
| A dangling symlink in the project no longer ends the run (U19, `21b1a827`) | `tree.py`, `tests/test_cvlr_tree.py` *(hunk)* | **Merged** as #408 (`365dd8aa`) |
| The research answer cache keyed by the run's CVLR pins (`a00cbae0`) | `cvlr_research.py`, `tests/test_cvlr_research.py` *(hunk)* | **P6**; the `entry.py` hunk rides P7 |
| A lane per tool-started sub-agent in the tape, a resumable recorder, and the vault tape re-recorded with the corpus bound (`eb832026`, `d729f4af`, `5e856e39`) | `composer/io/context.py`, `composer/testing/{harness_tape,record_tape,record_cvlr_tape}.py`, `composer/testing/ui_harness_cvlr_vault.py`, `tests/test_tape_subagent_lanes.py`, `.claude/skills/generate-tape/SKILL.md` | **P9**. The lane hunks are shared code, and the CVLR tape is the first that needs them |
| A run whose only output is curtailed partials is not reported as failed (U21, `3dae956b`); the report says why the properties fell back to one group (U8, `fffe1b42`); a malformed finding draft is asked for again (`7e0bcbbb`) | `composer/pipeline/ptypes.py`, `composer/cli/console_{autoprove,foundry}.py`, `composer/scripts/budget_math.py`, `tests/test_pipeline_result.py`, `composer/spec/source/report/{build,findings,grouping,render,schema}.py` *(hunks)*, the report template, `tests/test_autoprove_report.py` *(hunks)* | **master now**: every backend's report and exit status. The `console_solana.py` hunk rides P7 |
| The deliverable: `harness.patch`, one patch per component, a curtailed unit's edits, and one Prover conf per delivered unit (`57789d6c`, `6b03e4bc`, `03df1ee6`, `c44e22bf`) | `composer/spec/cvlr/patch.py`, `tests/test_cvlr_patch.py`, `pipeline.py`, `composer/pipeline/core.py` *(hunks: the formalizer hooks)*, report hunks (`CurtailedComponent.source_edits`, `prover_confs`), and hunks in `harness.py`, `conf.py` (`delivered_conf`), `author.py` and `vfs_diff.py` | **P7**, which reads every hunk. The hunks in files earlier slices own are appended when P7 lands. Since `bd62e232`, `patch.py` is `deliverable.py`, with one directory per unit; see [Work since 2026-11-02](#work-since-2026-11-02) |
| The Solana toolchain installed by `composer.scripts.solana_toolchain` for every image, and `verify-solana-image.sh` (`88cbe9ad`, `723f8dc0`) | `composer/scripts/solana_toolchain.py`, `scripts/Dockerfile.solana`, `scripts/verify-solana-image.sh`, `tests/test_cvlr_image.py`, the `sbf.py` hunk (`SBF_SUBCOMMAND_VERSION`) and the `cvlr_api_docs.py` hunk (`PINNED_NIGHTLY`) | **R3** |
| The alpha's README | `README-solana.md` | **P7**, the command it documents |

#### Work since 2026-11-02

The same rule applies. Most of this work came from the lending benchmarks (`cvlr-todo.md` U42–U58)
and from the prompt-recipes plan ([cvlr-prompt-recipes-plan.md](./cvlr-prompt-recipes-plan.md)).
Changes that touch only an unlanded slice's own files are not listed: the author's prompt text
(U36, U37, U43, `aff38c89`, `e63f8d85`, `a4ae28a7`) rides **P6** by prompt. A row marked
**master now** is repeated in [Miscellaneous](#miscellaneous-shared-changes-master-could-take).

| Change | Files | Rides |
|---|---|---|
| A halted cloud job returns the verdicts it finished (U32, `6266f39e`) | `composer/prover/{cloud,core,results}.py` *(hunks)*, `tests/test_cloud_results_fetch.py` *(hunk)* | **master now** |
| Where each timed-out rule stood, from the tree view's live statistics (U44, `73ff8676`) | `composer/prover/{cloud,core,results}.py` *(hunks)*, `tests/test_rule_statistics.py`, `tests/data/prover_statistics/`, `tests/test_cloud_results_fetch.py` *(hunk)* | **master now**. The author-prompt hunk rides P6 |
| A counterexample analysis answers the tool calls made beside the Prover's (`20c0ba75`) | `composer/prover/analysis.py`, `tests/test_cex_analysis_sibling_calls.py` | **Merged** as #406 (`ba2422cc`) |
| `run_prover`'s failures typed (`6d40a435`); an error's `[NNNN]` code read (`98148cb2`); a timeout's stop phase and dominant function read (`0386af4d`, `07a80edf`); the author's report never summarized (`75e0fcd9`) | `composer/prover/{core,ptypes,results}.py`, `composer/spec/source/{author,prover}.py`, `composer/tools/prover.py`, `composer/templates/{rule_feedback,flat_rule_feedback}.j2` *(hunks)*, `tests/conftest.py` *(hunk)*, `tests/test_prover_message.py`, `tests/test_{alert_errors,cex_analysis_failure_isolation}.py` *(hunks)* | **master now**, as one PR. The code read and the timeout reads come back through the typed failures, so they cannot land apart. The `verify.py` hunks that act on them ride with the recipe pushes, next row |
| Recipes K4–K14 (the author's CPI, descent, seeds and `try_accounts` passages moved into recipes, `5960dbf9`), each pushed to the author on the stop that needs it (`aad5a582`, `98148cb2`, `0386af4d`, `07a80edf`, `8dc53f61`, `64a549f5`, `859fdcbd`, `021a2024`) | `composer/kb/resources/recipes/cvlr-k{4..14}-*.md`, `cvlr_recipes_index.yaml`, `cvlr_baseline_facts.md`, `composer/kb/{kb_context,knowledge_base}.py` *(hunks)*, `tests/test_{kb_bundle,cvlr_bundle,cvlr_knowledge}.py` *(hunks)*; the push in `composer/spec/cvlr/verify.py` and `composer/templates/cvlr/verdicts.j2` *(hunks)*, with `tests/test_cvlr_findings.py` *(hunks)* | **K1** for the recipes, the index and `kb_context`. #298 took them on 2026-11-16 (`1c8af28f`), without `pushed_on` in the index. The push reads both K1 and the typed failures, so it rides the first PR after both are on master: K1 itself if #298 is still open then, otherwise **P6**. Its `test_cvlr_findings.py` cases go with it, although the rest of that file rides P7 |
| `CvlrInvariantGuidance`, a tool that renders `cvlr_invariant_guidance.j2` (`1d1cc039`, `5960dbf9`) | `composer/spec/guidance.py` *(hunk)*, `composer/templates/cvlr_invariant_guidance.j2` | **P6**, whose author binds it |
| Prioritized runs for CVLR (U46, `1858b4f6`). The shared part: focus exits common to both authors, and `add_run_mode_arg` / `resolve_run_mode` taking the modes an entry point offers | `composer/authoring/tools.py`, `composer/spec/source/{author,autoprove_common,pipeline}.py`, `composer/pipeline/run_mode.py` *(hunks)*, `tests/test_focus_exits.py` | **master now**: EVM's prioritized runs go through the shared focus exits. The CVLR hunks (`author.py`, `entry.py`, `pipeline.py`, `verify.py`, `tests/test_cvlr_{focus,entry}.py`) ride P6 and P7. `CVLR_RUN_MODES` offers comprehensive and prioritized only |
| The ranker is told the bonus that decides the pick (`13623ecc`) | `composer/spec/prioritize.py`, `composer/templates/property_prioritization_system.j2`, `tests/test_prioritize.py` *(hunks)* | **master now** |
| A cross-unit property is checked at the focus unit's own entry points, and the report records it as `run_scoped` (schema 3.8, `bf6283d5`) | `composer/spec/{prioritize,types}.py`, `composer/templates/property_prioritization_{prompt,system}.j2`, `composer/pipeline/core.py`, report *(hunks)*, `tests/test_prioritized_scope.py` | **P7**, with the hoist: the narrowing reads `SharedUnit.entry_points` |
| The hoist says what synthesis and salvage changed (`b93506d2`) and binds `HoistPlan` through the structured-output helper (`a3072a0d`) | `composer/spec/hoist.py`, `tests/test_structured_output.py` *(hunk)* | **P7** |
| A pinned replay keeps a prioritized run's `checked_at` narrowing (`672d52f9`) | `composer/pipeline/pinned.py`, `tests/test_pinned_properties.py` | **Dropped** with pinned runs. The property set keeps the narrowing instead (see *Dropped: pinned runs*) |
| report.json says why a run ended without a report (`ec5351af`, schema 3.9) | `composer/pipeline/{run_failure,refusal}.py`, `composer/{foundry,spec}/artifacts.py`, `composer/foundry/entry.py`, `composer/rustapp/adapter.py`, `composer/spec/gen_types.py`, `composer/spec/source/autoprove_common.py`, report *(hunks)*, `tests/test_run_failure.py` | **Merged** as #305 (`8eb2faeb`) at master's 3.5. Staging keeps 3.9 |
| The property ranking moves into report.json (`e0905887`, schema 3.10) | `composer/pipeline/core.py`, `composer/spec/artifacts.py`, report *(hunks)* | **Merged** as #306 (`f720b977`) at master's 3.3. Staging keeps 3.10 |
| Per-unit deliverables: one self-contained directory per unit, with its conf at `cvlr/confs/<module>.conf` (schema 4.0, `bd62e232`, `57e8e0e1`) | `composer/spec/cvlr/deliverable.py` (replaces `patch.py`), `tests/test_cvlr_deliverable.py` (replaces `test_cvlr_patch.py`), `composer/cargo/manifest.py`, `composer/pipeline/core.py`, report *(hunks: `unit_deliverables`)*, `composer/templates/autoprove_report.html.j2` *(hunk)*, `tests/test_pipeline_staged_formalizer.py` *(hunk)*, `README-solana.md`, `source_edits_integration.md` *(hunk)* | **P7**, in place of the run-wide patch. Master never had `deliverable_patch` or `prover_confs`, so there is nothing to backport |
| A verdict stamp leaves out the skips (U42, `5e605105`) | `composer/authoring/state.py`, `tests/test_rustapp_gate.py` *(hunks)* | **master now**. The stamp is P3b2b's, and the Crucible gate test exercises it |
| graphcore summarizes with the tools bound, and never resumes from an empty summary (`67871fbe`) | `graphcore` | **Held** until the graphcore PR branch `eric/summary-nonempty` merges, then a re-pin on master |
| `certora-cvlr`, the commands the Solana skill runs: `toolchain`, `setup`, `check`, `prove`, `wait`, `vacuity` (`e24568aa`, `932f6320`, `974966ed`, `27fa4bee`, `1aa3c5fb`) | `composer/cli/certora_cvlr.py`, `composer/spec/cvlr/{skill,skill_interface}.py`, `composer/templates/cvlr/skill_reference.j2`, `tests/test_cvlr_skill.py`, `pyproject.toml` *(hunk: the console script)*, `composer/prover/core.py` *(hunk: the poll `wait` uses)*, and hunks in `harness.py` (`SHARED_INVARIANTS`), `preflight.py`, `prover.py`, `tuning.py`, `verify.py` and `kb_context.py` | **A new slice, P10**: see [Order](#order-and-what-is-forced). It imports P6's author renderers and `anchor_handler_shape`, P3b3's vacuity, P7's guidance and K1's bundle |
| Pinocchio and jiminy programs (#309, `e8bb7ccd`; U57/U58) | `composer/spec/cvlr/{reference,scaffold}.py` *(hunks: `HarnessShim`)*, `composer/spec/cvlr/harness_files/{jiminy,pinocchio_0_8,pinocchio_0_9,pinocchio_0_10,pinocchio_0_11}.template.rs`, `tests/test_cvlr_{reference,scaffold}.py` *(hunks)*, `tests/conftest.py` *(hunk)*; `composer/templates/cvlr_reaching_{jiminy,pinocchio,pinocchio_info,pinocchio_view}_handler.j2` and the `author.py` hunk | **P1c**, [#311](https://github.com/Certora/AutoProver/pull/311), **merged** `fb080f41`: see [P1c](#p1c--pinocchio-and-jiminy-programs). Its files are P1's and P1b's. `AuthorSection`, the reaching templates and `author.py` ride **P6**, `pipeline.py` **P7** and `skill.py` **P10** |
| `cvlr-solana` 0.4.7, 0.5.2 and 0.6.1, whose account flags no longer cost a 2³ path split each (`0b48cdb8`) | `composer/spec/cvlr/reference.py`, `tests/test_cvlr_{reference,scaffold,api_docs}.py` *(hunks)* | **Merged** in #299 (`87277a65`) |
| The API corpus admits an earlier patch release of the pinned line (`28b9d064`) | `composer/tools/cvlr_api_rag.py`, `tests/test_cvlr_research.py` *(hunk)* | **C7b**. The `cvlr_research.py` hunk rides P6 |
| Anchor copies are judged by what the target links (`31c81906`) | `composer/spec/cvlr/forks.py`, `scaffold.py` *(hunk)*, `tests/test_cvlr_forks.py` | **Merged** as #409 (`21bb5dbc`), re-applied onto #299's fork list |
| A numbered `try_accounts` is inlined too (U48, `c7c3c061`) | `composer/spec/cvlr/envs/cvlr_inlining_anchor.txt`, `tests/test_cvlr_env_paths.py` *(hunk)* | **Tuning directives**, held |
| The vault tape replays in prioritized mode (`7de82d46`), and its recorded `expect_rule_failure` call carries a `pre_state` (`e4cea78c`) | `tests/test_cvlr_tape.py`, `composer/testing/ui_harness_cvlr_vault.py` | **P9** |
| Two test files with no home: `test_cvlr_build_permit.py` (`b1cfa162` and the `9d3fb3bb` staging refactor) and `test_cvlr_verify_report.py` (split from `test_cvlr_verify.py` in the `5e2f7470` merge) | `tests/test_cvlr_build_permit.py`, `tests/test_cvlr_verify_report.py` | They test P3b code that has merged, but they import names master lacks (`StagedUnit`, `RunFailed`). They ride **P6** with the `verify.py` hunks that add those names. When P6 is cut, any case that passes on master alone goes there as a follow-up |

The report's `schema_version` went from 3.1 to 4.0 on the branch, one step per change: 3.8
`run_scoped` (beside master's evaluate fields, which master numbers 3.2), 3.9 `run_failure`, 3.10
`prioritization` (master's 3.3), 4.0 `unit_deliverables`, and 4.1 `false_witness` (master's 3.4,
#310).
Each PR that changes the schema bumps it once, from whatever master has.

**#273's predefined property sets replaced pinned runs.** Since `489f8423`, master has
`--predefined-properties`, which loads the `property_set.json` every run writes. The branch then
moved the pin's two remaining features onto it and deleted pinned runs; see
[Dropped: pinned runs](#dropped-pinned-runs).

#### Work since 2026-11-17

The `feature/solana` PRs #321 to #413 are assigned by the same rule. Most came from the klend,
Squads and Kamino benchmarks ([klend-benchmark.md](./klend-benchmark.md), `cvlr-todo.md` U45–U60)
and from porting the Solana skill's guidance back (#358). Some changes touch only an unlanded
slice's own files, and those are not listed. These are the author, judge and extraction prompts
(P6), the editor and reviewer prompts (P5), `certora_cvlr.py`, `skill.py` and
`skill_reference.j2` (P10), and `pipeline.py` / `entry.py` (P7). A row marked **master now** is
repeated in [Miscellaneous](#miscellaneous-shared-changes-master-could-take).

Three new groupings come out of it:

* **P3b follow-ups to master.** These are changes to P3b's merged files that master's own tests
  exercise and that need nothing held, so rule 5 sent them to master. Merged as #415, #416 and #417.
* **The Prover-master bundle.** This is everything that runs only on the Prover's master branch.
  It is held together, with `prover_version`; see
  [Deferred: what needs the Prover's master branch](#deferred-what-needs-the-provers-master-branch).
* **The pin follow-up.** The cvlr releases 0.6.3 to 0.6.6, as one bump of P1b's reference set.
  Merged as #404.

| Change | Files | Rides |
|---|---|---|
| A job poll survives a dropped connection (#325, `1c098878`) | `composer/prover/cloud.py` *(hunk)*, `tests/test_cloud_poll_retry.py` | **master now** |
| A cloud job's results are read from its own environment's data API (#374, `3a0431c0`) | `composer/prover/cloud.py` *(hunks)*, `tests/test_{cloud_fetch_retry,cloud_results_fetch,prover_alert_report}.py` *(hunks)* | **master now**. It is written against master's #365, which staging has merged. The `skill.py`, `verify.py` and `test_cvlr_{skill,vacuity}.py` call-site renames ride with their slices |
| A gate tool batched with an edit is refused, and so is `code_editor` beside a change to what it reads (#325, #336) | `composer/spec/cvlr/{verify,editor}.py` *(hunks)*, `tests/test_cvlr_gate_batching.py` | **P5**, merged. The test reads the editor's `CHANGES_WHAT_THE_EDITOR_READS` |
| `commit_edit` / `revert_to_edit` refused twice in one turn (#354) | `composer/spec/source/munge/edit_tools.py` *(hunk)*, `tests/test_edit_tree_batching.py` | **P5**, merged, with the lifted editing core |
| Every added summary written with `#[force]` (#323, `15561c14`; EVMVerifier #8837, released in 8.21.0) | `composer/spec/cvlr/{tuning,author_tools,env_paths,state}.py` *(hunks)*, `tests/test_cvlr_{tuning,env_paths}.py` *(hunks)* | **P3b follow-up**, merged as #415, which also moved the beta CLI floors to 8.21.0. `parse_layer` was left out, for P10. The judge prompt rides P6, `skill.py` P10, K10's text K1 |
| External functions grouped by what they leave out (#373, `9aadae78`) | `composer/spec/cvlr/{externals,state,verify}.py` *(hunks)*, `composer/templates/cvlr/external_functions.j2`, `tests/test_cvlr_externals.py` *(hunk)* | **P3b follow-up**, merged as #416, as #373 alone. #382 and #392 added the havoc and recursion groups on top, and those are held. `test_cvlr_{author,judge_input}.py` ride P6 |
| `expect_rule_failure` requires the narrow values (#363), and its `pre_state` says who acts (#358) | `composer/spec/cvlr/author_tools.py` *(hunks)*, `tests/test_cvlr_expected_failures.py` *(hunks)* | **P3b follow-up**, merged as #417. The facts' mixed-width guidance rides K1, and the tape's re-recorded call rides P9 |
| A finding's `trust_class` described for the model (#358) | `composer/verification_results/model.py` *(hunk)* | **master now**. It is master's own schema, and the text is generic |
| A satisfy rule's verdict is a witness, not a proof (#383, schema 4.11; EVMVerifier #8920) | `composer/spec/source/report_prover.py` *(hunk: `rule_kinds`)*, `composer/spec/source/report/{collect,grouping,render,schema}.py` *(hunks)*, `tests/test_autoprove_report.py` *(hunks)* | **master now**: CVL's `satisfy` rules are read the same way, and an older Prover leaves the kind unset. The PARTIAL group status shares #380's grouping code, so whichever of this and P7 lands second takes the other's hunk. Zeus needs a change to show the kind |
| "RUN CURTAILED" only when partials exist and nothing was delivered (#368, #389) | `composer/pipeline/ptypes.py`, `composer/cli/console_{autoprove,foundry}.py` *(hunks)*, `tests/test_pipeline_result.py` *(hunks)* | **master now**, with U21's row. `console_solana.py` rides P7 |
| The recall scorer, scoped to the components a run formalized (#384, #387) | `composer/scripts/score_recall.py`, `tests/test_score_recall.py`, `composer/pipeline/property_set.py` *(hunk: `component_entry_points`)* | **No slice.** It reads only `report.json` and the property set, for EVM, Solana and Soroban alike, so rule 4 sends it to master as its own PR. The answer keys stay out of the repository |
| Harness shims' `extern` block declared `unsafe`, so an edition-2024 program compiles (#390) | `composer/spec/cvlr/harness_files/*.template.rs`, `tests/test_cvlr_harness_templates.py` | **Merged** as #407 (`20fc265a`). The test compiles every template under both editions, which also settles the compile-check question left open in [P1c](#p1c--pinocchio-and-jiminy-programs) |
| cvlr 0.6.3 (narrow fixed, U45), 0.6.5 (`native_math`) and 0.6.6 pinned (#321, #385, #391), with `ExtendArray` for the feature list the narrowing adds (#321) | `composer/spec/cvlr/{reference,scaffold}.py`, `composer/cargo/manifest.py` *(hunks)*, `tests/test_cvlr_{reference,scaffold,plumbing}.py` *(hunks)* | **Merged** as #404 (`662fd133`), with `cvlr-fixed` declared only for a program whose `fixed` it can share. `native_math` needs `-solanaTACSoundSignedMath` to be sound, so master's editor does not offer it until that flag lands. `cvlr_api_docs.py` and the rebuilt `cvlr_api.sqlite` ride C7b |
| Every public cvlr module gets an API corpus entry (#391) | `composer/scripts/cvlr_api_docs.py`, `composer/tools/cvlr_api_rag.py`, `tests/test_cvlr_{api_docs,research}.py` *(hunks)*, `composer/rag/corpora/cvlr_api.sqlite` | **C7b**. It has to be reconciled with #312's review; see [C7b](#c7b--the-cvlr-api-corpus) |
| Recipes K15 to K20 and the facts' new sections (#321, #329, #348, #351, #355, #358, #363, #375) | `composer/kb/resources/{cvlr_baseline_facts.md,cvlr_recipes_index.yaml,recipes/}`, `composer/kb/kb_context.py` *(hunks)*, `tests/test_cvlr_knowledge.py` *(hunks)* | **K1**: #298 took these on 2026-12-11. Later facts changes (#385, #392) come with its next refresh. #400's order bullet rides the Prover-master bundle. `test_cvlr_knowledge.py` rides P6 |
| New pushed symptoms: a few-paths timeout with nonlinear operations (K17, #348), `[6001]` / `[6002]` (K18, K19, #358) | `composer/prover/{ptypes,results}.py` *(hunks)*, `composer/spec/cvlr/verify.py`, `composer/templates/cvlr/verdicts.j2`, `tests/test_{rule_statistics,prover_message}.py`, `tests/test_cvlr_findings.py` *(hunks)* | The `ptypes` / `results` reads go with the typed failures (**master now**). #298 already holds `AnalysisErrorKind`, so whichever lands second drops its copy. The push rides K1 or P6, as before |
| `-solanaHavocUnresolvedCalls`, `#[reads_only]` summaries, the error-enum `name()` and comparison summaries (#382; EVMVerifier #8915) | `composer/spec/cvlr/{conf,tuning,author_tools,externals,state,verify}.py` *(hunks)*, `composer/spec/cvlr/envs/` *(hunks)*, `composer/templates/cvlr/external_functions.j2`, `tests/test_cvlr_{tuning,env_paths,plumbing}.py` *(hunks)* | **The Prover-master bundle** |
| The recursion bound and optimistic recursion (#392; EVMVerifier #8932), with K21 | `composer/spec/cvlr/{conf,author_tools,externals,state,vacuity,verify}.py` *(hunks)*, the vacuity prompts, `composer/kb/resources/recipes/cvlr-k21-recursion.md`, `tests/test_cvlr_{prover_settings,externals,judge_input,prove_options}.py` *(hunks)* | **The Prover-master bundle**. The judge prompt rides P6 and `certora_cvlr.py` P10, each once the bundle is on master |
| The TAC heap bound 1 MB (#355) | `composer/spec/cvlr/conf.py` *(`DEFAULT_HEAP_SIZE`, `BASE_CONF`)* | **The Prover-master bundle**, replacing the 256 KB that was held. `-solanaHeapSize` is released, so the bound could go to master alone. It is kept with `BASE_CONF`'s other changes so that they land as one |
| `certora-cvlr prove --group-id`, `--precise-bitwise`, `--heap-size` (#355) | `composer/cli/certora_cvlr.py`, `composer/spec/cvlr/{conf,prover}.py` *(hunks those options read)*, `tests/test_cvlr_prove_options.py` | **P10** |
| Starting directives: Vec growth summaries for v1.53 and three Anchor inlines (#362), the small-slice insertion sort (#366, with #400's shorter comment), and #382's layers | `composer/spec/cvlr/envs/` *(hunks)*, `tests/test_cvlr_env_paths.py` *(hunks)* | **Tuning directives**, held. #382's layer changes assume the havoc flag, so they wait for the Prover-master bundle |
| The report states the part a property's rules leave unestablished (#329, schema 4.3), names rule families and stand-ins (#380, 4.10), and says "Coverage complete" only when it is (#362) | `composer/spec/source/report/*` *(hunks)*, `composer/templates/autoprove_report.html.j2` *(hunks)*, `ReportableResult.unestablished_parts` in `composer/{foundry/author,rustapp/result,spec/cvl_generation}.py` and both null backends, `tests/test_{autoprove_report,pipeline_staged_formalizer,run_failure}.py` *(hunks)*, `tests/test_cvlr_report_subjects.py` | **P7**. CVLR is the only producer, so P7's description says, as it does for the hoist, that every other backend returns none. The `unestablished` and `family` fields of the CVLR mapping, and the publish gate's family check in `state.py`, ride P6 |
| A resumed unit says what did not carry over (#329) | `composer/spec/cvlr/{author,harness,state}.py` *(hunks)* | **P6** |
| The `property_generation` run mode, without the preflight (#359) | `composer/spec/cvlr/{entry,pipeline}.py` *(hunks)*, `tests/test_cvlr_{entry,property_generation}.py` | **P7** |
| The program's narrowing casts listed for the property extractor (#367), and extraction guidance as a template (#376, #377) | `composer/spec/solana/{model,narrowing}.py`, `composer/templates/solana/{component_context,property_prompt}.j2`, `composer/pipeline/ecosystem.py` *(hunk)*, `tests/test_{solana_narrowing_casts,null_solana_backend}.py`; `composer/spec/cvlr/guidance.py`, `composer/templates/cvlr/backend_guidance.j2`, `template_manifest.json` *(hunk)* | The Solana model and extraction templates ride **P7** with the design-property extraction. `guidance.py` and `backend_guidance.j2` ride **P7**, with their reader, `pipeline.py` |
| graphcore pinned at the submodule's `f4221b6` (#357) | `pyproject.toml` *(hunk)*, `graphcore` | **Superseded, done.** Master's #386 pins graphcore#44 (`017a1b5`), which also summarizes with the tools bound and keeps the history when no summary comes back. Staging took master's pin in `db9e9c43` (2026-12-17), and the gate passed on it. graphcore#42 is closed if #44 covers the empty-summary resume, and otherwise rebased onto it |
| The klend benchmark record (#352, #356) and README / tape-script corrections (#322) | `docs/klend-benchmark.md`; `README-solana.md`, `scripts/record_cvlr_tape.sh` | **D**; `README-solana.md` **P7**, the script **P9** |
| Anchor's System Program helpers have an effect, behind the fork's `certora` feature (#410), and Anchor 0.32.3 (#413) | `composer/spec/cvlr/{forks,scaffold}.py`, `composer/spec/cvlr/envs/cvlr_inlining_anchor.txt` *(hunk)*, `tests/test_cvlr_{forks,scaffold}.py`; K6, K13, the index and the facts *(hunks)* | **An Anchor-fork follow-up, to master now**: P1's files, on top of #409. The recipe text goes with it, because it describes what the feature does |
| K13: a success through `seeds` is reachable, and `init` is the blocked case (#396) | `composer/kb/resources/` *(hunks)*; the author's and judge's system prompts *(hunks)* | The recipe rides the Anchor-fork follow-up, which rewrites it again. The prompts ride **P6** |
| A recursive function is listed only as recursive (#395) | `composer/spec/cvlr/externals.py`, `tests/test_cvlr_externals.py` *(hunks)* | **The Prover-master bundle**, with the recursion bound |
| `AccountInfo`'s `Accounts` impl (#398) and `Rent::is_exempt` on `solana-program` 1.18 (#411) inlined | `composer/spec/cvlr/envs/` *(hunks)*, `tests/test_cvlr_env_paths.py` *(hunks)* | **Tuning directives**, held |

### P1c — Pinocchio and jiminy programs

**Merged 2026-11-17 as [#311](https://github.com/Certora/AutoProver/pull/311)** (`fb080f41`), cut
2026-11-16 from `eric/cvlr-pinocchio` as planned below. Review added two commits:

* `fe7a735e` gives Pinocchio 0.8 its own generation, `SOLANA_PINOCCHIO_0_8`, and 0.9 its own,
  `SOLANA_PINOCCHIO_0_9` with `pinocchio_0_9.template.rs`. They share `AccountInfo` and its layout
  but not the borrow state: 0.8 stores zero for "not borrowed", 0.9 all bits set. It also folds
  the harness module's declaration into the `no_std` rewrite.
* `66b4377f` rewrites only a framework program's own sources, and gates its allocator off under
  `certora` as well. A framework's generation now matches only a package that declares the
  framework (`Manifest.declares`, which reads `[target.*]` dependencies too); one that links it
  only through a dependency is on the SDK's generation.

On staging, 0.9 takes the `AccountInfo` reaching section and caveats, as 0.8 does, and
`README-solana.md` names the four Pinocchio generations. The plan as cut follows. A follow-up to master like P1b. Its source is #309 (`e8bb7ccd`) on `feature/solana`,
the U57/U58 work. A program on jiminy or Pinocchio links none of the SDK's platform crates, so
master's preflight places it on no platform generation and refuses it. With P1c it can: point it at
such a program and it picks the generation, scaffolds a harness that compiles for SBF, and the SBF
check in the gate passes.

**What it carries,** from `reference.py`, `scaffold.py` and their tests:

* `ChainReference.chain_crate` becomes `binding: ChainBinding`, `CrateRelease | HarnessShim`. A
  `HarnessShim` is a module the scaffold writes into `src/certora/` from a template, because no CVLR
  chain crate exists for the framework, and jiminy's crates are published only as git dependencies.
  Master's three readers of `chain_crate` are tests (`conftest.py`, `test_cvlr_scaffold.py`,
  `test_cvlr_plumbing.py`'s name only).
* Four generations: `SOLANA_JIMINY`, and Pinocchio 0.11–0.12, 0.10 and 0.8–0.9, each pinning the
  cvlr core alone (five as merged: 0.8 and 0.9 split in review). A witness crate may be listed at several lines.
* `PlatformGeneration.heap_opt_out`, replacing the SDK-only `custom-heap` switch, which moves from
  `scaffold.py` to `reference.py`: jiminy's `entrypoint!` has no such switch.
* The scaffold's `SourceEdit`, a whole-file rewrite that refuses a changed file, which gates a
  `no_std` program's `#![no_std]` and its panic handler off under `certora` (E0152 otherwise).
* `harness_files/{jiminy,pinocchio_0_8,pinocchio_0_10,pinocchio_0_11}.template.rs`, and the
  `test_cvlr_reference.py`, `test_cvlr_scaffold.py` and `conftest.py` hunks.

**What it leaves on the branch:** `AuthorSection` and `HarnessShim.author_section`, whose values
name the four `cvlr_reaching_*_handler.j2` templates that only `author.py` renders, ride **P6** with
them. P1c's `HarnessShim` has `module`, `template` and `requires`, and P6 adds the field. The
property-generation prompt and the `test_cvlr_{knowledge,research,focus}.py` hunks ride P6,
`pipeline.py` and `README-solana.md` **P7**, `skill.py` and its test **P10**, and
`test_cvlr_api_docs.py`'s hunk **C7b**.

**How it is cut.** After `eric/solana-staging` merges master past #299, branch `eric/cvlr-pinocchio`
from master and take `reference.py`, `scaffold.py` and the templates from the branch, then take
`author_section` and `AuthorSection` back out. The two test files are taken by hunk: the branch's
copies also carry later slices' cases (`ProgramModel`, `caveats`). The tests are unit cases over
synthetic metadata, with no toolchain and no Prover. Nothing compiles the four templates, though:
#309's evidence is two runs, inf-1.5's controller on jiminy and the Pinocchio escrow on 0.11.2 (job
`b140fff5`), which go in the description. A reviewer may ask for a compile check of a scaffolded
Pinocchio fixture. That is the one open question, and it would add a fixture crate, not code.
*What happened:* #311 merged without one. An edition-2024 program then failed to compile the
shims, and #390 fixed that on the branch. #390's `tests/test_cvlr_harness_templates.py` compiles
every template, standalone, under editions 2021 and 2024. Both went to master as #407.

**Size.** #309's share is +235 −15 in `reference.py`, +167 −37 in `scaffold.py`, 311 lines of
templates, and about +350 in tests. Less `AuthorSection`, about +410 code beside the templates.

### Order, and what is forced

Merged: ~~P1~~ → ~~P2~~ → ~~P3a1~~ → ~~P3b1~~ → ~~P3b2a~~ → ~~P3b2b~~ → ~~P3b3~~, ~~K1~~ → ~~P5~~, and
~~P1b~~ → ~~P1c~~, ~~C7b~~, and ~~P6~~, where those tracks meet (merged ones marked ✓):

```
P3b3 ✓─────────────────┐
K1 ✓───── P5 ✓─────────┼── P6 ✓──┬── P7 ── P10
P1b ✓─┬── C7b ✓────────┤
      └── P1c ✓────────┘
```

Each edge is a reader, not a preference:

* **P3b3 → P6.** `author.py` imports `vacuity`. P3b3 itself needed only P3b2b, which has merged.
* **K1 → P5.** P5's reviewer is the first production reader of `with_cvlr_solana_facts`.
* **P1b → C7b.** C7b builds one corpus per platform generation, from `reference.generations` and
  `reference.GitCommit`, which P1b lands.
* **P5, C7b → P6.** `author.py` imports P5's `editor` (and the folded P4's `anchor_surface` and
  `example`, which P6 carries), and `cvlr_research` binds C7b's three API tools. P6 also reads P1b
  (`test_cvlr_loop_bound.py`, `PLATFORM_TOOLS_ROOT`).
* **P6 → P7.** P7 composes all of it.
* **P1b → P1c → P6.** P1c, the Pinocchio and jiminy program kinds (#309), extends P1b's
  `reference.py` and `scaffold.py`. P6's author picks a reaching template by P1c's `HarnessShim`.
* **P6 → P10.** P10 is `certora-cvlr`, the commands the Solana skill
  ([cvlr-skill-plan.md](./cvlr-skill-plan.md)) runs in place of the pipeline. `skill.py` renders
  P6's author and judge prompts as reference text, and it reads P3b3's `core_finding`, P6's
  `anchor_handler_shape`, K1's bundle, and the extractor guidance (`guidance.py`), which rides P7
  with its first reader. So P10 follows P7. Its one
  shared hunk, the poll in `composer/prover/core.py` that `wait` uses, rides with it.

P7e (#428) waits for P7d (#427), which needs nothing that has not merged. P10 waits for P7. What constrains the follow-ups below
is review bandwidth, not the graph.

The tracks share one file. P1b's hunks in `conf.py` have landed, so P3b3's `CollectUnsatCore`
case in `solana_conf` merges past them.

**The follow-ups to master, beside the graph.** None of these is a node above. Each needs only
what has merged, and each shrinks the slices that come later:

* ~~the pin follow-up~~ (#404), ~~the forks follow-up~~ (#409), ~~the P1c follow-up~~ (#407), and
  ~~the P1 and P3a1 follow-ups~~ (#408), merged 2026-12-29;
* ~~the P3b follow-ups~~ (#415, #416, #417), merged 2026-12-29;
* the Anchor-fork follow-up (#410, #413, with K13's text from #396);
* the held tuning directives, less #382's layers;
* the Miscellaneous rows.

Part of the Prover-master bundle can be tried on Prover 8.22.0; the rest waits for the next release.
P7a, P7b and P7c landed without what is still held.

**The order, as of 2026-12-31.** K1, C7b, P3b3, P5, P6, P7a, P7b, P7c and the pin, P1c, forks and P3b
follow-ups are done. Next:

1. **P7d** (#427), then **P7e** (#428), both in review. P7e takes the rest of what P6 left out for
   want of a pipeline, listed in [P6](#p6--the-authoring-loop). Once #427 merges, #428 moves onto
   master. P10 follows.
2. **The soundness flags**, once the CVLR gate passes on Prover 8.22.0, in parallel with P7. The PR
   that turns on `-solanaHavocUnresolvedCalls` must also take staging's external-functions note:
   master's says an external call writes nothing, and #416 left a comment beside `BASE_CONF`.
3. **The Anchor-fork follow-up, the tuning directives and the Miscellaneous rows**, as review
   bandwidth allows.

Checked rather than assumed: the only modules outside `composer/spec/cvlr/` that import from it are
the two Solana CLI entry points, the tape driver and the env refresher — all of them CVLR-specific
themselves. No shared module reaches into the backend.

**What the re-partition costs.** Four of these — P1, P3a and P3b (before they were split), and P6 — are larger than any PR the
old wave 3 had except C6, and P1 and P6 are larger than C6, which was that wave's biggest. That is
the trade, and it should be made with the number in view: the old wave 3 was 12 PRs averaging 1,900
lines, not one of which a reviewer could run; this is 9 averaging 2,800, each with an exit criterion
in it. If a reviewer wants the smaller unit back, P1 is the place to ask — `scaffold.py` and its env
files are 1,430 of it and could go alone, at the price of landing the scaffold one PR ahead of the
`preflight` that is its only caller, which is the trade this whole re-cut exists to refuse.

**What it does not fix.** `composer/spec/cvlr/` is still eleven layers deep, and a slice still has
to be a *prefix* of that DAG. So P3a1's `tree` still lands before the production
code that calls it, and its justification is still a test rather than a caller. (P4's `example`
was the second such case; it now lands with its caller, P6.) The claim this
partition makes is narrower than "everything has a caller": it is that **no PR asks a reviewer to
judge a module with nothing in the diff that uses it**, which is a thing the old partition asked
four times over.

---

## Wave 3 — gates, the container, documentation

| PR | Files | Size | What it is |
|----|-------|------|------------|
| **P8** The end-to-end gate and its scenario | 9 | +2,930 | `test_cvlr_gate.py` and the `solana_vault_idl` Anchor program it runs against. Real models, real cargo, real cloud jobs. **Still owes the corpus flip.** The gate passes `rag_tools=()`, and its comment calls a corpus-backed run "the comparison, not the baseline". With the mount gone, that floor is an author with no CVLR reference at all, which nobody ships ([cvlr-api-docs-plan.md](./cvlr-api-docs-plan.md) §8.2). |
| **P9** The replay tape | 11 | +25,860 | The recorded run that lets the gate's shape be re-checked for the price of the builds and prover jobs alone. 24,753 of those lines are one generated file. Re-recorded on 2026-10-16 (`5e856e39`) with both corpora bound, after each tool-started sub-agent, the researcher included, was given a lane of its own (`eb832026`): 454 entries, from a run that delivered 4 of 4 units and carried the hoist and per-unit program edits. The replay passes. The lane change is in shared tape code (`composer/io/context.py`, `harness_tape.py`, `record_tape.py`) and rides here, because this tape is the first that needs it. |
| **R3** A Solana container | 8 | +400 −60 | `scripts/Dockerfile.solana` and `scripts/docker-compose.solana.yml`: a second AutoProver container, `autoprove-solana`, carrying the Rust toolchain and the platform-tools release, layered on the base image — which stays lean and loses nothing but its docs stage, where the one-element `for name in cvl` loop becomes `cvl solana` so the shared postgres gets the manual the backend is for. The shared service body moves to `scripts/docker-compose.common.yml`, which the EVM and Solana services both extend. The Solana image also generates the `cvlr_api_kb` manifest at build time, where it has a toolchain and the network, and `setup-db` ingests it beside the manual. The certora-cvlr-kb manifest discovery `setup-db` used to do is gone. The toolchain is installed by `composer.scripts.solana_toolchain`, at the versions the code builds with, and `scripts/verify-solana-image.sh` checks a built image: the toolchain, the entrypoint's guards and one Prover job, with no LLM. |
| **D** Documentation | ~6 | ≈ +3,600 | What is left after each slice carries its own section: the upstream-defect record, the knowledge plan, the API-documentation design note, this document, and the to-do index. The capture plan and the knowledge-bundle plan are not in it: both described the retired certora-cvlr-kb pipeline or a slicing this plan replaced, and were deleted from the branch on 2026-10-13. |

**R3 still goes after P7.** `tests/test_cvlr_image.py` imports `composer.spec.cvlr.conf` to check that
the image bakes `PLATFORM_TOOLS_VERSION`, which makes P1 the hard floor.
But the container exists to run `console-solana`, which is not a console script until P7, and nothing
builds the image in CI — so landing it earlier would ship an entrypoint guarding a command that does
not exist and would not even buy a build-breakage signal in exchange.

The container layout is the one `eric/crucible-app` already ships: one lean base image, and a
sibling image per toolchain layered on it with `FROM ${BASE_IMAGE}`. Crucible, Solana and a future
Soroban are then peers rather than flags on a single image, and none of them obliges an EVM run to
carry a toolchain it never invokes. The two branches disagreed on where the toolchain goes — under
`$HOME`, which the base image makes world-writable, or under `$AUTOPROVE_HOME`, root-owned and
world-readable. Solana's answer is the one to follow: a read-only Landlock grant over a tree the
confined build can also write grants nothing.

**Documentation moves with its subject.** The old **D** was 8,153 lines in one PR — the single worst
offender against the criterion this plan now applies, since a document describing code is exactly a
thing that cannot be evaluated apart from it. `docs/cvlr-backend-plan.md` splits along its own
section boundaries and each part rides the slice it describes. `who-edits-the-program.md`, planned
for P5, stays in D: it is mostly the history of record kinds the text editor replaced;
`application-abstraction.md`, `ecosystem-abstraction.md` and `formalization-abstraction.md` with
P7. What is left in **D** is the material that describes the work rather than the code.

---

## Miscellaneous: shared changes master could take

These are changes on the branch that touch shared code and that no CVLR slice needs in order to
work. Each was found while building the backend. None mentions Solana except in its motivation,
and each would read as an ordinary fix to someone who has never seen the branch. By rule 4 they
belong on master, each as its own small PR. They are listed here so that they are not forgotten,
and so that a CVLR PR does not quietly carry one.

The list is of things to *consider*, not a queue. Some of these change EVM behaviour, and whether
master wants that is its owners' call.

| Change | Files | What it fixes | Notes |
|---|---|---|---|
| A statically decided rule keeps its verdict (`3a2c523f`) | `composer/prover/results.py` *(hunk: `flatten_tree_view`)*, `tests/test_tree_view_static_verdict.py` | A rule the Prover decides by static analysis arrives in the tree view as a bare root with no children. The parser recursed into the children, found none, and dropped the rule from the results. | **Merged** as #405 (`ecf9ea9a`). Review added what a violation without a trace means to its readers: it is not sent for counterexample analysis, the report gives it as the Prover's own statement, and a violated `satisfy` is not written up as an attack. |
| A cloud results download that still fails after retrying is reported, not raised (`3087e754`) | `composer/prover/cloud.py`, `composer/prover/core.py`, `tests/test_cloud_fetch_retry.py`, `tests/test_cloud_results_fetch.py` | Once #223's retries are used up, the error escaped `run_prover` and ended the whole formalization, although the job had succeeded. It is now `CloudResultsUnavailable`, returned to the agent with the job link. | The original commit also lengthened the backoff to 10s/30s/60s, after a failure that recovered "minutes later". The port kept #223's 2s/4s. Whether master wants the longer schedule is a separate question for #223's owners. |
| A cloud job failure names its link and its alert errors (`26f7b796`, `fed133f7`) | `composer/prover/core.py` *(hunk: the `CloudJobError` message)*, `composer/prover/{cloud,results}.py` *(hunks: `ALERT_REPORT`, `error_alerts`)*, `tests/test_alert_errors.py` | A job that fails server-side leaves nothing on disk, so the status alone tells the agent nothing it can act on. An authoring agent then blames its own draft and simplifies it toward a tautology, or resubmits a draft that crashes the Prover. The `ERROR` entries of `Reports/alertReport.json` now reach it, with what to do about an out-of-resources stop. | Visible on EVM runs. Brings the alert-report read that P3b would otherwise carry. |
| A counterexample analysis claims only what the counterexample shows (`bcfeaaaa`) | `composer/templates/cex_instructions.j2` | The single-shot analyzer called two sibling rules passing controls, inferring their verdict from the absence of a counterexample. Both were SANITY_FAILED. | A CVL prompt change, so it changes EVM runs' counterexample analysis. Its motivation was CVLR, but nothing in it is. |
| A relative main-contract path resolves against the project root | `composer/pipeline/cli.py` *(hunk)* | Running the CLI from outside the project failed outright. | S1 was merged without it. Both readings agree wherever the old one worked. |
| `cli_pipeline` reaches `get_provider_for` through its module | `composer/pipeline/cli.py` *(hunk)* | Both the fake-LLM tape and the tape recorder install themselves by replacing `composer.llm.registry.get_provider_for`. A name bound at import time keeps the original. | **Check master first.** Master's `harness_tape.py` and `record_tape.py` patch that attribute, while master's `cli.py` still binds it at import. If a taped test goes through `cli_pipeline`, it may be calling a real, paid model. P9 needs this regardless. |
| A corpus is rebuilt, not ingested on top of (`e669ec81`, `519a6998`) | `composer/rag/wipe.py`, `composer/scripts/{ragbuild,rag_import}.py` *(hunks)*, `scripts/wipe_rag.py`, `tests/test_rag_wipe.py`, `scripts/autoprove-entrypoint.sh` *(hunk: `setup-db`)* | Ingest only inserts. Re-running it added a second copy of every row, or, for the CVL manual, died on a unique constraint part-way; `wipe_rag.py` could not empty the CVLR schemas. `--replace` empties each target first, and `setup-db` passes it. | Every corpus, CVL included. |
| A run whose only output is curtailed partials is not reported as failed (U21, `3dae956b`) | `composer/pipeline/ptypes.py`, `composer/cli/console_{autoprove,foundry}.py`, `composer/scripts/budget_math.py`, `tests/test_pipeline_result.py` | `all_failed` counted only deliveries, so a run the budget cut short after every component had published a partial printed "RUN FAILED" and exited 1. AIAutoProver reports the exit code as the job status. | Any backend's exit status. The `console_solana.py` hunk rides P7. |
| The report says why the properties fell back to one group (U8, `fffe1b42`), and asks again for a malformed finding draft (`7e0bcbbb`) | `composer/spec/source/report/{build,findings,grouping,render,schema}.py` *(hunks)*, `composer/templates/autoprove_report.html.j2` *(hunks)*, `tests/test_autoprove_report.py` *(hunks)* | A fallback grouping was reported without its reason, and a finding draft that failed structured output was dropped, so a confirmed violation could vanish from the findings. | Report schema changes; visible on EVM runs. |
| `OVERLAY_OWNED_KEYS` names the right registry | `composer/spec/source/prover.py` *(docstring)* | It says `author.EDITABLE_FLAGS`; the registry has been `author._FLAG_KEYS` for some time. | From the former S5. |
| Two ignored callback parameters typed `object` | `composer/authoring/judge.py`, `composer/spec/cvl_research.py` | `Any` where nothing reads the value. | Annotation only. Could ride with the docstring fix. |
| A halted cloud job returns the verdicts it finished (U32, `6266f39e`) | `composer/prover/{cloud,core,results}.py` *(hunks)*, `tests/test_cloud_results_fetch.py` *(hunk)* | `cloud_results` raised on HALTED before reading the tree view, so a job that hit the time limit threw away every rule it had already decided. Its results now come back marked halted, with a note that the TIMEOUT rules were cut off. | Any chain. |
| Where each timed-out rule stood (U44, `73ff8676`) | `composer/prover/{cloud,core,results}.py` *(hunks)*, `tests/test_rule_statistics.py`, `tests/data/prover_statistics/` | A TIMEOUT reached the author as a bare status. The report now ends with a line per timed-out rule: the phase it reached, its path count, and its top functions by branching and by nonlinear operations, from the tree view's live statistics. | Any chain. The prompt text that reads it is CVLR's and rides P6. |
| A counterexample analysis answers the tool calls made beside the Prover's (`20c0ba75`) | `composer/prover/analysis.py`, `tests/test_cex_analysis_sibling_calls.py` | When the author called another tool in the same turn as the Prover, that call had no result in the history, and the API rejected the analysis request with a 400. Every counterexample explanation in klend liquidation runs 3 and 4 was lost this way. | **Merged** as #406 (`ba2422cc`). CVL's analysis too. |
| `run_prover`'s failures are typed, and an error's `[NNNN]` code is read (`6d40a435`, `98148cb2`, `0386af4d`, `07a80edf`, `75e0fcd9`) | `composer/prover/{core,ptypes,results}.py`, `composer/spec/source/{author,prover}.py`, `composer/tools/prover.py`, `composer/templates/{rule_feedback,flat_rule_feedback}.j2` *(hunks)*, `tests/test_prover_message.py`, `tests/test_{alert_errors,cex_analysis_failure_isolation}.py` *(hunks)* | `run_prover` returned a failure as text, so no caller could tell a halted job from a failed download. It now returns `JobFailed`, `ResultsUnavailable` or `RunFailed`, and a coded analysis error carries its code. CVL's callers render the failure where it leaves `run_prover`, so the plugin protocol still sees a string. | The rule-feedback templates change with the code read. One PR, because the reads come back through the types. Plan: [cvlr-prompt-recipes-plan.md](./cvlr-prompt-recipes-plan.md). |
| Focus exits common to both authors, and run-mode resolution against the modes an entry point offers (U46, `1858b4f6`, shared hunks only) | `composer/authoring/tools.py`, `composer/spec/source/{author,autoprove_common,pipeline}.py`, `composer/pipeline/run_mode.py` *(hunks)*, `tests/test_focus_exits.py` | `FocusPolicy` belonged to the CVL author. It moves to `composer/authoring/tools.py`, and the give-up gate's count of `submit_buffer` calls becomes a `GiveUpFloor` naming the backend's own verify tool. `--run-mode`'s definition moves beside `resolve_run_mode`. | A refactor whose second user is only on the branch. If master's owners prefer, rule 5 lets it wait for P6. |
| The ranker is told the bonus that decides the pick (`13623ecc`) | `composer/spec/prioritize.py`, `composer/templates/property_prioritization_system.j2`, `tests/test_prioritize.py` *(hunks)* | The prompt said only "a fixed bonus". In the first prioritized klend run, the ranking's justification argued for a different claim from the one the run pursued. The prompt now states the selection rule with the bonus value. | EVM prioritized runs. |
| A verdict stamp leaves out the skips (U42, `5e605105`) | `composer/authoring/state.py`, `tests/test_rustapp_gate.py` *(hunks)* | The stamp covered the skips, so recording a skip in the same step as the verify call made it stale, and the author resubmitted an unchanged draft to get it back. The judge's stamp still covers the skips. | The stamper is shared, so the Rust-app gate changes the same way. |
| A job poll survives a dropped connection (#325) | `composer/prover/cloud.py` *(hunk)*, `tests/test_cloud_poll_retry.py` | `_poll_job_inner` raised on the first failed status read, so one connection reset 37 minutes in failed the unit while its job was still running. A transport error, timeout, 5xx or 429 is now retried at the next interval, and six in a row still raise. | Any chain. |
| A cloud job's results are read from its own environment's data API (#374) | `composer/prover/cloud.py` *(hunks)*, `tests/test_{cloud_fetch_retry,cloud_results_fetch,prover_alert_report}.py` *(hunks)* | `results_api()` chose the data API from the environment and ignored the job's link, so a dev job read from a production-configured machine got 404s, and a 404 alert report read as "no alerts". The host now comes from the job's link. | Any chain. It builds on master's #365. |
| "RUN CURTAILED" only when partials exist and nothing was delivered (#368, #389) | `composer/pipeline/ptypes.py`, `composer/cli/console_{autoprove,foundry}.py` *(hunks)*, `tests/test_pipeline_result.py` *(hunks)* | The consoles printed "RUN CURTAILED: the budget stopped every component" whenever nothing was delivered, including property-generation, `--stop-after-properties` and external-mode runs that finished normally. `CorePipelineResult.only_partials` now decides it. | Lands with or after U21's row. |
| A verified `satisfy` rule is a witness, not a proof (#383) | `composer/spec/source/report_prover.py` *(hunk: `rule_kinds`)*, `composer/spec/source/report/{collect,grouping,render,schema}.py` *(hunks)*, `tests/test_autoprove_report.py` *(hunks)* | The report called a verified `satisfy` rule VERIFIED, as if the property held on every execution. | EVM-visible, and a report-schema change. The kind comes from EVMVerifier #8920's `isSatisfyRule`, released in 8.22.0; an older Prover leaves it unset. #405 already reads the same field in `prover/results.py`. Zeus needs a change to show it. |
| A finding's `trust_class` described for the model (#358) | `composer/verification_results/model.py` *(hunk)* | The field had no description, so the schema a model fills in did not say what the three classes mean. | One field description. |
| The recall scorer (#384, #387) | `composer/scripts/score_recall.py`, `tests/test_score_recall.py`, `composer/pipeline/property_set.py` *(hunk: `component_entry_points`)* | Nothing measured a run's recall against a known bug list. | Benchmark tooling with no product caller. The keys are private and stay out of the repository. |

Changes that look shared but are not on this list, because a CVLR slice is their first reader:
the alert-report fetch in `cloud.py` and its parse in `prover/results.py` (landed with **P3b2b**);
`UnanalyzedCexHandler`
(`verify_rules` without a counterexample analysis, **P3b1**); `format_core_analysis`, which
CVL's sanity analysis shares with the vacuity analysis (**P3b3**); and
`make_run_link_fetcher` and the give-up reason (**P7**).

---

## Deferred: the starting tuning directives

The starting inlining and summary files (`composer/spec/cvlr/envs/`) landed with P1. The branch
has since changed them four times: Anchor's account validation, Anchor's
`system_program::transfer`, and `AccountInfo::try_borrow_lamports` are now inlined, and
`AccountInfo::realloc` is inlined instead of summarized. More changes are certain to follow,
because each real target the branch is pointed at turns up another call the Prover's model handles
badly.

**They are held on the branch and submitted together, in one PR, at a time of our choosing.** No
slice needs them. A target is verified with whatever starting directives master has, and a missing
directive costs a precise verdict, not a working backend. Submitting them one PR per discovery
would give a reviewer a stream of one-line regex changes, each with its own story. One PR that
covers the lot can show the measurement for all of them together.

That measurement exists for two of the four so far. `tests/test_cvlr_dropped_writes.py`, with
`tests/data/dropped_writes_probe.rs`, scaffolds a probe program, so it reads the starting files.
It submits canary rules that verify only if the model drops a write the real program makes. That
covers `realloc` and `system_program::transfer`. It is the PR's usage, and it travels with it.
It reads rule names through `cvlr/manifest.py`, which #267 landed. The
other two directives have no test on the branch, only their commit messages (`efd870b5`,
`e070d019`). Each wants a canary before it is submitted, or the PR description has to argue for it
instead.

While they are held, `tests/test_cvlr_env_paths.py`'s directive counts on the branch differ from
master's. They travel with the directives.

**2026-12-16: the held set has grown, and master has taken one from outside.** The branch has added:

* the numbered `try_accounts` (U48);
* the v1.53 Vec growth summaries and three Anchor inlines (#362);
* the small-slice insertion sort (#366);
* #382's error-enum `name()` and comparison summaries, and the removal of the bare `memhavoc_c`
  summary.

Master meanwhile merged #381 from another author, the `Interface<T>::try_from` inline (CERT-10197),
with its own `test_cvlr_env_paths.py` count. Staging has merged it. So "one PR, at a time of our
choosing" no longer holds by default: directives now reach master one fix at a time. The held set
should go soon, in one PR, before more of them conflict one count at a time. #382's layer changes
are the exception. They assume `-solanaHavocUnresolvedCalls`, so they go with the
[Prover-master bundle](#deferred-what-needs-the-provers-master-branch).

## Deferred: what needs the Prover's master branch

This section began as sound signed math alone. Since 2026-11-17 it covers every branch feature
that works only on the Prover's master branch. All of them are held together, behind the
`prover_version: master` pin that `BASE_CONF` carries.

| Held | Prover change | Since | In 8.22.0? |
|---|---|---|---|
| `-solanaTACSoundSignedMath` (`91f4261d`) | The fixes that let it coexist with `-solanaTACMathInt` (`upstream-defects.md` P8, P11) | 2026-10 | #8675 and #8902 yes; #8946 no |
| `-solanaHavocUnresolvedCalls`, `#[reads_only]` summaries, and #382's starting layers | EVMVerifier #8915, merged 2026-12-10 | #382 | yes; #8933 and #8943, which widen it, no |
| The recursion bound and optimistic recursion, `InlineRecursion`, K21 | EVMVerifier #8932, merged 2026-12-15 | #392 | no |
| `-solanaHeapSize` at 1 MB (#355, in place of 256 KB) | none; held only to land with the rest of `BASE_CONF` | #355 | yes |
| K20's order text: the recipe's ordering row and **Order.** paragraph, and the facts' "order of byte arrays and `Pubkey`s" bullet | EVMVerifier #8935 (exact byte swaps under sound signed math), merged 2026-12-18 | #400 | no |

Without `-solanaTACSoundSignedMath`, the Prover models a `u64` compared against a constant at or
above `2^63` as a comparison against a negative number. So `x == u64::MAX` is unsatisfiable: a rule
that assumes the sentinel is vacuous, and a program branch on it is never taken
(`docs/upstream-defects.md` P11). cvlr's `native_math` (0.6.5) is sound only with the flag on.
Without `-solanaHavocUnresolvedCalls`, a call the Prover neither inlines nor summarizes writes
nothing, so a rule that reads what it should have written can pass on a program that fails it.
Squads' "members sorted and unique" did exactly that. Both are soundness fixes, not tuning, and
they are the reason the bundle matters.

**The latest release, 8.22.0 (2026-12-15), has some of this.** It was cut before #8932 merged. The
last column above is read from the release's own commit (`86fda49`). #8837 (`#[force]`), which #323
needs, has been out since 8.21.0.

**So the bundle can go in two parts:**

1. **The soundness flags, on 8.22.0**: `-solanaTACSoundSignedMath`, `-solanaHavocUnresolvedCalls`,
   the heap bound, #382's hunks and layers, and the revert of `a2a6fe41` that gives master's editor
   `native_math` back. It raises master's `certora-cli` floor to 8.22.0.
2. **What needs the next release**: the recursion bound with K21 and #395, and #400's K20 order text.

**Run the CVLR gate on 8.22.0 before cutting the first part.** 8.22.0 lacks #8946, which removed
spurious violations under sound signed math, and #8933 and #8943, which let an unresolved call
overwrite stack pointers. If the gate shows spurious violations or lost verdicts, hold both parts
for the next release, as before. The branches keep `prover_version: master` either way, because they
also carry the second part.

The first part contains the `BASE_CONF` flags, the heap bound, and the `conf.py` / `tuning.py` /
`author_tools.py` / `externals.py` / `state.py` hunks of #382, with their tests. The second has the
same files' hunks of #392 and #400's two K20 files. Master's copies of those two are #298's, the
same text #400 starts from, so its hunks apply as they are. The prompt and skill halves ride P6 and
P10.

#400 also edits a third file, `cvlr_inlining_core.txt`. It drops the sorting comment's last
sentence, which said a sort keyed by byte arrays is not checked. That file is not in the bundle,
because master has no sorting block. The block came in with #366, which is one of the
[held directives](#deferred-the-starting-tuning-directives). Whichever PR carries #366 takes the
comment as #400 left it. If that PR goes to master before the bundle, the comment omits the caveat
for a while. That costs nothing: the comment only drops a claim, and K20 on master still says
the order is unchecked.

* **Not the pin to master.** It would run master's Solana end-to-end gate against an unreleased
  Prover. And the guard that keeps the pin visible cannot go with it.
  `test_the_master_prover_pin_is_still_tracked_as_a_ship_blocker` asserts the pin and its
  `cvlr-todo.md` item (U25) together, so whoever removes the pin also closes the item, and
  `cvlr-todo.md` is on the branch only. The guard is deleted with the pin, so it never goes to master.
* **Not a flag alone, ahead of its fixes.** Without them, sound signed math does not coexist with
  `-solanaTACMathInt`, which every Solana conf turns on. And no released Prover has the recursion
  bound yet.
* **Nothing on master is a product yet.** Master's submission path reads `BASE_CONF`, but nothing
  ships it until P7. The defects cost master nothing in the meantime.

**Branch work keeps adding to the bundle.** The P3b follow-ups in
[Work since 2026-11-17](#work-since-2026-11-17) were cut from before #382, for example #373 from
`9aadae78`, so they did not pull a held hunk in with them. The longer the release takes, the more
the merged files on staging diverge from master. That cost is paid at each slice check.

**P7 must not merge with the pin.** If the second part is still held by then, P7 waits for the
release, or lands without that part and the branch keeps it.

## Dropped: pinned runs

`composer/pipeline/pinned.py` wrote a run's analysis *and* properties to disk (`--pin-to`) so a
later run could re-enter at formalization (`--properties`), skipping the two phases that on one real
target were 98% of the wall clock before the first prover job. Both halves were pinned because a
unit is an index into the analysis, so properties keyed by component name can attach to a component
that has changed under the name. It was held back while it was unsettled whether this was the right
shape for "start a run somewhere other than the beginning".

Master settled it. #273's property set holds the same two halves, the whole system model and each
unit's final properties matched by name and unit index, and every run writes one. On 2026-11-15
the branch moved the pin's two remaining features onto it, and deleted `pinned.py`, the two CVLR
flags, the `pinned` / `pin_to` parameters of `cli_pipeline` and `run_pipeline`, and
`tests/test_pinned_properties.py`:

* **The target's commit.** `PropertySet.target_commit` records the project's checkout when the set
  is written, and a replay warns when the checkout has moved past it (`check_target`). A warning,
  not a refusal, for the reason the pin gave: a set refused on every unrelated commit would be
  rewritten reflexively.
* **A prioritized run's narrowing.** A property narrowed to the focus unit's entry points is
  recorded as a `ScopedPropertyFormulation`. A set that validated it as a plain property dropped
  `checked_at`, so its replay checked the property at every entry point it names.

Both are shared code on master's file. They ride as a follow-up to #273, and the narrowing's half
needs `ScopedPropertyFormulation`, which lands with `run_scoped` in **P7**, so it rides P7. The three
recovered fixtures were converted and are now `tests/data/property_sets/`, with their tests in
`tests/test_solana_property_sets.py`. They travel with the gate that replays them (**P8**).

What a pin did that a property set does not: a pinned run in prioritized mode ranked the pinned
properties again, and a property set written by a comprehensive run does not load into a
prioritized one (`PropertySet.loadable_in`). A prioritized replay needs a set that a prioritized
run wrote.

---

## Deferred: Solana's entry in the project-toolchain registry

`composer/cargo/toolchain.py` — `SolanaToolchain`, answering the two questions
`composer.rustapp.toolchain` asks a chain (which crate owns a file, and prepare a workspace) — and
the `PROJECT_TOOLCHAINS` entry binding it. [#243](https://github.com/Certora/AutoProver/pull/243)
was assembled with both and they came back out.

**It serves the Rust wheel path, not this branch.** The CVLR modules import `composer.cargo`'s
`metadata`, `sbf`, `session`, `symbols` and `depinfo`, and never `toolchain`; the only reader of the
registry is `composer/rustapp/adapter.py`, which is the wheel seam.

**Removed from the branch on 2026-10-14**, with the async `source_unit` it needed in
`composer/rustapp/`, so `composer/rustapp/` matches master except for `adapter.py`'s
`shared_unit`, which rides P7 with the hoist. The three `SolanaToolchain` cases in
`tests/test_cvlr_plumbing.py` went with it. Revive both from `eric/cargo-sbf` or this branch's
history if the Crucible work wants them.

**And it is a refactor with an owner already.**
[#98](https://github.com/Certora/AutoProver/pull/98) registers `{"solana": _Solana()}` — a lazy shim
over a `SolanaToolchain` in `composer.spec.solana.project`. So this was Crucible's toolchain lifted
into shared code, and landing it from here would put a second implementation on master with no
caller, on the line of the file that PR changes. It belongs with whatever moves Crucible off its own
copy; `d8ebccb7` on `eric/cargo-sbf` is the removal to revert for the text.

Keeping it out also keeps `composer/cargo/` purely additive wherever it lands, which is worth more
now than it was: under the re-cut the package arrives four files at a time, beside the CVLR module
that calls each one.

---

## Dropped: reporting whether the builds were confined

`AutoProverReport.build_environment` — `ConfinedBuilds | UnconfinedBuilds | None`, a `Builds` row in
the report header, a banner when a run was unconfined, and the `Formalizer.build_environment()` hook
that supplies it. It was written on the reasoning that an unconfined build makes every verdict in
the document a development result, and that stderr on the machine that ran it is not a record.

**It is not worth a schema field.** Nothing outside this backend reads it. S4 was opened with it,
and the field was removed before review.

An earlier version of this section said no formalizer on the branch overrides the hook. That was
wrong, and the deletion is larger than it said. `CvlrFormalizer.build_environment` in
`cvlr/pipeline.py` does override it. `tests/test_cvlr_findings.py` checks that override, and
`tests/test_cvlr_tape.py` asserts the field is present in a replayed report. So on a CVLR run the
field is set. The rebase kept it, because deleting a feature is not a rebase's call. What to
delete, if the drop stands: the field and its two types in `report/schema.py`; the
`build_environment` parameter in `report/build.py`; `report/render.py` and
`autoprove_report.html.j2`; the hook in `pipeline/core.py` and its override in `cvlr/pipeline.py`;
the three render tests; the `test_cvlr_findings.py` case; and the tape assertion.
`docs/cvlr-backend-plan.md` mentions the field in the record of a run that actually happened, and
should be left alone.

---

## Dropped: naming the CVLR corpus by tag

The branch treats `cvlr_kb` as a *tag*: an entry in `composer.rag.db.KNOWLEDGE_BASES`, a matching
factory in `composer/tools/rag_env.py`, a `--knowledge-base` flag on `ragbuild` that resolves the
first, and a `--rag-corpus` flag on `entry.py` that resolves both. None of that is how CVL, sanity or
Foundry reach a corpus, and asking why CVLR needs it has no answer that survives being asked twice.

A tag exists because a *wheel* has one: a Rust descriptor's `rag_db_default` crosses the FFI as a
string, so `rag_env` has to turn a string into a connection and a tool set. In-tree Python never
holds such a string unless a flag invents one. CVL's composition root builds a
`PostgreSQLRAGDatabase` from a constant and hands the object to `composer/spec/services.py`, which
never sees a name. The populate scripts pass `ragbuild --corpus <name>`. Since #244, that name
picks one of `db.py`'s connection constants inside `ragbuild` itself. It does not go through a
registry. The CVLR backend does both of those and needs no registry at either end.

So `db.py` gains one line — `CVLR_DEFAULT_CONNECTION`, beside the three constants that already name
a corpus's database — and nothing else. That line landed with #244. Not landing, in **P6** or anywhere: `ragbuild`'s
`--knowledge-base` flag, `rag_env`'s `_FACTORIES` entry, the `build_rag_tools(model=...)` parameter
added for a caller this drops, and the four `tests/test_rag_env.py` tests covering a registered
corpus. `tests/test_cvlr_rag.py` replaces the one of those worth keeping — that the three tools
bind, and that the prompt template names the tools that exist.

Only one `KNOWLEDGE_BASES` entry lands, `cvlr_api_kb`, in **C7b**, because that is where something
resolves a tag: `cvlr_api_docs.py` writes a manifest carrying `"knowledge_base": "cvlr_api_kb"`, and
`rag_import` has no other way to find the database it names. `cvlr_kb` gets no entry. It is filled
by `ragbuild --corpus cvlr`, which names its connection constant directly, and no manifest is
imported into it any more.

**The second corpus does not change the argument.** The branch went the other way after this
section was written, and was reworked back on 2026-10-13. The API-docs work (2026-09-24 onwards) registered both corpora in both maps,
gave `build_rag_tools` a `model` parameter so that two calls share one embedder, and made
`--rag-corpus` choose among `KNOWLEDGE_BASES` minus the API corpus. In practice that is
`{cvlr_kb, none}`, a boolean spelled as a tag. Two corpora make the in-tree case for a registry
weaker, not stronger. The researcher needs both corpora or neither, so nothing ever picks one
by name. A wheel's descriptor still could not declare two corpora, since `rag_db_default` is a
single string, so registering both does not serve that case either. The branch code is therefore
reworked rather than landed: see [decision 8](#decisions-to-make-before-starting).

`gen_docs.sh`'s `PROVENANCE` stamp was deferred to **C7b** until something read it. Its argument is
the one [cvlr-todo.md](./cvlr-todo.md) U6 gives: three manifests built in three places can be three
vintages, and one tag hides the seam. Under the new C7b two corpora are built on different
occasions, and `populate_cvlr_rag.sh` prints the manual's stamp beside the API manifest's `source`
line. It is still not CVLR-specific, since `gen_docs.sh` stamps all four manuals it builds. If it is
wanted for CVL too, rule 4 sends it to master on its own. **R3**'s Dockerfile writes its own copy in
its docs stage and does not call `gen_docs.sh`, so it is unaffected either way, at the cost of the
same `printf` living in two places.

The consequence lands in **P6** and **P7**: `cvlr_research.corpus_tools` opens both databases from
`db.py`'s constants and carries its own degrade-to-no-search for a corpus that will not open, and
`entry.py` has no flag for either.

---

## Dropped: rescuing a grouping the model encoded as JSON text

Wave 1's S2, now reverted on the branch. A `field_validator` on `GroupingResult.groups` accepted a
string that parses as JSON and is either the group list or the whole `GroupingResult` wrapping it,
returning anything else untouched for pydantic to reject. One run on the reference project produced the second shape,
and the report fell back to a single `general` bucket.

**Its one observation predates the more general fix.** `ae5cc069` was authored 2026-09-08;
[#212](https://github.com/Certora/AutoProver/pull/212) — retry a rejected grouping once with the
rejection appended — merged 2026-09-14. A rebase replayed the branch and put the validator *after*
the retry in the history, which is misleading: it was written against a `call_grouping_llm` where a
single rejection went straight to the fallback. Whether the retry alone fixes this has never been
tested, and the mis-encoding has not recurred since.

Two arguments against landing it meanwhile. It widens `GroupingResult`'s contract everywhere the
type is validated, to rescue one provider-level serialization slip — and the wrapper the model
doubles is forced by the API, since a tool-input schema cannot be a bare array, so there is no
schema change that would prevent it. And it leaves the part that made the failure dangerous: a
degraded grouping is invisible in the artifact — `build.py` computes a `fallback_reason`, logs it,
and never puts it in the report, so a flattened eighty-nine-property run still reads as a
legitimate single-group report. That is filed as U8 in
[cvlr-todo.md](./cvlr-todo.md).

**How to revive it.** `eric/grouping-rescue` (local, branched from master at `0fcec7d1`) carries the
validator, a docstring built around the two accepted encodings, and four tests — both rescued shapes
and four strings that must still be rejected. Cherry-pick `1df970c8`. The condition is a recurrence
with #212 in place, which is also the thing the invisible fallback makes hard to notice.

---

## Dropped: a second read-only source mount for the explorer

Wave 1's S5, now removed from the branch in `8fec7fad`. `LibrarySource` paired a set of read-only
tools over the specification library the target depends on with the statement that tells an agent
they exist; `build_source_tools` took one and gave the tools to the code explorer's env and the
statement to its prompt, through a `crate_source` parameter threaded into the shared Rust explorer
fragment. The argument was that a sub-agent is where a broad read costs least, since it returns a
short answer instead of filling the caller's context.

**Nothing ever built one.** Not on master, not on the branch. `cvlr/entry.py`, the only caller that
could, leaves it unset because which crates the target resolves is not known until preflight has
run. The crates reached the author for a while by another route: `cvlr/pipeline.py` built
`cvlr_source_tools` and handed them through `CvlrDeps`, never touching this seam. That mount is gone
too (`5b2afeff`), replaced by the research sub-agent P6 carries. So this was a design for a mount
that was then built another way, and then retired.

Two defects only a first user would have found, both arguing the same thing. The
`{% if crate_source %}` block lives in the Rust fragment alone, so an EVM caller would have bound
the tools and dropped the statement — exactly the pairing failure `LibrarySource` exists to prevent.
And that fragment names `cvlr_source_*` tools it cannot see, in a file `solana.j2` and `soroban.j2`
both include.

**How to revive it.** Revert `8fec7fad`, which carries the type, the parameter, the prompt plumbing
and the four `test_cvlr_knowledge.py` tests that covered the rendering. The condition is a caller
that actually wants the explorer to read the library, which means resolving the crates before the
source tools are built. Weigh it against giving the explorer `cvlr_research` instead. That is the
direction [cvlr-api-docs-plan.md](./cvlr-api-docs-plan.md) §1 points, and it needs no mount.

---

## Dropped: the practice manifest

The old **C7c**: project-derived CVLR idioms, imported into `cvlr_kb` from manifests built in
`certora-cvlr-kb`, with an `UNREVIEWED` disclosure in `cvlr_manual_search`'s description so that an
entry not yet signed off read as a lead rather than as authority.

**There is no such content left to disclose.** [cvlr-knowledge-plan.md](./cvlr-knowledge-plan.md)
§4 decided that CVLR practice knowledge is written by hand and delivered through the bundle (K1) and
the recipes (K2), not through corpus search, because a corpus is allowed to be absent at run time
and nothing load-bearing may depend on it. `26f7b9c9` then re-scoped `cvlr_kb` to the manual. On
2026-09-29 the live database held only the manual: 169 sections and 248 embedded documents, all
under `solana`. `populate_cvlr_rag.sh` no longer discovers manifests outside this repo, so the
disclosure has nothing to disclose and the discovery has nothing to find. `certora-cvlr-kb` is being
retired, and what survives of its ledger reaches AutoProver as K2's recipes.

**How to revive it.** Nothing to revert: the disclosure never landed on master, and the branch
dropped it with the discovery. The condition would be a second source of corpus rows that are
not signed off. If one appears, give it its own corpus and its own tools, as `cvlr_api_kb` has,
rather than an annotation inside `cvlr_kb`. A retrieval hit carries no provenance, and the tool
name is the only thing that can.

---

## Decisions to make before starting

**1. ~~[#238](https://github.com/Certora/AutoProver/pull/238) duplicates
[#223](https://github.com/Certora/AutoProver/pull/223).~~ Settled: #238 is closed, and #223 merged
on 2026-09-17 as `0fcec7d1`.** Of the two things worth carrying from the closed PR, one landed with
it: `_PERMANENT_FETCH_ERRORS` declines the four failures a second attempt cannot change — a bad
token, a malformed job reference, a missing job, an unparseable document. The other did not, and is
now a stated choice rather than an oversight: each attempt starts from an empty destination so a
truncated file cannot survive one, at the cost of re-downloading what already arrived, where the
client library's own completion markers would have let a retry resume. This branch never carried its
own copy, so its next rebase takes the fix rather than conflicting with it.

**2. Does the 3 MB tape belong in the repository?** P9 is the only PR here that a reviewer cannot
read. It is a generated artifact, and the argument for checking it in is that a gate nobody can run
protects nothing — but it is also 25,000 lines in every future clone and diff, and every
re-recording rewrites most of them.

**3. ~~When does the graphcore pin move?~~ Settled: with P3a1.** The bump was its own PR (R2) on the
reasoning that it changes the library under every consumer and deserves its own blast radius. It
does not, in practice: graphcore #39 is additive, and the one line it changes in an existing
function gives `fs_tools_layered` a `materializer` factory that defaults to today's behaviour, so no
existing caller moves. Nothing outside `cvlr/tree.py` uses what it adds. A two-file pin bump with no
user is not a review, so it lands with the code that needs it. P3a1's review tried a second bump,
to a `sync_base` for reusing a tree across runs (graphcore #40); the fresh tree per run made it
unnecessary, #40 was closed, and the pin stayed at `9f4e9fc`. It landed with #260.

**4. Three open PRs touch the same files as S4.**
[#185](https://github.com/Certora/AutoProver/pull/185) and
[#232](https://github.com/Certora/AutoProver/pull/232) are in the report package itself;
[#228](https://github.com/Certora/AutoProver/pull/228) is in `pipeline/core.py`, a few lines from
the give-up boundary S4 retypes. All three were open when this was written. Whichever landed second
would pay the merge in each pair, so the order was worth deciding deliberately rather than
discovering it.

*What happened:* #228 merged on 2026-09-18 and #232 on 2026-09-20, both ahead of S4. #228's merge
was mechanical. #232's was not, and it is why S4 was closed and folded into P7 (wave 1, *Why S4
was folded rather than rebuilt*). Only #185 is still open, and P7 now inherits that pairing.

**5. Is there an EVM-visible behaviour change anywhere in wave 1?** Two, and both PRs said so in
their own bodies rather than leaving a reviewer to find it. **S3** was the larger and is now on
master: every EVM trace renders through `TraceShape`, and `cex_dump` is a derived property whose
text gained a `<counterexample>` envelope, which two report tests had to be updated for. S4's was
smaller and deliberate: a component that gives up now records its reason in the report, on EVM runs
as much as any other. It now lands in **P7**, so P7 is the one wave-2 PR with an EVM-visible change.
Everything else in the wave either defaults to today's value or is reached
only by a caller that does not exist yet on master.

**6. What happens to the two open PRs the re-cut dissolves?** Both are answerable without closing
anything.

[#243](https://github.com/Certora/AutoProver/pull/243) — `composer/cargo/` — becomes **P1** by
*growing* rather than by closing: push `cvlr_reference`, `crates`, `conf`, `env_paths`, `scaffold`,
`preflight` and the `cvlr-preflight` script onto the same branch, retitle, and rewrite the body
around what the command does. `sbf` then moves out to P2, `symbols` to P3b and `depinfo` to P5,
which is most of the point — the eight files were never one reviewable unit, they were one
directory. The review history survives, and the reviewer who said the code needs its context gets
the context in the same thread. The alternative, closing it and opening P1 fresh, costs that thread
and buys nothing.

*What happened instead:* #243 was closed on 2026-09-18 and P1 opened fresh as
[#248](https://github.com/Certora/AutoProver/pull/248), from `eric/cvlr-preflight`.

[#244](https://github.com/Certora/AutoProver/pull/244) — the corpus — **stays as it is, minus
`composer/templates/cvlr_rag_tools.j2`**, which moves to P6 with the prompt that includes it. The
tools and the ingestion are a capability someone can run today; the template is a fragment with no
renderer. Dropping that one file also removes the old plan's only cross-wave ordering constraint.

*What happened instead:* #244 merged on 2026-09-22 with the template in it. That costs nothing
except one file on master that nothing renders until P6.

**7. ~~Does P3 land as one PR or two?~~ Settled: three, P3a1, P3a2 and P3b (2026-10-02, rejoined 2026-10-12).** One capability, +3,967 code and +2,280 tests, or two of
roughly half that at the cost of splitting `tests/test_cvlr_tree.py` and
`tests/test_cvlr_module_redirect.py` along the same line. The split is written into the tables above
as P3a/P3b because it is the better default, but it is the one place in the wave where the partition
is a judgement rather than a consequence of the DAG, and a reviewer who would rather read 6,000
lines of one story than two halves of it should say so before the split work is done.
*What happened:* P3a2 was dropped on 2026-10-14 with the munge records, and P3a1 merged as #260 with
the tree alone. The split of `tests/test_cvlr_tree.py` stands: its harness cases ride P3b1.
*And then:* P3b was split on 2026-10-16, first along the vacuity diagnostic (P3b3), which moves out
by whole files and one tool's entry in `gate_tools`, and then along what a stamp depends on:
submitting a draft (P3b1), and the summaries, edits and settings a verdict also depends on (P3b2).
P3b2 was split again on 2026-10-23, into those inputs (P3b2a) and how a verdict is read (P3b2b).

**8. ~~Does the "no tag registry" drop survive a second corpus?~~ Settled 2026-10-13: yes, and the
branch is reworked to match.** The API-docs work had registered `cvlr_kb` and `cvlr_api_kb` in both
`KNOWLEDGE_BASES` and `rag_env._FACTORIES`, opened both through `build_rag_tools`, and kept
`--rag-corpus`. The case for the drop is in
[Dropped: naming the CVLR corpus by tag](#dropped-naming-the-cvlr-corpus-by-tag): the flag's only
real choice was on or off, and a wheel could not declare two corpora anyway. Now
`cvlr_research.corpus_tools` opens both corpora by connection, no flag replaces
`--rag-corpus`, `cvlr_tape.missing_corpora` reads the same list, `rag_env.py` and its tests are
master's, and `KNOWLEDGE_BASES` holds only `cvlr_api_kb`, for `rag_import`.

---

## Appendix: the paths each PR takes

What to hand `git checkout eric/solana-staging -- …` after branching from `origin/master`. Every file
the branch changes appears below, except those carrying only the dropped build-environment field.
A path under two PRs, and the shared pipeline files marked *(hunks)*, are the overlaps noted in
wave 1 — take the feature's hunks there, not the whole file. Rows for merged PRs are kept as the
record of what went where; nothing is left to check out for those.

Rows marked *(split)* are files whose contents straddle a slice boundary and have to be cut rather
than moved. That is the bill rule 5 runs up, and it is paid almost entirely in tests, because the
code was already cut this way — the exception is `tuning.py`, whose layer families and
`compose_env` the scaffold needs in P1 and whose summary directives and `TuningFiles` the authoring
loop needs in P3b2a. It is a small bill: five files, and in three of them the straddling imports are
already local to the functions that need them.

| PR | Paths |
|----|-------|
| S1 *(merged)* | `composer/layout.py` `composer/spec/gen_types.py` `composer/sandbox/recipes.py` `composer/pipeline/ecosystem.py` `composer/foundry/entry.py` `composer/spec/source/autoprove_common.py` `tests/test_fs_forbidden_read.py` `tests/test_sandbox_config.py` `scripts/docker-compose.sandbox.yml` `composer/pipeline/cli.py` *(hunks)* |
| S3 *(merged)* | `composer/certora_env.py` `composer/prover/{certoraRunWrapper,core,ptypes,results}.py` `analyzer/analysis.py` `composer/tools/{prover,thinking}.py` `composer/authoring/buffer.py` `composer/core/context.py` `composer/cvl/tools.py` `composer/workflow/executor.py` `composer/spec/source/{autoprove_common,harness}.py` `composer/spec/source/munge/compile_check.py` `tests/conftest.py` `tests/test_prover_app.py` `tests/test_prover_options.py` `tests/test_wrapped_prover_runner.py` `tests/test_solana_cex_trace.py` `tests/data/solana_cex/` `tests/test_tree_parsing.py` `tests/test_cex_analysis_failure_isolation.py` `tests/test_autoprove_report.py` *(hunks)* |
| S4 *(closed)* | nothing: the give-up reason goes to P7, `job_input` to P3b3, whose review dropped it, the fetcher to P7 |
| P1 *(merged)* | `composer/cargo/{__init__,features,manifest,metadata,session}.py` `composer/spec/cvlr/{__init__,conf,crates,env_paths,forks,preflight,reference,scaffold,tuning}.py` `composer/spec/cvlr/envs/` `composer/spec/cvlr/harness_files/` `composer/prover/conf.py` `composer/spec/source/{prover,author,artifacts}.py` *(hunks)* `composer/spec/natspec/task_description.py` *(hunks)* `tests/test_cvlr_{env_paths,forks,plumbing,preflight,reference,scaffold}.py` `tests/test_prover_conf.py` `tests/test_rules_striping.py` *(hunks)* `tests/test_stuck_rule_warnings.py` *(hunks)* `tests/data/vault_sbf_symbols.txt` `pyproject.toml` `uv.lock` |
| P1b *(merged, #299 `fa53f242`; adds 1.18, the SBF check, the rustc 1.89 allocator names, split-table manifest edits)* | `composer/spec/cvlr/{reference,scaffold,preflight,crates,env_paths,conf}.py` `composer/spec/cvlr/envs/cvlr_inlining_core.txt` *(hunk: the allocator names)* `composer/cargo/manifest.py` *(hunk: split tables)* `composer/prover/results.py` *(hunk: frame dropping)* `tests/conftest.py` *(hunks: `read_from_commit`, `CVLR_SOLANA_0_5_1_COMMIT`)* `tests/test_solana_cex_trace.py` *(hunk)* `tests/data/{solana_1_18,anchor_1_2_1}_sbf_symbols.txt` *(hunks: SDK 3, platform-tools v1.53, the host toolchain, Prover master, the writable cargo home)* `composer/cargo/{metadata,sbf,sbf_build_script,session}.py` *(hunks)* `composer/sandbox/{config,recipes}.py` *(hunks)* `tests/test_cvlr_{reference,scaffold,preflight,forks,env_paths,plumbing,end_to_end}.py` *(hunks)* `tests/test_sandbox_config.py` *(hunks)* `tests/data/stake_sdk3_sbf_symbols.txt` `tests/data/vault_sbf_symbols.txt` |
| P1 follow-up *(merged, #408)* | `composer/spec/cvlr/preflight.py` *(hunk: `check(manifest_dir=…)`)* `composer/spec/cvlr/crates.py` *(hunk: drop `roots()`)* — plus the regression tests |
| P1c *(merged, #311 `fb080f41`; from #309)* | `composer/spec/cvlr/{reference,scaffold}.py` *(hunks: `HarnessShim` without `author_section`, the program kinds, `heap_opt_out`, `SourceEdit`)* `composer/cargo/manifest.py` *(hunk: `target`, `declares`)* `composer/spec/cvlr/preflight.py` *(hunk)* `composer/spec/cvlr/harness_files/{jiminy,pinocchio_0_8,pinocchio_0_9,pinocchio_0_10,pinocchio_0_11}.template.rs` `tests/test_cvlr_{reference,scaffold}.py` *(hunks)* `tests/conftest.py` *(hunk)* |
| Forks follow-up *(merged, #409; re-applied onto #299's `forks.py`)* | `composer/spec/cvlr/forks.py` `composer/spec/cvlr/scaffold.py` *(hunk)* `tests/test_cvlr_forks.py` *(`31c81906`)* |
| Pin follow-up *(merged, #404; cvlr 0.6.3–0.6.6: #321, #385, #391)* | `composer/spec/cvlr/{reference,scaffold}.py` `composer/cargo/manifest.py` *(hunks: the pins, `ExtendArray`)* `tests/test_cvlr_{reference,scaffold,plumbing}.py` *(hunks)* |
| P1c follow-up *(merged, #407; #390)* | `composer/spec/cvlr/harness_files/*.template.rs` `tests/test_cvlr_harness_templates.py` |
| Anchor-fork follow-up, to master now *(#410, #413, and K13's text from #396)* | `composer/spec/cvlr/{forks,scaffold}.py` `composer/spec/cvlr/envs/cvlr_inlining_anchor.txt` `composer/kb/resources/{cvlr_baseline_facts.md,cvlr_recipes_index.yaml}` `composer/kb/resources/recipes/cvlr-{k6,k13}-*.md` `tests/test_cvlr_{forks,scaffold}.py` *(hunks)* |
| P3b follow-ups *(merged, #415, #416, #417; from #323, #373 at `9aadae78`, #363 and #358's `pre_state`)* | `composer/spec/cvlr/{tuning,author_tools,env_paths,externals,state,verify}.py` *(hunks)* `composer/templates/cvlr/external_functions.j2` *(#373's version)* `tests/test_cvlr_{tuning,env_paths,externals,expected_failures}.py` *(hunks)* |
| P2 *(merged)* | `composer/cargo/sbf.py` `composer/spec/cvlr/prover.py` `tests/test_cvlr_end_to_end.py` `tests/test_cvlr_plumbing.py` *(split: `sbf_argv`, the build script, `write_submission`)* |
| Toolchains *(superseded: landed in P1b)* | `composer/spec/cvlr/conf.py` *(hunks: `PLATFORM_TOOLS_VERSION`, `HOST_RUST_TOOLCHAIN`)* `composer/cargo/{metadata,sbf,sbf_build_script,session}.py` *(hunks: the host toolchain)* `composer/sandbox/{config,recipes}.py` *(hunks: the host toolchain)* `composer/spec/cvlr/preflight.py` *(hunk: the host toolchain)* `tests/data/vault_sbf_symbols.txt` `tests/test_cvlr_env_paths.py` *(hunk: the v1.53 coverage counts, not the directive counts)* `tests/test_cvlr_plumbing.py` `tests/test_cvlr_scaffold.py` `tests/test_sandbox_config.py` *(hunks: the host toolchain)* |
| The Prover-master bundle *(in two parts since Prover 8.22.0: the soundness flags, then #392's recursion with K21 and #400's K20 text; was "sound signed math")* | `composer/spec/cvlr/conf.py` *(hunks: `-solanaTACSoundSignedMath`, `-solanaHavocUnresolvedCalls`, `-solanaHeapSize` / `DEFAULT_HEAP_SIZE`, `InlineRecursion`; not `prover_version`)* `composer/spec/cvlr/{tuning,author_tools,externals,state,verify,vacuity}.py` *(hunks: #382's `#[reads_only]` and havoc group, #392's recursion)* `composer/spec/cvlr/envs/` *(hunks: #382's layers)* `composer/templates/cvlr/external_functions.j2` *(hunks: #382, #392)* `composer/kb/resources/recipes/cvlr-k21-recursion.md` `composer/kb/resources/cvlr_recipes_index.yaml` *(hunk: K21)* `tests/test_cvlr_plumbing.py` *(hunks: `test_the_base_models_top_bit_constants_soundly`, the havoc flag)* `tests/test_cvlr_{tuning,prover_settings,externals,env_paths}.py` *(hunks)* |
| Tuning directives *(held)* | `composer/spec/cvlr/envs/` *(hunks)* `tests/test_cvlr_env_paths.py` *(hunk: the directive counts)* `tests/test_cvlr_dropped_writes.py` `tests/data/dropped_writes_probe.rs` |
| P3a1 *(merged)* | `composer/spec/cvlr/tree.py` `composer/spec/cvlr/preflight.py` *(hunk: `source`)* `composer/layout.py` `composer/pipeline/ecosystem.py` *(hunks: `RUST_BUILD_DIRS`)* `graphcore` `pyproject.toml` *(hunk: the pin)* `tests/test_cvlr_tree.py` *(split: the cases with no harness)* `tests/test_fs_forbidden_read.py` *(hunk)* |
| P3a1 follow-up *(merged, #408)* | `composer/spec/cvlr/tree.py` *(hunks: drop `.cvlr_work`, the `materialize` docstring, the dangling symlink)* `tests/test_cvlr_tree.py` *(hunk: the dangling symlink)* |
| P3a2 *(dropped)* | nothing: `munge.py` and the module-redirect tests are deleted on the branch |
| P3b1 *(merged, #267; `composer/prover/accounting.py` new in review, `UnanalyzedCexHandler` dropped)* | `composer/spec/cvlr/harness.py` *(split: `HarnessModule`, `CvlrArtifactStore` with `declare_modules`, `GeneratedHarness` without its published fields)* `composer/spec/cvlr/manifest.py` *(new work)* `composer/spec/cvlr/verify.py` *(the gate: `BuildPermit`, `HarnessTarget`, `_RunAccounting`, `CargoCheck`, `VerifyRules` without analysis or the notes P3b2 adds)* `composer/spec/cvlr/state.py` *(split: `PROVER_VALIDATION_KEY`, the generation state)* `composer/prover/core.py` *(hunk: `UnanalyzedCexHandler`)* `composer/spec/cvlr/tree.py` *(docstring: no placeholder module)* `composer/spec/util.py` `composer/pipeline/ecosystem.py` `composer/spec/{solana,soroban}/model.py` *(hunks: `slugify_rust_module`)* `pyproject.toml` `uv.lock` *(hunks: `pyelftools`)* `tests/test_cvlr_verify.py` `tests/test_cvlr_manifest.py` `tests/test_slugify_rust_module.py` `tests/test_{solana,soroban}_components.py` *(hunks)* `tests/test_cvlr_tree.py` *(split: the feature-gating case)* `tests/test_cvlr_plumbing.py` *(split: `_RunAccounting`)* |
| P3b2a *(merged, #268; `optimistic_loop` landed as a bool, `OptimisticLoop` rides P6)* | `composer/spec/cvlr/author_tools.py` *(split: `SummarizeForProver`, `AdjustProverConfig`)* `composer/spec/cvlr/tuning.py` *(split: `SummaryDirective`, `TuningFiles`, appended to what P1 landed)* `composer/spec/cvlr/conf.py` *(hunks: `SettingsEdit`, `merge_settings`)* `composer/spec/cvlr/state.py` *(split: summaries, edits, settings, `tuning_history`)* `composer/spec/cvlr/verify.py` *(the staging of summaries and edits, the settings in the submission, the inert-summaries note)* `composer/cargo/symbols.py` `composer/templates/cvlr/inert_summaries.j2` `template_manifest.json` *(hunk: `_InertSummaries`)* `tests/test_cvlr_tuning.py` `tests/test_cvlr_symbols.py` `tests/test_cvlr_prover_settings.py` `tests/test_cvlr_verify.py` *(additions)* `tests/test_cvlr_plumbing.py` *(split: the `optimistic_loop` conf case)* |
| P3b2b *(merged, #280; classification by `assertOrigin`, markings in the verdict stamps, `verify_rules` re-judges the last run)* | `composer/spec/cvlr/author_tools.py` *(split: the markings)* `composer/spec/cvlr/state.py` *(split: `LastVerdicts`, `external_functions`)* `composer/spec/cvlr/externals.py` `composer/spec/cvlr/verify.py` *(the report's notes, `unaccounted`, `accounted_for`, the re-judge; less P3b3's vacuity tool)* `composer/templates/cvlr/{verdicts,external_functions}.j2` `composer/authoring/state.py` *(hunks: `CheckingExtra`, `make_verdict_stamper`, `check_completion`)* `composer/prover/core.py` *(hunks: `ProverReport.alerts`, `ProverReport.incomplete`)* `composer/prover/results.py` *(hunks: `assert_origin`, the alert report)* `composer/prover/cloud.py` *(hunk: `_fetch_alert_report`)* `composer/prover/ptypes.py` *(hunk: `GeneratedKind`, `classify_violation`)* `tests/test_assert_origin.py` `tests/test_cvlr_expected_failures.py` `tests/test_cvlr_externals.py` `tests/test_prover_alert_report.py` `tests/test_solana_cex_trace.py` *(hunk)* `tests/test_cvlr_verify.py` *(additions)* `tests/data/solana_cex/assert_origin/` |
| P3b3 *(merged, #295 `53f233c0`; review dropped the template fragments, `job_input` and the `_record_link` hook, and added `composer/spec/core_analysis.py` and the `cvlr/vacuity_*.j2` templates)* | `composer/spec/cvlr/vacuity.py` `tests/data/cvlr_unsat_core/assertion_in_core.txt` `composer/templates/cvlr_vacuity_{prompt,system_prompt}.j2` `composer/templates/unsat_core_{format,reading_steps}.j2` `composer/templates/sanity_tool_prompt.j2` `composer/spec/cvlr/verify.py` *(the rest: `_DiagnosticAccounting`, `VacuityDeps`, `ExplainVacuity`, the `explain_vacuity` entry in `gate_tools`)* `composer/spec/cvlr/conf.py` *(hunks: `CheckVerdicts`, `CollectUnsatCore`, `RunOverlay.purpose`, the `solana_conf` case)* `composer/spec/cvlr/prover.py` *(hunk: `Submission.purpose`)* `composer/spec/source/report_prover.py` *(hunks: `job_input`, `fetch_unsat_cores`)* `composer/prover/cloud.py` *(hunk: `_results_api` → `results_api`)* `composer/spec/cvlr/verify.py` *(the `_record_link` hook)* `tests/test_cvlr_vacuity.py` |
| Anchor-reach probe *(held; may never land)* | `tests/test_cvlr_anchor_reach.py` `tests/data/anchor_reach_probe.rs` |
| P4 *(folded into P6, #401 closed)* | see P6 |
| C7b *(merged, #312 `e4b6f4eb`; on SQLite since 2026-12-11; review replaced the fixtures with `composer/cargo/rustdoc.py`, added `composer/rag/cvlr_api.py`, dropped the plan document)* | `docs/cvlr-api-docs-plan.md` `composer/scripts/cvlr_api_docs.py` `composer/cargo/doctest.py` `composer/tools/cvlr_api_rag.py` `composer/tools/cvlr_rag.py` *(hunks: the docstrings)* `composer/scripts/init-db.sql` *(hunks: `cvlr_api_rag`)* `composer/rag/db.py` *(hunks: `CVLR_API_DEFAULT_CONNECTION`, the `cvlr_api_kb` entry and its comment — not `cvlr_kb`'s; decision 8)* `scripts/populate_cvlr_rag.sh` `scripts/gen_docs.sh` `.gitignore` `docs/rag-import-format.md` *(hunks, after the fix above)* `tests/test_cvlr_api_docs.py` `tests/data/cvlr_rustdoc/` `tests/test_cvlr_research.py` *(split: the tool cases, through `test_the_surface_heading_is_shared_by_the_producer_and_the_tool`)* `tests/test_cargo_doctest.py` `tests/test_cvlr_recipe_examples.py` `composer/cargo/rustdoc.py` `composer/rag/cvlr_api.py` `composer/rag/corpora/cvlr_api.sqlite` *(staging commits it; #312 does not)* |
| K1 *(**merged** `56c9c4e5`, #298; refreshed 2026-12-11 with K15–K20, `pushed_on` and `AnalysisErrorKind`; K21 and `[6000]` in review)* | `composer/spec/services.py` `composer/workflow/executor.py` *(hunks: `CVL_BUNDLE`)* `composer/ui/tool_display.py` *(hunk: `get_cvlr_recipe`)* `template_manifest.json` *(hunk: `kb_index.j2`)* `composer/kb/kb_context.py` `composer/kb/knowledge_base.py` `composer/kb/resources/cvlr_baseline_facts.md` `composer/templates/kb_index.j2` `composer/templates/cvl_kb_index.j2` *(deleted: `git rm` it; `kb_index.j2` replaces it)* `tests/test_kb_bundle.py` `tests/test_cvlr_bundle.py` *(less the two author-prompt cases; plus K3's test)* `composer/kb/resources/cvlr_recipes_index.yaml` `composer/kb/resources/recipes/cvlr-*.md` *(K1–K20; K21 is in the Prover-master bundle)* `composer/prover/ptypes.py` *(hunk: `AnalysisErrorKind`)* `composer/kb/knowledge_base.py` *(hunks)* — and, if #298 is still open once the typed failures are on master, the recipe push: `composer/spec/cvlr/verify.py` `composer/templates/cvlr/verdicts.j2` `tests/test_cvlr_findings.py` *(hunks)* |
| P5 *(merged, #402 `2f6933d8`; the path-aware edit id is #403)* | `composer/spec/cvlr/editor.py` `composer/cargo/depinfo.py` `composer/templates/cvlr_munge_editor_system.j2` `composer/templates/cvlr_munge_review_system.j2` `composer/spec/source/munge/{edit_tools,munge_agent,vfs_diff}.py` `composer/spec/source/munge/edit_store.py` *(with `AppliedEdit`, moved there by the lift)* `composer/spec/cvl_generation.py` *(hunk: onto the lifted core)* `composer/spec/context.py` *(hunks: `CvlrGeneration`, `CvlrJudge`; `editor.py` is their first importer)* `composer/spec/source/{author,live_explorer}.py` *(hunks: onto the lifted core)* `tests/test_cvlr_editor.py` `tests/test_cvlr_gate_batching.py` `composer/spec/cvlr/verify.py` *(hunk: `batched_with_a_change` and `VERIFY_TOOL`, #325/#336)* `tests/test_edit_tree_batching.py` *(#354)* |
| P6 *(merged, #420 `5dfab9a8`)* | `composer/spec/cvlr/{anchor_surface,example,rust_source}.py` `composer/templates/cvlr/anchor_handler_shape.j2` `tests/test_cvlr_anchor_surface.py` `tests/test_cvlr_worked_example.py` *(was P4)* `composer/spec/cvlr/author.py` `composer/spec/cvlr/verify.py` *(hunks: `AuthorModel`, `CexAnalysis`, `_CaptureCallbacks`, `VerifyDeps.analysis`)* `tests/test_cvlr_plumbing.py` *(split: the capture and bound-model cases)* `composer/spec/cvlr/conf.py` *(hunk: `OptimisticLoop`, the stored reason, in place of #268's bool)* `composer/spec/cvlr/state.py` *(the remainder: the publish gate — `PropertyRuleMapping`, `RuleSubject`, `validate_property_rules`, `validate_rule_subjects`, `check_cvlr_completion`, `HarnessAssumptions`, `harness_assumptions`, `CVLR_JUDGE_KEY`, `FEEDBACK`, `CvlrGenerationInput`)* `composer/spec/cvlr/harness.py` *(hunk: `GeneratedHarness`'s published fields: `skipped`, `final_link`, `output_link`)* `tests/test_cvlr_tree.py` *(hunk: the `output_link` case)* `composer/spec/cvlr/verify.py` *(hunk: `_nothing_to_submit`, the all-skipped stamp)* `tests/test_cvlr_verify.py` *(hunk: the publish-gate fields in `_state`)* `composer/spec/cvlr_research.py` `composer/templates/cvlr_{feedback_prompt,property_generation_prompt,property_generation_system_prompt,property_judge_system_prompt,research,research_system_prompt}.j2` `composer/templates/cvlr_rag_tools.j2` *(new work: delete)* `composer/ui/tool_display.py` *(hunks: `cvlr_research` and the `cvlr_api_*` / manual entries)* `composer/spec/source/source_env.py` `template_manifest.json` `tests/test_cvlr_judge_input.py` `tests/test_cvlr_knowledge.py` *(less K3's case, which K1 moved)* `tests/test_cvlr_bundle.py` *(hunk: the two author-prompt cases)* `tests/test_cvlr_research.py` *(split: the corpora, researcher and prompt cases)* `tests/test_cvlr_rag.py` *(new work: drop the template case)* `tests/data/cvlr_judge/` `tests/test_cvlr_author_cache_ttl.py` `tests/test_cvlr_loop_bound.py` `tests/data/loop_bound_probe.rs` `composer/spec/guidance.py` *(hunk: `CvlrInvariantGuidance`)* `composer/templates/cvlr_invariant_guidance.j2` `composer/templates/cvlr_reaching_{jiminy,pinocchio,pinocchio_info,pinocchio_view}_handler.j2` `tests/test_cvlr_focus.py` *(the author cases)* `tests/test_cvlr_build_permit.py` `tests/test_cvlr_verify_report.py` *(less any case that passes on master alone)* `composer/spec/cvlr/state.py` *(hunks: `unestablished`, `RuleSubject.family`, the family check)* `composer/spec/cvlr/{author,harness}.py` *(hunks: the resume notice, #329)* |
| P7 | `composer/spec/cvlr/guidance.py` `composer/templates/cvlr/backend_guidance.j2` `composer/spec/source/report/{schema,collect,build}.py` *(hunks: `Abandoned`, `reason`, 3.2)* `composer/pipeline/core.py` *(hunks: `_abandonment`)* `tests/test_autoprove_report.py` *(hunks: the give-up cases)* `composer/spec/cvlr/pipeline.py` `composer/spec/cvlr/entry.py` *(the whole file, now including the parser P1 did not take)* `composer/spec/cvlr/harness.py` *(hunk: `CvlrArtifactStore._job_info_payload`)* the `cvlr-preflight` console script *(new work, still to write)* `composer/spec/cvlr/reference.py` *(hunks: `ProgramModel`, `withholding`)* `tests/test_cvlr_reference.py` *(hunks)* `composer/spec/source/report_prover.py` *(hunk: `make_run_link_fetcher`)* `composer/cli/console_solana.py` `composer/cli/tui_solana.py` `composer/spec/context.py` *(the remainder)* `composer/spec/services.py` `composer/ui/tool_display.py` *(the remainder)* `tests/test_cvlr_entry.py` `tests/test_cvlr_findings.py` `tests/test_cvlr_author.py` `tests/test_cvlr_judge_round_cost.py` `tests/test_cvlr_plumbing.py` *(the remainder)* `tests/test_autoprove_integration.py` `.github/workflows/integration-tests.yml` `composer/spec/cvlr/deliverable.py` `tests/test_cvlr_deliverable.py` `composer/cargo/manifest.py` *(hunk: `bd62e232`)* `tests/test_cvlr_focus.py` *(the entry and pipeline cases)* `composer/spec/{prioritize,types}.py` `composer/templates/property_prioritization_{prompt,system}.j2` `tests/test_prioritized_scope.py` *(hunks: `run_scoped`)* `composer/spec/hoist.py` `tests/test_structured_output.py` *(hunk: `HoistPlan`)* `composer/templates/property_hoisting_{prompt,system}.j2` `tests/test_hoist.py` `composer/pipeline/{core,keys,ecosystem}.py` *(hunks: the hoist, the formalizer hooks)* `composer/foundry/pipeline.py` `composer/rustapp/adapter.py` `composer/spec/source/pipeline.py` `composer/spec/{solana,soroban}/null_backend.py` *(hunks: `shared_unit`)* `composer/spec/solana/model.py` `composer/templates/solana/{analysis_prompt,component_context,property_prompt}.j2` `tests/test_solana_components.py` `composer/spec/source/report/{schema,build,render}.py` `composer/templates/autoprove_report.html.j2` *(hunks: hoisted claims, the deliverable)* `tests/test_pipeline_{staged_formalizer,overlap}.py` `tests/test_context_cache.py` `composer/cli/ap_trail.py` *(hunk)* `composer/cli/diagnostics/ap_trail_recover.py` `tests/test_ap_trail_recover.py` `README.md` `README-solana.md` `ARCHITECTURE.md` `budget_integration.md` `composer/pipeline/PLUGIN.md` `composer/spec/source/report/coverage.py` `composer/spec/source/report/grouping.py` *(hunks: #329, #362, #380)* `composer/{foundry/author,rustapp/result,spec/cvl_generation}.py` *(hunks: `unestablished_parts`)* `tests/test_cvlr_report_subjects.py` `tests/test_cvlr_property_generation.py` `composer/spec/solana/narrowing.py` `tests/test_solana_narrowing_casts.py` `tests/test_null_solana_backend.py` *(hunk)* `tests/test_cvlr_source_edits.py` *(from P5)* |
| P10 *(the skill's commands)* | `composer/cli/certora_cvlr.py` `composer/spec/cvlr/{skill,skill_interface}.py` `composer/templates/cvlr/skill_reference.j2` `tests/test_cvlr_skill.py` `pyproject.toml` *(hunk: the `certora-cvlr` script)* `composer/prover/core.py` *(hunk: the poll `wait` uses)* `composer/spec/cvlr/{harness,preflight,prover,tuning,verify}.py` `composer/kb/kb_context.py` *(hunks: what the skill reads)* `tests/test_cvlr_prove_options.py` *(#355; #392's recursion options after the bundle)* |
| P8 | `tests/test_cvlr_gate.py` `test_scenarios/solana_vault_idl/` |
| P9 | `composer/testing/` `scripts/record_cvlr_tape.sh` `tests/test_cvlr_tape.py` `tests/test_tape_setup.py` `composer/io/context.py` *(hunks: sub-agent lanes)* `tests/test_tape_subagent_lanes.py` `.claude/skills/generate-tape/SKILL.md` |
| R3 | `scripts/Dockerfile` `scripts/Dockerfile.solana` `scripts/docker-compose.yml` `scripts/docker-compose.common.yml` `scripts/docker-compose.solana.yml` `scripts/autoprove-entrypoint.sh` `tests/test_cvlr_image.py` `composer/scripts/solana_toolchain.py` `scripts/verify-solana-image.sh` |
| Miscellaneous, to master | `composer/prover/results.py` *(hunks: `flatten_tree_view`, the alert errors)* `tests/test_tree_view_static_verdict.py` `composer/prover/{cloud,core}.py` *(hunks: the results fetch, the job failure's link and alerts)* `tests/test_cloud_fetch_retry.py` `tests/test_cloud_results_fetch.py` `tests/test_alert_errors.py` `composer/templates/cex_instructions.j2` `composer/pipeline/cli.py` *(hunks)* `composer/spec/source/prover.py` *(docstring)* `composer/authoring/judge.py` `composer/spec/cvl_research.py` `composer/rag/wipe.py` `composer/scripts/{ragbuild,rag_import}.py` *(hunks)* `scripts/wipe_rag.py` `tests/test_rag_wipe.py` `scripts/autoprove-entrypoint.sh` *(hunk: `setup-db`)* `composer/pipeline/ptypes.py` `composer/cli/{console_autoprove,console_foundry}.py` `composer/scripts/budget_math.py` `tests/test_pipeline_result.py` `composer/spec/source/report/{build,findings,grouping,render,schema}.py` `composer/templates/autoprove_report.html.j2` `tests/test_autoprove_report.py` *(hunks: U8, U21, the finding drafts)* `composer/prover/{cloud,core,ptypes,results,analysis}.py` *(hunks: U32, U44, the typed failures and the code read, the sibling calls)* `composer/spec/source/{author,prover}.py` `composer/tools/prover.py` `composer/templates/{rule_feedback,flat_rule_feedback}.j2` *(hunks)* `tests/test_{rule_statistics,prover_message,cex_analysis_sibling_calls}.py` `tests/data/prover_statistics/` `tests/test_{cloud_results_fetch,alert_errors,cex_analysis_failure_isolation}.py` *(hunks)* `composer/authoring/{state,tools}.py` `composer/spec/source/{autoprove_common,pipeline}.py` `composer/pipeline/run_mode.py` *(hunks: U42, the shared focus exits)* `tests/test_{focus_exits,rustapp_gate}.py` *(hunks)* `composer/spec/prioritize.py` `composer/templates/property_prioritization_system.j2` `tests/test_prioritize.py` *(hunks: `13623ecc`)* `tests/test_cloud_poll_retry.py` *(#325)* `composer/prover/cloud.py` *(hunks: #325's poll retry, #374's data API host)* `composer/pipeline/ptypes.py` `composer/cli/console_{autoprove,foundry}.py` *(hunks: #368, #389)* `composer/spec/source/report_prover.py` `composer/spec/source/report/{collect,grouping,render,schema}.py` *(hunks: #383's rule kind)* `composer/verification_results/model.py` *(hunk: `trust_class`)* `composer/scripts/score_recall.py` `tests/test_score_recall.py` `composer/pipeline/property_set.py` *(hunk: `component_entry_points`)* |
| Run failure, to master *(merged as #305)* | `composer/pipeline/{run_failure,refusal}.py` `composer/{foundry,spec}/artifacts.py` `composer/foundry/entry.py` `composer/rustapp/adapter.py` `composer/spec/gen_types.py` `composer/spec/source/autoprove_common.py` `composer/spec/source/report/{render,schema}.py` `composer/templates/autoprove_report.html.j2` *(hunks)* `tests/test_run_failure.py` |
| graphcore re-pin *(superseded by master's #386, graphcore#44 `017a1b5`; staging took it in `db9e9c43`)* | nothing; close or rebase graphcore#42 |
| Property-set follow-up, which now rides P7e (#428) | `composer/pipeline/property_set.py` *(hunks: `target_commit`, `check_target`, `git_head`; the `RecordedProperty` narrowing rides P7)* `composer/pipeline/core.py` *(hunks: the commit recorded and checked)* `tests/test_pipeline_property_set.py` *(hunks)* |
| Recorded Solana property sets, with P8 | `tests/data/property_sets/` `tests/test_solana_property_sets.py` |
| D | `docs/` *(less the sections that ride their slice, and less `rag-import-format.md`, which goes with C7b)* |

---

## Appendix: the old partition, and where it went

The first draft's names appear in commit messages, in two open PR bodies and in
[cvlr-todo.md](./cvlr-todo.md). This is the map.

| Old | Where it went | Why |
|-----|---------------|-----|
| **S6** | K1 | A one-instance refactor; merges with the instance that justifies it. |
| **R1** | P1 *(metadata, session)*, P2 *(sbf)*, P3b2a *(symbols)*, P5 *(depinfo)* | One directory, four unrelated consumers. The PR the feedback was about. |
| **C1a** | P1 | The conf vocabulary lands with the preflight that writes it. |
| **C1c** | P1 | Scaffold and preflight were already one thing; C1a was their only missing input. |
| **C3a** | nothing: the munge vocabulary was deleted (2026-10-14); its fork half, now `forks.py`, went to P1 | The dependency-fork half landed with the `scaffold` that calls it. The vocabulary was planned for P3a1 and P3a2, beside the `tree` that applied it, until text edits replaced it. |
| **C2** | P3a1 *(tree, the graphcore pin)*; its crate mount, `crate_mount` and `source_tools`, is deleted (`5b2afeff`) | The working copy and the agents' view of the crates are two subjects, not one. The second is now the research sub-agent in P6. |
| **C5a** | P2 *(prover)*, P3b2a *(tuning, less the layer families, which go to P1)*, P6 *(anchor_surface, via the folded P4)* | Three modules with three different first callers. |
| **C4a1** | P2 *(rules)*, P3b1 *(state, harness)*, P6 *(the publish gate)* | `rules` belongs with submission; `state` and `harness` belong with the `verify` that reads them, and the publish gate with the author that runs it. |
| **C5b** | P3b1, P3b2, P3b3 *(`explain_vacuity`)* | `verify` lands with its three inputs and with the `symbols` it exists to match against. |
| **C4b** | P6 *(via the folded P4)* | The worked example lands with the surface analysis it renders, and with the author that shows it. |
| **C3b** | P5 | Unchanged in content; gains `depinfo`, its only caller. |
| **C4a2** | P6 | Gains the research sub-agent its prompts name, which replaced the crate mount. |
| **C6** | P7 | Unchanged in content, less the argument parser, which goes to P1 with `preflight`. |
| **C7a** | P6 *(the template)*, otherwise unchanged as [#244](https://github.com/Certora/AutoProver/pull/244) | The tools are usable today; only the fragment lacked a renderer. |
| **C7b** | C7b, moved to wave 2 ahead of P6 | Now the rustdoc producer, the `cvlr_api_kb` corpus and its tools. The discovery seam it was going to land is deleted. |
| **C7c** | dropped | `cvlr_kb` is now the manual alone; see *Dropped: the practice manifest*. |
| **C8a**, **C8b** | P8, P9 | Renamed only. |
| **R3** | unchanged | Still after the CLI exists. |
| **K2** | K1 | The bundle loads the recipe index, so the index and its two bodies cannot land after it. |
| **D** | distributed, then D | A document describing code is the clearest case rule 5 has. |
