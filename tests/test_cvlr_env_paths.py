"""Spelling the starting tuning files for the platform generation a target is on.

A directive whose path was renamed matches nothing. It does not raise, log, or fail the build,
and the prover runs with a different configuration than the file appears to describe. The tests
check that a rewrite happens where it must, and does not happen where it must not.

:func:`test_every_declared_alias_still_names_something_in_the_starting_files` is the one that
goes stale quietly. An alias is written against a starting layer. After that file changes, an
alias whose path no longer appears still looks like coverage.
"""

import re
from pathlib import Path

import pytest

from composer.cargo.metadata import CratePackage, RegistrySource, Workspace
from composer.cargo.symbols import as_the_prover_names
from composer.spec.cvlr.env_paths import PathDialect, dialect_for
from composer.spec.cvlr.tuning import (
    ENV_DIR,
    INLINING,
    STARTING_ENVS,
    compose_env,
    starting_env,
)
from composer.spec.cvlr.reference import SOLANA_V1_18, SOLANA_V2, SOLANA_V3, SOROBAN, PathAlias

#: Every crate the post-split Solana platform layer is spread across, as a target resolves them.
SPLIT_CRATES = (
    "solana-account-info",
    "solana-pubkey",
    "solana-program-error",
    "solana-program-pack",
    "solana-rent",
    "solana-clock",
    "solana-sysvar",
    "solana-hash",
    "solana-sdk-ids",
    "solana-cpi",
    "solana-instruction",
    # The vault resolves these, and the symbol table below has symbols in them. No alias names them.
    "solana-program-entrypoint",
    "solana-sha256-hasher",
    "solana-system-interface",
)


#: The target the dialect is built for. It links every crate a test's workspace resolves.
PROGRAM = CratePackage(
    name="prog",
    version="0.1.0",
    manifest_path=Path("/nonexistent/prog/Cargo.toml"),
    lib=None,
    features=(),
    source=None,
)


def _registry(name: str) -> CratePackage:
    return CratePackage(
        name=name,
        version="2.3.0",
        manifest_path=Path("/nonexistent") / name / "Cargo.toml",
        lib=None,
        features=(),
        source=RegistrySource("registry+https://github.com/rust-lang/crates.io-index"),
    )


def _workspace(*resolved: str) -> Workspace:
    """A ``Workspace`` whose :data:`PROGRAM` links exactly ``resolved``, and nothing else.

    Only the graph matters here: the dialect reads which crates the program links and nothing
    about the files on disk."""
    packages = tuple(_registry(name) for name in resolved)
    return Workspace(
        root=Path("/nonexistent"),
        target_directory=Path("/nonexistent/target"),
        members=(PROGRAM,),
        packages=(PROGRAM, *packages),
        links={PROGRAM: packages},
    )


@pytest.fixture
def split() -> PathDialect:
    """The dialect a post-split target gets."""
    return dialect_for(_workspace("solana-program", *SPLIT_CRATES), PROGRAM, SOLANA_V2)


@pytest.fixture
def monolithic() -> PathDialect:
    """The dialect a 1.18 target gets, where the canonical paths are already the right ones."""
    return dialect_for(_workspace("solana-program"), PROGRAM, SOLANA_V1_18)


# ---------------------------------------------------------------------------------------------
# rewriting


