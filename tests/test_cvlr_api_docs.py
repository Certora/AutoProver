"""What the CVLR API producer emits.

Everything here is pure: the walk's output is written by hand as :class:`DocumentedCrate`s, so
these tests are about what the producer does with items, not about rustdoc's schema. Whether the
walk reads real rustdoc right is ``test_every_documented_path_compiles_in_a_scaffolded_project``
at the bottom, which is ``expensive``: it documents the pinned crates and lets cargo judge every
path the corpus offers.
"""

import json
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from composer.cargo.doctest import Failed, Passed, check_examples, fences
from composer.cargo.rustdoc import FORMAT_VERSION, parse_crate
from composer.cargo.metadata import CargoMetadataJson, Workspace, parse_metadata
from composer.rag.cvlr_api import SURFACE_HEADING, ApiPath
from composer.rag.import_format import ManualBlockKind, RagManifest
from composer.scripts.cvlr_api_docs import (
    PROBE_LOCKS_DIR,
    PROBE_PACKAGE,
    CfgGate,
    CrateDocs,
    DeclaredCrates,
    DocumentedCrate,
    ExampleGate,
    FeatureGate,
    Item,
    ItemKind,
    LocalCheckout,
    Origin,
    Published,
    RustdocUnavailable,
    _check_sources_resolved,
    _leaves,
    _probe_crate,
    _write_manifest,
    build_manifest,
    crate_sources,
    cvlr_packages,
    document_family,
    document_generations,
    documented_generations,
    index_family,
    gate_of,
    gated_sources,
    manifest_source,
    probe_lockfile,
    render_type,
    undocumented_report,
    update_probe_lockfile,
    writable_from,
)
from tests.conftest import CVLR_SOLANA_0_5_1_COMMIT, read_from_commit

_ASSERT_LE = Item(
    name="cvlr_assert_le",
    kind=ItemKind.MACRO,
    crate="cvlr-asserts",
    path="cvlr_asserts::cvlr_assert_le",
    signature="macro_rules! cvlr_assert_le {\n    ($lhs:expr, $rhs:expr) => { ... };\n}",
)
_IS_U128 = Item(
    name="is_u128",
    kind=ItemKind.FUNCTION,
    crate="cvlr-mathint",
    path="cvlr_mathint::is_u128",
    signature="fn is_u128(v: NativeIntU64) -> bool",
    docs="Whether `v` fits in a `u128`.",
    aliases=("cvlr::is_u128", "cvlr::mathint::is_u128"),
)
#: A block rustdoc would build, and one it would not.
_COMPILED_SOURCE = "let layout = 1;\n"
_WITH_EXAMPLE = Item(
    name="fun_acc_infos_with_mem_layout",
    kind=ItemKind.FUNCTION,
    crate="cvlr-solana",
    path="cvlr_solana::fun_acc_infos_with_mem_layout",
    signature="fn fun_acc_infos_with_mem_layout()",
    docs=f"Lead.\n\n```\n{_COMPILED_SOURCE}```\n",
)
_WITH_IGNORED = Item(
    name="cvlr_deserialize_nondet_accounts",
    kind=ItemKind.FUNCTION,
    crate="cvlr-solana",
    path="cvlr_solana::cvlr_deserialize_nondet_accounts",
    signature="fn cvlr_deserialize_nondet_accounts()",
    docs="```ignore\nlet accounts = cvlr_deserialize_nondet_accounts();\n```\n",
)


def _family(origin: Origin = Published()) -> list[DocumentedCrate]:
    return [
        DocumentedCrate("cvlr-asserts", "0.6.2", (_ASSERT_LE,), origin),
        DocumentedCrate("cvlr-mathint", "0.6.2", (_IS_U128,), origin),
        DocumentedCrate("cvlr-solana", "0.5.2", (_WITH_IGNORED, _WITH_EXAMPLE), origin),
    ]


def _passing(crates: list[DocumentedCrate]) -> ExampleGate:
    """The gate's verdict as if every example had compiled, for tests about everything else."""
    return ExampleGate(verdicts={source: Passed() for source in gated_sources(crates)})


def _section(manifest: RagManifest, crate: str, version: str, leaf: str) -> str:
    headers = ApiPath(crate, version, leaf).headers()
    section = next(s for s in manifest.manual_sections if list(s.headers) == headers)
    return "\n".join(b.body for b in section.blocks)


# ---------------------------------------------------------------------------------------------
# an entry


def test_an_alias_reaches_the_entry_body():
    # `cvlr_api_lookup` finds a name only a re-export spells by the entry's own text.
    body = "\n".join(text for _kind, text in _IS_U128.body())
    assert "Also reachable as `cvlr::is_u128`, `cvlr::mathint::is_u128`." in body


def test_an_associated_item_has_no_path_line():
    method = Item(
        name="NativeIntU64::u64_max", kind=ItemKind.FUNCTION, crate="cvlr-mathint", path=None,
        signature="fn u64_max() -> Self",
    )
    assert not any(text.startswith("Path:") for _kind, text in method.body())


def test_a_gate_is_stated_in_the_entry():
    gated = Item(
        name="x", kind=ItemKind.FUNCTION, crate="c", path="c::x", signature="fn x()",
        gate=FeatureGate("std"),
    )
    assert "Behind the `std` cargo feature" in "\n".join(t for _k, t in gated.body())


def test_an_item_only_an_undeclared_crate_spells_is_not_writable():
    declared = {"cvlr", "cvlr_solana"}
    unreachable = Item(
        name="SECTION", kind=ItemKind.CONSTANT, crate="cvlr-rule-manifest",
        path="cvlr_rule_manifest::SECTION", signature="const SECTION: &str",
    )
    assert not writable_from(unreachable, declared)
    assert writable_from(_IS_U128, declared), "the facade alias is writable"
    assert writable_from(Item("T::m", ItemKind.FUNCTION, "cvlr-x", None, "fn m()"), declared)


# ---------------------------------------------------------------------------------------------
# type rendering


@pytest.mark.parametrize(
    "node, expected",
    [
        ({"primitive": "u64"}, "u64"),
        ({"generic": "Self"}, "Self"),
        ({"resolved_path": {"path": "Pubkey", "args": None}}, "Pubkey"),
        ({"borrowed_ref": {"lifetime": "'a", "is_mutable": True, "type": {"primitive": "u8"}}},
         "&'a mut u8"),
        ({"slice": {"primitive": "u8"}}, "[u8]"),
        ({"array": {"type": {"primitive": "u8"}, "len": "32"}}, "[u8; 32]"),
        ({"tuple": []}, "()"),
        ({"tuple": [{"primitive": "u8"}, {"primitive": "bool"}]}, "(u8, bool)"),
        ({"raw_pointer": {"is_mutable": False, "type": {"primitive": "u8"}}}, "*const u8"),
    ],
)
def test_types_render_as_rust(node, expected):
    assert render_type(node) == expected


def test_an_unmodelled_type_elides_rather_than_guessing():
    # The caller is about to write this into Rust that has to compile, so a shape this does not
    # model becomes `_` rather than something plausible and wrong.
    assert render_type({"some_future_kind": {"whatever": 1}}) == "_"
    assert render_type(None) == "_"


# ---------------------------------------------------------------------------------------------
# the manifest


