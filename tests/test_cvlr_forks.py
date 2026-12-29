"""Pointing a target at the Anchor fork Certora maintains, and refusing when it cannot.

Upstream ``anchor_lang::error::Error`` boxes its payload and the Solana Prover rejects that as
[3006]. On an Anchor target the fork is what makes a handler analyzable.

The failure is quiet. A target left on the crates.io crate builds, submits, and then reports
[3006], a pointer-analysis message with nothing about a fork. A version the fork does not cover
has to block. A project that already chooses where Anchor comes from has to be left alone.

No cargo and no network. ``Workspace`` objects are built in the test. That the fork builds is
covered by ``tests/test_cvlr_anchor_reach.py``, which is expensive.
"""

import re
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from composer.cargo.manifest import ManifestEditor, parse_manifest
from composer.cargo.metadata import (
    CratePackage,
    GitSource,
    PackageSource,
    RegistrySource,
    Workspace,
)
from composer.spec.cvlr.forks import (
    ANCHOR_FORK,
    AlreadySourced,
    ForkPlan,
    ForkRefused,
    already_patched,
    patch_tables,
    plan_overrides,
)
from composer.spec.cvlr.reference import SOLANA_V2, SOLANA_V3

REGISTRY = RegistrySource("registry+https://github.com/rust-lang/crates.io-index")


def _workspace(root: Path, *resolved: CratePackage) -> Workspace:
    return Workspace(
        root=root, target_directory=root / "target", members=(), packages=resolved
    )


def _package(name: str, version: str, source: PackageSource | None = REGISTRY) -> CratePackage:
    return CratePackage(
        name=name,
        version=version,
        manifest_path=Path("/nonexistent") / f"{name}-{version}" / "Cargo.toml",
        lib=None,
        features=(),
        source=source,
    )


#: The package being verified. A member, so a path source.
_TARGET = _package("target", "0.1.0", source=None)

_ROOT = '[workspace]\nmembers = ["."]\n'


def _planned(plan: ForkPlan | ForkRefused) -> ForkPlan:
    assert isinstance(plan, ForkPlan), plan
    return plan


def _refused(plan: ForkPlan | ForkRefused) -> ForkRefused:
    assert isinstance(plan, ForkRefused), plan
    return plan


def _added(plan: ForkPlan | ForkRefused) -> str:
    """The workspace manifest ``_ROOT`` once ``plan``'s overrides are added to it."""
    plan = _planned(plan)
    manifest = ManifestEditor(_ROOT)
    for _, table in patch_tables(plan):
        manifest.apply(table, note="added by AutoProver")
    return manifest.text()


# ---------------------------------------------------------------------------------------------
# what it writes


def test_a_covered_anchor_version_is_pointed_at_its_branch(tmp_path):
    plan = _planned(
        plan_overrides(
            _workspace(tmp_path, _package("anchor-lang", "0.31.1")),
            _TARGET,
            SOLANA_V2.forks,
        )
    )
    (override,) = plan.overrides
    assert override.branch == "certora-v0.31.1"
    assert override.repo == "https://github.com/Certora/anchor.git"


def test_the_manifest_addition_redirects_the_graph_at_the_fork(tmp_path):
    addition = _added(
        plan_overrides(
            _workspace(tmp_path, _package("anchor-lang", "0.31.1")),
            _TARGET,
            SOLANA_V2.forks,
        )
    )
    assert "[patch.crates-io.anchor-lang]" in addition
    assert 'git = "https://github.com/Certora/anchor.git"' in addition
    assert 'branch = "certora-v0.31.1"' in addition


def test_the_manifest_says_these_are_not_the_deployed_dependencies(tmp_path):
    """A property proved against a fork is a property of the fork. The patch section says so,
    next to the dependency it replaces."""
    addition = _added(
        plan_overrides(
            _workspace(tmp_path, _package("anchor-lang", "0.31.1")),
            _TARGET,
            SOLANA_V2.forks,
        )
    )
    assert "NOT the deployed program's" in addition
    assert "Certora fork of Anchor" in addition


def test_a_branch_is_named_rather_than_a_commit_pinned(tmp_path):
    """The lockfile records the commit, so the build stays reproducible without editing this
    manifest every time the fork moves."""
    addition = _added(
        plan_overrides(
            _workspace(tmp_path, _package("anchor-lang", "0.31.1")),
            _TARGET,
            SOLANA_V2.forks,
        )
    )
    assert "rev =" not in addition


