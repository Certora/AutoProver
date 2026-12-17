from typing import (
    Any, Callable, Collection, Literal, Annotated, Mapping, Self, Sequence, TypedDict, cast,
    TYPE_CHECKING,
)
from functools import cache
from importlib.resources import files
from dataclasses import dataclass
from pydantic import BaseModel, ConfigDict, Field, BeforeValidator, model_validator
from pydantic.dataclasses import dataclass as pydantic_dataclass
import yaml

from graphcore.graph import CacheMarker

from composer.prover.ptypes import AnalysisErrorKind, GeneratedKind
from composer.templates.loader import load_jinja_template
from composer.spec.gen_types import TypedTemplate

if TYPE_CHECKING:
    from graphcore.graph import PromptInput

type _ContextLoader = Callable[[], str]

#: Where the CVL fix is made: the spec, the prover configuration, or the source.
type CvlChannel = Literal["CVL", "CONF", "EDIT"]


def _one_or_many(v: object) -> object:
    return [v] if isinstance(v, str) else v


class KBRecipe[C: str](BaseModel):
    """One recipe in an index.

    ``C`` is the channel names for one agent family. A channel is a tool that family has, so each
    family keeps its own set.
    """

    #: A misspelt key would otherwise load as its default: a ``pushedOn:`` pushes on nothing.
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    triggers: list[str]
    file: str
    search_terms: list[str] = Field(default_factory=list)
    note: str | None = Field(default=None)
    channel: Annotated[list[C], BeforeValidator(_one_or_many)]


class IndexModel[C: str, R: KBRecipe[Any]](BaseModel):
    #: Unknown keys are an error. The agent only sees what ``kb_index.j2`` renders, so prose added
    #: to the YAML would be dropped on load.
    model_config = ConfigDict(extra="forbid")

    #: Rendered with the index. This is where the agent reads what each channel means.
    channels: dict[C, str]
    recipes: list[R]

    @model_validator(mode="after")
    def _every_channel_has_a_meaning(self) -> Self:
        unexplained = {c for r in self.recipes for c in r.channel} - self.channels.keys()
        if unexplained:
            raise ValueError(f"recipes use channels the legend does not explain: {sorted(unexplained)}")
        return self

    @model_validator(mode="after")
    def _every_id_is_unique(self) -> Self:
        ids = [r.id for r in self.recipes]
        repeated = {i for i in ids if ids.count(i) > 1}
        if repeated:
            raise ValueError(f"recipe ids appear more than once: {sorted(repeated)}")
        return self


class RecipeIndexParams(TypedDict):
    #: ``KBRecipe[str]`` because the template only prints the channel name. The vocabulary is
    #: checked when the index loads, and ``composer.meta.resolver`` cannot resolve a generic
    #: params type.
    recipes: Sequence[KBRecipe[str]]
    channels: Mapping[str, str]
    kb_retrieval_name: str
    label: str


def _resource_file_loader(s: str) -> _ContextLoader:
    return lambda: (files() / "resources" / s).read_text()


@dataclass(frozen=True)
class ContextSpec:
    title: str
    loader: _ContextLoader


@dataclass(frozen=True)
class RecipeSet[C: str, R: KBRecipe[Any]]:
    """The recipe index shown to every agent in the family, and the bodies fetched by id."""

    tool_name: str
    index_resource: str
    parse_index: Callable[[object], IndexModel[C, R]]
    index_template: TypedTemplate[RecipeIndexParams]


@dataclass(frozen=True)
class KnowledgeBundle[C: str, R: KBRecipe[Any]]:
    """Context documents for one agent family, and a recipe set when the family has recipes.

    Frozen so the loaders can be memoized on the bundle. Each document is read once per process.
    Anything that changes between runs belongs in the agent's own prompt.
    """

    #: The manual name used in the recipe index preamble.
    label: str
    specs: tuple[ContextSpec, ...]
    recipes: RecipeSet[C, R] | None = None


# Not cached: ``functools.cache`` erases the generic return type. Every caller that runs more than
# once per process is itself cached: ``kb_loader``, ``context_documents`` and ``_pushable_recipes``.
def _kb_model[C: str, R: KBRecipe[Any]](recipes: RecipeSet[C, R]) -> IndexModel[C, R]:
    index_text = (files() / "resources" / recipes.index_resource).read_text()
    return recipes.parse_index(yaml.safe_load(index_text))


def _kb_index[C: str, R: KBRecipe[Any]](recipes: RecipeSet[C, R]) -> Mapping[str, str]:
    return {r.id: r.file for r in _kb_model(recipes).recipes}


