from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, TypedDict
from typing_extensions import ReadOnly
from pydantic import BaseModel, Field
from functools import cached_property
from composer.spec.util import slugify_filename
from composer.spec.service_host import Sort
from .types import CROSS_OWNER, ComponentName, CrossOwner, SolidityIdentifier, ContractName, SourceIdentifier


class FeatureUnit(Protocol):
    """The per-unit interface the shared pipeline driver needs, independent of ecosystem.

    Each ecosystem's unit wrapper (EVM's :class:`ContractComponentInstance`, Solana's
    instruction instance, …) satisfies it; ecosystem-specific code — prompts, backends,
    formalizers — works with the concrete unit type. This keeps the driver's per-unit cache
    keys, task ids, labels, and context tags ecosystem-agnostic."""

    @property
    def display_name(self) -> ComponentName:
        """Human label for tasks / report rows."""
        ...

    @property
    def slug(self) -> str:
        """Filesystem-safe slug used as an artifact-id base."""
        ...

    @property
    def unit_index(self) -> int:
        """Stable per-run index used in task ids."""
        ...

    @property
    def owner(self) -> SourceIdentifier | CrossOwner:
        """The main entity whose component this unit is, or ``CROSS_OWNER`` for the unit of the
        properties about several main entities together. ``display_name`` and ``unit_index``
        are unique only among the units of one owner."""
        ...

    def cache_material(self) -> str:
        """Stable string identifying this unit, hashed into its per-unit cache key."""
        ...

    def context_tag(self) -> dict[str, object]:
        """The tag persisted alongside this unit's workflow context."""
        ...

    def feature_json(self) -> dict[str, object]:
        """The unit's semantic content as a JSON-able dict, for a backend that
        marshals it across a boundary (e.g. a Rust wheel's ``FormalizeInput.component``).
        The shape is ecosystem-specific; the paired backend knows how to read it."""
        ...

type ContractSort = Literal["dynamic", "singleton", "multiple"]


class ExternalDependency(BaseModel):
    external_actor: str = Field(description="The name of the external actor interacted with")
    description : str = Field(description="A description of the interaction with the external actor")

class ComponentInteraction(BaseModel):
    contract_name: ContractName = Field(description="The conceptual name of the contract interacted with (matching the `name` field of an ExplicitContract in the application)")
    component : ComponentName | None = Field(description="The specific component within that contract interacted with")
    description : str = Field(description="A description of the interaction with the contract component.")

type Interaction = ComponentInteraction | ExternalDependency

class ContractComponent(BaseModel):
    """
    A single major "component" within a contract.
    """
    name: ComponentName = Field(description="A short, concise name of the component")
    description: str = Field(description="A longer description describing *what* this component does, not *how* it does it.")
    external_entry_points : list[str] = Field(description="The signatures/names of any external entry points explicitly part of this component")
    state_variables : list[str] = Field(description="The name & types of any storage/state variables explicitly linked to this entry point")
    interactions: list[Interaction] = Field(description="A list of interactions with other components; either external actors or other components described in this system")
    requirements : list[str] = Field(description="A list of natural language requirements for this component, i.e., it's behavioral specification")

    @cached_property
    def intra_application_interactions(self) -> list[ComponentInteraction]:
        to_ret : list[ComponentInteraction] = []
        for int in self.interactions:
            if isinstance(int, ComponentInteraction) and int.contract_name != self.name:
                to_ret.append(int)
        return to_ret

class ExplicitContract(BaseModel):
    """
    A concrete contract type in the system.
    """
    sort: ContractSort = Field(description=("The sort of the contract. `dynamic` if instances of this type are "
        "dynamically created by the system itself. `multiple` if multiple instances are expected to be "
        "deployed by some external actor/administrator. `singleton` if only one instance will exist in a deployed system."))
    name: ContractName = Field(description=(
        "A short, conceptual label for this contract, used to refer to it across the "
        "system description. May be the same as solidity_identifier when the design "
        "doc names the contract by its Solidity identifier directly."
    ))
    solidity_identifier: SolidityIdentifier = Field(
        pattern=r"^[a-zA-Z_$][a-zA-Z0-9_$]*$",
        description=(
            "The Solidity identifier this contract will be deployed/compiled under. "
            "Derived from authoritative sources where possible (see system analysis "
            "prompt). Always a syntactically valid Solidity identifier."
        ),
    )
    description : str = Field(description="A short description of what this contract's role is in the system")
    components : list[ContractComponent] = Field(description="Components making up this contract.")