def test_the_signature_is_code_and_the_prose_is_not():
    # The importer holds code aside behind a <code-ref-N> placeholder so it stays out of the
    # keyword-searchable text. A signature mis-tagged as prose would pollute every keyword hit.
    family = _family()
    manifest = build_manifest(family, "test", _passing(family))
    headers = ApiPath("cvlr-asserts", "0.6.2", "cvlr_assert_le").headers()
    section = next(s for s in manifest.manual_sections if list(s.headers) == headers)
    code = [b for b in section.blocks if b.kind is ManualBlockKind.CODE]
    assert [b.body for b in code] == [_ASSERT_LE.signature]


def test_the_surface_lists_every_item_and_says_it_is_closed():
    family = _family()
    manifest = build_manifest(family, "test", _passing(family))
    body = _section(manifest, "cvlr-solana", "0.5.2", SURFACE_HEADING)
    assert "`cvlr_deserialize_nondet_accounts` — function" in body
    assert "`fun_acc_infos_with_mem_layout` — function" in body
    assert "2 items" in body
    assert "an item that is not on it is not defined in `cvlr-solana` 0.5.2" in body
    # A facade's listing is short, and a reader must not take it for the facade's reach.
    assert "listed under the crate that defines it" in body


# ---------------------------------------------------------------------------------------------
# the undocumented report


def test_the_report_lists_exactly_the_items_with_no_prose():
    """The corpus can only carry what the crates carry, and this is the ask against them.

    It has to be a list of *items*, not of doc-comment lines: what an agent hits is a specific
    name with nothing behind it, and the person fixing it needs that name.
    """
    family = _family()
    report = undocumented_report(family, _passing(family))
    assert "`cvlr_assert_le`" in report
    assert "`is_u128`" not in report


def test_the_report_counts_what_it_lists():
    family = _family()
    report = undocumented_report(family, _passing(family))
    assert "1 of 4 items carry no prose documentation." in report


def test_the_report_carries_the_signature_of_each_missing_item():
    # Whoever writes the doc comment needs to see what they are documenting without opening the
    # crate; a bare name would send them looking for it.
    family = _family()
    report = undocumented_report(family, _passing(family))
    assert _ASSERT_LE.signature.splitlines()[0] in report


# ---------------------------------------------------------------------------------------------
# header paths have to be unique
#
# The manual product keys on the header path, and a crate exporting a macro and the function it
# expands into is ordinary CVLR: ``cvlr-log`` does it, ``cvlr-spec`` does it four times, and
# ``cvlr-solana-stake`` exports two functions of one name. The importer numbers a repeated path as
# the next part of one section, so duplicate leaves would silently merge into a single entry.


def _item(name: str, kind: ItemKind, path: str) -> Item:
    return Item(name=name, kind=kind, crate="cvlr-log", path=path, signature=f"{kind} {name}")


def test_one_name_for_two_items_is_told_apart_by_kind():
    # Which is the distinction in every real case: the macro and the function it expands into.
    leaves = _leaves([
        _item("cvlr_log", ItemKind.MACRO, "cvlr_log::cvlr_log"),
        _item("cvlr_log", ItemKind.FUNCTION, "cvlr_log::log::cvlr_log"),
    ])
    assert leaves == ["cvlr_log (macro)", "cvlr_log (function)"]


def test_one_name_and_one_kind_fall_back_to_the_defining_path():
    # ``cvlr-solana-stake`` exports `get_minimum_delegation` twice, both functions.
    leaves = _leaves([
        _item("get_minimum_delegation", ItemKind.FUNCTION, "cvlr_solana_stake::get_minimum_delegation"),
        _item("get_minimum_delegation", ItemKind.FUNCTION, "cvlr_solana_stake::tools::get_minimum_delegation"),
    ])
    assert leaves == [
        "cvlr_solana_stake::get_minimum_delegation",
        "cvlr_solana_stake::tools::get_minimum_delegation",
    ]


def test_a_name_that_is_already_unique_is_left_alone():
    """Almost every entry, and the reason the qualifier is not applied uniformly.

    An agent reaches these sections by name; putting a parenthesis in the middle of every header
    in the corpus to accommodate a few collisions would make the common case read worse.
    """
    items = [_item("cvlr_log", ItemKind.MACRO, "cvlr_log::cvlr_log"), _item("log_u64", ItemKind.FUNCTION, "p")]
    assert _leaves(items) == ["cvlr_log", "log_u64"]


def test_indistinguishable_items_are_refused_rather_than_dropped():
    # Same name, same kind, same path: there is nothing left to key on, and silently keeping one
    # of the two is the outcome nobody could detect.
    with pytest.raises(RustdocUnavailable, match="overwrite each other"):
        _leaves([_item("x", ItemKind.FUNCTION, "p::x"), _item("x", ItemKind.FUNCTION, "p::x")])


# ---------------------------------------------------------------------------------------------
# documenting a local checkout


def _checkout(name: str) -> LocalCheckout:
    root = Path("/home/eric/src/cvlr")
    return LocalCheckout(
        root=root, crate_dir=root / name, version="0.6.1", revision="cvlr-v0.6.1-3-g8d9d463-dirty"
    )


def test_a_checkout_enters_as_a_patch_and_not_as_a_dependency(tmp_path):
    """Which is what keeps the pin and the source apart.

    A path *dependency* would let a checkout decide the version too, and a corpus describing a
    release this build does not support is exactly what the pin exists to prevent. As a patch, a
    checkout that has moved off the pin fails at cargo instead.
    """
    from composer.spec.cvlr.reference import SOLANA_V2

    _probe_crate(tmp_path, SOLANA_V2, {"cvlr-asserts": _checkout("cvlr-asserts")})
    manifest = (tmp_path / "Cargo.toml").read_text()
    deps, patch = manifest.split("[patch.crates-io]")
    assert f'cvlr = "={SOLANA_V2.core.version}"' in deps
    assert "path" not in deps
    assert 'cvlr-asserts = { path = "/home/eric/src/cvlr/cvlr-asserts" }' in patch


def test_a_probe_with_no_checkouts_patches_only_the_unpublished_releases(tmp_path):
    """The corpus documents the release a run builds, and for an unpublished one that is its
    commit, not whatever crates.io has under an older version."""
    from composer.spec.cvlr.reference import SOLANA_V2

    unpublished = read_from_commit(SOLANA_V2, CVLR_SOLANA_0_5_1_COMMIT)

    _probe_crate(tmp_path, unpublished, {})
    _, patch = (tmp_path / "Cargo.toml").read_text().split("[patch.crates-io]")
    assert {line.split(" = ")[0] for line in patch.strip().splitlines()} == {
        p.name for p in unpublished.from_commits()
    }
    for p in unpublished.from_commits():
        assert p.commit.patch_line(p.name) in patch


def test_a_checkout_replaces_the_commit_for_the_crates_it_defines(tmp_path):
    from composer.spec.cvlr.reference import SOLANA_V2

    unpublished = read_from_commit(SOLANA_V2, CVLR_SOLANA_0_5_1_COMMIT)

    root = Path("/home/eric/src/cvlr-solana")
    checkout = LocalCheckout(
        root=root, crate_dir=root / "cvlr-solana", version="0.5.1", revision="v0.5.1"
    )
    _probe_crate(tmp_path, unpublished, {"cvlr-solana": checkout})
    _, patch = (tmp_path / "Cargo.toml").read_text().split("[patch.crates-io]")
    assert 'cvlr-solana = { path = "/home/eric/src/cvlr-solana/cvlr-solana" }' in patch
    assert "cvlr-spl-token = { git" in patch
    assert patch.count("cvlr-solana = ") == 1


