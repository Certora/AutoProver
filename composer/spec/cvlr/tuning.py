"""The two tuning files a CVLR build gives the Solana Prover, and how each is assembled.

The Prover verifies the compiled SBF program. Before it checks a rule, it decides which calls to
analyze through their bodies and what it may assume about the calls it does not analyze. Those
two answers are the inlining file and the summaries file. A package names them in
``[package.metadata.certora]`` (``solana_inlining``, ``solana_summaries``), and ``cargo
certora-sbf`` reports them to the Prover through the build manifest. Every directive in either
file is a regular expression over demangled symbol names.

Inlining (:data:`INLINING`)
    One directive per line, ``#[inline] <pattern>`` or ``#[inline(never)] <pattern>``. An inlined
    call is analyzed through its body. Any other call is opaque. The Prover does not look inside
    it: the call's return value is unconstrained, and it writes nothing, so everything the real
    function would have written keeps the value it had before the call. A summary (below) names
    the few locations it does write. The starting configuration leaves
    ``core``, ``std``, ``alloc``, ``solana_program`` and ``anchor_lang`` opaque by default. The
    exceptions are the functions whose effects a rule depends on: the ``AccountInfo`` accessors,
    ``invoke``, error conversions, and Anchor's account loaders.

Summaries (:data:`SUMMARIES`)
    Points-to summaries for opaque calls: one or more ``#[type(<location>:<kind>)]`` lines, then
    the pattern they describe. A location is a register (``r0``, the return value) or memory at an
    offset from one (``(*i64)(r1+8)``, the second word written through the first argument, which
    is where an out-pointer return lands). A kind is ``num``, ``ptr_heap`` or ``ptr_external``.
    The pointer analysis needs a type for memory an opaque call wrote, and without the body a
    summary is the only source of one.

    A summary applies only to a call the Prover leaves opaque. The Prover inlines every function
    the inlining file does not mark ``#[inline(never)]``, which includes the program's own, and
    ignores the summary of an inlined function. A ``#[force]`` line among the annotations makes
    the function opaque, overriding the inlining file, so the summary always applies. The Prover
    rejects ``#[force]`` on a summary with no ``#[type]`` line. The starting layers do not force:
    they are written for functions the starting inlining layers leave opaque.

    When several patterns match a function, the Prover uses the first in the file and ignores the
    rest, their types and their ``#[force]`` included.

A pattern that matches nothing is not an error. The directive does not apply, and the Prover runs
with a different configuration than the file appears to describe. Most of the care taken below
is about that failure.

Each file is split into layers. The starting layers live only under :data:`ENV_DIR`. A unit's
layer lives only in the run's state. The composites are in the target's ``envs/`` directory::

    <stem>_core.txt           starting configuration: the Rust runtime and the Solana platform
    <stem>_anchor.txt         starting configuration: the Anchor framework (inlining only)
    <stem>.txt                generated from the starting layers, named by the package
    <stem>_<unit>.txt         generated from the unit's layer and then those, named by one unit's conf

When to change which layer:

- **The starting layers** are the configuration every target begins with, kept under
  :data:`ENV_DIR`. A change every target needs, such as a soundness fix, is made there. They are
  written with pre-split ``solana_program::`` paths, and :mod:`composer.spec.cvlr.env_paths`
  rewrites those into the target's platform generation when a composite is built. They are not
  copied into the target. A composite carries their content, spelled for that target.
- **The unit layer** holds the directives one unit's submission needs. A rule may need to see
  through a library function the starting layers leave opaque (``#[inline]``). A function may be
  too expensive or impossible to analyze, and a rule does better leaving it opaque
  (``#[inline(never)]``). An opaque call that the pointer analysis cannot type needs a summary.
  The layer is per unit because a pattern applies to the whole build, and no cargo feature can
  scope it. It is written against the project's own symbols, so paths in it are not rewritten.
- **The composites are not edited.** :func:`compose_env` builds them from the layers, and the
  scaffold rewrites the package composite whenever it differs from that. A directive written into
  a composite is not in any layer, and the next composition drops it.

Summaries the authoring loop adds (:class:`SummaryDirective`, written by :class:`TuningFiles`)
    The pointer analysis refuses some code, most often [3308] on an Anchor
    ``#[error_code]`` enum formatting its ``#[msg("...")]`` string. Any
    ``require!`` or ``?`` in a handler can reach it, and a rule on that path
    gets no verdict. The remedy is a summary in the unit layer.

    Every directive in a unit layer is forced, because the function in the
    way is usually one the Prover would inline: the program's own, or a
    library function inlined for its effects. Unforced, its summary would
    parse, match a symbol the build defines, and change nothing. So every
    directive also carries at least one ``#[type]``.

    A summary is unsound. It replaces a function with one that returns an
    unconstrained value and writes only the locations the summary names.
    Summarizing the wrong function produces a green rule that checked less
    than it appears to. Every directive carries a ``why``, which the judge and
    the report both get, and adding one invalidates the prover stamp
    (:func:`summary_history`). This module does not check that a summary avoids
    the code under test: a regex cannot be matched against symbols before a
    build. The judge does that, using ``why``.
"""