@pytest.mark.parametrize(
    ("canonical", "expected"),
    [
        (
            "^solana_program::account_info::AccountInfo::lamports$",
            "^solana_account_info::AccountInfo::lamports$",
        ),
        (
            "^solana_program::pubkey::Pubkey::find_program_address$",
            "^solana_pubkey::Pubkey::find_program_address$",
        ),
        (
            "^<solana_program::program_error::ProgramError as core::convert::From<u64>>::from$",
            "^<solana_program_error::ProgramError as core::convert::From<u64>>::from$",
        ),
        ("^solana_program::system_program::id$", "^solana_sdk_ids::system_program::id$"),
        ("^solana_program::incinerator::check_id$", "^solana_sdk_ids::incinerator::check_id$"),
        ("^solana_program::rent::Rent::minimum_balance$", "^solana_rent::Rent::minimum_balance$"),
        # Three concepts in one pattern, which is why aliases are substrings rather than prefixes.
        (
            "^solana_program::sysvar::rent::<impl solana_program::sysvar::Sysvar for "
            "solana_program::rent::Rent>::get$",
            "^solana_sysvar::rent::<impl solana_sysvar::Sysvar for solana_rent::Rent>::get$",
        ),
    ],
)
def test_a_renamed_concept_is_spelled_as_the_defining_crate(
    split: PathDialect, canonical: str, expected: str
) -> None:
    assert split.spellings(canonical) == (expected,)


def test_a_symbol_that_survived_the_split_is_left_alone(split: PathDialect) -> None:
    """``solana-program`` is a partial facade. ``invoke``, ``invoke_signed``,
    ``set_return_data``, and ``get_stack_height`` are still real functions there, and a target's
    symbol table lists them under the canonical spelling."""
    for pattern in (
        "^solana_program::program::invoke$",
        "^solana_program::program::invoke_signed$",
        "^solana_program::program::set_return_data$",
        "^solana_program::instruction::get_stack_height$",
    ):
        assert split.spellings(pattern) == (pattern,)


def test_a_concept_on_both_sides_of_the_split_is_emitted_under_both_spellings(
    split: PathDialect,
) -> None:
    """``solana-program`` kept its own ``invoke_signed_unchecked``. The one on the call path is
    ``solana-cpi``'s. A summary of only one of them leaves the other fully analyzed."""
    assert split.spellings("^solana_program::program::invoke_signed_unchecked$") == (
        "^solana_program::program::invoke_signed_unchecked$",
        "^solana_cpi::invoke_signed_unchecked$",
    )


def test_a_symbol_level_alias_beats_the_module_it_sits_inside() -> None:
    """Longest canonical wins. The module gets one answer, and the symbol that disagrees with it
    gets another. Shortest-first would apply the module's answer and leave the specific alias
    with nothing to match."""
    dialect = PathDialect(
        (
            PathAlias("solana_program::program", ("wholesale",)),
            PathAlias("solana_program::program::invoke_signed_unchecked", ("just_this_one",)),
        )
    )
    assert dialect.spellings("^solana_program::program::invoke_signed_unchecked$") == (
        "^just_this_one$",
    )
    assert dialect.spellings("^solana_program::program::invoke$") == ("^wholesale::invoke$",)


# ---------------------------------------------------------------------------------------------
# the blanket


def test_the_blanket_stays_on_the_monolith(split: PathDialect) -> None:
    """``^solana_program::.*$`` is not respelled for the split crates, so they are analyzed.

    A non-inlined function is external: it returns an arbitrary value and writes nothing. Widened,
    the blanket made ``Sysvar::from_account_info`` return through memory and never succeed, and made
    ``solana_stake_interface``'s authorization and stake math oracles.
    """
    blanket = "^solana_program::.*$"
    assert split.spellings(blanket) == (blanket,)


def test_a_path_that_merely_starts_with_the_split_crate_is_not_widened(
    split: PathDialect,
) -> None:
    """``^solana_program::instruction::get_stack_height$`` names one function; widening it would
    point a directive at symbols that do not exist. The literal ``.*`` is what tells the two
    apart."""
    pattern = "^solana_program::instruction::get_stack_height$"
    assert split.spellings(pattern) == (pattern,)


# ---------------------------------------------------------------------------------------------
# what a target that predates the split gets