def test_a_checkout_that_defines_no_cvlr_crate_is_refused(tmp_path):
    """The one failure a caller cannot see: the build finishes, describing the published releases.

    It is the same argument as :meth:`ChainReference.withholding`'s — a setting whose only effect
    is "changed nothing" is indistinguishable from one that worked.
    """
    metadata = CargoMetadataJson.model_validate({
        "packages": [{
            "id": "program", "name": "solana-program", "version": "2.0.0",
            "manifest_path": f"{tmp_path}/Cargo.toml",
        }],
        "workspace_root": str(tmp_path),
        "workspace_members": ["program"],
    })
    with pytest.raises(RustdocUnavailable, match="defines no CVLR crate"):
        cvlr_packages(parse_metadata(metadata))


def test_a_package_resolves_to_its_own_directory_not_the_workspace_root():
    # What `[patch]` has to name. A workspace root would patch in the wrong crate, or nothing.
    metadata = CargoMetadataJson.model_validate({
        "packages": [
            {
                "id": "asserts", "name": "cvlr-asserts", "version": "0.6.2",
                "manifest_path": "/src/cvlr/cvlr-asserts/Cargo.toml",
            },
            {
                "id": "serde", "name": "serde", "version": "1.0.0",
                "manifest_path": "/src/cvlr/serde/Cargo.toml",
            },
        ],
        "workspace_root": "/src/cvlr",
        "workspace_members": ["asserts", "serde"],
    })
    (found,) = cvlr_packages(parse_metadata(metadata))
    assert (found.name, found.root) == ("cvlr-asserts", Path("/src/cvlr/cvlr-asserts"))


def test_a_checkout_corpus_is_indistinguishable_from_a_published_one():
    """The rows must not mention where they came from, and this is the reason.

    A checkout is documented in order to be *tried*: to see how an author agent works with
    documentation still in review. A caveat no released corpus carries would make the agent's
    behaviour differ from what the released corpus produces.

    Provenance is recorded where no agent reads it — the manifest's source line and the log.
    """
    published = _family()
    checkout = _family(origin=_checkout("cvlr-asserts"))
    built = build_manifest(checkout, "s", _passing(checkout))
    assert built == build_manifest(published, "s", _passing(published))
    assert "/home/eric/src" not in built.model_dump_json()


def test_the_manifest_source_names_every_checkout_it_read():
    """What someone looking at an ingested corpus and wondering why it disagrees with crates.io has.

    Grouped by checkout rather than listed per crate: fifteen crates from two trees is two facts.
    It is also the only durable trace, since the rows carry none.
    """
    from composer.spec.cvlr.reference import SOLANA_V2

    unpublished = read_from_commit(SOLANA_V2, CVLR_SOLANA_0_5_1_COMMIT)

    assert "checkout" not in manifest_source(unpublished, {})
    commit = unpublished.from_commits()[0].commit
    assert f"{commit.repo} @ {commit.rev[:12]}" in manifest_source(unpublished, {})
    source = manifest_source(
        unpublished, {"cvlr-asserts": _checkout("cvlr-asserts"), "cvlr-log": _checkout("cvlr-log")}
    )
    assert f"cvlr {SOLANA_V2.core.version}" in source
    assert source.count("/home/eric/src/cvlr @ cvlr-v0.6.1-3-g8d9d463-dirty") == 1
    assert "cvlr-asserts, cvlr-log" in source


def test_the_undocumented_report_records_that_it_measured_a_checkout():
    # The list is meant to shrink, and it shrinks in a checkout first. A report that did not say
    # which tree it counted would read as a measurement of the published crates.
    family = _family(origin=_checkout("cvlr-asserts"))
    report = undocumented_report(family, _passing(family))
    assert "local checkouts" in report
    assert "/home/eric/src/cvlr @ cvlr-v0.6.1-3-g8d9d463-dirty" in report


# ---------------------------------------------------------------------------------------------
# the walk
#
# Hand-written rustdoc payloads, in the format this parser reads, shaped like what the pinned
# crates emit. rustdoc's `paths` gives the path an item is *defined* at, and the CVLR house style
# is a private `mod` plus a public re-export: `mod core;` + `pub use crate::core::*`. The
# definition path then names a private module, and an author who writes it gets
# `error[E0603]: module `core` is private`.


def _base(item_id: int, name: str | None, inner: dict, visibility: str = "public",
          docs: str | None = None, attrs: list | None = None) -> dict:
    return {
        "id": item_id, "crate_id": 0, "name": name, "visibility": visibility, "docs": docs,
        "attrs": attrs or [], "deprecation": None, "inner": inner,
    }


def _module(item_id: int, name: str, children: list[int], visibility: str = "public",
            docs: str | None = None) -> dict:
    return _base(item_id, name, {"module": {"is_crate": False, "items": children,
                                            "is_stripped": False}}, visibility, docs)


def _use(item_id: int, target: int, name: str, *, glob: bool = False,
         visibility: str = "public") -> dict:
    return _base(item_id, None, {"use": {"source": name, "name": name, "id": target,
                                         "is_glob": glob}}, visibility)


def _glob(item_id: int, target: int, source: str) -> dict:
    return _use(item_id, target, source.rsplit("::", 1)[-1], glob=True)


_NO_GENERICS = {"params": [], "where_predicates": []}


def _unit_struct(item_id: int, name: str, generics: dict | None = None) -> dict:
    return _base(item_id, name, {"struct": {"kind": "unit", "generics": generics or _NO_GENERICS,
                                            "impls": []}}, docs=f"{name}.")


def _function(item_id: int, name: str, inputs: list | None = None, output=None,
              visibility: str = "public", attrs: list | None = None) -> dict:
    sig = {"inputs": inputs or [], "output": output, "is_c_variadic": False}
    header = {"is_const": False, "is_unsafe": False, "is_async": False, "abi": "Rust"}
    return _base(item_id, name, {"function": {"sig": sig, "generics": _NO_GENERICS,
                                              "header": header, "has_body": True}},
                 visibility, attrs=attrs)


def _impl(item_id: int, for_id: int, for_path: str, members: list[int], *,
          trait: str | None = None, synthetic: bool = False, blanket: bool = False,
          args: dict | None = None) -> dict:
    return _base(item_id, None, {"impl": {
        "trait": {"path": trait, "id": 900, "args": None} if trait else None,
        "for": {"resolved_path": {"path": for_path, "id": for_id, "args": args}},
        "items": members, "is_synthetic": synthetic,
        "blanket_impl": {"generic": "T"} if blanket else None,
    }}, visibility="default")


def _crate_docs(name: str, index: list[dict], paths: dict[int, tuple[int, list[str], str]],
                externals: dict[int, str] | None = None) -> CrateDocs:
    payload = {
        "root": 0, "format_version": FORMAT_VERSION,
        "index": {str(i["id"]): i for i in index},
        "paths": {str(k): {"crate_id": c, "path": p, "kind": kind}
                  for k, (c, p, kind) in paths.items()},
        "external_crates": {str(k): {"name": v} for k, v in (externals or {}).items()},
    }
    return CrateDocs(name=name, version="1.0.0", crate=parse_crate(json.dumps(payload)))