@pytest.mark.parametrize("version", list(ANCHOR_FORK.branches))
def test_every_declared_version_maps_to_a_branch(tmp_path, version):
    plan = _planned(
        plan_overrides(
            _workspace(tmp_path, _package("anchor-lang", version)),
            _TARGET,
            SOLANA_V2.forks,
        )
    )
    assert plan.overrides and plan.overrides[0].branch == f"certora-v{version}"


# ---------------------------------------------------------------------------------------------
# what it refuses, and what it leaves alone


def test_an_uncovered_version_blocks_rather_than_leaving_the_boxing_in(tmp_path):
    """crates.io has Anchor 1.2.2 and the fork does not, which is why versions are listed. A
    derived name would send cargo after a branch that does not exist, and the error would be
    about git."""
    refused = _refused(
        plan_overrides(
            _workspace(tmp_path, _package("anchor-lang", "1.2.2")), _TARGET, SOLANA_V3.forks
        )
    )
    (blocked,) = refused.blocked
    assert "1.2.2" in blocked.problem
    assert "1.2.1" in blocked.resolution


@pytest.mark.parametrize("fork", SOLANA_V2.forks, ids=lambda f: f.crates[0])
def test_an_uncovered_version_names_the_releases_that_fork_covers(tmp_path, fork):
    refused = _refused(
        plan_overrides(
            _workspace(tmp_path, _package(fork.crates[0], "0.0.1")),
            _TARGET,
            SOLANA_V2.forks,
        )
    )
    (blocked,) = refused.blocked
    assert fork.covered() in blocked.resolution
    for other in SOLANA_V2.forks:
        if other is not fork:
            assert other.covered() not in blocked.resolution


def test_a_project_that_already_sources_anchor_itself_is_left_alone(tmp_path):
    """A path dependency means the project already decided where Anchor comes from. Overriding
    it would replace that choice."""
    plan = _planned(
        plan_overrides(
            _workspace(tmp_path, _package("anchor-lang", "0.31.1", source=None)),
            _TARGET,
            SOLANA_V2.forks,
        )
    )
    assert plan.overrides == ()
    assert [a.crate for a in plan.already] == ["anchor-lang"]
    assert not plan.already[0].points_at_fork


def test_a_project_already_patched_to_the_fork_is_recognized_as_such(tmp_path):
    """A project already on the fork is recognized from the resolved graph. ``cargo metadata``
    reports the patch as a git source, not as the ``[patch.crates-io.<crate>]`` header this
    module writes. Projects write ``anchor-lang = { git = … }`` under one shared header. Searching
    for either spelling misses the other, and a second entry for a key TOML already has is a
    manifest cargo refuses."""
    patched = _package(
        "anchor-lang",
        "0.31.1",
        source=GitSource.parse(
            "git+https://github.com/Certora/anchor.git?branch=certora-v0.31.1#3ebe7595"
        ),
    )
    patched = replace(patched, features=("certora",))
    plan = _planned(plan_overrides(_workspace(tmp_path, patched), _TARGET, SOLANA_V2.forks))
    assert plan.overrides == ()
    (already,) = plan.already
    assert already.points_at_fork
    assert "nothing to do" in already.describe()


def test_a_project_sourcing_anchor_from_some_other_fork_is_left_alone_and_said_so(tmp_path):
    """The two cases read identically from the outside and only one of them is fine. This module
    will not override somebody's choice, but a reader of a [3006] failure needs to know it was
    made."""
    other = _package(
        "anchor-lang",
        "0.31.1",
        source=GitSource.parse("git+https://github.com/someone/anchor.git?branch=main"),
    )
    plan = _planned(plan_overrides(_workspace(tmp_path, other), _TARGET, SOLANA_V2.forks))
    (already,) = plan.already
    assert not already.points_at_fork
    assert "someone/anchor" in already.describe()
    assert "will not analyze" in already.describe()


def _linked_workspace(root: Path, links: dict[CratePackage, tuple[CratePackage, ...]]) -> Workspace:
    """A workspace whose graph is ``links``: every package named in it is resolved."""
    packages = tuple(dict.fromkeys([*links, *(d for deps in links.values() for d in deps)]))
    return Workspace(
        root=root, target_directory=root / "target", members=(), packages=packages, links=links
    )


def test_a_crate_the_target_links_twice_is_blocked_rather_than_half_redirected(tmp_path):
    """One ``[patch.crates-io]`` entry replaces one semver-compatible release. The other copy
    would stay upstream and keep [3006] in the build."""
    old, new = _package("anchor-lang", "0.29.0"), _package("anchor-lang", "0.31.1")
    refused = _refused(
        plan_overrides(_linked_workspace(tmp_path, {_TARGET: (old, new)}), _TARGET, SOLANA_V2.forks)
    )
    (blocked,) = [b for b in refused.blocked if b.crate == "anchor-lang"]
    assert "0.29.0" in blocked.problem and "0.31.1" in blocked.problem


