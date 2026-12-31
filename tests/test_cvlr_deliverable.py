"""Each unit's deliverables: a directory with a patch of that unit's tree alone and the files the
patch adds, and its conf beside the other units'."""

import dataclasses
import json
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace

import pytest

from composer.pipeline.ptypes import Curtailed, Delivered, GaveUp
from composer.spec.cvlr.baseline import (
    BASELINE_FILE,
    ProjectSources,
    record_written,
    source_files,
    update_baseline,
)
from composer.spec.cvlr.conf import PLATFORM_TOOLS_VERSION, OptimisticLoop, TunableConf
from composer.spec.cvlr.deliverable import (
    COMPONENTS_DIR,
    CONFS_DIR,
    FILES_DIR,
    StaleEdit,
    UndeliverableEdit,
    UnitTree,
    clear_components,
    program_sources,
    source_digest,
    write_unit,
)
from composer.spec.cvlr.harness import GeneratedHarness, HarnessModule
from composer.spec.cvlr.scaffold import ENVS_DIR
from composer.spec.cvlr.tuning import SummaryDirective
from composer.spec.source.munge.edit_store import AppliedEdit

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

_CARGO = '[package]\nname = "p"\n'
#: How the scaffold marks a line it added to a manifest.
_NOTE = " # added by AutoProver"
_SCAFFOLDED_CARGO = (
    f"{_CARGO}\n[features]\ncertora = []\n"
    f"certora_unit_vault = []{_NOTE}\ncertora_unit_fees = []{_NOTE}\n"
)
_LIB = 'fn f() {}\n#[cfg(feature = "certora")]\nmod certora;\n'


def _project(root: Path) -> Path:
    (root / "src").mkdir(parents=True)
    (root / "Cargo.toml").write_text(_CARGO)
    (root / "Cargo.lock").write_text("# lock v1\n")
    (root / "src" / "lib.rs").write_text("fn f() {}\n")
    (root / "src" / "processor.rs").write_text("fn process() {}\n")
    return root


def _scaffold(root: Path) -> None:
    """What a run leaves in the project: the scaffold and every unit's declarations, the modules of
    the units delivered so far, and output that is not source."""
    (root / "Cargo.toml").write_text(_SCAFFOLDED_CARGO)
    (root / "Cargo.lock").write_text("# lock v2\n")
    (root / "src" / "lib.rs").write_text(_LIB)
    specs = root / "src" / "certora" / "specs"
    specs.mkdir(parents=True, exist_ok=True)
    (root / "src" / "certora" / "mod.rs").write_text("pub mod specs;\n")
    (specs / "mod.rs").write_text("pub mod fees;\npub mod vault;\n")
    (specs / "fees.rs").write_text("// fees rules\n")
    (specs / "vault.rs").write_text("// vault rules, as written\n")
    (specs / "cut.rs.unverified").write_text("// cut draft\n")
    envs = root / ENVS_DIR
    envs.mkdir(parents=True, exist_ok=True)
    (envs / "cvlr_summaries.txt").write_text(";; package\n")
    (root / "target").mkdir(exist_ok=True)
    (root / "target" / "out.txt").write_text("built\n")
    (root / "certora" / "cvlr" / "reports").mkdir(parents=True, exist_ok=True)
    (root / "certora" / "cvlr" / "reports" / "report.json").write_text("{}\n")


_HARNESSES = [
    f"src/certora/specs/{module}.rs{suffix}"
    for module in ("vault", "fees", "cut")
    for suffix in ("", ".unverified")
]


def _run(root: Path) -> ProjectSources:
    """A run up to where its units start: it scaffolds the project and declares the units."""
    update_baseline(root)
    _scaffold(root)
    return record_written(root, harnesses=_HARNESSES)


def _edited_from(sources: ProjectSources, edits: Iterable[str]) -> dict[str, str | None]:
    """What the editor records for ``edits`` it makes in the run that has ``sources``."""
    before = program_sources(sources.scaffolded, manifest="Cargo.toml")
    return {path: source_digest(before, path) for path in edits}


def _tree(
    sources: ProjectSources, own_module: str, *, edits: dict[str, str] | None = None
) -> UnitTree:
    return UnitTree(
        own={
            f"src/certora/specs/{own_module}.rs": f"// {own_module} rules\n",
            "src/certora/specs/mod.rs": f"pub mod {own_module};\n",
            f"src/certora/envs/cvlr_summaries_{own_module}.txt": f";; {own_module}\n",
        },
        edits=edits or {},
        edited_from=_edited_from(sources, edits or {}),
        manifest="Cargo.toml",
        feature=HarnessModule(own_module).feature,
    )