def test_a_target_without_the_split_crates_keeps_the_canonical_spelling(
    monolithic: PathDialect,
) -> None:
    """An alias names a crate; if the target does not resolve it, the alias is not merely useless
    but wrong — on 1.18 the canonical path is the real one. Dropping unresolvable spellings is what
    lets the aliases be declared unconditionally against the newest generation."""
    for pattern in (
        "^solana_program::account_info::AccountInfo::lamports$",
        "^solana_program::pubkey::Pubkey::find_program_address$",
        "^solana_program::rent::Rent::minimum_balance$",
    ):
        assert monolithic.spellings(pattern) == (pattern,)


def test_a_chain_with_no_split_gets_a_dialect_that_changes_nothing() -> None:
    dialect = dialect_for(_workspace("soroban-sdk"), PROGRAM, SOROBAN)
    assert dialect.aliases == ()
    assert dialect.spellings("^soroban_sdk::Env::storage$") == ("^soroban_sdk::Env::storage$",)


# ---------------------------------------------------------------------------------------------
# rendering a whole file


def test_rendering_preserves_comments_blank_lines_and_attributes(split: PathDialect) -> None:
    source = (
        "; a comment\n"
        "\n"
        "#[inline(never)] ^core::.*$\n"
        "#[inline] ^solana_program::account_info::AccountInfo::lamports$\n"
    )
    assert split.render(source) == (
        "; a comment\n"
        "\n"
        "#[inline(never)] ^core::.*$\n"
        "#[inline] ^solana_account_info::AccountInfo::lamports$\n"
    )


def test_a_fanned_out_summary_carries_its_whole_annotation_block(split: PathDialect) -> None:
    """A points-to summary's ``#[type(...)]`` lines *precede* its pattern, so a second spelling that
    did not repeat them would be a pattern with no summary attached — silently no longer a
    summary."""
    source = (
        ";; a summary\n"
        "#[type((*i32)(r1+0):num)]\n"
        "^solana_program::program::invoke_signed_unchecked$\n"
    )
    assert split.render(source) == (
        ";; a summary\n"
        "#[type((*i32)(r1+0):num)]\n"
        "^solana_program::program::invoke_signed_unchecked$\n"
        "\n"
        "#[type((*i32)(r1+0):num)]\n"
        "^solana_cpi::invoke_signed_unchecked$\n"
    )


def test_a_fanned_out_forced_summary_stays_forced(split: PathDialect) -> None:
    """``#[force]`` is part of the annotation block. Left behind, the second spelling's summary
    would not apply wherever the Prover inlines the function."""
    source = (
        "#[force]\n#[reads_only]\n#[type(r0:num)]\n"
        "^solana_program::program::invoke_signed_unchecked$\n"
    )
    assert split.render(source) == (
        "#[force]\n"
        "#[reads_only]\n"
        "#[type(r0:num)]\n"
        "^solana_program::program::invoke_signed_unchecked$\n"
        "\n"
        "#[force]\n"
        "#[reads_only]\n"
        "#[type(r0:num)]\n"
        "^solana_cpi::invoke_signed_unchecked$\n"
    )


def test_rendering_twice_is_not_claimed_and_is_not_reachable(split: PathDialect) -> None:
    """Rendering rendered output is not the identity. The alias for a symbol that exists on both
    sides of the split lists the canonical spelling as one of its own replacements, so a second
    pass fans that copy out again.

    Callers render from the starting layer. :func:`starting_env` re-reads ``envs/`` on each
    call. This checks that a second pass would duplicate the line, so a caller that starts
    feeding rendered text back in fails here.
    """
    summaries = starting_env("cvlr_summaries_core.txt", split)
    assert summaries.count("^solana_cpi::invoke_signed_unchecked$") == 1
    assert split.render(summaries).count("^solana_cpi::invoke_signed_unchecked$") == 2


def test_recomposing_a_composite_is_stable(split: PathDialect) -> None:
    """The composite is built from the starting layers every time, so composing twice gives the
    same file."""
    once = compose_env(INLINING, dialect=split)
    assert compose_env(INLINING, dialect=split) == once