def test_a_second_copy_only_a_sibling_links_does_not_block_the_target(tmp_path):
    """Another program's dependency pins an older Anchor. The target links one copy, so the patch
    for that version is enough: cargo applies it only where the version satisfies the
    requirement, and the sibling's copy keeps its upstream source."""
    linked, sibling_only = _package("anchor-lang", "0.32.0"), _package("anchor-lang", "0.31.1")
    pyth = _package("pyth-solana-receiver-sdk", "1.0.1")
    oracle = _package("oracle", "0.1.2", source=None)
    graph = {_TARGET: (linked,), oracle: (linked, pyth), pyth: (sibling_only,)}
    plan = _planned(plan_overrides(_linked_workspace(tmp_path, graph), _TARGET, SOLANA_V2.forks))
    (anchor,) = [o for o in plan.overrides if o.crate == "anchor-lang"]
    assert (anchor.version, anchor.branch) == ("0.32.0", "certora-v0.32.0")
    assert any("anchor-lang 0.31.1" in note and "not linked" in note for note in plan.notes())


def test_copies_only_siblings_link_neither_block_nor_patch(tmp_path):
    """The target links ``anchor-lang`` and no ``anchor-spl``. Two siblings link different
    ``anchor-spl`` releases, which is no reason to refuse the target its ``anchor-lang`` fork."""
    lang = _package("anchor-lang", "0.32.0")
    old, new = _package("anchor-spl", "0.29.0"), _package("anchor-spl", "0.31.1")
    first, second = (_package(name, "0.1.0", source=None) for name in ("first", "second"))
    graph = {_TARGET: (lang,), first: (old,), second: (new,)}
    plan = _planned(plan_overrides(_linked_workspace(tmp_path, graph), _TARGET, SOLANA_V2.forks))
    assert [o.crate for o in plan.overrides] == ["anchor-lang"]
    assert "anchor-spl" in plan.inapplicable


_FORKED = GitSource.parse(
    "git+https://github.com/Certora/anchor.git?branch=certora-v0.31.1#3ebe7595"
)


def test_a_patch_table_entry_for_a_siblings_version_does_not_hide_the_targets_copy(tmp_path):
    """The table's entry redirected the sibling's 0.31.1. The target's 0.32.0 is still the crates.io
    one. A second entry needs a key of its own, which the refusal spells out."""
    linked = _package("anchor-lang", "0.32.0")
    redirected = _package("anchor-lang", "0.31.1", source=_FORKED)
    sibling = _package("sibling", "0.1.0", source=None)
    refused = _refused(
        plan_overrides(
            _linked_workspace(tmp_path, {_TARGET: (linked,), sibling: (redirected,)}),
            _TARGET,
            SOLANA_V2.forks,
            already_redirected=frozenset({"anchor-lang"}),
        )
    )
    (blocked,) = refused.blocked
    assert "0.32.0 from crates.io" in blocked.problem
    assert "0.31.1" in blocked.problem
    (entry,) = re.findall(r"`(.+?)`", blocked.resolution)
    (redirect,) = tomllib.loads(entry).values()
    assert redirect == {
        "package": "anchor-lang",
        "git": ANCHOR_FORK.repo,
        "branch": ANCHOR_FORK.branches["0.32.0"],
    }
    assert "anchor-lang" not in tomllib.loads(entry)


@pytest.mark.parametrize("already_redirected", [frozenset(), frozenset({"anchor-lang"})])
def test_a_linked_copy_left_on_crates_io_beside_a_redirected_one_is_blocked(
    tmp_path, already_redirected
):
    redirected = _package("anchor-lang", "0.31.1", source=_FORKED)
    upstream = _package("anchor-lang", "0.32.0")
    refused = _refused(
        plan_overrides(
            _linked_workspace(tmp_path, {_TARGET: (redirected, upstream)}),
            _TARGET,
            SOLANA_V2.forks,
            already_redirected=already_redirected,
        )
    )
    assert [b.crate for b in refused.blocked] == ["anchor-lang"]


def test_a_patch_that_sends_the_targets_copy_to_another_fork_is_named(tmp_path):
    other = GitSource.parse("git+https://github.com/someone/anchor.git?branch=main")
    copy = _package("anchor-lang", "0.31.1", source=other)
    plan = _planned(
        plan_overrides(
            _linked_workspace(tmp_path, {_TARGET: (copy,)}),
            _TARGET,
            SOLANA_V2.forks,
            already_redirected=frozenset({"anchor-lang"}),
        )
    )
    (already,) = plan.already
    assert isinstance(already, AlreadySourced) and not already.points_at_fork