_VAULT_EDITS = {
    "Cargo.toml": _SCAFFOLDED_CARGO.replace(
        "certora_unit_vault = []", 'certora_unit_vault = ["dep"]'
    ),
    "src/processor.rs": '#[cfg(feature = "certora_unit_vault")]\nfn process() {}\n',
}


def _added(patch: str) -> set[str]:
    return {line[len("+++ b/"):] for line in patch.splitlines() if line.startswith("+++ b/")}


def test_a_unit_tree_has_its_own_harness_and_no_other_units(tmp_path):
    """Other units' modules, drafts, summaries and features are out. The edits are in, the manifest
    edit included, and the features are withdrawn from it too."""
    root = _project(tmp_path / "proj")
    sources = _run(root)

    written = write_unit(root, "vault", sources, _tree(sources, "vault", edits=_VAULT_EDITS), None)

    patch = (root / written.patch).read_text()
    assert _added(patch) == {
        "Cargo.toml",
        "src/lib.rs",
        "src/processor.rs",
        "src/certora/mod.rs",
        "src/certora/specs/mod.rs",
        "src/certora/specs/vault.rs",
        "src/certora/envs/cvlr_summaries.txt",
        "src/certora/envs/cvlr_summaries_vault.txt",
    }
    assert 'certora_unit_vault = ["dep"]' in patch
    assert "certora_unit_fees" not in patch
    assert "// vault rules\n" in patch and "as written" not in patch
    assert "lock v2" not in patch


def test_the_files_a_patch_adds_are_copied_beside_it_and_edits_are_not(tmp_path):
    root = _project(tmp_path / "proj")
    sources = _run(root)

    write_unit(root, "fees", sources, _tree(sources, "fees"), None)

    files = root / COMPONENTS_DIR / "fees" / FILES_DIR
    copied = sorted(p.relative_to(files).as_posix() for p in files.rglob("*") if p.is_file())
    assert copied == [
        "src/certora/envs/cvlr_summaries.txt",
        "src/certora/envs/cvlr_summaries_fees.txt",
        "src/certora/mod.rs",
        "src/certora/specs/fees.rs",
        "src/certora/specs/mod.rs",
    ]
    assert (files / "src/certora/specs/fees.rs").read_text() == "// fees rules\n"


@needs_git
def test_each_patch_applies_to_the_clean_project_and_not_onto_another(tmp_path):
    """Including the edit to a file that had no final newline, which a diff has to mark for
    ``git apply`` to accept it."""
    root = _project(tmp_path / "proj")
    (root / "src" / "lib.rs").write_text("fn f() {}")
    sources = _run(root)
    vault = write_unit(root, "vault", sources, _tree(sources, "vault", edits=_VAULT_EDITS), None)
    fees = write_unit(root, "fees", sources, _tree(sources, "fees"), None)

    def applied(name: str, patch: str) -> Path:
        tree = _project(tmp_path / name)
        (tree / "src" / "lib.rs").write_text("fn f() {}")
        subprocess.run(
            ["git", "apply", str(root / patch)], cwd=tree, check=True, capture_output=True
        )
        return tree

    vault_tree = applied("vault", vault.patch)
    assert (vault_tree / "Cargo.toml").read_text() == (
        f'{_CARGO}\n[features]\ncertora = []\ncertora_unit_vault = ["dep"]{_NOTE}\n'
    )
    assert "certora_unit_vault" in (vault_tree / "src" / "processor.rs").read_text()
    assert (vault_tree / "src" / "lib.rs").read_text() == _LIB
    assert not (vault_tree / "src" / "certora" / "specs" / "fees.rs").exists()

    fees_tree = applied("fees", fees.patch)
    assert (fees_tree / "Cargo.toml").read_text() == (
        f"{_CARGO}\n[features]\ncertora = []\ncertora_unit_fees = []{_NOTE}\n"
    )
    assert (fees_tree / "src" / "processor.rs").read_text() == "fn process() {}\n"
    assert (fees_tree / "src" / "certora" / "specs" / "mod.rs").read_text() == "pub mod fees;\n"

    second = subprocess.run(
        ["git", "apply", "--check", str(root / fees.patch)], cwd=vault_tree, capture_output=True
    )
    assert second.returncode != 0