def test_the_starting_files_are_returned_verbatim_without_a_dialect() -> None:
    """`starting_env` answers "what is stored", so without a dialect it changes nothing."""
    for name in STARTING_ENVS:
        assert starting_env(name) == (ENV_DIR / name).read_text()


def test_an_empty_dialect_is_the_identity() -> None:
    for name in STARTING_ENVS:
        assert PathDialect().render((ENV_DIR / name).read_text()) == (ENV_DIR / name).read_text()


# ---------------------------------------------------------------------------------------------
# keeping the aliases honest as the starting layers change


def test_every_declared_alias_still_names_something_in_the_starting_files() -> None:
    """An alias is written against a starting layer. After that layer changes, one whose canonical
    path no longer appears anywhere is dead weight that reads like coverage — and the failure mode it is
    supposed to prevent is itself silent, so nothing else would notice."""
    starting = "\n".join((ENV_DIR / name).read_text() for name in STARTING_ENVS)
    for alias in SOLANA_V2.platform.path_aliases:
        canonical = alias.canonical
        assert canonical in starting, (
            f"{canonical} is aliased but appears in none of the starting tuning files; either "
            f"the directive was removed or the alias was written against a stale file"
        )


# ---------------------------------------------------------------------------------------------
# pinned against a real binary


#: Demangled symbols from a real Anchor program built for SBF — the evidence the alias table was
#: derived from. Checked in because it is the only thing that can catch an alias being *wrong*: every
#: other test here can only catch one being stale, and a wrong alias is just as silent.
SYMBOLS_FIXTURE = Path(__file__).parent / "data" / "vault_sbf_symbols.txt"


def _measured_symbols() -> tuple[str, ...]:
    return tuple(
        line.strip()
        for line in SYMBOLS_FIXTURE.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    )


def test_every_alias_rewrites_to_a_path_the_binary_actually_defines(split: PathDialect) -> None:
    """The alias table was read off this symbol table. ``solana-program`` is a partial facade:
    some symbols moved and some did not, so an alias is per symbol.

    An alias is skipped when the fixture has no symbol under either spelling. The program does
    not exercise that concept. Those are checked by the starting-file test above.
    """
    symbols = _measured_symbols()
    unexercised: list[str] = []
    for alias in SOLANA_V2.platform.path_aliases:
        spellings = (alias.canonical, *alias.actual)
        if not any(sp in s for s in symbols for sp in spellings):
            unexercised.append(alias.canonical)
            continue
        assert any(a in s for s in symbols for a in alias.actual), (
            f"{alias.canonical} is exercised by the binary but none of its aliases "
            f"{alias.actual} names a path it defines — the alias names the wrong crate"
        )
    # Stated rather than asserted away: these are the concepts a lamports vault does not touch, and
    # the list changing is a signal about the fixture, not a failure.
    assert unexercised == [
        "solana_program::program_pack",
        "solana_program::clock",
        "solana_program::hash",
        "solana_program::system_program",
        "solana_program::incinerator",
    ]


def test_the_dialect_measurably_restores_coverage_and_costs_none(split: PathDialect) -> None:
    """Two counts against a real binary, because each misses what the other catches.

    Directives that match something: the Anchor error conversion is already inside
    ``^.*anchor_lang.*$``, so changing its ``#[inline]`` changes how that symbol is treated
    without changing whether anything reaches it. Symbols reached: a rewrite can double a
    directive and address no more of the binary, or revive directives while dropping a symbol.
    Only the symbol set shows a dropped symbol.
    """
    import re

    symbols = _measured_symbols()

    def stats(text: str) -> tuple[int, set[str]]:
        live, reached = 0, set()
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith(";") or s.startswith("#[type(") or s == "#[reads_only]":
                continue
            pattern = re.sub(r"^#\[inline(?:\(never\))?\]\s*", "", s).strip()
            hits = {x for x in symbols if re.search(pattern, x)}
            if hits:
                live += 1
                reached |= hits
        return live, reached

    for name, directives, coverage in (
        ("cvlr_inlining_core.txt", (4, 14), (6, 16)),
        ("cvlr_inlining_anchor.txt", (12, 13), (24, 24)),
        ("cvlr_summaries_core.txt", (3, 6), (3, 4)),
    ):
        (lb, cb), (la, ca) = stats(starting_env(name)), stats(starting_env(name, split))
        assert (lb, la) == directives, f"{name} directives: {lb} -> {la}"
        assert (len(cb), len(ca)) == coverage, f"{name} symbols: {len(cb)} -> {len(ca)}"
        assert cb <= ca, f"{name} lost coverage of {sorted(cb - ca)}"