def _items(
    *crates: CrateDocs,
    declared: frozenset[str] | None = None,
    conditionally: frozenset[str] = frozenset(),
) -> dict[str, list[Item]]:
    """Each crate's entries, every crate declared unless ``declared`` says otherwise."""
    family = index_family(crates)
    always = frozenset(c.module_name for c in crates) if declared is None else declared
    return {c.name: c.items(family, DeclaredCrates(always, conditionally)) for c in crates}


def _named(items: list[Item], name: str) -> Item | None:
    return next((i for i in items if i.name == name), None)


def _written(item: Item | None) -> list[str]:
    assert item is not None
    return [p for p in (item.path, *item.aliases) if p is not None]


def test_a_public_module_is_an_entry_documented_or_not():
    """A module's doc is where a crate states what holds across its items (a hazard, a setting the
    items need), and the items' docs point there; without an entry that pointer leads nowhere."""
    crate = _crate_docs("c", [
        _module(0, "c", [1, 2], docs="What holds across the crate."),
        _module(1, "documented", [], docs="A hazard every item shares."),
        _module(2, "bare", []),
    ], {0: (0, ["c"], "module"), 1: (0, ["c", "documented"], "module"),
        2: (0, ["c", "bare"], "module")})
    items = _items(crate)["c"]
    root = _named(items, "c")
    assert root is not None and root.kind is ItemKind.MODULE and root.signature == "mod c"
    assert root.path == "c" and root.docs == "What holds across the crate."
    documented = _named(items, "documented")
    assert documented is not None and documented.path == "c::documented"
    # An undocumented module is listed and reported like any undocumented item.
    bare = _named(items, "bare")
    assert bare is not None and bare.docs is None
    documented_crate = DocumentedCrate("c", "1.0.0", tuple(items))
    report = undocumented_report([documented_crate], _passing([documented_crate]))
    assert "`bare` — module" in report


def test_only_a_module_holding_nothing_but_the_glob_is_another_name_for_the_globbed_module():
    """`pub mod wrap { pub use dep::m::*; }` is `dep::m` under a second name, and has no entry of
    its own. A module that globs and declares more of its own (`cvlr_spl_token` over
    `cvlr_solana::token`) is its own module."""
    dep = _crate_docs("dep", [_module(0, "dep", [1]), _module(1, "m", [2]), _unit_struct(2, "S")],
                      {0: (0, ["dep"], "module"), 1: (0, ["dep", "m"], "module"),
                       2: (0, ["dep", "m", "S"], "struct")})
    fac = _crate_docs(
        "fac",
        [_module(0, "fac", [1, 3]), _module(1, "wrap", [2]), _glob(2, 10, "dep::m"),
         _module(3, "mixed", [4, 5]), _glob(4, 10, "dep::m"), _unit_struct(5, "Own")],
        {0: (0, ["fac"], "module"), 1: (0, ["fac", "wrap"], "module"),
         3: (0, ["fac", "mixed"], "module"), 5: (0, ["fac", "mixed", "Own"], "struct"),
         10: (1, ["dep", "m"], "module")},
        externals={1: "dep"},
    )
    items = _items(dep, fac)
    assert _written(_named(items["dep"], "m")) == ["dep::m", "fac::wrap"]
    assert _written(_named(items["dep"], "S")) == ["dep::m::S", "fac::wrap::S", "fac::mixed::S"]
    assert _named(items["fac"], "wrap") is None
    assert _named(items["fac"], "mixed") is not None


def test_a_private_module_is_not_an_entry():
    crate = _crate_docs("c", [_module(0, "c", [1]), _module(1, "hidden", [], visibility="default")],
                        {0: (0, ["c"], "module"), 1: (0, ["c", "hidden"], "module")})
    assert _named(_items(crate)["c"], "hidden") is None


def _log_crate() -> CrateDocs:
    """`cvlr-log`'s shape: everything declared in private modules, re-exported by root globs, and
    one function re-exported a second time under a short name."""
    return _crate_docs("log", [
        _module(0, "log", [1, 2]),
        _glob(1, 10, "crate::core"), _glob(2, 20, "crate::logging"),
        _module(10, "core", [11, 12], visibility="crate"),
        _function(11, "log_u64"),
        _module(12, "rt", [13]), _function(13, "rt_decl"),
        _module(20, "logging", [21, 22], visibility="crate"),
        _function(21, "cvlr_log"), _use(22, 21, "clog"),
    ], {0: (0, ["log"], "module"), 11: (0, ["log", "core", "log_u64"], "function"),
        12: (0, ["log", "core", "rt"], "module"), 13: (0, ["log", "core", "rt", "rt_decl"],
                                                       "function"),
        21: (0, ["log", "logging", "cvlr_log"], "function")})


def test_globs_of_private_modules_compose():
    items = _items(_log_crate())["log"]
    assert _written(_named(items, "log_u64")) == ["log::log_u64"]
    assert _written(_named(items, "rt")) == ["log::rt"]
    assert _written(_named(items, "rt_decl")) == ["log::rt::rt_decl"]
    # A rename is a second path to the same entry, not a second entry.
    assert _written(_named(items, "cvlr_log")) == ["log::cvlr_log", "log::clog"]


def test_a_facade_glob_reaches_through_a_prelude_glob():
    """`cvlr`'s shape: `pub mod log { pub use cvlr_log::*; }`, a prelude that globs that module,
    and `pub use prelude::*` at the root. All three paths compile, and the root one is shortest."""
    log = _log_crate()
    fac = _crate_docs("fac", [
        _module(0, "fac", [1, 2, 3]),
        _module(1, "log", [10]), _glob(10, 50, "log"),
        _module(2, "prelude", [20]), _glob(20, 1, "super::log"),
        _glob(3, 2, "prelude"),
    ], {0: (0, ["fac"], "module"), 1: (0, ["fac", "log"], "module"),
        2: (0, ["fac", "prelude"], "module"), 50: (1, ["log"], "module")},
        externals={1: "log"})
    items = _items(log, fac, declared=frozenset({"fac"}))
    assert _written(_named(items["log"], "log_u64")) == [
        "fac::log_u64", "fac::log::log_u64", "fac::prelude::log_u64", "log::log_u64",
    ]


def test_a_re_export_in_a_public_submodule_is_reached_through_it():
    dep = _crate_docs("dep", [_module(0, "dep", [1]), _unit_struct(1, "SubOnly")],
                      {0: (0, ["dep"], "module"), 1: (0, ["dep", "SubOnly"], "struct")})
    fac = _crate_docs("fac", [
        _module(0, "fac", [1, 2]),
        _module(1, "sub", [10]), _use(10, 50, "SubOnly"),
        _module(2, "hidden", [20], visibility="default"), _use(20, 50, "SubOnly"),
    ], {0: (0, ["fac"], "module"), 1: (0, ["fac", "sub"], "module"),
        50: (1, ["dep", "SubOnly"], "struct")}, externals={1: "dep"})
    item = _named(_items(dep, fac)["dep"], "SubOnly")
    assert _written(item) == ["dep::SubOnly", "fac::sub::SubOnly"]


def test_an_item_no_path_reaches_is_not_an_entry():
    """The sealed-trait pattern: `mod sealed { pub trait Sealed {} }` is public inside a private
    module, and no path outside the crate names it."""
    crate = _crate_docs("c", [
        _module(0, "c", [1]), _module(1, "sealed", [2], visibility="default"),
        _base(2, "Sealed", {"trait": {"generics": _NO_GENERICS, "items": [], "bounds": [],
                                      "is_auto": False, "is_unsafe": False}}),
    ], {0: (0, ["c"], "module"), 2: (0, ["c", "sealed", "Sealed"], "trait")})
    assert _named(_items(crate)["c"], "Sealed") is None