def _original(root: Path) -> dict[str, str]:
    """What a run starting now diffs its patches against."""
    update_baseline(root)
    return dict(record_written(root, harnesses=_HARNESSES).original)


def test_a_second_run_does_not_take_the_first_ones_writing_for_the_original(tmp_path):
    root = _project(tmp_path / "proj")
    clean = source_files(root)
    _run(root)
    assert _original(root) == clean


@needs_git
def test_changes_made_between_runs_are_in_the_next_baseline(tmp_path):
    """A fix to a file the run left alone, a fix to one it had wired the harness into, a new file
    and a deleted one."""
    root = _project(tmp_path / "proj")
    (root / "src" / "old.rs").write_text("fn old() {}\n")
    _run(root)
    (root / "src" / "processor.rs").write_text("fn process() { fixed() }\n")
    (root / "src" / "lib.rs").write_text("fn first() {}\nfn second() {}\n\n" + _LIB)
    (root / "src" / "math.rs").write_text("fn add() {}\n")
    (root / "src" / "old.rs").unlink()

    assert _original(root) == {
        "Cargo.toml": _CARGO,
        "src/lib.rs": "fn first() {}\nfn second() {}\n\nfn f() {}\n",
        "src/processor.rs": "fn process() { fixed() }\n",
        "src/math.rs": "fn add() {}\n",
    }


def test_a_file_deleted_between_runs_stays_deleted(tmp_path):
    """One the run had edited, too."""
    root = _project(tmp_path / "proj")
    update_baseline(root)
    (root / "src" / "processor.rs").write_text("fn process() {} // wired\n")
    record_written(root)
    (root / "src" / "processor.rs").unlink()

    assert "src/processor.rs" not in _original(root)


def test_a_module_the_run_dropped_can_become_the_users(tmp_path):
    root = _project(tmp_path / "proj")
    _run(root)
    fees = root / "src" / "certora" / "specs" / "fees.rs"
    fees.unlink()
    update_baseline(root)
    record_written(root, harnesses=["src/certora/specs/vault.rs"])
    fees.write_text("// mine\n")
    update_baseline(root)
    original = record_written(root).original
    assert original["src/certora/specs/fees.rs"] == "// mine\n"
    assert "src/certora/specs/vault.rs" not in original


def test_a_change_that_overlaps_the_scaffold_is_warned_of_until_it_is_settled(tmp_path, caplog):
    """By every run, since each one's patches are against the older version."""
    root = _project(tmp_path / "proj")
    _run(root)
    lib = root / "src" / "lib.rs"
    lib.write_text(_LIB.replace("mod certora;", "pub mod certora; // mine"))
    for _ in range(3):
        caplog.clear()
        assert _original(root)["src/lib.rs"] == "fn f() {}\n"
        assert "cannot tell your changes from AutoProver's in src/lib.rs" in caplog.text

    lib.write_text("fn f() {}\nfn mine() {}\n")
    caplog.clear()
    assert _original(root)["src/lib.rs"] == "fn f() {}\nfn mine() {}\n"
    assert not caplog.text


def test_a_file_checked_out_again_with_a_change_beside_the_scaffolds_is_the_users(tmp_path, caplog):
    root = _project(tmp_path / "proj")
    _run(root)
    (root / "src" / "lib.rs").write_text("fn f() {}\nfn next_to_the_scaffold() {}\n")
    assert _original(root)["src/lib.rs"] == "fn f() {}\nfn next_to_the_scaffold() {}\n"
    assert not caplog.text


def test_a_file_the_scaffold_created_can_become_the_users(tmp_path, caplog):
    root = _project(tmp_path / "proj")
    ignore = root / ".gitignore"
    update_baseline(root)
    ignore.write_text(".certora_internal\n")
    record_written(root)

    ignore.write_text("secrets.env\n.certora_internal\n")
    assert ".gitignore" not in _original(root)
    assert "in .gitignore" in caplog.text

    ignore.write_text("secrets.env\n")
    assert _original(root)[".gitignore"] == "secrets.env\n"


def test_a_file_the_scaffold_created_and_the_user_emptied_is_the_users(tmp_path):
    """It exists, so a patch that created it would not apply."""
    root = _project(tmp_path / "proj")
    update_baseline(root)
    (root / ".gitignore").write_text(".certora_internal\n")
    record_written(root)
    (root / ".gitignore").write_text("")
    assert _original(root)[".gitignore"] == ""