#: The frame every LLM-authored path field in this module is written in. Stated once and
#: spliced into each such description so the three of them cannot drift apart.
PROJECT_RELATIVE = (
    "The path is relative to the project root — the directory the file tools list and read "
    "from, not the directory the contract happens to sit in."
)

class SourceExplicitContract(ExplicitContract):
    """
    A concrete contract type in the system.
    """
    path: str = Field(description=(
        "The relative path to the file which defines the contract type this represents. "
        + PROJECT_RELATIVE
    ))

class HarnessDefinition(BaseModel):
    path: str
    name: SolidityIdentifier

class HarnessedExplicitContract(SourceExplicitContract):
    harnesses: list[HarnessDefinition]

class ExternalActor(BaseModel):
    """
    Some "external actor" to the system. This may be an administrator, an EOA,
    or some off-chain component, or a contract deployed and managed by someone else.
    """
    name: str = Field(description="A short, unique identifier for this external actor")
    description : str = Field(description="A short, technical description of this external actor")
    assumptions: list[str] = Field(description="A list of assumptions or requirements about this external actor's behavior")

class SourceExternalActor(ExternalActor):
    """
    Some "external actor" to the system. This may be an administrator, an EOA,
    or some off-chain component, or a contract deployed and managed by someone else.
    """
    path : str | None = Field(description=(
        "The relative path to the interface describing this external actor, if relevant. "
        + PROJECT_RELATIVE
    ))

type SystemComponent = ExternalActor | ExplicitContract

# Bound is ``BaseModel`` (not ``SystemComponent``) so non-EVM ecosystems can parameterize it
# with their own component unions (e.g. Solana's programs/authorities); the EVM subclasses below
# still pin the concrete ``SystemComponent`` union.
class BaseApplication[T : BaseModel](BaseModel):
    application_type: str = Field(description="A concise, description of the type of application (AMM/Liquidity Provider/etc.)")
    description: str = Field(description="A description of the application's main functionality (2 - 3 sentences max)")
    components : list[T] = Field(description="The system components (explicit contract & external actors) that comprise this application")

class Application(BaseApplication[SystemComponent]):
    """
    A description of the application.
    """

    @cached_property
    def contract_components(self) -> list[ExplicitContract]:
        to_ret = []
        for c in self.components:
            if not isinstance(c, ExplicitContract):
                continue
            to_ret.append(c)
        return to_ret
    
class SourceApplication(BaseApplication[SourceExplicitContract | SourceExternalActor]):
    """
    A description of the application.
    """
    @cached_property
    def contract_components(self) -> list[SourceExplicitContract]:
        to_ret = []
        for c in self.components:
            if not isinstance(c, SourceExplicitContract):
                continue
            to_ret.append(c)
        return to_ret

class HarnessedApplication(BaseApplication[HarnessedExplicitContract | SourceExternalActor]):
    @cached_property
    def contract_components(self) -> list[HarnessedExplicitContract]:
        to_ret = []
        for c in self.components:
            if not isinstance(c, HarnessedExplicitContract):
                continue
            to_ret.append(c)
        return to_ret


class FromSourceContract(ExplicitContract):
    """Base for contracts in the ``from-current-source`` (natspec
    ``update``/``existing``) workflow.

    Split into two concrete variants by relationship to the change being
    built: :class:`ExistingFromSource` (contract is already in the source
    tree, either untouched or being edited) and :class:`FreshFromSource`
    (new contract being introduced by this task — no source path yet).
    """


class ExistingFromSource(FromSourceContract):
    """An already-present contract in the source tree."""
    path: str = Field(description=(
        "The relative path to the file defining this contract. " + PROJECT_RELATIVE
    ))
    tag: Literal["unchanged", "edited"] = Field(description=(
        "Relationship of this contract to the change being built: "
        "'unchanged' if it's an existing dependency left as-is, "
        "'edited' if an existing contract is being modified for this task."
    ))