def test_a_target_known_to_link_nothing_needs_no_fork(tmp_path):
    """Empty links are an answer. Only a target missing from them is unknown."""
    sibling = _package("sibling", "0.1.0", source=None)
    graph = {_TARGET: (), sibling: (_package("anchor-lang", "0.25.0"),)}
    plan = _planned(plan_overrides(_linked_workspace(tmp_path, graph), _TARGET, SOLANA_V2.forks))
    assert plan.overrides == ()
    assert "anchor-lang" in plan.inapplicable


def test_a_siblings_uncovered_version_does_not_block_the_target(tmp_path):
    linked, uncovered = _package("anchor-lang", "0.32.0"), _package("anchor-lang", "0.25.0")
    sibling = _package("sibling", "0.1.0", source=None)
    graph = {_TARGET: (linked,), sibling: (uncovered,)}
    plan = _planned(plan_overrides(_linked_workspace(tmp_path, graph), _TARGET, SOLANA_V2.forks))
    (override,) = plan.overrides
    assert (override.version, override.unlinked) == ("0.32.0", (uncovered,))


def test_an_unlinked_copy_is_reported_only_beside_a_patch(tmp_path):
    """The target's own copy is a path dependency, so nothing is patched, and there is no patch
    for the sibling's copy to be left out of."""
    own = _package("anchor-lang", "0.32.0", source=None)
    sibling_only = _package("anchor-lang", "0.31.1")
    sibling = _package("sibling", "0.1.0", source=None)
    graph = {_TARGET: (own,), sibling: (sibling_only,)}
    plan = _planned(plan_overrides(_linked_workspace(tmp_path, graph), _TARGET, SOLANA_V2.forks))
    assert plan.overrides == ()
    assert [type(a) for a in plan.already] == [AlreadySourced]


def test_every_copy_counts_when_the_targets_links_are_unknown(tmp_path):
    """A workspace with no links for the target does not say that the copies are unused."""
    two_copies = _workspace(
        tmp_path, _package("anchor-lang", "0.29.0"), _package("anchor-lang", "0.31.1")
    )
    refused = _refused(plan_overrides(two_copies, _TARGET, SOLANA_V2.forks))
    assert [b.crate for b in refused.blocked] == ["anchor-lang"]


def test_a_target_that_is_not_an_anchor_program_needs_nothing(tmp_path):
    plan = _planned(
        plan_overrides(
            _workspace(tmp_path, _package("solana-program", "2.3.0")),
            _TARGET,
            SOLANA_V2.forks,
        )
    )
    assert not plan
    assert _added(plan) == _ROOT
    # Reported rather than dropped: "Anchor was not replaced" is what a reader of a [3006] failure
    # needs to know, and silence looks the same as success.
    assert set(plan.inapplicable) == {"anchor-lang", "anchor-spl", "anchor-lang-error", "fixed"}


# ---------------------------------------------------------------------------------------------
# keeping the declaration honest


def test_the_branch_list_matches_what_the_fork_publishes():
    """Read from ``Certora/anchor`` on 2026-11-15. The fork also has ``-pad-error`` and
    ``-reduce-error`` branches of 0.29.0, and ``v<version>+certora.1`` tags-as-branches of four
    releases. Those are not ``certora-v`` release branches and are not in this list."""
    versions = list(ANCHOR_FORK.branches)
    as_tuples = [tuple(int(part) for part in v.split(".")) for v in versions]
    assert as_tuples == sorted(as_tuples), "keep the list ordered so a gap is visible"
    assert len(set(versions)) == len(versions)
    for version, branch in ANCHOR_FORK.branches.items():
        assert branch == f"certora-v{version}"
    # crates.io releases the fork has no branch for, which is why the list is not derived.
    assert "0.25.0" not in versions
    assert "1.2.2" not in versions


def test_every_override_says_why_it_exists_and_covers_at_least_one_version():
    for fork in SOLANA_V2.forks:
        assert fork.crates and fork.branches
        assert len(fork.why) > 80, (
            f"{fork.crates}'s reason ends up verbatim in somebody's Cargo.toml, and it is the only "
            f"explanation they will get"
        )