def test_a_unit_layer_goes_before_the_starting_layers() -> None:
    layer = "#[inline] ^prog::handler$\n"
    header, found, starting = compose_env(INLINING, unit_layer=layer).partition(layer)
    assert found
    assert header + starting == compose_env(INLINING)


# ---------------------------------------------------------------------------------------------
# ProgramError::from is inlined


def test_program_error_from_is_inlined_in_the_composite() -> None:
    """Left opaque with no summary, ``ProgramError::from`` havocs the ``Result`` discriminant a
    handler returns, and ``res.is_err()`` cannot be proved.
    """
    composite = compose_env(INLINING)
    from_u64 = [ln for ln in composite.splitlines() if "From<u64>>::from$" in ln and ln.startswith("#[")]
    assert from_u64 == [
        "#[inline] ^<solana_program::program_error::ProgramError as core::convert::From<u64>>::from$"
    ]


def test_program_error_from_is_inlined_under_the_dialect(split: PathDialect) -> None:
    """It has to hold in the spelling that matches. The starting layer names
    ``solana_program::program_error::``, which matches nothing on a post-split target. The rewrite
    to ``solana_program_error::`` is what makes the directive apply, so an ``inline(never)`` there
    would take effect."""
    composite = compose_env(INLINING, dialect=split)
    assert (
        "#[inline] ^<solana_program_error::ProgramError as core::convert::From<u64>>::from$"
        in composite
    )
    assert "#[inline(never)] ^<solana_program_error::ProgramError" not in composite


#: Stake's ``main`` on SDK 3. It links no ``solana-program``. The SDK 3 aliases were measured from
#: this file.
SDK3_SYMBOLS_FIXTURE = Path(__file__).parent / "data" / "stake_sdk3_sbf_symbols.txt"


def _sdk3_symbols() -> tuple[str, ...]:
    return tuple(
        line.strip()
        for line in SDK3_SYMBOLS_FIXTURE.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    )


def test_every_sdk3_alias_the_binary_exercises_names_a_path_it_defines() -> None:
    """On SDK 3 the canonical spelling does not appear in the binary, so an alias is exercised when
    its target spelling does. The aliases this binary never mentions are listed here."""
    symbols = _sdk3_symbols()
    unexercised = [
        alias.canonical
        for alias in SOLANA_V3.platform.path_aliases
        if not any(a in s for s in symbols for a in alias.actual)
    ]
    assert unexercised == [
        "solana_program::program_pack",
        "solana_program::hash",
        "solana_program::system_program",
        "solana_program::incinerator",
        "solana_program::program::invoke_signed_unchecked",
        "solana_program::instruction::get_stack_height",
        "solana_program::poseidon",
        # Stake is not an Anchor program. The Anchor 1.x fixture below exercises it.
        "anchor_lang::error::",
    ]


