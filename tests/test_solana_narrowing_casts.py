"""The scan of a Solana program's source for `as` conversions to narrow integers, and the property
prompt that lists what it finds.

A truncating `as` loses a value silently. The extractor is handed the sites so it can ask of each whether
a reachable value exceeds the target type."""

from pathlib import Path

import composer
from composer.pipeline.ecosystem import SOLANA, _render_solana_property_prompt
from composer.spec.context import MainTarget
from composer.spec.solana.model import (
    ProgramComponent,
    SolanaApplication,
    SolanaComponentInstance,
    SolanaInstruction,
    SolanaProgram,
)
from composer.spec.solana.narrowing import MAX_SITES, scan_narrowing_casts
from composer.spec.types import ProgramName, RustIdentifier, SourceIdentifier


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _codes(root: Path) -> list[str]:
    return [s.code for s in scan_narrowing_casts(root / "src", root).sites]


def test_a_cast_of_a_computed_value_is_listed_with_its_place(tmp_path: Path):
    _write(tmp_path, "src/state/market.rs", "fn f(slot: u32) {\n    o.set_spread(slot as u16);\n}\n")

    (site,) = scan_narrowing_casts(tmp_path / "src", tmp_path).sites

    assert (site.path, site.line, site.target) == ("src/state/market.rs", 2, "u16")
    assert site.code == "o.set_spread(slot as u16);"


def test_casts_that_keep_every_value_are_left_out(tmp_path: Path):
    _write(
        tmp_path,
        "src/lib.rs",
        "let a = 7 as u8;\n"
        "let b = 0xff_u64 as u8;\n"
        "let c = true as u8;\n"
        "let d = BLOCK_SIZE as u32;\n"
        "let e = Kind::Order as u8;\n"
        "let f = u16::MAX as u32;\n"
        "let g = crate::consts::MAX_SEATS as u16;\n",
    )

    assert _codes(tmp_path) == []


def test_an_expression_is_listed_at_each_site(tmp_path: Path):
    _write(tmp_path, "src/lib.rs", "let n = (v.len() + 1) as u32;\nlet m = (v.len() + 1) as u32;\n")

    assert len(_codes(tmp_path)) == 2


def test_the_same_cast_at_many_sites_is_listed_once_with_a_count(tmp_path: Path):
    for name in ("a", "b", "c"):
        _write(tmp_path, f"src/handlers/{name}.rs", "seeds(market.bump_seed as u8);\n")

    (site,) = scan_narrowing_casts(tmp_path / "src", tmp_path).sites

    assert site.path == "src/handlers/a.rs"
    assert site.repeats == 2


def test_test_code_and_comments_are_not_scanned(tmp_path: Path):
    _write(
        tmp_path,
        "src/lib.rs",
        "// x as u16 in a comment\nfn f() {}\n#[cfg(test)]\nmod tests {\n    let y = z as u8;\n}\n",
    )
    _write(tmp_path, "src/tests/helpers.rs", "let y = z as u8;\n")
    _write(tmp_path, "src/certora/spec.rs", "let y = z as u8;\n")

    assert _codes(tmp_path) == []


def test_a_missing_source_tree_has_no_sites(tmp_path: Path):
    found = scan_narrowing_casts(tmp_path / "absent", tmp_path)

    assert found.sites == [] and found.omitted == 0


def test_past_the_cap_the_scan_counts_what_it_left_out(tmp_path: Path):
    lines = "".join(f"let x = (v{i} + 1) as u8;\n" for i in range(MAX_SITES + 5))
    _write(tmp_path, "src/lib.rs", lines)

    found = scan_narrowing_casts(tmp_path / "src", tmp_path)

    assert len(found.sites) == MAX_SITES and found.omitted == 5


def _app() -> SolanaApplication:
    program = SolanaProgram(
        name=ProgramName("Market"),
        program_identifier=RustIdentifier("market"),
        description="An order book.",
        instructions=[
            SolanaInstruction(
                name="place", description="Places an order.", accounts=[], args=[], requirements=[]
            )
        ],
        components=[
            ProgramComponent(
                name="Orders",
                description="Order placement.",
                instructions=["place"],
                account_types=[],
                interactions=[],
                requirements=[],
            )
        ],
    )
    return SolanaApplication(
        application_type="Order book", description="An order book.", components=[program]
    )


def _prompt(project_root: Path) -> str:
    main = SOLANA.locate_main(
        _app(),
        MainTarget(SourceIdentifier("market"), "programs/market/src/lib.rs"),
        project_root,
    )
    (unit,) = SOLANA.units(main)
    assert isinstance(unit, SolanaComponentInstance)
    return _render_solana_property_prompt(unit, "existing", [])


def test_the_property_prompt_lists_the_program_casts_with_paths_from_the_project_root(
    tmp_path: Path,
):
    _write(tmp_path, "programs/market/src/state.rs", "o.set_spread(slot as u16);\n")

    prompt = _prompt(tmp_path)

    assert "## Narrowing conversions in the program" in prompt
    assert "`programs/market/src/state.rs:1` → `u16`" in prompt


def test_a_program_without_narrowing_casts_gets_no_section(tmp_path: Path):
    _write(tmp_path, "programs/market/src/lib.rs", "fn f() {}\n")

    assert "## Narrowing conversions in the program" not in _prompt(tmp_path)


def test_a_source_linked_from_outside_the_project_is_not_read(tmp_path: Path):
    _write(tmp_path, "elsewhere/secret.rs", "let y = z as u8;\n")
    project = tmp_path / "project"
    _write(project, "src/lib.rs", "fn f() {}\n")
    (project / "src" / "linked.rs").symlink_to(tmp_path / "elsewhere" / "secret.rs")

    assert _codes(project) == []


def test_what_only_the_extractor_needs_stays_out_of_the_shared_context(tmp_path: Path):
    """The author and the judge render the component context too, and have a fixed list of
    properties to work from."""
    context = (Path(composer.__file__).parent / "templates/solana/component_context.j2").read_text()

    assert "narrowing_casts" not in context
    assert "State such a property once" not in context