def test_the_path_line_goes_through_a_declared_crate():
    """A project declares the facade and not the sub-crates: `dep::f` is `E0433` there, so the
    entry's `Path:` is the facade's, however much shorter the other is."""
    dep = _crate_docs("dep", [_module(0, "dep", [1]), _function(1, "f")],
                      {0: (0, ["dep"], "module"), 1: (0, ["dep", "f"], "function")})
    fac = _crate_docs("fac", [_module(0, "fac", [1]), _module(1, "deep", [10]),
                              _use(10, 50, "f")],
                      {0: (0, ["fac"], "module"), 1: (0, ["fac", "deep"], "module"),
                       50: (1, ["dep", "f"], "function")}, externals={1: "dep"})
    item = _named(_items(dep, fac, declared=frozenset({"fac"}))["dep"], "f")
    assert item is not None and item.path == "fac::deep::f" and item.aliases == ("dep::f",)



def test_the_path_line_prefers_a_crate_every_project_declares():
    """`cvlr-fixed` is declared only for a program on `fixed`, and the facade re-exports it. Its
    own path is shallower, and it is `E0433` in every other project."""
    dep = _crate_docs("dep", [_module(0, "dep", [1]), _function(1, "f")],
                      {0: (0, ["dep"], "module"), 1: (0, ["dep", "f"], "function")})
    fac = _crate_docs("fac", [_module(0, "fac", [1]), _module(1, "deep", [10]),
                              _use(10, 50, "f")],
                      {0: (0, ["fac"], "module"), 1: (0, ["fac", "deep"], "module"),
                       50: (1, ["dep", "f"], "function")}, externals={1: "dep"})
    items = _items(dep, fac, declared=frozenset({"fac"}), conditionally=frozenset({"dep"}))
    item = _named(items["dep"], "f")
    assert item is not None and item.path == "fac::deep::f" and item.aliases == ("dep::f",)


def _spanned(item: dict, file: str, begin: int, end: int) -> dict:
    return {**item, "span": {"filename": file, "begin": [begin, 1], "end": [end, 1]}}


def test_a_gate_on_a_module_reaches_what_is_written_inside_it():
    """`#[cfg(feature = "fixed")] pub mod exact;` gates all of `exact.rs`, and rustdoc records the
    `cfg` on the module alone. A `#[macro_export]` macro written there is listed at the crate root,
    so where it is written is read from its span."""
    gated = {"other": '#[attr = CfgTrace([NameValue { name: "feature", value: Some("fixed"), '
                      'span: src/lib.rs:3:7: 3:24 (#0) }])]'}
    macro = _base(4, "exact_lit", {"macro": "macro_rules! exact_lit { () => {} }"},
                  attrs=["macro_export"])
    crate = _crate_docs("c", [
        _spanned(_module(0, "c", [1, 3, 4]), "src/lib.rs", 1, 10),
        _spanned({**_module(1, "exact", [2]), "attrs": [gated]}, "src/exact.rs", 1, 50),
        _spanned(_function(2, "mul"), "src/exact.rs", 5, 9),
        _spanned(_function(3, "plain"), "src/lib.rs", 6, 7),
        _spanned(macro, "src/exact.rs", 40, 45),
    ], {0: (0, ["c"], "module"), 1: (0, ["c", "exact"], "module"),
        2: (0, ["c", "exact", "mul"], "function"), 3: (0, ["c", "plain"], "function"),
        4: (0, ["c", "exact_lit"], "macro")})
    items = _items(crate)["c"]
    gates = {name: getattr(_named(items, name), "gate", "missing")
             for name in ("mul", "exact_lit", "plain")}
    assert gates == {"mul": FeatureGate("fixed"), "exact_lit": FeatureGate("fixed"), "plain": None}

def test_a_generic_type_gets_its_traits_and_its_methods_under_its_bare_name():
    const_d = {"params": [{"name": "D", "kind": {"const": {"type": {"primitive": "u32"},
                                                           "default": None}}}],
               "where_predicates": []}
    args = {"angle_bracketed": {"args": [{"const": {"expr": "D", "value": None,
                                                     "is_literal": False}}], "constraints": []}}
    crate = _crate_docs("c", [
        _module(0, "c", [1]), _unit_struct(1, "Dec", const_d),
        _impl(2, 1, "Dec", [3], args=args), _function(3, "new"),
        _impl(4, 1, "Dec", [], trait="CvlrLog", args=args),
        _impl(5, 1, "Dec", [], trait="Send", synthetic=True, args=args),
        _impl(6, 1, "Dec", [], trait="Into", blanket=True, args=args),
    ], {0: (0, ["c"], "module"), 1: (0, ["c", "Dec"], "struct")})
    items = _items(crate)["c"]
    dec = _named(items, "Dec")
    assert dec is not None and dec.signature == "struct Dec<const D: u32>"
    assert dec.traits == ("CvlrLog",)
    assert _named(items, "Dec::new") is not None


def test_a_trait_s_methods_are_entries_and_its_associated_types_its_signature():
    receiver = ["self", {"borrowed_ref": {"lifetime": None, "is_mutable": False,
                                          "type": {"generic": "Self"}}}]
    context = {"qualified_path": {"name": "Context", "args": None, "self_type": {"generic": "Self"},
                                  "trait": {"path": "", "id": 1, "args": None}}}
    crate = _crate_docs("c", [
        _module(0, "c", [1]),
        _base(1, "Formula", {"trait": {"generics": _NO_GENERICS, "items": [2, 3], "bounds": [],
                                       "is_auto": False, "is_unsafe": False}}),
        _base(2, "Context", {"assoc_type": {"generics": _NO_GENERICS, "bounds": [], "type": None}},
              visibility="default"),
        _function(3, "eval", [receiver, ["ctx", {"borrowed_ref": {
            "lifetime": None, "is_mutable": False, "type": context}}]],
                  {"primitive": "bool"}, visibility="default"),
    ], {0: (0, ["c"], "module"), 1: (0, ["c", "Formula"], "trait")})
    items = _items(crate)["c"]
    formula = _named(items, "Formula")
    assert formula is not None and formula.signature == "trait Formula { type Context; }"
    method = _named(items, "Formula::eval")
    assert method is not None and method.path is None
    assert method.signature == "fn eval(&self, ctx: &Self::Context) -> bool"


def test_an_inferred_type_is_elided():
    assert render_type("infer") == "_"
    inferred_arg = {"resolved_path": {"path": "Vec", "id": 1, "args": {
        "angle_bracketed": {"args": ["infer"], "constraints": []}}}}
    assert render_type(inferred_arg) == "Vec<_>"


def test_a_trait_implemented_in_the_trait_s_crate_is_named_on_the_type():
    """`cvlr-log` implements `CvlrLog` for `cvlr-mathint`'s `NativeInt`; the impl is in the
    trait's crate, and the type's entry still names it."""
    mathint = _crate_docs("mathint", [_module(0, "mathint", [1]), _unit_struct(1, "NativeInt")],
                          {0: (0, ["mathint"], "module"),
                           1: (0, ["mathint", "NativeInt"], "struct")})
    log = _crate_docs("log", [
        _module(0, "log", []),
        _impl(1, 50, "NativeInt", [], trait="CvlrLog"),
    ], {0: (0, ["log"], "module"), 50: (1, ["mathint", "NativeInt"], "struct")},
        externals={1: "mathint"})
    item = _named(_items(mathint, log)["mathint"], "NativeInt")
    assert item is not None and item.traits == ("CvlrLog",)