def test_a_harness_left_after_the_project_was_checked_out_again_is_in_no_patch(tmp_path):
    root = _project(tmp_path / "proj")
    _run(root)
    (root / "Cargo.toml").write_text(_CARGO)
    update_baseline(root)
    sources = record_written(root, harnesses=["src/certora/specs/admin.rs"])
    assert (root / "src" / "certora" / "specs" / "vault.rs").exists()
    for files in (sources.original, sources.scaffolded):
        assert not {"src/certora/specs/vault.rs", "src/certora/specs/fees.rs"} & files.keys()


def test_a_project_scaffolded_before_there_was_a_baseline_is_warned_of(tmp_path, caplog):
    """By every run: the patches do not apply to the project as it was before AutoProver."""
    root = _project(tmp_path / "proj")
    _run(root)
    assert not caplog.text
    (root / BASELINE_FILE).unlink()
    for _ in range(2):
        caplog.clear()
        assert _original(root)["Cargo.toml"] == _SCAFFOLDED_CARGO
        assert "Cargo.toml has its scaffold" in caplog.text


def test_restoring_the_project_restores_the_baseline(tmp_path):
    root = _project(tmp_path / "proj")
    _run(root)
    (root / "Cargo.toml").write_text(_CARGO)
    (root / "src" / "lib.rs").write_text("fn f() {}\n")
    shutil.rmtree(root / "src" / "certora")

    assert _original(root) == {
        "Cargo.toml": _CARGO,
        "src/lib.rs": "fn f() {}\n",
        "src/processor.rs": "fn process() {}\n",
    }


def test_a_run_killed_while_writing_leaves_the_original_as_it_was(tmp_path, caplog):
    """And says which files it is unsure of, a change of the user's to another file included."""
    root = _project(tmp_path / "proj")
    update_baseline(root)
    _scaffold(root)
    (root / "src" / "processor.rs").write_text("fn process() { fixed() }\n")
    for _ in range(2):
        caplog.clear()
        original = _original(root)
        assert "src/certora/mod.rs" not in original
        assert original["src/lib.rs"] == "fn f() {}\n"
        assert "src/processor.rs" in caplog.text


@needs_git
def test_a_patch_applies_to_a_file_with_windows_line_endings(tmp_path):
    """And to one with a form feed, which is not a line ending to ``git``."""
    source = b"fn a() {}\r\nfn b() {}\x0cfn c() {}\r\n"
    root = _project(tmp_path / "proj")
    (root / "src" / "processor.rs").write_bytes(source)
    sources = _run(root)
    edited = source.decode().replace("fn b()", "pub fn b()")
    written = write_unit(
        root, "vault", sources, _tree(sources, "vault", edits={"src/processor.rs": edited}), None
    )

    clean = _project(tmp_path / "clean")
    (clean / "src" / "processor.rs").write_bytes(source)
    subprocess.run(["git", "apply", str(root / written.patch)], cwd=clean, check=True)
    assert (clean / "src" / "processor.rs").read_bytes() == edited.encode()


@needs_git
def test_a_patch_adds_an_empty_file_and_can_empty_one(tmp_path):
    root = _project(tmp_path / "proj")
    sources = _run(root)
    edits = {"src/new.rs": "", "src/processor.rs": ""}
    written = write_unit(root, "vault", sources, _tree(sources, "vault", edits=edits), None)

    clean = _project(tmp_path / "clean")
    subprocess.run(["git", "apply", str(root / written.patch)], cwd=clean, check=True)
    assert (clean / "src" / "new.rs").read_text() == ""
    assert (clean / "src" / "processor.rs").read_text() == ""


@pytest.mark.parametrize("path", ["", "../outside.rs", "Cargo.lock", "src/alias.rs", "linked/lib.rs"])
def test_an_edit_no_patch_can_carry_is_refused_and_not_left_out(tmp_path, path):
    root = _project(tmp_path / "proj")
    (root / "src" / "alias.rs").symlink_to("lib.rs")
    (root / "linked").symlink_to("src")
    sources = _run(root)
    with pytest.raises(UndeliverableEdit):
        write_unit(root, "vault", sources, _tree(sources, "vault", edits={path: "x\n"}), None)
    assert not (root / COMPONENTS_DIR).exists()


