# CVLR API documentation — two corpora and a research agent

How the CVLR backend's agents learn what CVLR provides. Three pieces:

* **`cvlr_api_kb`** — a corpus generated mechanically from the CVLR crates' **API documentation**
  (rustdoc), at the releases this build pins for each platform generation, with its examples
  compiled.
* **`cvlr_kb`** — the Solana Prover manual, and nothing else. Prose, hand-written, allowed to lag.
* **`cvlr_research`** — a research sub-agent that answers CVLR questions out of both, in the shape
  `cvl_research.py` has for CVL. The author and the judge call it; they hold no search tools.

**The two corpora are the point, not an implementation detail.** A retrieval hit carries no
provenance, so a stale manual paragraph and a generated signature would arrive indistinguishable
from one corpus. Kept apart, which tool answered says how far to trust the answer, and the
researcher is told that the generated one wins.

This replaced a read-only mount of the CVLR crates' source (`cvlr-backend-plan.md` §5.5), removed in
`5b2afeff` after a corpus-only run showed the corpora could carry the author (§8). Practice
knowledge — how to write a good rule — is a different channel again, the hand-written knowledge
bundle ([cvlr-knowledge-plan.md](./cvlr-knowledge-plan.md)).

---

## 1. What the source mount gave, and what replaces each part

| The mount gave | Now |
|---|---|
| **Negative evidence** — a grep can say a name does not appear | A vector search always returns its nearest rows, so "nothing relevant" is not evidence. Each crate has a synthetic *complete public surface* section (§4.4), read through `cvlr_api_surface` as a closed list, and the researcher may not infer absence any other way (§5.2) |
| **Authority** — source outranks recalled advice | The API corpus outranks the manual (§4.1). rustdoc is the code's account of itself, one step from the code, and a doc comment can be wrong where a signature cannot; the compile gate (§4.7) and the pin (§2) close most of that distance |
| **Tolerance for any CVLR line** — the mount showed whatever the build resolved | Nothing: one CVLR line per platform generation, and other lines are refused (§2) |
| **Macro contracts** — recovered by reading expansions | Doc comments. The published crates have almost none; the unreleased upstream documentation has all of them (§4.2). Until it is released, a corpus built from crates.io lacks them |
| A local grep, at no model cost | A sub-agent call. Measured at about 10% of a run (§8) |

The code explorer never had the mount, and has nothing from this either. If it needs CVLR knowledge,
giving it `cvlr_research` is the direction, not a second mount.

---

## 2. One CVLR line per platform generation

**The run pins the reference set for the project's platform generation, and a project that pins a
different CVLR is refused at preflight.** That is the CVL arrangement: the Prover ships one CVL, and
the language version is not a thing a project chooses. For CVLR it is a policy rather than a
physical constraint, but the contract is the same. The reference set is
[`composer/spec/cvlr/reference.py`](../composer/spec/cvlr/reference.py). Solana has three
generations, because a chain crate is bound to one SDK line and each line has its own
`AccountInfo`:

| Generation | Core | `cvlr-solana`, `cvlr-solana-stake`, `cvlr-spl-token` |
|---|---|---|
| `solana-program` 1.18 (`SOLANA_V1_18`) | `cvlr` 0.6.6 | `cvlr-solana` 0.4.7 only |
| `solana-program` 2.x (`SOLANA_V2`) | `cvlr` 0.6.6 | 0.5.2 |
| `solana-*` 3.x (`SOLANA_V3`) | `cvlr` 0.6.6 | 0.6.1 |