import re
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from composer.spec.cvlr.env_paths import PathDialect

#: The starting layers, shipped in the wheel. Every composite is built from these.
ENV_DIR = files(__package__) / "envs"


@dataclass(frozen=True)
class StartingLayer:
    """One starting layer of a tuning file."""

    #: The ``<layer>`` in ``<stem>_<layer>.txt``.
    name: str
    #: What the layer's directives cover, as prose. The composite names its layers by this, since
    #: the layer files themselves are not in the target.
    covers: str


@dataclass(frozen=True)
class EnvFamily:
    """One tuning file, split into layers."""

    stem: str
    #: What the file's directives are, as prose.
    kind: str
    #: The starting layers, in composition order, each named ``<stem>_<layer>.txt``.
    layers: tuple[StartingLayer, ...]

    @property
    def starting(self) -> tuple[str, ...]:
        """The starting layers' file names, in the order the composite carries them."""
        return tuple(f"{self.stem}_{layer.name}.txt" for layer in self.layers)

    @property
    def composite(self) -> str:
        """The file the package declares. Generated from the starting layers."""
        return f"{self.stem}.txt"

    def unit_composite(self, unit: str) -> str:
        """The file one unit's conf names. Generated from the starting layers and the unit's.

        A summary is a symbol pattern the prover applies to the whole build, not something a cargo
        feature can scope. Lines added to a file every unit's conf names would apply to every
        unit's submission.
        """
        return f"{self.stem}_{unit}.txt"


_CORE = StartingLayer("core", "the Rust runtime and the Solana platform")

#: Which calls the Prover analyzes through their bodies. Declared as ``solana_inlining``.
INLINING = EnvFamily(
    "cvlr_inlining",
    kind="Inlining directives",
    layers=(_CORE, StartingLayer("anchor", "the Anchor framework")),
)
#: What the pointer analysis may assume about the memory an opaque call writes. Declared as
#: ``solana_summaries``.
SUMMARIES = EnvFamily("cvlr_summaries", kind="Points-to summaries", layers=(_CORE,))
ENV_FAMILIES = (INLINING, SUMMARIES)

#: The starting layers — one content for every target, as against the per-unit layer.
STARTING_ENVS = tuple(name for f in ENV_FAMILIES for name in f.starting)


_GENERATED_HEADER = """;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;
;;; Generated — this is the file the build reports to the prover.
;;; Rewritten on every run, so an edit made here is lost. Composed,
;;; in order, from AutoProver's starting configuration for:
{layers}
;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;
"""


def starting_env(name: str, dialect: PathDialect = PathDialect()) -> str:
    """One starting layer, spelled for the target's platform generation.

    The default dialect changes nothing, so a caller comparing against the file on disk gets that
    file.
    """
    return dialect.render((ENV_DIR / name).read_text())


def compose_env(
    family: EnvFamily, *, unit_layer: str | None = None, dialect: PathDialect = PathDialect()
) -> str:
    """The generated composite: header, the unit layer if there is one, then the starting layers.

    The unit layer is first because the Prover uses the first summary that matches a function, and
    a unit's directive is meant to apply where a starting one matches too.

    The scaffold writes the package-level composite, which has no ``unit_layer``. A unit layer is
    one unit's directives, so they are not applied to another unit's submission (see
    :meth:`EnvFamily.unit_composite`). Those are the project's own symbols, so the dialect leaves them
    alone.
    """
    header = _GENERATED_HEADER.format(
        layers="\n".join(f";;;   {layer.covers}" for layer in family.layers)
    )
    parts = [header]
    if dialect.aliases:
        # Said in the file, so a reader who knows the upstream ``solana_program::`` paths is not
        # surprised to find other crates' paths in their place.
        parts.append(
            f";;; {len(dialect.aliases)} solana_program path prefixes respelled for the "
            f"crates this project resolves\n"
        )
    if unit_layer:
        parts.append(unit_layer)
    parts += [starting_env(name, dialect) for name in family.starting]
    return "\n".join(p.rstrip("\n") for p in parts) + "\n"