def test_only_the_units_own_feature_is_left_and_the_projects(tmp_path):
    """An edit replayed from the cache has the features of the run it was made in."""
    root = _project(tmp_path / "proj")
    sources = _run(root)
    cached = _SCAFFOLDED_CARGO + f"certora_unit_gone = []{_NOTE}\ncertora_unit_own = []\n"
    written = write_unit(
        root, "vault", sources, _tree(sources, "vault", edits={"Cargo.toml": cached}), None
    )
    patch = (root / written.patch).read_text()
    assert "+certora_unit_own = []" in patch and "+certora_unit_vault = []" in patch
    assert "certora_unit_gone" not in patch and "certora_unit_fees" not in patch


def test_an_edit_replayed_onto_a_changed_file_is_refused(tmp_path):
    """Edits are whole files, so the patch would undo the user's change and apply cleanly."""
    root = _project(tmp_path / "proj")
    replayed = _tree(_run(root), "vault", edits=_VAULT_EDITS)
    (root / "src" / "processor.rs").write_text("fn process() { fixed() }\n")
    sources = _run(root)

    with pytest.raises(StaleEdit, match=r"src/processor\.rs were made to another version"):
        write_unit(root, "vault", sources, replayed, None)
    assert not (root / COMPONENTS_DIR / "vault").exists()

    unrecorded = dataclasses.replace(
        _tree(sources, "vault", edits=_VAULT_EDITS), edited_from={}
    )
    with pytest.raises(StaleEdit):
        write_unit(root, "vault", sources, unrecorded, None)


def test_an_edit_is_replayed_when_only_the_other_units_changed(tmp_path):
    """Their features are in the manifest the edit was made to."""
    root = _project(tmp_path / "proj")
    replayed = _tree(_run(root), "vault", edits=_VAULT_EDITS)
    manifest = root / "Cargo.toml"
    manifest.write_text(_SCAFFOLDED_CARGO.replace("certora_unit_fees", "certora_unit_admin"))
    sources = record_written(root)
    assert write_unit(root, "vault", sources, replayed, None).patch


def test_two_units_that_make_the_same_edit_are_both_delivered(tmp_path):
    """The edit store keys an edit by its text, so both have the record of whichever came last."""
    root = _project(tmp_path / "proj")
    sources = _run(root)
    edits = {"Cargo.toml": _SCAFFOLDED_CARGO + "certora_shared = []\n"}
    vault, fees = (_tree(sources, module, edits=edits) for module in ("vault", "fees"))
    assert vault.edited_from == fees.edited_from
    for module, tree in (("vault", vault), ("fees", fees)):
        patch = (root / write_unit(root, module, sources, tree, None).patch).read_text()
        assert "+certora_shared = []" in patch and f"+certora_unit_{module} = []" in patch


def test_a_unit_directory_is_named_for_a_module(tmp_path):
    root = _project(tmp_path / "proj")
    sources = _run(root)
    with pytest.raises(ValueError):
        write_unit(root, "../vault", sources, _tree(sources, "vault"), None)


def test_rewriting_a_unit_replaces_its_directory_and_clearing_removes_them_all(tmp_path):
    root = _project(tmp_path / "proj")
    sources = _run(root)
    stale = root / COMPONENTS_DIR / "vault" / "stale.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale\n")
    stale_conf = root / CONFS_DIR / "vault.conf"
    stale_conf.parent.mkdir(parents=True)
    stale_conf.write_text("{}\n")

    write_unit(root, "vault", sources, _tree(sources, "vault"), None)
    assert not stale.exists()
    assert not stale_conf.exists()

    write_unit(root, "fees", sources, _tree(sources, "fees"), {"msg": "fees"})
    clear_components(root)
    assert not (root / COMPONENTS_DIR).exists()
    assert not (root / CONFS_DIR).exists()


def _formalizer(root: Path, sources: ProjectSources):
    """A formalizer whose ``deps`` hold only what :meth:`settle` reads. The package is the root."""
    from composer.spec.cvlr.env_paths import PathDialect
    from composer.spec.cvlr.harness import CvlrArtifactStore
    from composer.spec.cvlr.pipeline import CvlrFormalizer

    deps = SimpleNamespace(
        store=CvlrArtifactStore(root, Path(".")),
        preflight=SimpleNamespace(
            package="p",
            package_dir=Path("."),
            scaffold=SimpleNamespace(dialect=PathDialect()),
        ),
    )
    return CvlrFormalizer(None, None, deps=deps, build=None, sources=sources)  # type: ignore[arg-type]


def _outcome(slug: str, name: str, result: object) -> SimpleNamespace:
    return SimpleNamespace(feat=SimpleNamespace(slug=slug, display_name=name), result=result)