Soroban has one per `soroban-sdk` generation, each pinning `cvlr-soroban` and
`cvlr-soroban-derive` from a commit of the `cvlr-soroban` repository, since none of them is
published: `SOROBAN_V30` 0.5.0 from `main`, `SOROBAN_V25` and `SOROBAN_V22` 0.4.0 from that
generation's branch. The scaffold reads which generation
the project is on and pins that set. What the run compiles is guaranteed equal to it, because
anything else was refused. The corpus documents exactly that set, so there is no version divergence
to caveat. Landed in [#248](https://github.com/Certora/AutoProver/pull/248).

Every release is on crates.io. A release that is not yet published can be read from its release
commit through a `[patch.crates-io]` entry the scaffold writes, so the project still declares the
crates.io version.

The refusal widens one that already existed — `scaffold` refusing a CVLR pin that does not match the
project's platform generation — to any pin that is not ours, in the same place and before any LLM
spend. It rests on splitting the old `VersionGap` into two types, because only one of them is a
refusal:

```python
type Divergence = Mismatched | Absent

@dataclass(frozen=True)
class Mismatched:   # refuse: the project builds a CVLR release this build does not support
    crate: str; reference: str; resolved: str

@dataclass(frozen=True)
class Absent:       # fine: the project does not depend on it at all
    crate: str; reference: str
```

There is no escape hatch. A flag that lets a project drift would silently degrade every answer the
researcher gives, and there is no such flag for CVL either. Two consequences are open:

* **A bump means a corpus rebuild**, and the two must land together or every answer is about the
  wrong release. In the image they do, since the manifest is generated from the same checkout
  (§6); a host database has to be repopulated. `reference.py`'s docstring says so.
* **The scaffold could offer to bump an off-reference project** instead of refusing it. That edits
  the client's dependency graph, so it is a decision rather than a task (U29).

### 2.3 `--withhold-crate` does not reach the researcher

A run can withhold a crate that models a named on-chain program (`cvlr-solana-stake`) when the
target *is* that program, so its model would be an answer key (`docs/stake-benchmark.md`). Only a
`ProgramModel` can be withheld, so the setting is a statement about the target rather than about
what CVLR the run may know. The researcher needs no filter for it, for three reasons in ascending
weight:

1. **The withheld crate is not in the graph.** The scaffold never pins it, so an answer naming it
   costs one failed `cargo_check`, not a wrong verdict.
2. **The corpus does not hold what withholding protects.** The leak would be the crate's *body*; the
   corpus holds the signatures and doc comments of a crate published on crates.io.
3. **A per-run filter would cost the cache.** The researcher's answers are cached across runs under
   one namespace per set of pins (§5.1), which is only sound because nothing else about a run
   reaches it.

---

## 3. Shape

```
  producers                               corpora
  scripts/gen_docs.sh
    └► solana.html ──► ragbuild ────────► cvlr_kb       (schema cvlr_rag)
  composer/scripts/cvlr_api_docs.py
    └► *.rag.json  ──► rag_import ──────► cvlr_api_kb   (schema cvlr_api_rag)

  search tools
  composer/tools/cvlr_rag.py      ◄────── cvlr_kb
    cvlr_manual_search / cvlr_keyword_search / cvlr_get_section
  composer/tools/cvlr_api_rag.py  ◄────── cvlr_api_kb
    cvlr_api_search / cvlr_api_lookup / cvlr_api_surface
        │
  composer/spec/cvlr_research.py — binds both, applies the ordering
    cvlr_research(question)
        │
    ┌───┴───┐
  author  judge
```

`scripts/populate_cvlr_rag.sh` builds and ingests both on a host. The Solana container generates the
API manifest when the image is built and ingests both at `setup-db`.

---

## 4. The two corpora

### 4.1 Why two, and not one corpus with a `"CVLR API"` header root

1. **Regeneration lifecycle.** Ingest is a plain insert under a uniqueness constraint, so the
   operational model is drop-and-rebuild (`rag_import --replace` empties the corpus first). The API corpus is rebuilt on a CVLR bump and the manual on
   a documentation revision. Merged, either rebuild drags the other along.
2. **Retrieval interference.** rustdoc rows are short and dense; manual rows are long prose. In one
   vector index a prose query surfaces paragraphs that *discuss* `nondet` above the `nondet()`
   signature. Two indexes let the researcher ask each one deliberately.
3. **A retrieval hit carries no provenance.** This is the deciding one. Search returns headers,
   content and a score, and nothing says how much to trust a row. Under a header-root convention the
   only difference between a generated signature and a stale paragraph is a string the model has to
   notice. **The tool's own name is the affordance**: an answer from `cvlr_api_lookup` is
   authoritative because of which tool returned it.

Each corpus has its own role and schema in `init-db.sql` and its own connection constant in
`composer/rag/db.py`. `cvlr_api_kb` also has a `KNOWLEDGE_BASES` entry, which is how `rag_import`
resolves the tag its manifest carries.

### 4.2 The producer

[`composer/scripts/cvlr_api_docs.py`](../composer/scripts/cvlr_api_docs.py). For each platform
generation of every chain (`--chain` narrows it to one chain; the default is all of them, because
the corpus is one table serving every chain, and a build of one chain alone replaces the other's
crates with nothing) it builds a probe crate depending on that generation's whole pinned
family (`ChainReference.cargo_dependencies()`) and runs `cargo +<nightly> rustdoc --output-format
json` over it, offline. One probe per generation, because their chain crates are bound to different
platform crates; a crate the generations share, the core, is documented once, across chains too. A
release read from a commit is filed under its version *and* commit (`0.4.0+e69d7ac8cb67`,
`CrateRelease.documented_version`), because two commits can carry one version: the Soroban lines
22 and 25 each pin `cvlr-soroban` 0.4.0 from their own branch, with different surfaces, and the run's pin
names the same label, so each line is shown its own. The compiler emits the item list,
the signatures, the doc comments and the re-export targets, so the producer is cargo plus a JSON
walk: no model, no API key, and testable by the ordinary suite over trimmed real rustdoc output
(`tests/test_cvlr_api_docs.py`, `tests/data/cvlr_rustdoc/`). It replaced a producer in the private
`certora-cvlr-kb` repository that inferred the surface with a regex scanner and a model.

What it emits is a **contract**: signature, defining crate, feature gate, deprecation, the facade
paths an item is reachable by, and its documentation. Not its implementation. A `macro` item carries
its matchers with the body elided, which is the call signature and nothing more; an expansion would
invite a dependency on binding names nobody promised. The walk has to get three things right:

* **Methods are not path-addressable.** `NativeIntU64::u64_max` lives inside an `impl`, not in
  rustdoc's `paths`, and was the single most-searched name in the recorded run. Inherent impls are
  walked.
* **The facade re-exports almost everything, through private modules and globs.** rustdoc gives the
  *defining* path, and CVLR's house style is a private `mod` plus a public re-export, so an entry
  must name the path a scaffolded project can actually write. Getting the glob cases wrong once made
  a third of the corpus unreachable (§8).
* **Trait-impl methods are mechanical.** Twenty `Add`/`Sub`/`Mul` impls would bury the questions
  people ask. Their methods are not emitted; the type's entry names the traits it implements.

**rustdoc JSON is nightly-only and explicitly unstable.** The parser accepts one `format_version`
(`FORMAT_VERSION`, 60) and fails loudly on any other, so a format change is a broken rebuild rather
than a thin corpus. `PINNED_NIGHTLY` (`nightly-2026-07-06`) is the dated nightly that emits it, and
the images generate the manifest with it; moving one means moving the other.

**`--crate-source PATH`** documents a local CVLR checkout instead of the published crates: each CVLR
package the checkout defines replaces the release through `[patch.crates-io]`, so the pin still
decides which crates the corpus holds and the checkout decides what is in them. A checkout of one
`cvlr-solana` release line is patched into only the generation that pins that line. The rows are
byte-identical to what the same crates emit once released; where the build came from is recorded
only in the manifest's `source` line and the log, which no agent reads. That is how documentation is
tried before it is published.

**Every exported item is documented, read from the releases that document it.** The releases
published before October 2026 document 66 of 284 items; `cvlr-asserts`, for one, had 31 items and
no prose. Both repositories have since documented every item and check for it in CI. The core's
documented release, `cvlr` 0.6.2, is published, and so is `cvlr-solana` 0.5.1; 0.6.0 is read from
its release commit until it is. Built from those pins, the corpus has 0 of 354 items without prose
(2026-10-27). The producer's `--undocumented` report is how that is rechecked after a bump. At
`cvlr` 0.6.3, with `cvlr-fixed`'s `narrow` module documented, it is 0 of 442 (2026-11-18); at
0.6.4, with the `exact` module too, 0 of 495 (2026-11-25); at 0.6.5, with `cvlr-mathint`'s
`native_math` module, 0 of 553 (2026-12-11). At 0.6.6 the walk also gives every public module an entry,
crate roots included: 65 entries, 0 of 618 (2026-12-15). Module docs are where `narrow`, `exact` and
`native_math` state their Prover hazards and required settings, and the item docs point there. An
undocumented module is reported like any undocumented item. A crate root is reachable through the
facade module that holds nothing but a glob of it (`cvlr::mathint` for `cvlr_mathint`), recorded as
an alias; a module that globs another and declares more of its own (`cvlr_spl_token` over
`cvlr_solana::token`) is not an alias of it. `cvlr_api_lookup` returns the entry named exactly
first, since keyword ranking puts a long module entry behind the short entries of its own items.

### 4.3 Header paths

```
["CVLR API", "cvlr-asserts", "0.6.1", "cvlr_assert!"]
["CVLR API", "cvlr-solana", "0.5.0", "cvlr_deserialize_nondet_accounts"]
["CVLR API", "cvlr-asserts", "0.6.1", "Complete public surface"]
```

Level 2 is the *defining* crate, not the facade. The release at level 3 is what keeps the
generations apart: the corpus holds `cvlr-solana` 0.5.1 and 0.6.0 side by side, and the tools show a
run only the rows at the releases it pins (`ApiCorpus.admits`). A release read from a commit is
labelled with its version and commit (`0.4.0+e69d7ac8cb67`), and such a label admits only itself.
The table holds every chain's crates, and a run pins only its own, so a crate some generation pins
that the run does not — the other chain's, or `cvlr-spl-token` to a `solana-program` 1.18 run — is
refused outright (`ApiCorpus.excluded`, from `cvlr_research.excluded_crates`). A crate no generation
pins, such as one of the core's sub-crates, is shown at whatever version the corpus holds. The level
also makes a stale corpus visible in every answer. A leaf is qualified by its kind, and by its defining path, only where the
bare name is not unique: a crate exporting a macro and the function it expands into is ordinary
CVLR, and two identical leaves would violate the importer's uniqueness constraint.

### 4.4 What each item contributes, and the one synthetic section

Per item, both products ([rag-import-format.md](./rag-import-format.md) §2): a `manual_sections`
entry — signature, documentation and examples — which is what an exact lookup returns, and
`embedded_groups` for the prose, which is what a natural-language question lands on. The second is
thin wherever an item is undocumented, and conceptual questions lean on the manual until upstream
documentation lands.

**One synthetic section per crate lists its complete public surface**, marked `atomic` so chunking
never splits it. It is the only row that supports a closed-world read: the researcher fetches it
and can say "this crate exports 41 items and `nondet_option` is not among them" rather than "I found
nothing".

### 4.5 Tools — `composer/tools/cvlr_api_rag.py`

| tool | for |
|---|---|
| `cvlr_api_search(query)` | "what helper does X?" — natural language over the item documentation |
| `cvlr_api_lookup(name)` | "what is the exact signature of X, and how do I import it?" — keyword search and fetch in one call, because the author usually has an identifier |
| `cvlr_api_surface(crate)` | "does X exist?" — the closed-world read of §4.4 |

Every docstring says that this corpus is generated from the CVLR crates and is authoritative, and
that where it disagrees with the manual or with recall, it is right. The tools are built per run,
from the run's pins, so filtering out the other generation's rows happens below the agent.

### 4.6 `cvlr_kb` is the manual

`cvlr_kb` is the Solana Prover manual, built by `gen_docs.sh` and ingested by
`ragbuild --corpus cvlr`, and nothing else (`26f7b9c9`). It once also held a generated crate
reference, which `cvlr_api_kb` replaces, and project-derived practice entries, which became the
hand-written bundle. A check of the live database before the re-scope found it already held only the
manual. Its tool docstrings say what it is for — methodology, idiom, pitfalls — and send the
question of what exists to `cvlr_api_lookup`.

### 4.7 The compile gate

An author copies the examples it is shown, so every code block the corpus presents as compiled has
compiled. `gate_examples` classifies each block the way rustdoc parses its fence
([`composer/cargo/doctest.py`](../composer/cargo/doctest.py)) and type-checks every block rustdoc
would build — `cargo check`, host target, offline, one module per block in one invocation —
against the whole pinned family, as a doctest would see it. What the corpus then shows:

* **Compiled and passed** — under a label saying it was compiled against the pinned crates.
* **Failed** — removed, with a line saying so, and listed in the log and in the `--undocumented`
  report. Upstream examples may rely on doctest context the gate does not reproduce, so a failure
  drops the block rather than the build; the build fails only when the check itself cannot run.
* **Not built by rustdoc** (`ignore`, `text`, `compile_fail`) — kept, under a label saying it was not
  compiled and should be read as a sketch.

Each generation's examples are checked in its own probe. A shared crate's example is kept only if
it compiled in every generation that checked it. In the image's manifest (2026-10-20), 19 example
blocks are shown as compiled, 67 as not compiled, and none were dropped; a chain crate's examples
count once per generation. A doctest sees
every family crate as a direct dependency, so an example may import `cvlr_macros::…` where a
scaffolded project must write `cvlr::…`; the researcher's prompt tells it to give the entry's facade
path instead.

The recipes' code blocks go through the same machinery (`tests/test_cvlr_recipe_examples.py`), and a
recipe fence must be either compilable or explicitly `ignore`. All three current recipes are
fragments of a rule that need the program around them, so all are marked `ignore` and the gate
compiles nothing there yet.

Completeness is not a separate gate. With rustdoc there is one extraction, so the thing to assert is
that each surface section lists exactly the items the walk emitted.

---

## 5. The research agent

### 5.1 `composer/spec/cvlr_research.py`

Deliberately close to `composer/spec/cvl_research.py`: the same graph shape, the rough-draft
validator (a draft before delivering keeps the answer grounded), `run_to_completion` on a unique
thread. It gets the CVLR facts bundle (`with_cvlr_facts`) — the facts without the recipe index, since
it cannot retrieve a recipe. What differs:

* **It is indexed from the start.** Its answers are cached across runs under
  `("cvlr_research", "cached", <digest of the pins>)` (`research_cache_ns`). The author asks the
  same API questions across units, rounds and the judge, and the pin is what makes an answer a fact
  about a release rather than about a run. The pins are in the key because an answer about one
  generation is not a fact about the other; an unpublished release's commit is part of its pin.
* **It holds both corpora's tools and nothing else** — no filesystem, no project source. It answers
  about CVLR, not about the program, and holding both is what lets one agent apply the ordering.
* **It takes nothing run-specific** beyond the question (§2.3).

### 5.2 `composer/templates/cvlr_research_system_prompt.j2`

Modelled on the CVL research prompt, with four CVLR-specific rules:

1. **The ordering.** `cvlr_api_*` is generated from the pinned crates with its examples compiled;
   `cvlr_*` is the manual, useful for *how* and *why* and allowed to be out of date about *what
   exists*. When they disagree, the API corpus is right — and the answer says so rather than
   reconciling them silently, because a contradiction is a defect report for the manual.
2. **Existence is settled in one place.** A name not retrieved is a name not had. "Does X exist" is
   answered from `cvlr_api_surface`, read as closed — never from an empty search, never from the
   manual's silence.
3. **Scope.** The tools show the run's pinned releases and nothing else. There is no version
   caveat to give and no per-run exclusion to honour.
4. **Answer in the shape the caller needs**: the signature, and the import path that compiles in a
   scaffolded project.

### 5.3 The tool contract

`cvlr_research(question)`. The not-found contract is in the tool's own description as well as the
sub-agent's prompt, so the caller knows that "I could not establish that" is an answer and not a
failure to retry around. Its display entry is `CommonTools.cvlr_research` in
`composer/ui/tool_display.py`.

---

## 6. Where it runs

`scripts/populate_cvlr_rag.sh` on a host: it builds the API manifest (`--crate-source` to document a
checkout), ingests it, and ingests the manual if `gen_docs.sh` has built it. In the container,
`scripts/Dockerfile.solana` generates the manifest at image build time, where it has a toolchain and
the network: `python -m composer.scripts.solana_toolchain api-manifest` installs `PINNED_NIGHTLY`,
runs the producer over every Solana generation, and removes the nightly in the same layer, so the
image keeps only the manifest. `setup-db` ingests it beside the manual. The EVM image carries no
Rust toolchain, so `setup-db` run from it fills the manual alone.

A cloud database is seeded from the Solana image with `ragbuild --replace --corpus cvlr` and
`rag_import --replace`, not with `setup-db`, which applies `init-db.sql` as the compose database's
superuser.

## 7. Tests

`tests/test_cvlr_api_docs.py` drives the producer over five trimmed payloads from a real rustdoc run
— the asserts crate, the mathint crate, the `cvlr` facade, the derive crate and the Solana chain
crate, between them every re-export shape the walk handles. They are trimmed rather than written by
hand, because a hand-written payload encodes the author's belief about rustdoc's schema, and that
belief is what is most likely to be wrong. It also checks that a checkout reaches only its own
generation. `tests/test_cvlr_research.py` covers the tools against a corpus the producer built,
including a corpus holding two generations, which a run sees only its own of; the per-generation
cache key; and the researcher's prompt and contract. `tests/test_cvlr_rag.py` covers the manual's
tools.

---

## 8. Evidence

### 8.1 The corpus-only runs

**The corpus replaced the mount on evidence, not argument.** Two corpus-only runs on the vault
scenario, against the recorded mount-only run as the baseline.

*Run #1, 2026-09-25, stopped at 34 minutes on purpose.* It found the corpus defective: two
`error[E0603]: module 'layout' is private`, which an audit widened to 138 of 200 entries offering no
path a scaffolded project could write. The cause was re-export resolution skipping globs, at two
levels. Fixed, with `cvlr-solana` added as a test fixture because the old fixtures carried none of
those shapes. The qualitative evidence from this run stands: the macro contract reached the author
through a doc comment; the ordering caught the manual claiming an 8-element account array against
the reference's 16 and called it stale (now [upstream-defects.md](./upstream-defects.md) M2); the
not-found contract held on PDA derivation; and the researcher cost about 10% of the run.

*Run #2, 2026-09-28, completed: 2h47m* (`run_id 70e88da52c3841deafd5ee9bde211952`):

| | baseline (mount) | run #1 (broken corpus) | run #2 |
|---|---|---|---|
| CVLR lookups | 178 source calls | 15 sub-agents @ 34m | **51 sub-agents** |
| compile errors | — | 2 × `E0603` @ 25m | **0** |
| rules authored | 19 published | — | 41 in flight, 9 published |

Zero compile errors of any kind across 2,668 lines of authored CVLR, with imports taken from the
corpus — including `use cvlr_solana::cvlr_deserialize_nondet_accounts;`, exactly the path the glob
fix produces. Two of the three units died to an `httpx.ReadTimeout` on a streaming response, not
to the corpus; the client has since been made to retry it.

### 8.2 Where the corpus is not yet exercised

**The replay tape runs with the corpus; the live gate does not.** The vault tape was recorded with
both corpora and the researcher bound, its sub-agents in lanes of their own (`5e856e39`). The live
gate (`tests/test_cvlr_gate.py`) still passes `rag_tools=()`, which measures an author with no CVLR
reference at all — a configuration nobody ships (landing plan P8). And the cache's benefit is
unmeasured: an indexed tool injects prior findings into an invocation rather than skipping it, so
the saving is in turns and tokens per question, and it needs a run against a warm index to see.