@cache
def kb_loader[C: str, R: KBRecipe[Any]](recipes: RecipeSet[C, R]) -> Callable[[str], str | None]:
    ind = _kb_index(recipes)
    kb_resource_dir = files() / "resources"

    def loader(id: str) -> str | None:
        if id not in ind:
            return None
        f = kb_resource_dir / ind[id]
        if not f.is_file():
            return None
        return f.read_text()

    return loader


def recipe_index_document[C: str, R: KBRecipe[Any]](label: str, recipes: RecipeSet[C, R]) -> str:
    model = _kb_model(recipes)
    params: RecipeIndexParams = {
        "kb_retrieval_name": recipes.tool_name,
        "recipes": cast(Sequence[KBRecipe[str]], model.recipes),
        "channels": cast(Mapping[str, str], model.channels),
        "label": label,
    }
    return recipes.index_template.bind(params).render_to(load_jinja_template)


def recipe_bodies[C: str, R: KBRecipe[Any]](recipes: RecipeSet[C, R]) -> dict[str, str]:
    """Every recipe's body, keyed by its retrieval id, for a reader outside AutoProver."""
    kb_resource_dir = files() / "resources"
    return {r.id: (kb_resource_dir / r.file).read_text() for r in _kb_model(recipes).recipes}


@cache
def context_documents[C: str, R: KBRecipe[Any]](bundle: KnowledgeBundle[C, R]) -> tuple[str, ...]:
    """The bundle's documents, with the recipe index last.

    Specs are loaded from files. The index is rendered from the bundle, so it is appended here.
    """
    titled = [(s.title, s.loader()) for s in bundle.specs]
    if bundle.recipes is not None:
        titled.append(
            (f"{bundle.label} Recipes", recipe_index_document(bundle.label, bundle.recipes))
        )
    return tuple(
        f"""
<context-document>
Title: {title}

{body}
</context-document>
"""
        for title, body in titled
    )


def with_context[C: str, R: KBRecipe[Any]](
    bundle: KnowledgeBundle[C, R], prompt: "PromptInput"
) -> "PromptInput":
    """The bundle's documents, a cache marker, then ``prompt``.

    The marker ends the cached prefix. The cache TTL comes from the builder's cache manager.
    The documents sit in the initial prompt, so a summarization rebuild keeps them.
    ``front_matter`` does not survive those rebuilds.
    """
    rest = prompt if isinstance(prompt, list) else [prompt]
    return [*context_documents(bundle), CacheMarker, *rest]


KB_INDEX_TEMPLATE = TypedTemplate[RecipeIndexParams]("kb_index.j2")

CVL_RECIPES = RecipeSet[CvlChannel, KBRecipe[CvlChannel]](
    tool_name="get_cvl_recipe",
    index_resource="cvl_recipes_index.yaml",
    parse_index=lambda raw: IndexModel[CvlChannel, KBRecipe[CvlChannel]].model_validate(raw),
    index_template=KB_INDEX_TEMPLATE,
)

CVL_BUNDLE = KnowledgeBundle[CvlChannel, KBRecipe[CvlChannel]](
    label="CVL",
    recipes=CVL_RECIPES,
    specs=(
        ContextSpec(
            title="CVL Baseline Knowledge",
            loader=_resource_file_loader("cvl_baseline_facts.md"),
        ),
        ContextSpec(
            title="CVL Summarization and Linking Guide",
            loader=_resource_file_loader("cvl_summarization_rag_draft.md"),
        ),
        ContextSpec(
            title="Invariants and Quantifiers Guide",
            loader=_resource_file_loader("cvl_invariants_quantifiers.md"),
        ),
    ),
)


def with_cvl_context(prompt: "PromptInput") -> "PromptInput":
    return with_context(CVL_BUNDLE, prompt)


#: Each name is one of the author's tools. The channel says which tool can make the fix.
#: ``RULE`` is ``put_harness``. ``SUMMARY`` is ``summarize_for_prover``. ``EDIT`` is ``code_editor``.
#: ``CONF`` is ``adjust_prover_config``, and only for the loop and recursion bounds and whether each
#: is assumed.
#: ``SKIP`` is ``record_skip``.
type CvlrChannel = Literal["RULE", "SUMMARY", "EDIT", "CONF", "SKIP"]


_SYMPTOM = ConfigDict(extra="forbid")


@pydantic_dataclass(frozen=True, config=_SYMPTOM)
class GeneratedSymptom:
    """A rule stopped on an assertion the Prover generated, of this kind."""

    generated: GeneratedKind


@pydantic_dataclass(frozen=True, config=_SYMPTOM)
class ErrorSymptom:
    """A rule ended in an error with this code, written as the number (``error: 3308``)."""

    error: AnalysisErrorKind