@pytest.mark.asyncio
async def test_settling_writes_every_unit_with_a_harness_and_the_report_names_them(tmp_path):
    """A delivered unit gets a patch and a conf whether or not it edited the program. A curtailed
    one gets a patch with its draft as the module, and no conf. A unit that gave up gets nothing.
    ``cumulative_diff`` stays the edits against the tree the run left; ``patch_path`` names the
    unit's patch."""
    root = _project(tmp_path / "proj")
    sources = _run(root)
    settings = TunableConf(loop_iter=4, optimistic_loop=OptimisticLoop(why="bounded by input"))
    summary = SummaryDirective(pattern="^<p::E as Display>::fmt$", why="[3308]", types=("r0:num",))
    edited = GeneratedHarness(
        commentary="",
        harness="// vault rules\n",
        applied_edits=[
            AppliedEdit(edit_id="e", executive_summary="forward the feature", why_sound="cfg")
        ],
        vfs={"src/processor.rs": '#[cfg(feature = "certora_unit_vault")]\nfn process() {}\n'},
        edited_from=_edited_from(sources, ["src/processor.rs"]),
        declared_rules=["rule_b", "rule_a"],
        summaries=[summary],
        settings=settings,
    )
    outcomes = [
        _outcome("vault", "Vault & Fees", Delivered(result=edited, deliverable=Path("vault.rs"))),
        _outcome(
            "fees",
            "Fees",
            Delivered(
                result=GeneratedHarness(
                    commentary="", harness="// fees rules\n", settings=TunableConf()
                ),
                deliverable=Path("fees.rs"),
            ),
        ),
        _outcome(
            "cut",
            "Cut",
            Curtailed(
                Delivered(
                    result=edited.model_copy(update={"harness": "// cut draft\n"}),
                    deliverable=Path("cut.rs.unverified"),
                )
            ),
        ),
        _outcome("lost", "Lost", GaveUp(reason="no")),
    ]
    formalizer = _formalizer(root, sources)
    run = SimpleNamespace(source=SimpleNamespace(project_root=str(root)))
    for outcome in outcomes:
        await formalizer.settle(outcome, run)  # type: ignore[arg-type]

    deliverables = formalizer.unit_deliverables()
    assert list(deliverables) == ["Cut", "Fees", "Vault & Fees"]
    vault = deliverables["Vault & Fees"]
    assert vault.patch == (COMPONENTS_DIR / "vault" / "vault.patch").as_posix()
    assert vault.conf == (CONFS_DIR / "vault.conf").as_posix()
    # It skipped every property, so no build listed a rule.
    assert deliverables["Fees"].conf is None
    assert deliverables["Cut"].conf is None
    assert not (root / COMPONENTS_DIR / "lost").exists()

    vault_patch = (root / vault.patch).read_text()
    assert "certora_unit_vault" in vault_patch and "certora_unit_fees" not in vault_patch
    assert "certora_unit_lost" not in vault_patch
    assert summary.pattern in vault_patch
    cut_patch = (root / deliverables["Cut"].patch).read_text()
    assert "+++ b/src/certora/specs/cut.rs\n" in cut_patch and "// cut draft" in cut_patch
    assert "unverified" not in cut_patch

    conf = json.loads((root / vault.conf).read_text())
    assert "build_script" not in conf
    assert conf["cargo_features"] == ["certora", "certora_unit_vault"]
    assert conf["cargo_tools_version"] == PLATFORM_TOOLS_VERSION
    assert conf["loop_iter"] == "4" and conf["optimistic_loop"] is True
    assert conf["rule"] == ["rule_a", "rule_b"]
    assert "&" not in conf["msg"]
    (summaries,) = conf["solana_summaries"]
    assert Path(summaries).parent == ENVS_DIR
    assert (root / COMPONENTS_DIR / "vault" / FILES_DIR / summaries).is_file()

    records = await formalizer.source_edits(outcomes, run)  # type: ignore[arg-type]
    assert [r.component for r in records] == ["Vault & Fees"]
    assert records[0].patch_path == vault.patch
    assert "certora_unit_vault" in records[0].cumulative_diff
    assert "mod certora" not in records[0].cumulative_diff
    partials = await formalizer.curtailed_source_edits(outcomes, run)  # type: ignore[arg-type]
    assert [r.patch_path for r in partials] == [deliverables["Cut"].patch]