class FreshFromSource(FromSourceContract):
    """A new contract being introduced by this task — no source path yet."""
    tag: Literal["new"] = Field(description=(
        "This contract is being introduced by this task; there is no existing "
        "source file for it yet."
    ))


class FromSourceApplication(BaseApplication[ExistingFromSource | FreshFromSource | SourceExternalActor]):
    """Application variant for the ``from-current-source`` workflow — each
    explicit contract is tagged ``edited`` / ``unchanged`` / ``new`` via the
    :class:`FromSourceContract` subtype split.
    """
    @cached_property
    def contract_components(self) -> list[FromSourceContract]:
        to_ret: list[FromSourceContract] = []
        for c in self.components:
            if not isinstance(c, FromSourceContract):
                continue
            to_ret.append(c)
        return to_ret


type NatspecApplication = FromSourceApplication | Application
type AnyApplication = Application | SourceApplication | HarnessedApplication | FromSourceApplication

@dataclass
class ContractInstance:
    ind: int
    app: AnyApplication

    @property
    def contract(self) -> ExplicitContract:
        return self.app.contract_components[self.ind]

    @cached_property
    def sibling_contracts(self) -> list[ExplicitContract]:
        to_ret : list[ExplicitContract] = []
        for (ind, c) in enumerate(self.app.contract_components):
            if ind == self.ind:
                continue
            to_ret.append(c)
        return to_ret

@dataclass
class ContractComponentInstance:
    ind: int
    _contract: ContractInstance

    @property
    def app(self) -> AnyApplication:
        return self._contract.app
    
    @property
    def contract(self) -> ExplicitContract:
        return self._contract.contract
    
    @property
    def ommer_contracts(self) -> list[ExplicitContract]:
        return self._contract.sibling_contracts

    @property
    def contract_index(self) -> int:
        """Index of the parent contract within the application."""
        return self._contract.ind

    @property
    def component(self) -> ContractComponent:
        return self.contract.components[self.ind]

    @property
    def slugified_name(self) -> str:
        """Filesystem-safe slug for this component, used as an output filename base.
        Slug uniqueness within a contract is guaranteed upstream: component analysis
        rejects any application whose sibling components slugify to the same id (see
        ``validate_solidity_connectivity``), so no disambiguation is needed here."""
        return slugify_filename(self.component.name)

    # -- FeatureUnit protocol (the ecosystem-agnostic view the driver consumes) ---------
    @property
    def display_name(self) -> ComponentName:
        return self.component.name

    @property
    def slug(self) -> str:
        return self.slugified_name

    @property
    def unit_index(self) -> int:
        return self.ind

    @property
    def owner(self) -> SourceIdentifier | CrossOwner:
        return self.contract.solidity_identifier

    def cache_material(self) -> str:
        return "|".join([self.app.model_dump_json(), str(self.ind), str(self._contract.ind)])

    def context_tag(self) -> dict[str, object]:
        return {"component": self.component.model_dump()}

    def feature_json(self) -> dict[str, object]:
        return self.component.model_dump(mode="json")

    @staticmethod
    def from_app(
        app: AnyApplication,
        contract_index: int,
        component_index: int,
    ) -> "ContractComponentInstance":
        """Reconstruct from an application model and indices."""
        return ContractComponentInstance(
            ind=component_index,
            _contract=ContractInstance(ind=contract_index, app=app),
        )

class CrossUnitHasNoContract(TypeError):
    """Raised where code written for one contract's component reaches the cross unit."""