def test_the_sdk3_dialect_reaches_the_sysvar_reads_and_cpi_the_program_calls() -> None:
    """The tuning files spell these `solana_program::`, and the program has no such crate, so a
    directive matches only after the dialect rewrites it."""
    import re

    symbols = _sdk3_symbols()

    def reached(text: str) -> set[str]:
        hits: set[str] = set()
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith(";") or s.startswith("#[type(") or s == "#[reads_only]":
                continue
            pattern = re.sub(r"^#\[inline(?:\(never\))?\]\s*", "", s).strip()
            hits |= {x for x in symbols if re.search(pattern, x)}
        return hits

    calls = {
        "solana_sysvar::clock::<impl solana_sysvar::Sysvar for solana_clock::Clock>::get",
        "solana_sysvar::rent::<impl solana_sysvar::Sysvar for solana_rent::Rent>::get",
        "solana_cpi::set_return_data",
    }
    v3 = PathDialect(SOLANA_V3.platform.path_aliases)
    assert not calls & reached(starting_env("cvlr_inlining_core.txt"))
    assert calls <= reached(starting_env("cvlr_inlining_core.txt", v3))


#: A 1.18 program. Its one rule calls each platform function the tuning files name.
V1_18_SYMBOLS_FIXTURE = Path(__file__).parent / "data" / "solana_1_18_sbf_symbols.txt"