#: Marks a summary whose function the Prover never inlines, so that the summary applies.
FORCE = "#[force]"

#: ``<location>:<kind>``, for the forms the Prover's summaries parser accepts: the value of ``r0``,
#: or memory at an offset from one of ``r0`` to ``r5``. Only a pointer kind other than ``ptr_stack``
#: takes a size. Written without spaces: the Prover's parser takes some, but fails on one inside a
#: size.
_SUMMARY_TYPE = re.compile(
    r"(r0|\(\*i(8|16|32|64)\)\(r[0-5]\+[0-9]+\)):"
    r"(num|ptr_stack|(ptr_input|ptr_global|ptr_heap|ptr_external)(\([0-9]+\))?)"
)


#: A ``{`` that does not open a repetition count. Python reads it as a literal. The Prover's regex
#: engine, Java's, refuses the pattern.
_LITERAL_BRACE = re.compile(r"(?<!\\)\{(?![0-9]+(,[0-9]*)?\})")


class InvalidSummary(ValueError):
    """A summary the Prover's summaries parser would refuse, or would read as something else."""


def summary_pattern_problem(pattern: str) -> str | None:
    """Why the Prover would not read ``pattern`` as one symbol pattern, if it would not."""
    if not pattern.strip():
        return "The symbol pattern is blank."
    if pattern.splitlines() != [pattern]:
        return f"{pattern!r} has a line break. A symbol pattern is one line."
    if pattern.startswith(("#", ";")) or "#[" in pattern:
        return (
            f"{pattern!r} is not a symbol pattern: the Prover reads `#[...]` as an annotation and a "
            "line starting with `;` as a comment. Give only the regex."
        )
    if _LITERAL_BRACE.search(pattern):
        return (
            f"{pattern!r} has an unescaped `{{`, which the Prover's regex engine refuses. Escape the "
            r"braces of a symbol such as `f::{{closure}}`: `^f::\{\{closure\}\}$`."
        )
    try:
        re.compile(pattern)
    except re.error as exc:
        return (
            f"{pattern!r} is not a valid regex: {exc}. Escape any of `( ) [ ] * + ? . |` that is part "
            "of the symbol's name."
        )
    return None


def summary_type_problem(summary_type: str) -> str | None:
    """Why the Prover would refuse ``summary_type`` as a ``<location>:<kind>``, if it would."""
    if _SUMMARY_TYPE.fullmatch(summary_type):
        return None
    return (
        f"{summary_type!r} is not a `<location>:<kind>`. A location is `r0`, the return register, or "
        "memory at an offset from a register, `(*i<W>)(r<N>+<offset>)`, with W one of 8, 16, 32 and "
        "64 and N from 0 to 5. A kind is num, ptr_stack, ptr_input, ptr_global, ptr_heap or "
        "ptr_external; the last four may give a size, `ptr_heap(16)`. "
        "Write it without spaces."
    )


@dataclass(frozen=True)
class SummaryDirective:
    """One symbol pattern the prover should summarize rather than analyze.

    Rendered forced (:data:`FORCE`), so it applies whether or not the Prover would have inlined the
    function. Raises :class:`InvalidSummary` for one the Prover would refuse: it then refuses the
    whole file, and no rule in the unit gets a verdict.
    """

    #: A regex over demangled symbols, spelled as the canonical files spell them.
    #: Anchored with ``^`` and ``$`` by convention, for example
    #: ``^<vault::VaultError as core::fmt::Display>::fmt$``.
    pattern: str
    #: Why analyzing it fails, and why summarizing it is sound for this batch.
    #: Written into the unit's tuning file and the report.
    why: str
    #: Each a ``<location>:<kind>``, such as ``(*i32)(r1+0):num``, rendered as one
    #: ``#[type(...)]`` line. Every location the function writes that a later
    #: dereference reaches needs one: the rest keep their old contents.
    types: tuple[str, ...]

    def __post_init__(self) -> None:
        if (problem := summary_pattern_problem(self.pattern)) is not None:
            raise InvalidSummary(problem)
        if not self.types:
            raise InvalidSummary(
                f"{self.pattern} has no type. The Prover rejects a forced summary without one, "
                "and an unforced one does not apply to a function it inlines."
            )
        for t in self.types:
            if (problem := summary_type_problem(t)) is not None:
                raise InvalidSummary(problem)

    def render(self) -> str:
        lines = [f"; {line}" for line in self.why.strip().splitlines() or [""]]
        lines.append(FORCE)
        lines += [f"#[type({t})]" for t in self.types]
        lines.append(self.pattern)
        return "\n".join(lines)