def test_writability_is_decided_per_item_not_by_name():
    """A writable item elsewhere with the same name does not make an unwritable one writable, nor
    its methods."""
    dep = _crate_docs("dep", [
        _module(0, "dep", [1, 2]),
        _function(1, "shared"), _unit_struct(2, "S"),
        _impl(3, 2, "S", [4]), _function(4, "m"),
    ], {0: (0, ["dep"], "module"), 1: (0, ["dep", "shared"], "function"),
        2: (0, ["dep", "S"], "struct")})
    fac = _crate_docs("fac", [
        _module(0, "fac", [1, 2]), _function(1, "shared"), _unit_struct(2, "S"),
    ], {0: (0, ["fac"], "module"), 1: (0, ["fac", "shared"], "function"),
        2: (0, ["fac", "S"], "struct")})
    items = _items(dep, fac, declared=frozenset({"fac"}))
    assert items["dep"] == []
    assert {i.name for i in items["fac"]} == {"fac", "shared", "S"}


def test_modules_that_glob_each_other_export_each_other_s_items():
    crate = _crate_docs("c", [
        _module(0, "c", [1, 2]),
        _module(1, "a", [11, 12]), _function(11, "fa"), _glob(12, 2, "super::b"),
        _module(2, "b", [21, 22]), _function(21, "fb"), _glob(22, 1, "super::a"),
    ], {0: (0, ["c"], "module"), 1: (0, ["c", "a"], "module"), 2: (0, ["c", "b"], "module"),
        11: (0, ["c", "a", "fa"], "function"), 21: (0, ["c", "b", "fb"], "function")})
    items = _items(crate)["c"]
    assert sorted(_written(_named(items, "fa"))) == ["c::a::fa", "c::b::fa"]
    assert sorted(_written(_named(items, "fb"))) == ["c::a::fb", "c::b::fb"]


def test_a_not_compiled_block_keeps_a_fence_its_body_cannot_close():
    docs = "Before.\n\n````text\nline\n```\nmore\n````\n\nAfter."
    rendered = ExampleGate(verdicts={}).render(docs)
    (fence,) = fences(rendered)
    assert fence.body == "line\n```\nmore\n"
    assert rendered[fence.end:] == "\nAfter."


def _probe(packages: list[dict]) -> Workspace:
    return parse_metadata(CargoMetadataJson.model_validate({
        "packages": [{"id": "probe", "name": "cvlr-api-probe", "version": "0.0.0",
                      "manifest_path": "/probe/Cargo.toml"}, *packages],
        "workspace_root": "/probe",
        "workspace_members": ["probe"],
    }))


def test_a_checkout_cargo_did_not_read_is_refused():
    """cargo ignores a patch whose version the graph does not accept, and exits 0."""
    checkout = LocalCheckout(root=Path("/src/cvlr"), crate_dir=Path("/src/cvlr/cvlr-asserts"),
                             version="0.6.3", revision="x")
    registry = _probe([{
        "id": "asserts", "name": "cvlr-asserts", "version": "0.6.2",
        "manifest_path": "/registry/cvlr-asserts-0.6.2/Cargo.toml",
        "source": "registry+https://github.com/rust-lang/crates.io-index",
    }])
    with pytest.raises(RustdocUnavailable, match="did not read cvlr-asserts"):
        _check_sources_resolved(registry, {"cvlr-asserts": checkout})
    patched = _probe([{
        "id": "asserts", "name": "cvlr-asserts", "version": "0.6.3",
        "manifest_path": "/src/cvlr/cvlr-asserts/Cargo.toml",
    }])
    _check_sources_resolved(patched, {"cvlr-asserts": checkout})


def test_a_checkout_no_generation_pins_is_refused(tmp_path):
    from composer.spec.cvlr.reference import SOLANA_V2, SOLANA_V3

    off_pin = LocalCheckout(root=Path("/src/cvlr-solana"), crate_dir=Path("/src/cvlr-solana/cvlr-solana"),
                            version="0.9.0", revision="x")
    with pytest.raises(RustdocUnavailable, match="cvlr-solana 0.9.0"):
        document_generations([SOLANA_V2, SOLANA_V3], tmp_path, {"cvlr-solana": off_pin})


def test_a_member_directory_contributes_only_its_own_crate(tmp_path, monkeypatch):
    from composer.scripts import cvlr_api_docs

    for member in ("cvlr-asserts", "cvlr-log"):
        (tmp_path / member).mkdir()
        (tmp_path / member / "Cargo.toml").touch()
    workspace = parse_metadata(CargoMetadataJson.model_validate({
        "packages": [
            {"id": m, "name": m, "version": "0.6.2", "manifest_path": f"{tmp_path}/{m}/Cargo.toml"}
            for m in ("cvlr-asserts", "cvlr-log")
        ],
        "workspace_root": str(tmp_path),
        "workspace_members": ["cvlr-asserts", "cvlr-log"],
    }))
    monkeypatch.setattr(cvlr_api_docs, "_read_workspace", lambda root, no_deps: workspace)
    monkeypatch.setattr(cvlr_api_docs, "_revision", lambda root: "x")
    assert set(crate_sources([tmp_path / "cvlr-asserts"])) == {"cvlr-asserts"}
    assert set(crate_sources([tmp_path / "cvlr-asserts", tmp_path / "cvlr-log"])) == {
        "cvlr-asserts", "cvlr-log",
    }


def test_an_associated_type_constraint_is_rendered():
    returned = {"impl_trait": [{"trait_bound": {"trait": {
        "path": "CvlrFormula", "id": 58,
        "args": {"angle_bracketed": {"args": [], "constraints": [
            {"name": "Context", "args": None, "binding": {"equality": {"type": {"generic": "Ctx"}}}},
        ]}}}, "generic_params": [], "modifier": "none"}}]}
    assert render_type(returned) == "impl CvlrFormula<Context = Ctx>"


def test_a_checkout_of_one_release_line_reaches_only_its_generation():
    """Patched into the other generation's probe, cargo would not read an SDK 3 cvlr-solana
    checkout."""
    from composer.scripts.cvlr_api_docs import sources_for
    from composer.spec.cvlr.reference import SOLANA_V2, SOLANA_V3

    root = Path("/home/eric/src/cvlr-solana")
    sdk3 = LocalCheckout(
        root=root,
        crate_dir=root / "cvlr-solana",
        version=SOLANA_V3.binding.version,
        revision="x",
    )
    core = _checkout("cvlr-asserts")
    sources = {"cvlr-solana": sdk3, "cvlr-asserts": core}
    assert sources_for(SOLANA_V3, sources) == sources
    assert sources_for(SOLANA_V2, sources) == {"cvlr-asserts": core}


# ---------------------------------------------------------------------------------------------
# the examples
#
# The verdicts come from `cargo check` (tests/test_cargo_doctest.py runs it for real); these pin
# what the corpus does with a verdict, which needs no cargo.


def test_only_blocks_rustdoc_would_build_are_sent_to_the_compiler():
    gated = gated_sources(_family())
    assert gated == {_COMPILED_SOURCE: ["cvlr-solana::fun_acc_infos_with_mem_layout"]}


