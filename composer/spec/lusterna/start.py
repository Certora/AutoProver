"""Starting a Lusterna run on claims the skill's agent wrote."""

import difflib
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from composer.spec.cvlr.deliverable import changed_since
from composer.spec.lusterna.functions import FunctionIndex, RustFunction
from composer.spec.lusterna.run import (
    RUNS_DIR,
    STATING,
    Claim,
    LusternaRun,
    RunRefused,
    RunState,
    new_workspace_path,
)
from composer.spec.lusterna.workspace import Workspace, copy_as_shipped

_PREAMBLE = (
    "This property was written for the whole program by another verification tool, which has not "
    "established it. The first paragraph is the property. The second is the claim to formalize: "
    "what the listed functions decide of the property. State the claim in full, for every input "
    "the functions accept, and add no assumption beyond the inputs being well formed. If it cannot "
    "be stated in full, say in the doc comment of each theorem what is left out."
)


@dataclass(frozen=True)
class Program:
    """The package to work on, and what is known of it before setup."""

    workspace_root: Path
    #: Relative to :attr:`workspace_root`.
    package_dir: Path
    #: The package's harness, relative to :attr:`workspace_root`.
    harness: Path
    #: The project's files as they were before setup.
    baseline: Path


@dataclass(frozen=True)
class Started:
    run: LusternaRun
    workspace: Path
    #: Program files that are not as they were before setup. The run works on them as they were.
    changed_since_setup: Sequence[str]


def resolve_functions(claim: Claim, program: FunctionIndex) -> list[RustFunction]:
    """The functions ``claim`` names. Raises :class:`RunRefused` for one Lusterna cannot take."""
    found: list[RustFunction] = []
    for path in claim.functions:
        function = program.get(path)
        if function is None:
            near = difflib.get_close_matches(path, program.paths(), n=3)
            raise RunRefused(
                f"{claim.title!r} names {path}, which is not a function of the program"
                + (f"; did you mean {' or '.join(near)}?" if near else "")
            )
        if function.takes_accounts:
            raise RunRefused(
                f"{claim.title!r} names {path}, which takes Solana accounts. Lusterna cannot "
                f"translate it; name the functions under it that do the computation"
            )
        found.append(function)
    return found


def lusterna_spec(claims: Sequence[Claim], program: FunctionIndex) -> dict[str, Any]:
    """The input file that states ``claims`` to Lusterna. A property's id is the claim's position,
    from 1."""
    entrypoints: dict[str, None] = {}
    properties: list[dict[str, Any]] = []
    for number, claim in enumerate(claims, 1):
        paths = [program.compiler_path(f) for f in resolve_functions(claim, program)]
        entrypoints |= dict.fromkeys(paths)
        properties.append({
            "id": number,
            "kind": {"Rule": {"fns": [p.removeprefix("crate::") for p in paths]}},
            "title": claim.title,
            "natspec": f"{_PREAMBLE}\n\nProperty: {claim.property}\n\nClaim: {claim.claim}",
            "locked": True,
        })
    return {"infer": False, "entrypoints": list(entrypoints), "properties": properties}


def start(
    program: Program, name: str, claims: Sequence[Claim], *, budget: float, stage_minutes: float
) -> Started:
    """Copy the program as shipped and state ``claims`` about it, in the background.

    Raises :class:`RunRefused`, leaving nothing behind."""
    run = LusternaRun(program.workspace_root / RUNS_DIR / name)
    if run.directory.exists():
        raise RunRefused(f"there already is a run named {name!r}; pick another name")
    root = new_workspace_path(program.workspace_root, name)
    # Left by a run whose directory in the project is gone, so nothing refers to it.
    shutil.rmtree(root, ignore_errors=True)
    root.parent.mkdir(parents=True, exist_ok=True)
    try:
        copy_as_shipped(
            program.workspace_root, root, baseline=program.baseline, harness=program.harness
        )
        workspace = Workspace(root, PurePosixPath(program.package_dir))
        index = FunctionIndex.of_crate(root / program.package_dir / "src")
        workspace.initialize(lusterna_spec(claims, index))
        run.directory.mkdir(parents=True)
        run.keep_sources("shipped", workspace.rust_sources())
        run.write(RunState(
            workspace=root, crate=workspace.crate, budget=budget,
            stage_minutes=stage_minutes, claims=list(claims),
        ))
        run.launch(STATING)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(run.directory, ignore_errors=True)
        raise
    changed = changed_since(program.workspace_root, program.baseline)
    return Started(
        run, root, [p for p in changed if not Path(p).is_relative_to(program.harness)]
    )