@pydantic_dataclass(frozen=True, config=_SYMPTOM)
class AlertSymptom:
    """The job's alert report carries a message with this code, written as the number
    (``alert: 6002``). A Prover can raise such a code as a warning that leaves every rule encoded,
    so no rule's errors carry it."""

    alert: AnalysisErrorKind


@pydantic_dataclass(frozen=True, config=_SYMPTOM)
class StatusSymptom:
    """A rule came back with this status.

    ``TIMEOUT`` is a rule that ran out of its own time, in a job that did not halt. A halted job
    cuts its unfinished rules off as ``TIMEOUT`` too, and those are :class:`JobSymptom`'s.
    """

    status: Literal["SANITY_FAILED", "TIMEOUT"]


@pydantic_dataclass(frozen=True, config=_SYMPTOM)
class TimeoutSymptom:
    """How a rule timed out: before reaching the solver, with one function holding most of it, or
    on few paths with nonlinear operations, so that what holds it is the arithmetic on them rather
    than their number."""

    timeout: Literal["static analysis", "dominant function", "few paths"]


@pydantic_dataclass(frozen=True, config=_SYMPTOM)
class JobSymptom:
    """The job as a whole ended this way."""

    job: Literal["halted"]


#: What ``verify_rules`` can recognise in a result, and so what a recipe can be pushed on. A value
#: is equal to the index entry that names it, which is how a result finds its recipes.
type Symptom = (
    GeneratedSymptom | ErrorSymptom | AlertSymptom | StatusSymptom | TimeoutSymptom | JobSymptom
)


class CvlrRecipe(KBRecipe[CvlrChannel]):
    #: The symptoms that make ``verify_rules`` attach this recipe's body to its result, so the
    #: author gets it without having to recognise the situation.
    pushed_on: list[Symptom] = Field(default_factory=list)


CVLR_SOLANA_RECIPES = RecipeSet[CvlrChannel, CvlrRecipe](
    tool_name="get_cvlr_recipe",
    index_resource="cvlr_recipes_index.yaml",
    parse_index=lambda raw: IndexModel[CvlrChannel, CvlrRecipe].model_validate(raw),
    index_template=KB_INDEX_TEMPLATE,
)

_CVLR_SOLANA_SPECS = (
    ContextSpec(
        title="CVLR and the Certora Solana Prover",
        loader=_resource_file_loader("cvlr_baseline_facts.md"),
    ),
)

#: CVLR on Solana only: the facts and recipes are about Solana accounts, CPIs and the Solana
#: Prover, and do not hold for Soroban.
#:
#: For the author and the judge, which both have ``get_cvlr_recipe``. The legend names the author's
#: tools, and the judge uses it to see where a fix was made.
CVLR_SOLANA_BUNDLE = KnowledgeBundle[CvlrChannel, CvlrRecipe](
    label="CVLR", recipes=CVLR_SOLANA_RECIPES, specs=_CVLR_SOLANA_SPECS
)

#: The same facts, without the recipe index, for an agent that cannot call ``get_cvlr_recipe``.
#: The index tells its reader to fetch a recipe and names the author's tools.
CVLR_SOLANA_FACTS_BUNDLE = KnowledgeBundle[CvlrChannel, CvlrRecipe](
    label="CVLR", specs=_CVLR_SOLANA_SPECS
)


type PushableRecipes = RecipeSet[CvlrChannel, CvlrRecipe]


@cache
def _pushable_recipes(recipes: PushableRecipes) -> tuple[CvlrRecipe, ...]:
    return tuple(_kb_model(recipes).recipes)


def recipes_pushed_on(recipes: PushableRecipes, symptoms: Collection[Symptom]) -> list[CvlrRecipe]:
    """The recipes of ``recipes`` pushed on any of ``symptoms``, each once, in index order."""
    return [r for r in _pushable_recipes(recipes) if any(s in symptoms for s in r.pushed_on)]


def pushed_recipes(recipes: PushableRecipes, symptoms: Collection[Symptom]) -> list[str]:
    """The bodies of the recipes of ``recipes`` pushed on any of ``symptoms``, each once, in index
    order."""
    kb_resource_dir = files() / "resources"
    return [(kb_resource_dir / r.file).read_text() for r in recipes_pushed_on(recipes, symptoms)]


def with_cvlr_solana_context(prompt: "PromptInput") -> "PromptInput":
    return with_context(CVLR_SOLANA_BUNDLE, prompt)


def with_cvlr_solana_facts(prompt: "PromptInput") -> "PromptInput":
    return with_context(CVLR_SOLANA_FACTS_BUNDLE, prompt)