_PROSE = "Lead.\n\n```rust\n# use cvlr::prelude::*;\nlet x = 1;\n```\n\nAfter.\n"


def test_a_compiled_example_is_labelled_and_shows_what_was_compiled():
    gate = ExampleGate(verdicts={"use cvlr::prelude::*;\nlet x = 1;\n": Passed()})
    rendered = gate.render(_PROSE)
    assert (
        "write the paths their entries give:_\n```rust\nuse cvlr::prelude::*;\nlet x = 1;\n```\n"
        in rendered
    )
    assert rendered.startswith("Lead.\n\n") and rendered.endswith("\n\nAfter.\n")


def test_a_failed_example_is_removed_and_the_removal_said():
    gate = ExampleGate(verdicts={"use cvlr::prelude::*;\nlet x = 1;\n": Failed("error[E0425]")})
    rendered = gate.render(_PROSE)
    assert "let x = 1" not in rendered
    assert "did not compile against the pinned crates" in rendered
    assert rendered.endswith("\n\nAfter.\n")


@pytest.mark.parametrize("info", ["ignore", "rust,ignore", "text", "compile_fail"])
def test_a_block_that_was_not_compiled_says_so(info):
    docs = f"```{info}\nlet x = ;\n```\n"
    rendered = ExampleGate(verdicts={}).render(docs)
    assert f"_Not compiled (marked `{info}` upstream)" in rendered
    assert f"```{info}\nlet x = ;\n```" in rendered
    assert "_Compiled" not in rendered


def test_an_example_with_no_verdict_is_refused_rather_than_shown():
    from composer.cargo.doctest import GateUnavailable

    with pytest.raises(GateUnavailable):
        ExampleGate(verdicts={}).render("```\nlet x = 1;\n```\n")


def test_the_corpus_carries_the_gate_s_labels():
    family = _family()
    manifest = build_manifest(
        family, "test", ExampleGate(verdicts={_COMPILED_SOURCE: Failed("error")})
    )
    prose = _section(manifest, "cvlr-solana", "0.5.2", "fun_acc_infos_with_mem_layout")
    assert "let layout" not in prose
    assert "did not compile" in prose
    ignored = _section(manifest, "cvlr-solana", "0.5.2", "cvlr_deserialize_nondet_accounts")
    assert "_Not compiled (marked `ignore` upstream)" in ignored


def test_the_report_names_each_dropped_example_and_where_it_was():
    family = _family()
    gate = ExampleGate(
        verdicts={_COMPILED_SOURCE: Failed("\nerror[E0433]: failed to resolve\n  --> x.rs")},
        owners=gated_sources(family),
    )
    report = undocumented_report(family, gate)
    assert "Examples that do not compile — 1 of 1" in report
    assert (
        "- `cvlr-solana::fun_acc_infos_with_mem_layout`: `error[E0433]: failed to resolve`"
        in report
    )
    assert "Examples that do not compile" not in undocumented_report(family, _passing(family))


# ---------------------------------------------------------------------------------------------
# what an item's attributes say


@pytest.mark.parametrize(
    ("attr", "gate"),
    [
        ('#[cfg(feature = "std")]', FeatureGate("std")),
        ('#[doc(cfg(feature = "std"))]', FeatureGate("std")),
        ({"other": '#[cfg(feature = "std")]'}, FeatureGate("std")),
        # Naming one of these features would tell the reader the wrong thing to turn on.
        ('#[cfg(any(feature = "a", feature = "b"))]', CfgGate('any(feature = "a", feature = "b")')),
        ('#[cfg(all(feature = "a", unix))]', CfgGate('all(feature = "a", unix)')),
        # Not a gate on the item existing.
        ('#[cfg_attr(feature = "a", derive(Debug))]', None),
        ("macro_export", None),
        # What format 60 actually emits for an evaluated `cfg`, spans and all (cvlr-nondet's
        # `havoc`, cvlr-asserts' `cvlr_vacuity_check`).
        ({"other": '#[attr = CfgTrace([NameValue { name: "feature", value: Some("std"), span: '
                   '/r/cvlr-nondet-0.6.2/src/lib.rs:9:7: 9:24 (#0) }])]'}, FeatureGate("std")),
        ({"other": '#[attr = CfgTrace([Not(NameValue { name: "feature", value: Some("vacuity"), '
                   'span: /r/core.rs:214:10: 214:31 (#0) }, /r/core.rs:214:6: 214:32 (#0))])]'},
         CfgGate('not(feature = "vacuity")')),
        ({"other": '#[attr = CfgTrace([Any([NameValue { name: "feature", value: Some("a"), '
                   'span: x }, NameValue { name: "unix", value: None, span: x }], x)])]'},
         CfgGate('any(feature = "a", unix)')),
        # rustc's internal type, printed: a shape this does not know is no gate, not a wrong one.
        ({"other": "#[attr = CfgTrace([Version(1, 2)])]"}, None),
        ({"other": "#[attr = CfgAttrTrace]"}, None),
    ],
)
def test_a_cfg_is_reported_as_the_gate_it_is(attr, gate):
    assert gate_of([attr]) == gate





# ---------------------------------------------------------------------------------------------
# checked-in probe lockfiles


def _all_documented_generations():
    from composer.spec.cvlr.reference import REFERENCE_SET

    return [r for chain in REFERENCE_SET for r in documented_generations(chain)]


def _satisfies_line(version: str, line: str) -> bool:
    """Whether ``version`` matches a Cargo caret requirement ``line`` (e.g. ``"3"``, ``"1.18"``)."""
    want = [int(p) for p in line.split(".")]
    got = [int(p) for p in version.split("-")[0].split(".")]
    if len(want) == 1:
        return got[0] == want[0]
    return got[0] == want[0] and got[1] >= want[1]


def test_every_documented_generation_has_a_unique_probe_lockfile_and_no_orphans():
    references = _all_documented_generations()
    expected = [probe_lockfile(r) for r in references]
    assert len(set(expected)) == len(expected), "two generations map to the same lockfile"
    missing = [p for p in expected if not p.is_file()]
    assert not missing, (
        f"missing probe lockfile(s): {missing}. "
        "Run `uv run --no-sync python -m composer.scripts.cvlr_api_docs --update-locks`."
    )
    on_disk = set(PROBE_LOCKS_DIR.glob("*.lock"))
    assert on_disk == set(expected), f"orphan probe lockfiles: {sorted(on_disk - set(expected))}"


def test_every_probe_lockfile_matches_the_reference_set():
    """Catches a pin bump in ``reference.py`` whose checked-in probe lockfile was not refreshed,
    without needing cargo or the network."""
    for reference in _all_documented_generations():
        lock = probe_lockfile(reference)
        data = tomllib.loads(lock.read_text())
        packages = data.get("package", [])
        by_name: dict[str, list[dict]] = {}
        for pkg in packages:
            by_name.setdefault(pkg["name"], []).append(pkg)
        assert PROBE_PACKAGE in by_name, f"{lock} does not lock {PROBE_PACKAGE}"
        local = [p["name"] for p in packages if p["name"] != PROBE_PACKAGE and "source" not in p]
        assert not local, f"{lock} contains local path dependencies: {local}"
        for crate in reference.documented().crates():
            matches = [p for p in by_name.get(crate.name, ()) if p["version"] == crate.version]
            assert matches, (
                f"{lock} does not lock {crate.name} {crate.version}; "
                "run `uv run --no-sync python -m composer.scripts.cvlr_api_docs --update-locks`."
            )
            if crate.commit is not None:
                assert any(
                    p["source"].startswith("git+") and crate.commit.rev in p["source"]
                    for p in matches
                ), f"{lock} does not lock {crate.name} to commit {crate.commit.rev}"
            else:
                assert any(p["source"].startswith("registry+") for p in matches), (
                    f"{lock} does not lock {crate.name} from crates.io"
                )
        for sdk in reference.platform.sdk_crates:
            versions = [p["version"] for p in by_name.get(sdk.name, ())]
            assert any(_satisfies_line(v, sdk.line) for v in versions), (
                f"{lock} has {sdk.name} {versions}, expected line {sdk.line}; "
                "run `uv run --no-sync python -m composer.scripts.cvlr_api_docs --update-locks`."
            )