@dataclass
class CrossContractComponentInstance(ContractComponentInstance):
    """A unit of properties about several main contracts of a run together.

    It belongs to no one contract. Its ``component`` is named ``name`` and describes the interplay
    of ``mains``; ``ind`` is its index among the run's cross units. Everything that reads one
    contract (``contract``, ``ommer_contracts``, ``contract_index``) raises
    :class:`CrossUnitHasNoContract`. Only a run of several main contracts has cross units, and
    such a run writes no specs, so the code that formalizes a component never receives one.
    """

    mains: tuple[ContractInstance, ...] = ()
    name: ComponentName = ComponentName("")

    @staticmethod
    def of(
        mains: Sequence[ContractInstance], name: ComponentName, index: int
    ) -> "CrossContractComponentInstance":
        if len(mains) < 2:
            raise ValueError("a cross unit needs several main contracts")
        return CrossContractComponentInstance(
            ind=index, _contract=mains[0], mains=tuple(mains), name=name,
        )

    @property
    def contract(self) -> ExplicitContract:
        raise CrossUnitHasNoContract("the cross-contract unit belongs to no one contract")

    @property
    def ommer_contracts(self) -> list[ExplicitContract]:
        raise CrossUnitHasNoContract("the cross-contract unit belongs to no one contract")

    @property
    def contract_index(self) -> int:
        raise CrossUnitHasNoContract("the cross-contract unit belongs to no one contract")

    @property
    def component(self) -> ContractComponent:
        names = ", ".join(m.contract.solidity_identifier for m in self.mains)
        return ContractComponent(
            name=self.name,
            description=f"How the main contracts {names} work together.",
            external_entry_points=[],
            state_variables=[],
            interactions=[],
            requirements=[],
        )

    @property
    def owner(self) -> SourceIdentifier | CrossOwner:
        return CROSS_OWNER

    def cache_material(self) -> str:
        return "|".join([
            self.app.model_dump_json(), CROSS_OWNER, self.name, *(str(m.ind) for m in self.mains),
        ])


# The structural shape a template-param TypedDict must have to be marked: a
# ``sort`` plus a per-component ``context``. Used only as the ``@component_context``
# bound, so the decorator statically rejects param dicts that don't actually carry
# these two fields.
#
# ``context`` is the ``FeatureUnit`` protocol, not one ecosystem's unit: each ecosystem
# declares its own param dict naming its *concrete* unit (EVM's
# ``ContractComponentInstance``, Solana's ``SolanaComponentInstance``), and each conforms
# here. ``ReadOnly`` is what makes that widening sound — a read-only item is covariant, so
# a dict whose ``context`` is one concrete unit satisfies a protocol asking for any.
class ComponentContextProtocol(TypedDict):
    sort: ReadOnly[Sort]
    context: ReadOnly[FeatureUnit | None]

# Dunder attribute stamped on marked classes. A trailing-underscore-pair name so
# it is never subject to identifier name-mangling.
_context_marker_attr = "__template_ctxt_params__"


def component_context[T: ComponentContextProtocol](t: type[T]) -> type[T]:
    """Assert a template-param TypedDict conforms to the context-param shape, and
    mark it for coherent fuzzing. Two roles:

    * **Conformance check.** Python has no native way to declare that a TypedDict
      "implements" a shape — TypedDict inheritance only *adds* keys, it can't
      assert that a separately-declared dict (e.g. one that already extends some
      other params base) matches a protocol. Routing the dict through this
      decorator, whose parameter is bound ``T: ComponentContextProtocol``, makes
      the type checker verify at the declaration site that it really carries
      ``sort: Sort`` and a ``context`` that is some ``FeatureUnit``. The dict is
      returned unchanged, so this is a purely checked pass-through.
    * **Runtime marker.** Stamps ``_context_marker_attr`` on the class object (not
      on instances). The template fuzz test discovers marked classes by this
      attribute and, for each, reads the *declared* ``context`` type and draws a unit
      of it coherent with the drawn ``sort`` rather than independently — templates
      read sort-gated, subtype-specific fields off the context, so an incoherent pair
      renders into a crash (see ``tests/test_fuzzed_templates.py``). This is why each
      ecosystem's param dict must name its concrete unit type: the ``FeatureUnit``
      protocol is not something the fuzzer can construct.

    The marker is an attribute, not an annotation, so it never appears among the
    TypedDict's keys (``get_type_hints`` / ``__required_keys__`` are untouched).
    Because TypedDict class attributes are not inherited by derived TypedDicts, each
    concrete param dict must be decorated directly — marking a base does not
    propagate.
    """
    setattr(t, _context_marker_attr, True)
    return t