def test_the_anchor_fork_covers_both_crates_it_publishes(tmp_path):
    """Patching only ``anchor-lang`` clears [3006], because the boxing is in
    ``anchor_lang::error``, and leaves ``anchor-spl`` upstream. Its ``TokenAccount`` and ``Mint``
    are newtypes with a private field. The fork adds ``new_unchecked`` for those, so a harness
    can build a token account. Both crates are redirected to the same branch."""
    plan = _planned(
        plan_overrides(
            _workspace(
                tmp_path, _package("anchor-lang", "0.31.1"), _package("anchor-spl", "0.31.1")
            ),
            _TARGET,
            SOLANA_V2.forks,
        )
    )
    assert {o.crate: o.branch for o in plan.overrides} == {
        "anchor-lang": "certora-v0.31.1",
        "anchor-spl": "certora-v0.31.1",
    }


def test_an_anchor_1_x_target_has_its_error_crate_redirected_with_it(tmp_path):
    """Anchor 1.1.0 moved ``anchor_lang::error`` into ``anchor-lang-error``. A copy of it left on
    crates.io sits beside the fork's, with its own ``Error`` type."""
    plan = _planned(
        plan_overrides(
            _workspace(
                tmp_path,
                _package("anchor-lang", "1.2.1"),
                _package("anchor-spl", "1.2.1"),
                _package("anchor-lang-error", "1.2.1"),
            ),
            _TARGET,
            SOLANA_V3.forks,
        )
    )
    assert {o.crate: o.branch for o in plan.overrides} == {
        "anchor-lang": "certora-v1.2.1",
        "anchor-spl": "certora-v1.2.1",
        "anchor-lang-error": "certora-v1.2.1",
    }


def test_one_forks_two_crates_share_one_reason_in_the_manifest(tmp_path):
    """Two crates from one fork share one explanation. Repeating it under each reads like two
    unrelated edits."""
    addition = _added(
        plan_overrides(
            _workspace(
                tmp_path, _package("anchor-lang", "0.31.1"), _package("anchor-spl", "0.31.1")
            ),
            _TARGET,
            SOLANA_V2.forks,
        )
    )
    assert addition.count("Certora fork of Anchor") == 1
    assert "anchor-lang 0.31.1 -> certora-v0.31.1" in addition
    assert "anchor-spl 0.31.1 -> certora-v0.31.1" in addition


def test_the_fixed_fork_is_planned_from_the_version_the_corpus_pins(tmp_path):
    """The known release is ``fixed`` 1.23.1 on ``certora-v1.23.1``. One branch is listed because
    that is the release the fork is known to cover."""
    plan = _planned(
        plan_overrides(_workspace(tmp_path, _package("fixed", "1.23.1")), _TARGET, SOLANA_V2.forks)
    )
    (override,) = plan.overrides
    assert override.repo == "https://github.com/Certora/fixed.git"
    assert override.branch == "certora-v1.23.1"


# ---------------------------------------------------------------------------------------------
# reading a patch table somebody else wrote


def test_the_inline_spelling_every_real_project_uses_is_recognized():
    """Projects write one ``[patch.crates-io]`` header with an inline table per crate. This
    module writes a ``[patch.crates-io.<crate>]`` sub-table. They are the same TOML and share no
    text, so a search for either misses the other."""
    inline = """
[patch.crates-io]
anchor-lang = { git = "https://github.com/Certora/anchor.git", branch = "certora-v0.29.0" }
anchor-spl = { git = "https://github.com/Certora/anchor.git", branch = "certora-v0.29.0" }
spl-token-2022 = { git = "https://github.com/example/solana-program-library.git" }
"""
    assert already_patched(parse_manifest(inline)) == frozenset(
        {"anchor-lang", "anchor-spl", "spl-token-2022"}
    )


def test_the_subtable_spelling_this_module_writes_is_recognized_too():
    subtables = """
[patch.crates-io.anchor-lang]
git = "https://github.com/Certora/anchor.git"
branch = "certora-v0.31.1"
"""
    assert already_patched(parse_manifest(subtables)) == frozenset({"anchor-lang"})


def test_a_manifest_with_no_patch_table_redirects_nothing():
    assert already_patched(parse_manifest('[workspace]\nmembers = ["."]\n')) == frozenset()
    assert already_patched(parse_manifest("[patch]\n")) == frozenset()


def test_a_crate_the_table_already_names_is_left_alone(tmp_path):
    """The graph is what cargo computed, but a snapshot taken before the patch table was applied
    still shows the registry. A second entry for a key TOML already has is a manifest cargo
    refuses."""
    plan = _planned(
        plan_overrides(
            _workspace(tmp_path, _package("anchor-lang", "0.31.1")),
            _TARGET,
            SOLANA_V2.forks,
            already_redirected=frozenset({"anchor-lang"}),
        )
    )
    assert plan.overrides == ()
    (already,) = plan.already
    assert "already redirected" in already.describe()