def render_layer(directives: tuple[SummaryDirective, ...]) -> str:
    return "".join(f"{d.render()}\n\n" for d in directives).removesuffix("\n")


@dataclass(frozen=True)
class TuningFiles:
    """Where one unit's tuning files are, and how paths in them are spelled.

    ``unit`` names the file this unit's directives land in. Every unit shares
    one working tree. A summary is a regex over symbols that the prover applies
    to the whole build, and a cargo feature cannot scope it. A shared file
    would apply one unit's summaries to another unit's submission. The unit's
    conf names the unit's composite. The project's own declaration in
    ``[package.metadata.certora]`` is left alone.
    """

    envs_dir: Path
    dialect: PathDialect
    #: The harness module name. It is what makes these files this unit's.
    unit: str

    def composite_path(self, family: EnvFamily = SUMMARIES) -> Path:
        """The composite this unit's conf names."""
        return self.envs_dir / family.unit_composite(self.unit)

    def write(self, directives: tuple[SummaryDirective, ...]) -> None:
        """Recompose the summaries file this unit's conf names.

        Rewritten from ``directives``, not appended. The recorded state and the
        file then cannot drift. A run with no directives composes to the
        starting configuration. Dropping a directive from state removes it from
        disk.

        Called from the build path. The tool that records a directive does not
        write the file. One writer reads state the reducer has already merged.
        A tool writing its own view of the list would race another call and
        drop one of the two.
        """
        self.envs_dir.mkdir(parents=True, exist_ok=True)
        self.composite_path(SUMMARIES).write_text(self.summaries_text(directives))

    def summaries_text(self, directives: tuple[SummaryDirective, ...]) -> str:
        """What :meth:`write` puts in the summaries file this unit's conf names."""
        return compose_env(SUMMARIES, unit_layer=render_layer(directives), dialect=self.dialect)

    def ensure_composite(self) -> None:
        """Create this unit's summaries composite when the conf's file is absent.

        A submission names the path before the unit has any directives. An
        empty file is enough. :meth:`write` on a later build replaces it from
        state. A file that is already there is left as it is, so constructing
        the target again does not drop directives a build has written.
        """
        if not self.composite_path().is_file():
            self.write(())

    def missing(self) -> tuple[str, ...]:
        """Package tuning files that should be on disk and are not.

        A summary written where the build reads no tuning file changes nothing.
        The tool would report success and the next run would hit the same
        [3308]. These composites are the scaffold's, and the build manifest
        declares them. The unit's own file is created with the target
        (:meth:`ensure_composite`).
        """
        return tuple(
            family.composite
            for family in ENV_FAMILIES
            if not (self.envs_dir / family.composite).is_file()
        )


def merge_summaries(
    left: list[SummaryDirective], right: list[SummaryDirective]
) -> list[SummaryDirective]:
    """Append summary directives, in order. A repeated pattern replaces the earlier directive.

    Two ``summarize_for_prover`` calls can land in one graph step. LangGraph
    refuses two writes to a field with no reducer. Each call contributes only
    its own directive, so neither has to have seen the other's. A replacement
    takes the earlier directive's place in the order.
    """
    return list({d.pattern: d for d in [*left, *right]}.values())


def summary_history(directives: tuple[SummaryDirective, ...]) -> tuple[str, ...]:
    """The directives as ``version_history`` tokens, so an earlier stamp goes stale.

    Keyed on the pattern and the types, which is what the prover does
    differently, and on the rendering being forced. ``why`` is left out, so
    rewording a justification does not require a new submission.
    """
    return tuple(f"forced-summary:{d.pattern}:{','.join(d.types)}" for d in directives)