def test_document_family_refuses_when_probe_lockfile_is_missing(tmp_path, monkeypatch):
    from composer.scripts import cvlr_api_docs
    from composer.spec.cvlr.reference import SOLANA_V3

    monkeypatch.setattr(cvlr_api_docs, "PROBE_LOCKS_DIR", tmp_path / "empty-locks")
    monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/cargo")
    with pytest.raises(RustdocUnavailable, match="--update-locks"):
        document_family(SOLANA_V3, tmp_path / "probe")


def test_document_family_locks_published_builds_and_seeds_checkouts(tmp_path, monkeypatch):
    from composer.spec.cvlr.reference import SOLANA_V3

    monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/cargo")
    expected_lock = probe_lockfile(SOLANA_V3).read_text()

    recorded: list[tuple[list[str], str]] = []

    def fake_run(cmd, *, cwd, **_kwargs):
        recorded.append((list(cmd), (Path(cwd) / "Cargo.lock").read_text()))
        return subprocess.CompletedProcess(cmd, 1, "", "stop here")

    monkeypatch.setattr(subprocess, "run", fake_run)

    for name, sources, fetch, expected_cmd in [
        ("offline", {}, False, ["cargo", "fetch", "-q", "--locked", "--offline"]),
        ("online", {}, True, ["cargo", "fetch", "-q", "--locked"]),
        (
            "checkout",
            {"cvlr-asserts": _checkout("cvlr-asserts")},
            False,
            ["cargo", "fetch", "-q", "--offline"],
        ),
    ]:
        recorded.clear()
        with pytest.raises(RustdocUnavailable, match="stop here"):
            document_family(SOLANA_V3, tmp_path / name, sources=sources, fetch=fetch)
        assert recorded == [(expected_cmd, expected_lock)], name


def test_update_probe_lockfile_seeds_from_existing_lockfile(tmp_path, monkeypatch):
    from composer.scripts import cvlr_api_docs
    from composer.spec.cvlr.reference import SOLANA_V3

    locks_dir = tmp_path / "locks"
    locks_dir.mkdir()
    monkeypatch.setattr(cvlr_api_docs, "PROBE_LOCKS_DIR", locks_dir)
    monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/cargo")
    target = probe_lockfile(SOLANA_V3)
    target.write_text("# existing seed\n")

    seen_seed: list[str] = []

    def fake_run(cmd, *, cwd, **_kwargs):
        lock = Path(cwd) / "Cargo.lock"
        seen_seed.append(lock.read_text())
        lock.write_text("# updated lock\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    written = update_probe_lockfile(SOLANA_V3, offline=True)
    assert written == target
    assert seen_seed == ["# existing seed\n"]
    assert target.read_text() == "# updated lock\n"


# ---------------------------------------------------------------------------------------------
# against the pinned crates
#
# The corpus's central promise is the path: an entry says "write this", and an author does. The
# producer cannot check that against itself, so this asks cargo. Each Solana generation is
# documented for real, and every path and alias it offers is compiled as a `use` in a crate with
# exactly the reference set's dependencies, which is what a scaffolded project declares.


def _candidates(item: Item) -> list[str]:
    return [p for p in (item.path, *item.aliases) if p is not None]


@pytest.mark.expensive
def test_every_documented_path_compiles_in_a_scaffolded_project(tmp_path):
    if shutil.which("cargo") is None:
        pytest.skip("cargo is not on PATH")
    for n, reference in enumerate(documented_generations("solana")):
        probe = tmp_path / f"generation-{n}"
        probe.mkdir()
        crates = document_family(reference, probe, fetch=True)
        project = tmp_path / f"project-{n}"
        _probe_crate(project, reference, {})
        shutil.copyfile(probe / "Cargo.lock", project / "Cargo.lock")

        # An associated item is reached through its type. A gate the corpus reports held in the
        # documented build, which is the scaffold's.
        items = [i for c in crates for i in c.items if i.path is not None]
        paths = sorted({p for item in items for p in _candidates(item)})
        verdicts = dict(zip(paths, check_examples(project, [f"use {p};\n" for p in paths])))

        # The entry's `Path:` is the one an author writes, so it has to compile, and so does
        # every alias through a crate the project declares. An alias through any other crate is
        # E0433 there by construction, and is listed for the reader who has that crate.
        declared = DeclaredCrates.of(reference)
        broken = [
            f"{item.crate}::{item.name}: {p}"
            for item in items
            for p in _candidates(item)
            if (p == item.path or p.split("::")[0] in declared)
            and not isinstance(verdicts[p], Passed)
        ]
        assert not broken, f"{reference.line()}: paths that do not compile\n" + "\n".join(broken)

        # The probe declares the conditional crates too. A program that does not call for them
        # declares only the reference set, and an entry the corpus does not gate has to compile
        # there as well, by the path it names.
        plain = tmp_path / f"plain-{n}"
        _write_manifest(plain, "plain", reference.cargo_dependencies(), reference, {})
        shutil.copyfile(probe / "Cargo.lock", plain / "Cargo.lock")
        ungated = sorted({i.path for i in items if i.gate is None and i.path is not None})
        plain_verdicts = zip(ungated, check_examples(plain, [f"use {p};\n" for p in ungated]))
        unreachable = [p for p, verdict in plain_verdicts if not isinstance(verdict, Passed)]
        assert not unreachable, (
            f"{reference.line()}: ungated paths that need a conditional crate\n"
            + "\n".join(unreachable)
        )

        # `render_type` writes `_` for a type shape it does not model; the pinned crates have none.
        # A parameter named `_` (`eval_with_states(&self, ctx0, _: &Self::Context)`) is not one.
        elided = [
            f"{i.crate}::{i.name}: {i.signature}"
            for c in crates for i in c.items
            if i.kind is not ItemKind.MACRO and re.search(r"(?<![\w'])_(?![\w:])", i.signature)
        ]
        assert not elided, f"{reference.line()}: types rendered as `_`:\n" + "\n".join(elided)

        by_name = {(i.crate, i.name): i for c in crates for i in c.items}
        # A derive is written as a derive, which rustdoc's index does not say on its own.
        assert by_name["cvlr-derive", "Nondet"].signature == "#[derive(Nondet)]"
        # An inherent method has no path of its own, and is emitted under its type.
        u64_max = by_name["cvlr-mathint", "NativeIntU64::u64_max"]
        assert u64_max.path is None and u64_max.signature == "fn u64_max() -> Self"
        # A macro carries its matchers and not its expansion.
        assert_le = by_name["cvlr-asserts", "cvlr_assert_le"].signature
        assert assert_le.startswith("macro_rules! cvlr_assert_le") and "{ ... }" in assert_le