def test_the_starting_files_address_1_18_symbols_as_spelled(monolithic: PathDialect) -> None:
    """1.18 uses the starting spelling, so it has no aliases. Each platform function this binary
    links has a directive that names it. The `fmt` impls are matched only by a blanket."""
    import re

    symbols = [
        line.strip()
        for line in V1_18_SYMBOLS_FIXTURE.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    blankets = {r"^solana_program::.*$", r"^.*::fmt$"}
    patterns = [
        pattern
        for name in ("cvlr_inlining_core.txt", "cvlr_summaries_core.txt")
        for line in starting_env(name, monolithic).splitlines()
        if (s := line.strip()) and not s.startswith((";", "#[type("))
        if (pattern := re.sub(r"^#\[inline(?:\(never\))?\]\s*", "", s).strip()) not in blankets
    ]
    assert monolithic.aliases == ()
    unnamed = [s for s in symbols if not any(re.search(p, s) for p in patterns)]
    assert unnamed == [
        "<solana_program::program_error::ProgramError as core::fmt::Debug>::fmt",
        "<solana_program::pubkey::PubkeyError as core::fmt::Debug>::fmt",
    ]


# ---------------------------------------------------------------------------------------------
# Anchor's error crate


#: An Anchor 1.1.0+ program. `anchor_lang::error` is the `anchor-lang-error` crate.
ANCHOR_1_2_1_SYMBOLS_FIXTURE = Path(__file__).parent / "data" / "anchor_1_2_1_sbf_symbols.txt"

ERROR_CODE_FROM = "<anchor_lang_error::Error as core::convert::From<anchor_lang_error::ErrorCode>>::from"


def _inlined_by_a_specific_directive(text: str, symbol: str) -> bool:
    """Whether an ``#[inline]`` directive other than a blanket matches ``symbol``. The anchor
    blanket ``^.*anchor_lang.*$`` is ``#[inline(never)]``, so it never counts."""
    import re

    return any(
        re.search(line.removeprefix("#[inline]").strip(), symbol)
        for line in (raw.strip() for raw in text.splitlines())
        if line.startswith("#[inline] ")
    )


def test_the_rent_check_after_an_init_is_inlined_on_1_18(monolithic: PathDialect) -> None:
    """Anchor's `init` ends with this check. Left to the `solana_program` blanket it is external, and
    the Prover lets it overwrite the new account's data length."""
    assert _inlined_by_a_specific_directive(
        compose_env(INLINING, dialect=monolithic), "solana_program::rent::Rent::is_exempt"
    )


def test_anchor_1_1_error_conversions_are_spelled_as_the_error_crate() -> None:
    dialect = dialect_for(_workspace(*SPLIT_CRATES, "anchor-lang-error"), PROGRAM, SOLANA_V3)
    assert dialect.spellings(
        "^<anchor_lang::error::Error as core::convert::From<anchor_lang::error::ErrorCode>>::from$"
    ) == (f"^{ERROR_CODE_FROM}$",)


def test_anchor_1_0_keeps_the_canonical_error_spelling() -> None:
    """On SDK 3, Anchor 1.0.x still spells its errors as ``anchor_lang``."""
    dialect = dialect_for(_workspace(*SPLIT_CRATES), PROGRAM, SOLANA_V3)
    pattern = "^<anchor_lang::error::Error as core::convert::From<anchor_lang::error::AnchorError>>::from$"
    assert dialect.spellings(pattern) == (pattern,)


def test_an_error_crate_the_program_does_not_link_keeps_the_canonical_spelling() -> None:
    """A sibling member or a dev-dependency resolving ``anchor-lang-error`` is not in the 1.0
    program, so its error paths stay in ``anchor_lang``."""
    workspace = _workspace(*SPLIT_CRATES)
    sibling = Workspace(
        root=workspace.root,
        target_directory=workspace.target_directory,
        members=workspace.members,
        packages=(*workspace.packages, _registry("anchor-lang-error")),
        links=workspace.links,
    )
    dialect = dialect_for(sibling, PROGRAM, SOLANA_V3)
    pattern = "^<anchor_lang::error::Error as core::convert::From<anchor_lang::error::AnchorError>>::from$"
    assert dialect.spellings(pattern) == (pattern,)


def test_the_anchor_1_1_dialect_inlines_the_error_conversion_the_program_calls() -> None:
    """Measured: left to the blanket, this conversion on ``Signer::try_from``'s error path is opaque,
    and ``signer.key()`` in the handler fails with [3003]."""
    symbols = [
        line.strip()
        for line in ANCHOR_1_2_1_SYMBOLS_FIXTURE.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert ERROR_CODE_FROM in symbols
    dialect = dialect_for(_workspace(*SPLIT_CRATES, "anchor-lang-error"), PROGRAM, SOLANA_V3)
    assert not _inlined_by_a_specific_directive(compose_env(INLINING), ERROR_CODE_FROM)
    assert _inlined_by_a_specific_directive(compose_env(INLINING, dialect=dialect), ERROR_CODE_FROM)


# ---------------------------------------------------------------------------------------------
# Anchor's account validation is inlined however the Prover numbers it


@pytest.mark.parametrize("suffix", ["", "_0", "_2"])
def test_a_numbered_try_accounts_is_inlined(suffix: str) -> None:
    """A generic impl monomorphized more than once is numbered by the Prover, and the bare name is
    then not a symbol. The lending benchmark's ``AccountLoader`` validation came back external as
    ``try_accounts_0`` to ``_2``, which left every handler-level rule on it vacuous.
    """
    symbol = (
        "<anchor_lang::accounts::account_loader::AccountLoader<T> as anchor_lang::Accounts<B>>"
        "::try_accounts" + suffix
    )
    inlines = [
        ln.removeprefix("#[inline]").strip()
        for ln in starting_env("cvlr_inlining_anchor.txt").splitlines()
        if ln.startswith("#[inline] ")
    ]
    assert any(re.search(pattern, symbol) for pattern in inlines)


@pytest.mark.parametrize("account_info", ["solana_program::account_info", "solana_account_info"])
def test_the_account_info_try_accounts_is_inlined(account_info: str) -> None:
    """Anchor implements `Accounts` for `AccountInfo`, a foreign type, so the name demangles as
    `<impl ... for ...>`. Left external, the account slice pointer it advances came back arbitrary,
    and every later field's validation failed a generated overflow assert on it."""
    symbol = (
        "anchor_lang::accounts::account_info::<impl anchor_lang::Accounts<B> for "
        f"{account_info}::AccountInfo>::try_accounts"
    )
    assert _inlined_by_a_specific_directive(starting_env("cvlr_inlining_anchor.txt"), symbol)


# ---------------------------------------------------------------------------------------------
# Anchor conversions that return their Result through memory are inlined

#: As the binary of CERT-10197 spells them. It is a post-split program.
PROGRAM_TRY_FROM = (
    "<anchor_lang::accounts::program::Program<T> as "
    "core::convert::TryFrom<&solana_account_info::AccountInfo>>::try_from"
)
INTERFACE_TRY_FROM = (
    "<anchor_lang::accounts::interface::Interface<T> as "
    "core::convert::TryFrom<&solana_account_info::AccountInfo>>::try_from"
)
#: The blanket impl for every ``T: Ids``, which ``Interface<T>::try_from`` calls.
CHECK_ID = "<T as anchor_lang::CheckId>::check_id"
SYSTEM_ACCOUNT_TRY_FROM = "anchor_lang::accounts::system_account::SystemAccount::try_from"

CONVERSIONS = [PROGRAM_TRY_FROM, INTERFACE_TRY_FROM, CHECK_ID, SYSTEM_ACCOUNT_TRY_FROM]
#: The conversions whose names have no platform path, so no dialect respells them.
PLATFORM_FREE = {CHECK_ID, SYSTEM_ACCOUNT_TRY_FROM}


def test_the_interface_conversion_is_inlined_in_the_composite() -> None:
    """Measured in CERT-10197: left to the blanket, ``Interface<T>::try_from`` is opaque, the
    ``Result`` it returns through memory is not written, and a harness that assumes ``Ok`` has no
    feasible path. ``check_id`` is a separate function in that binary too.
    """
    composite = compose_env(INLINING)
    interface = [ln for ln in composite.splitlines() if "interface::Interface<T>" in ln]
    assert interface == [
        "#[inline] ^<anchor_lang::accounts::interface::Interface<T> as "
        r"core::convert::TryFrom<&solana_program::account_info::AccountInfo>>::try_from(_\d+)?$"
    ]
    assert r"#[inline] ^<.+ as anchor_lang::CheckId>::check_id(_\d+)?$" in composite.splitlines()


def test_the_system_account_conversion_is_inlined_in_the_composite() -> None:
    """Anchor marks ``SystemAccount::try_from`` ``#[inline(never)]``, so it is a call in every
    binary, as it is in that of CERT-10197. Its ``Result`` is returned through memory as well."""
    composite = compose_env(INLINING)
    assert (
        r"#[inline] ^anchor_lang::accounts::system_account::SystemAccount::try_from(_\d+)?$"
        in composite.splitlines()
    )


@pytest.mark.parametrize("symbol", CONVERSIONS)
def test_an_anchor_conversion_is_inlined_under_the_dialect(split: PathDialect, symbol: str) -> None:
    """The starting layer names ``solana_program::account_info::``, which a post-split binary does
    not have. A name with no platform path matches in either spelling."""
    assert _inlined_by_a_specific_directive(compose_env(INLINING, dialect=split), symbol)
    assert _inlined_by_a_specific_directive(compose_env(INLINING), symbol) == (
        symbol in PLATFORM_FREE
    )


@pytest.mark.parametrize("symbol", CONVERSIONS)
def test_every_instantiation_of_an_anchor_conversion_is_inlined(
    split: PathDialect, symbol: str
) -> None:
    """All instantiations of a generic have one demangled name, as do the copies of a function of a
    crate linked twice. The prover names them ``try_from_0``, ``try_from_1`` and so on, and a
    directive that ends in ``try_from$`` matches none of them."""
    composite = compose_env(INLINING, dialect=split)
    renamed = as_the_prover_names([symbol, symbol, symbol])
    assert renamed == {f"{symbol}_0", f"{symbol}_1", f"{symbol}_2"}
    for name in sorted(renamed):
        assert _inlined_by_a_specific_directive(composite, name), name
