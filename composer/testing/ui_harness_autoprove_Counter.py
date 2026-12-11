"""
Fake-LLM end-to-end UI harness for ``tui_autoprove.py`` (auto-prove
multi-agent pipeline).

Substitutes the real ``ChatAnthropic`` built via
``composer.llm.registry.get_provider_for(...).builder_for(...)`` with a
``FakeMessagesListChatModel`` preloaded with a hand-authored tape of
responses. Every other part of the pipeline runs normally — ``AutoProveApp``
TUI, real tool execution (solc, Typechecker.jar, certoraTypeCheck.py,
the real Certora prover, PreAudit subprocess), workflow graphs,
checkpointing, Postgres-backed store/checkpointer, RAG.

Scenario inputs and wiring instructions live under
``composer/testing/scenarios/autoprove_counter/``.

The scenario is deliberately constrained to one contract with one component
so that the per-component ``asyncio.gather`` fan-outs in the extraction and
CVL phases collapse to a single lane each. Multiple properties are still
authored per-phase — a single authoring agent services them sequentially, so
each lane stays linear.

``AutoProveTaskHandler.format_hitl_prompt`` raises ``NotImplementedError``
— there is no Textual-side HITL prompt in this pipeline. The interactive
post-bug-analysis *refinement conversation* is a different mechanism: it
runs through a ``RichConsoleConversationClient`` outside the Textual
screen and consumes plain-text human input from stdin. **Run the pipeline
with ``--interactive``** to exercise it — the refinement conversation's four
tape entries live in the ``extract-0`` lane, after the property-extraction
entries. Routing is per-lane now, so skipping ``--interactive`` just leaves
those entries unconsumed rather than corrupting another phase. Every
expected human reply is embedded as a ``[TAPE EXPECTATION: respond ...]``
marker inside the preceding AI message so the operator running the harness
knows what to type.

Lanes and call order
--------------------
The pipeline runs several phases concurrently (``asyncio.gather``), so there
is no single global call order any more. ``HarnessFakeLLM`` routes each call
to a per-phase *lane* keyed by the ``run_task`` task_id (read from the
``get_current_task_id`` ContextVar that ``run_task`` sets). Within a lane the
calls happen in the order authored below; sub-agents (CEX analyzer,
cvl_research, code_explorer) inherit their parent phase's task_id, so their
responses live in the parent's lane.

    system-analysis : run_component_analysis (+ code_explorer sub-agent)
    harness         : run_harness_creation / classifier_agent
    autosetup       : run_autosetup_phase — a subprocess, makes NO LLM calls,
                      so it has no lane
    ── after harness creation, these lanes run concurrently ──
    extract-0        : run_property_inference (+ refinement when --interactive)
    ── formalization, after the pre-formalization setup joins ──
    formalize-0      : batch_cvl_generation, component=<one>
                        (+ cvl_research, code_explorer, feedback ×2, CEX ×1 —
                        surfaces the real ``incrementOther`` implementation bug)
    ── final, best-effort report phase ──
    report           : build_report → call_grouping_llm (one structured-output
                        call partitioning the formalized properties into groups)

    Per-component lanes are ``extract-{component index}`` / ``formalize-{component
    index}`` (from ``pipeline.core``); the Counter has a single component, index 0.
"""

from typing import Any
import uuid

from composer.testing.harness_tape import HarnessFakeLLM, install_fake_llm
from composer.spec.source.prover import STUCK_RULE_NAG_THRESHOLD
from composer.spec.source.task_ids import (
    DESIGN_DOC_DISCOVERY_TASK_ID,
    SYSTEM_ANALYSIS_TASK_ID, HARNESS_TASK_ID, REPORT_TASK_ID,
)
from composer.pipeline.core import extract_task_id, formalize_task_id

from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.messages.tool import ToolCall


def _tc(tool: str, **args: Any) -> ToolCall:
    """Tool-call dict with a unique ``id`` (LangGraph binds tool responses back
    to calls by id, so every entry needs its own). ``tool`` is the tool name;
    ``**args`` are the call arguments (so a tool with a ``name`` argument works)."""
    return {
        "id": f"toolu_{uuid.uuid4().hex[:20]}",
        "name": tool,
        "args": args,
        "type": "tool_call",
    }


def _ai(text: str = "", *tool_calls: ToolCall) -> AIMessage:
    """Build a tape entry: optional text + zero or more tool_calls. LangGraph's
    agent loop transitions to the tools node when ``tool_calls`` is non-empty,
    and to END (returning to output_key extraction) otherwise."""
    content: list[str | dict] = []
    if text:
        content.append(text)
    content.extend(
        {"type": "tool_use", "id": t["id"], "name": t["name"], "input": t["args"]}
        for t in tool_calls
    )
    return AIMessage(content=content, tool_calls=list(tool_calls))


# ---------------------------------------------------------------------------
# Scenario artifacts (Solidity + CVL)
# ---------------------------------------------------------------------------
#
# The Solidity source is staged on disk in
# ``composer/testing/scenarios/autoprove_counter/src/Counter.sol``. These CVL
# strings are emitted as ``put_buffer`` arguments during the component-CVL
# phase. Real tools validate them:
#
#   - Typechecker.jar  — gatekeeps ``put_buffer`` (rejects parse errors).
#   - Certora prover   — gatekeeps ``submit_buffer`` / ``collect_results``
#                        (proves or CEXes the buffer).


# Intentionally malformed surface-syntax CVL. Triggers the Typechecker.jar
# rejection path on Q5's malformed ``put_buffer`` (a tool-coverage turn); the
# put is rejected and creates no buffer.
BROKEN_PARSE_CVL = """\
invariant not_valid_cvl()
    this is definitely not valid CVL syntax;
"""

# The author's first draft: the two increment() rules, but nothing for
# ``other_increments_by_one``. Typechecks (it is COMPONENT_CVL minus its last rule),
# so it is the feedback judge rather than the Typechecker that rejects it, on
# coverage. Drives the good=False -> revise -> good=True round of the tape.
PARTIAL_COMPONENT_CVL = """\
methods {
    function count() external returns (uint256) envfree;
    function increments(address) external returns (uint256) envfree;
    function increment() external;
    function incrementOther(address) external;
}

rule increment_increases_count {
    env e;
    mathint before = count();
    increment(e);
    assert to_mathint(count()) == before + 1,
        "increment() must increase count by exactly 1";
}

rule increment_increases_sender_tally {
    env e;
    address s = e.msg.sender;
    mathint before = increments(s);
    increment(e);
    assert to_mathint(increments(s)) == before + 1,
        "increment() must increase increments[msg.sender] by exactly 1";
}
"""

# Component-CVL spec: three rules covering all three extracted properties.
# The first two rules verify on the first prover run. The third rule —
# ``incrementOther_credits_target_when_distinct`` — CEXes against
# ``Counter.incrementOther`` (which has a real off-target bug: it credits
# ``msg.sender`` instead of ``other``). The tape responds to that CEX by
# calling ``expect_rule_failure`` to mark the rule as surfacing a real
# implementation bug, then re-collects to refresh the buffer's completion
# stamp — the failure is forgiven as expected-to-fail, not excluded from the run.
COMPONENT_CVL = """\
methods {
    function count() external returns (uint256) envfree;
    function increments(address) external returns (uint256) envfree;
    function increment() external;
    function incrementOther(address) external;
}

rule increment_increases_count {
    env e;
    mathint before = count();
    increment(e);
    assert to_mathint(count()) == before + 1,
        "increment() must increase count by exactly 1";
}

rule increment_increases_sender_tally {
    env e;
    address s = e.msg.sender;
    mathint before = increments(s);
    increment(e);
    assert to_mathint(increments(s)) == before + 1,
        "increment() must increase increments[msg.sender] by exactly 1";
}

rule incrementOther_credits_target_when_distinct {
    env e;
    address other;
    require other != 0;
    require other != e.msg.sender;
    mathint before_other = increments(other);
    incrementOther(e, other);
    assert to_mathint(increments(other)) == before_other + 1,
        "incrementOther(other) must increase increments[other] by exactly 1 when other != msg.sender";
}
"""


# ---------------------------------------------------------------------------
# SourceApplication payload — emitted by the component-analysis result tool
# ---------------------------------------------------------------------------
#
# Shape must satisfy pydantic validation of
# ``composer.spec.system_model.SourceApplication`` AND the
# ``validate_solidity_connectivity`` validator: unique names, all referenced
# components / external actors exist, and every declared ``path`` names a real
# file under the scenario's project root. One SourceExplicitContract ("Counter")
# with one ContractComponent ("Increment"), no interactions, no external
# actors — minimal valid shape.

_APP_RESULT = {
    "application_type": "Counter",
    "description": (
        "A minimal singleton Counter application that maintains a global "
        "count and a per-caller tally of invocations via two external "
        "entry points (``increment`` and ``incrementOther``)."
    ),
    "components": [
        {
            "sort": "singleton",
            "name": "Counter",
            "path": "src/Counter.sol",
            "description": (
                "The only contract in the system; owns the count and per-"
                "caller tally state and the two increment entry points."
            ),
            "solidity_identifier": "Counter",
            "components": [
                {
                    "name": "Increment",
                    "description": (
                        "Handles all count updates through the "
                        "``increment()`` and ``incrementOther(address)`` "
                        "external entry points."
                    ),
                    "external_entry_points": [
                        "increment()", "incrementOther(address)"
                    ],
                    "state_variables": [
                        "uint256 count",
                        "mapping(address => uint256) increments",
                    ],
                    "interactions": [],
                    "requirements": [
                        "Each call to increment() increases count by exactly 1.",
                        "Each call to increment() increases increments[msg.sender] by exactly 1.",
                        "Each call to incrementOther(other) increases increments[other] by exactly 1.",
                        "increment() must not revert under normal operation.",
                    ],
                }
            ],
        }
    ],
}


# ---------------------------------------------------------------------------
# AgentSystemDescription payload — emitted by the classifier-agent result tool
# ---------------------------------------------------------------------------
#
# Shape must satisfy pydantic validation of
# ``composer.spec.source.harness.AgentSystemDescription`` AND the
# ``classifier_agent`` validator: every ``transitive_closure[*].solidity_identifier``
# must map to a known SourceExplicitContract, every ``external_interfaces[*].name``
# must map to a known SourceExternalActor (with a path).
#
# We use ``harness_determination=None`` (→ ``num_instances`` None) so
# ``needs_harnessing()`` returns False and the harness-generation sub-agent is
# skipped. ``erc20_contracts=[]`` and ``external_interfaces=[]`` so the
# summaries sub-agent is skipped.

_CLASSIFIER_RESULT = {
    "non_trivial_state": (
        "A non-trivial state has been reached once at least one call to "
        "increment() has executed: count > 0 and increments[msg.sender] > 0 "
        "for that sender."
    ),
    "transitive_closure": [
        {
            "link_fields": [],
            "harness_determination": None,
            "solidity_identifier": "Counter"
        }
    ],
    "erc20_contracts": [],
    "external_interfaces": [],
}


# ---------------------------------------------------------------------------
# PropertyFormulation payloads — emitted by the bug-analysis result tool
# ---------------------------------------------------------------------------
#
# The bug-analysis agent's result schema is ``list[PropertyFormulation]``
# wrapped via the ``(type, doc)`` overload of ``result_tool_generator``, so
# the tool args are ``{"value": [...]}``.

_BUG_ANALYSIS_PROPS = [
    {
        "title": "count_increments_by_one",
        "methods": ["increment()"],
        "sort": "safety_property",
        "description": (
            "After calling increment(), the global count must be exactly "
            "one greater than before the call."
        ),
    },
    {
        "title": "sender_increments_by_one",
        "methods": ["increment()"],
        "sort": "safety_property",
        "description": (
            "After calling increment(), increments[msg.sender] must be "
            "exactly one greater than before the call."
        ),
    },
    {
        "title": "other_increments_by_one",
        "methods": ["incrementOther(address)"],
        "sort": "safety_property",
        "description": (
            "After calling incrementOther(other), increments[other] must "
            "be exactly one greater than before the call."
        ),
    },
]


# After the user works through the refinement conversation, the AI is asked
# to refine property 3 (incrementOther) so that it is explicit about which
# storage slot is supposed to move and which is supposed to stay put. The
# updated list is what eventually feeds the component-CVL phase.

_REFINED_BUG_ANALYSIS_PROPS = [
    {
        "title": "count_increments_by_one",
        "methods": ["increment()"],
        "sort": "safety_property",
        "description": (
            "After calling increment(), the global count must be exactly "
            "one greater than before the call."
        ),
    },
    {
        "title": "sender_increments_by_one",
        "methods": ["increment()"],
        "sort": "safety_property",
        "description": (
            "After calling increment(), increments[msg.sender] must be "
            "exactly one greater than before the call."
        ),
    },
    {
        "title": "other_increments_by_one",
        "methods": ["incrementOther(address)"],
        "sort": "safety_property",
        "description": (
            "After calling incrementOther(other) with other != msg.sender, "
            "increments[other] must increase by exactly 1 and "
            "increments[msg.sender] must be unchanged."
        ),
    },
]


# ---------------------------------------------------------------------------
# The tape
# ---------------------------------------------------------------------------
#
# Authored as one list per phase ("lane"), assembled into the per-lane
# ``_AUTOPROVE_TAPE`` dict at the bottom. HarnessFakeLLM serves each LLM call
# from its lane's cursor (keyed by run_task task_id), so the scripted responses
# stay correct even though the pipeline runs phases concurrently. Within a lane,
# entries are popped in order; if the pipeline issues a call the lane doesn't
# have, the fake raises. Editing the tape is the cheap loop.

_SYSTEM_ANALYSIS_TAPE: list[BaseMessage] = [

    # ───────────────────────────────────────────────────────────────────
    # P1. Component analysis (run_component_analysis → SourceApplication)
    # ───────────────────────────────────────────────────────────────────
    # Tools available: memory, write_rough_draft, read_rough_draft,
    #   source_tools = list_files, get_file, grep_files, code_explorer,
    #                  code_document_ref.
    # Validator: validate_solidity_connectivity (graph wellformedness plus the
    #   existence of every declared source path; no drafted requirement — we can
    #   hit `result` at any time once the application shape is correct).

    # P1.1 — exercise memory + list_files + get_file. Memory paths must sit
    # under /memories; `view /memories` is the harmless exercise.
    _ai(
        "Cataloguing memory and surveying the project layout.",
        _tc("memory", command="view", path="/memories"),
        _tc("list_files"),
        _tc("get_file", path="src/Counter.sol"),
    ),

    # P1.2 — exercise grep_files. Returns matches for `increment` in the
    # source; the agent uses the result to narrow understanding.
    _ai(
        "Grepping for the entry point symbol.",
        _tc(
            "grep_files",
            search_string="increment",
            matching_lines=False,
        ),
    ),

    # P1.3 — exercise code_explorer. This spawns the code-explorer sub-agent
    # (CE.1..CE.2 below). The indexed variant caches by normalized question
    # hash; subsequent code_explorer calls with the same question return
    # without an LLM call, so we only pay for it here. Tool is registered
    # as ``code_explorer`` by ``indexed_code_explorer_tool`` — note the
    # ``source_displays()`` mapping uses the stale key ``explore_code``,
    # but the tool itself is dispatched under ``code_explorer``.
    _ai(
        "Delegating a state-shape question to the code-explorer sub-agent.",
        _tc(
            "code_explorer",
            question=(
                "What storage state does the Counter contract maintain, and "
                "which function modifies it?"
            ),
        ),
    ),

    # CE.1 — code-explorer sub-agent turn 1. Tools: base_source_tools
    # (list_files, get_file, grep_files) + result. The sub-agent has no
    # memory/rough_draft tools (see composer/spec/code_explorer.py).
    _ai(
        "Explorer: inspecting Counter.sol.",
        _tc("get_file", path="src/Counter.sol"),
    ),

    # CE.2 — code-explorer result. Schema is (str, "Your findings about
    # the source code"), so args are {"value": "..."}.
    _ai(
        "Explorer: findings ready.",
        _tc(
            "result",
            value=(
                "Counter stores `uint256 public count` and "
                "`mapping(address => uint256) public increments`. Both are "
                "mutated by the single external entry point `increment()`, "
                "which adds 1 to `count` and 1 to `increments[msg.sender]`."
            ),
        ),
    ),

    # P1.4 — exercise rough_draft tools before result. No drafted validator
    # in this phase, so the order is just for coverage.
    _ai(
        "Drafting a one-paragraph summary for self-reference.",
        _tc(
            "write_rough_draft",
            rough_draft=(
                "Counter is a singleton with one component (Increment). "
                "State: count (uint256) + increments (address→uint256). "
                "One entry: increment(). No external interactions."
            ),
        ),
    ),
    _ai(
        "Reading back the draft before emitting the application model.",
        _tc("read_rough_draft"),
    ),

    # P1.5 — emit the SourceApplication. Satisfies validate_solidity_connectivity
    # (unique names, no dangling interaction references since there are no
    # interactions, and a declared path that exists in the scenario tree).
    _ai(
        "Application model ready.",
        _tc("result", **_APP_RESULT),
    ),

    # ───────────────────────────────────────────────────────────────────
    # P2. Classifier agent (run_harness_creation → classifier_agent →
    #     AgentSystemDescription)
    # ───────────────────────────────────────────────────────────────────
    # Tools available: memory, source_tools, result.
    # Validator: every transitive_closure[*].name must be a known
    #   SourceExplicitContract and every external_interfaces[*].name must
    #   be a known SourceExternalActor with a non-None path. We return zero
    #   external interfaces and only "Counter" in the closure.
    #
    # After this result, `needs_harnessing()` returns False
    # (num_instances=None) so generate_harnesses is skipped. Empty erc20 +
    # empty external_interfaces means setup_summaries is skipped by
    # `run_autoprove_pipeline`.
    #
    # The preaudit subprocess runs between this phase and the invariant
    # phase — it's a real `python -m orchestrator` call and does not
    # consume LLM calls.

]

_HARNESS_TAPE: list[BaseMessage] = [

    # P2.1 — exercise list_files in this agent's thread (different from
    # the P1 thread, so the listing call re-runs against the real fs).
    _ai(
        "Classifier: surveying project contents before classifying.",
        _tc("list_files"),
    ),

    # P2.2 — emit the AgentSystemDescription. Empty external_interfaces +
    # empty erc20_contracts + num_instances=None short-circuits the next
    # two pipeline phases (harnessing + summaries).
    _ai(
        "Counter is standalone — no harnessing, no external summaries.",
        _tc("result", **_CLASSIFIER_RESULT),
    ),

    # ───────────────────────────────────────────────────────────────────
    # P3. Bug analysis (run_bug_analysis, 1 component)
    # ───────────────────────────────────────────────────────────────────
    # Tools available: rough_draft (via get_rough_draft_tools),
    #   bug_analysis_tools (= source_tools), result.
    # Validator: standard bind_standard (output_key). Result schema is
    #   (list[PropertyFormulation], "The security properties ..."), so args
    #   are {"value": [...]}.
    #
    # `refinement` is None from the pipeline, so there is NO refinement-loop
    # conversation after this — once `result` fires, the phase ends.

]

_BUG_TAPE: list[BaseMessage] = [

    # P3.1 — exercise source_tools + rough_draft. No drafted requirement,
    # kept for coverage.
    _ai(
        "Bug analysis: inspecting the entry point source.",
        _tc("get_file", path="src/Counter.sol"),
        _tc(
            "write_rough_draft",
            rough_draft=(
                "increment() unconditionally adds 1 to count and 1 to "
                "increments[msg.sender]. incrementOther(other) is meant "
                "to credit increments[other] but the implementation looks "
                "off — flag a property over its intended behavior. Three "
                "safety properties total: (a) increment() bumps count "
                "by 1, (b) increment() bumps increments[msg.sender] by 1, "
                "(c) incrementOther(other) bumps increments[other] by 1."
            ),
        ),
    ),

    # P3.2 — read draft before emitting result.
    _ai(
        "Bug analysis: re-reading the draft.",
        _tc("read_rough_draft"),
    ),

    # P3.3 — emit all three properties in one result call. Schema is the
    # ``_AgentRoundResult`` BaseModel (composer/spec/bug.py): ``items`` is the
    # property list and ``reasoning`` is a required narrative field — there
    # is no ``value`` wrapper here, unlike the tuple-shaped result tools.
    _ai(
        "Delivering the three extracted properties.",
        _tc(
            "result",
            items=_BUG_ANALYSIS_PROPS,
            reasoning=(
                "increment() unconditionally mutates two storage slots: it "
                "adds 1 to `count` and 1 to `increments[msg.sender]`. "
                "incrementOther(other) is documented to credit "
                "`increments[other]` by 1; whether the implementation "
                "actually does that is a question for the prover. The "
                "three pre/post equalities on those slots are the obvious "
                "safety properties; nothing else in the contract surface "
                "is worth formalizing at this stage."
            ),
        ),
    ),


    # ───────────────────────────────────────────────────────────────────
    # P4. Component CVL generation (batch_cvl_generation, component=<one>)
    # ───────────────────────────────────────────────────────────────────
    # The only authoring lane, so it carries the file's whole tool coverage
    # (research, guidance, skip/unskip, expect-fail/passage, the Typechecker
    # rejection path) as well as the judge good=False -> revise -> good=True
    # round and the surface-a-real-bug path.
    #
    # 3 refined properties from P3b.
    #
    # The spec contains three rules: two that hold against the
    # implementation and one (``incrementOther_credits_target_when_distinct``)
    # that CEXes because ``Counter.incrementOther`` has a real bug — it
    # credits ``msg.sender`` instead of ``other``. The author marks that
    # rule as expected-to-fail with a reason explaining the surfaced bug,
    # then re-runs the prover with the rule excluded so
    # ``validations[prover]`` can be stamped.

]

_CVL_TAPE: list[BaseMessage] = [

    # ── Tool coverage (Q1-Q9) ──────────────────────────────────────────
    # These turns exist to exercise tool dispatch, not to advance the spec.
    # They ran in the structural-invariant CVL lane until that phase was
    # removed; this is now the only authoring lane, so they live here.

    # Q1 — exercise the similarity + keyword search paths.
    _ai(
        "Surveying the CVL manual for rule and invariant patterns.",
        _tc(
            "cvl_manual_search",
            question=(
                "What is the syntax for declaring a parametric invariant "
                "in CVL?"
            ),
            similarity_cutoff=0.5,
            max_results=5,
            manual_section=[],
        ),
        _tc(
            "cvl_keyword_search",
            query={"any_of": [{"all_of": ["invariant"]}]},
            min_depth=0,
            limit=5,
        ),
    ),

    # Q2 — exercise section retrieval + recipe retrieval (hit path).
    _ai(
        "Fetching the Invariants section and retrieving a recipe.",
        _tc("get_cvl_manual_section", headers=["Invariants"]),
        _tc("get_cvl_recipe", id="R1"),
    ),

    # Q3 — exercise the recipe miss path + all three guidance tools + memory
    # view. The recipe id is expected to miss — the harness only cares about
    # exercising the tool dispatch, not the result value.
    _ai(
        "Checking for a recipe and pulling guidance.",
        _tc("get_cvl_recipe", id="R99"),
        _tc("erc20_guidance"),
        _tc("unresolved_call_guidance"),
        _tc("structural_invariant_guidance"),
        _tc("memory", command="view", path="/memories"),
    ),

    # Q4 — delegate a CVL-syntax question to the research sub-agent.
    # Spawns CR.{1-3}.
    _ai(
        "Delegating an invariant-syntax question to the researcher.",
        _tc(
            "cvl_research",
            question=(
                "What is the correct syntax to write an invariant over a "
                "single top-level uint256 storage field using "
                "currentContract?"
            ),
        ),
    ),

    # CR.1 — research sub-agent, turn 1. Tools: write_rough_draft,
    # read_rough_draft, base_rag_tools (cvl_manual_*, kb_*), result.
    # Validator `_wrote_rough_draft` rejects result until drafted=True.
    _ai(
        "Researcher: sketching an answer + pulling the manual section.",
        _tc(
            "write_rough_draft",
            rough_draft=(
                "Plan: quote the parametric-invariant syntax from the "
                "Invariants section of the manual. Give a worked example "
                "against a uint256 storage field called `count`."
            ),
        ),
        _tc(
            "cvl_manual_search",
            question="invariant syntax currentContract storage field",
            similarity_cutoff=0.5,
            max_results=5,
            manual_section=[],
        ),
    ),

    # CR.2 — research: read the draft so drafted flips true.
    _ai(
        "Researcher: reading the draft before answering.",
        _tc("read_rough_draft"),
    ),

    # CR.3 — research result. Schema is (str, "Your research findings"), so
    # args are {"value": "..."}.
    _ai(
        "Researcher: answer ready.",
        _tc(
            "result",
            value=(
                "An invariant over a single storage field uses the form:\n"
                "  invariant <name>()\n"
                "      currentContract.<field> <relational-op> <expr>;\n"
                "For a uint256 `count`, non-negativity is expressed as:\n"
                "  invariant count_nonneg()\n"
                "      currentContract.count >= 0;\n"
                "Parametric invariants quantify over free variables in the "
                "parameter list (e.g., `invariant f(address a) ...`)."
            ),
        ),
    ),

    # Q5 — intentionally malformed CVL via put_buffer. Typechecker.jar rejects
    # the parse, so the tool returns the error text and creates no buffer.
    _ai(
        "Drafting a scratch buffer.",
        _tc("put_buffer", name="scratch", cvl=BROKEN_PARSE_CVL),
    ),

    # Q6 — exercise get_cvl + record_skip against a real batch title.
    _ai(
        "Reading back the draft + recording a tentative skip.",
        _tc("get_cvl"),
        _tc(
            "record_skip",
            property_title="other_increments_by_one",
            reason=(
                "Tentative — will be undone on the next turn to exercise "
                "unskip_property."
            ),
        ),
    ),

    # Q7 — exercise unskip_property. Empty-reason sentinel in merge_skips
    # filters the entry out, so state["skipped"] returns to [].
    _ai(
        "Undoing the tentative skip.",
        _tc("unskip_property", property_title="other_increments_by_one"),
    ),

    # Q8 — exercise expect_rule_failure + expect_rule_passage as a pair. The
    # rule name needn't match anything in curr_spec — both tools just record a
    # rule_skips entry. `expect_rule_passage` removes it with the DELETE_SKIP
    # sentinel, so state["rule_skips"] returns to {} before R1 puts the real
    # spec. (The load-bearing expect_rule_failure is R4, further down.)
    _ai(
        "Marking a rule expected-to-fail...",
        _tc(
            "expect_rule_failure",
            rule_name="count_zero",
            reason=(
                "Tentative mark — about to unmark to exercise the paired "
                "expect_rule_passage tool."
            ),
        ),
    ),
    _ai(
        "Actually, just kidding",
        _tc("expect_rule_passage", rule_name="count_zero"),
    ),

    # ── The component spec proper ──────────────────────────────────────

    # R1 — put the incomplete first draft as a run-target buffer covering only the two
    # increment() properties. Typechecks, so it reaches the judge (which rejects on coverage).
    _ai(
        "Writing a first pass as a run-target buffer.",
        _tc(
            "put_buffer",
            name="core",
            cvl=PARTIAL_COMPONENT_CVL,
            property_rules={
                "count_increments_by_one": ["increment_increases_count"],
                "sender_increments_by_one": ["increment_increases_sender_tally"],
            },
        ),
    ),

    # R2 — request feedback. Spawns J1.{1-3}. The judge returns good=False, so
    # the buffer's feedback validation is NOT stamped and the author must revise.
    _ai(
        "Requesting judge feedback on the first draft.",
        _tc("feedback_tool"),
    ),

    # J1.1 — feedback judge, first invocation, turn 1.
    _ai(
        "Judge: inspecting the draft.",
        _tc("get_cvl"),
        _tc(
            "write_rough_draft",
            rough_draft=(
                "Two rules, both about increment(). Nothing addresses "
                "other_increments_by_one, and it carries no skip "
                "declaration. Coverage is incomplete. Verdict: NOT GOOD."
            ),
        ),
    ),
    _ai(
        "Judge: reading the draft.",
        _tc("read_rough_draft"),
    ),
    # J1.3 — good=False. No digest stamped; the author has to come back.
    _ai(
        "Judge: rejecting the draft on coverage.",
        _tc(
            "result",
            good=False,
            feedback=(
                "The property other_increments_by_one is neither formalized "
                "nor skipped. Add a rule for incrementOther(address), or "
                "record a skip with a justification."
            ),
        ),
    ),

    # R3 — author addresses the feedback by re-putting the buffer with the full
    # three-rule spec and assigning all three properties. Changing the buffer
    # content invalidates any prior stamp regardless.
    _ai(
        "Adding the missing incrementOther rule and assigning all three properties.",
        _tc(
            "put_buffer",
            name="core",
            cvl=COMPONENT_CVL,
            property_rules={
                "count_increments_by_one": ["increment_increases_count"],
                "sender_increments_by_one": ["increment_increases_sender_tally"],
                "other_increments_by_one": ["incrementOther_credits_target_when_distinct"],
            },
        ),
    ),

    # R4 — second feedback round. Spawns J2.{1-3}, which approves.
    _ai(
        "Requesting judge feedback on the revised spec.",
        _tc("feedback_tool"),
    ),

    # J2.1 — feedback judge, second invocation, turn 1.
    _ai(
        "Judge: inspecting the revised spec.",
        _tc("get_cvl"),
        _tc(
            "write_rough_draft",
            rough_draft=(
                "Three rules, each asserting the exact post-condition for "
                "its respective property. The incrementOther rule "
                "constrains other != msg.sender per the refined property. "
                "Coverage is complete. Verdict: GOOD."
            ),
        ),
    ),
    _ai(
        "Judge: reading the draft.",
        _tc("read_rough_draft"),
    ),
    # J2.3 — good=True verdict. Stamps the buffer's feedback validation at its
    # current digest (which includes its claimed properties). rule_skips enters
    # only the prover stamp, so the later expect_rule_failure won't invalidate
    # this one.
    _ai(
        "Judge: approving the component spec.",
        _tc("result", good=True, feedback=""),
    ),

    # R5 — first prover run: submit the buffer, then collect its result. The two
    # increment() rules verify; the incrementOther rule CEXes (msg.sender credited
    # instead of other). The buffer is not complete, so the completion gate stays
    # closed. Exactly ONE violated rule → exactly ONE ``analyze_cex_raw`` LLM call
    # fires inside the background job during ``collect_results`` (CEX.2 below).
    _ai("Submitting the buffer for verification.", _tc("submit_buffer", name="core")),
    _ai("Collecting the results.", _tc("collect_results", wait=True)),

    # CEX.2 — inline analysis of the incrementOther CEX. Plain AIMessage,
    # no tool_calls, mirrors the CEX.1 entry in the invariant-CVL phase.
    # Critical placement: after R5's collect_results and before R6 in the lane.
    _ai(
        "Counter-example analysis for rule "
        "``incrementOther_credits_target_when_distinct``:\n\n"
        "The prover constructed a state where ``msg.sender`` and "
        "``other`` are distinct nonzero addresses and ``increments[other]"
        "`` starts at 0. After the call, ``increments[other]`` is still "
        "0 — the implementation incremented ``increments[msg.sender]`` "
        "instead. This is a real bug in ``Counter.incrementOther``: it "
        "credits the caller rather than the target address. The CVL "
        "rule is correctly written; the implementation is wrong.\n\n"
        "Suggested action: leave the rule in place as a regression "
        "witness, mark it expected-to-fail with a citation back to the "
        "implementation bug, and surface this in the final commentary "
        "so a human can fix the Solidity."
    ),

    # R6 — author responds to the surfaced bug by marking the rule as
    # expected-to-fail. ``expect_rule_failure`` writes into ``rule_skips``
    # via a Command. ``rule_skips`` enters only the prover stamp, so the prior
    # feedback stamp remains valid.
    _ai(
        "The CEX flags a real bug in Counter.incrementOther. Marking the "
        "rule as expected-to-fail so we can re-run the prover with it "
        "excluded.",
        _tc(
            "expect_rule_failure",
            rule_name="incrementOther_credits_target_when_distinct",
            reason=(
                "Surfaces a real implementation bug in "
                "Counter.incrementOther: the function credits "
                "increments[msg.sender] instead of increments[other]. "
                "The rule (and the property it formalizes) are correct; "
                "the Solidity needs to be fixed. Tracking the rule as "
                "expected-to-fail so the spec still verifies for the two "
                "increment() properties while the bug is open."
            ),
        ),
    ),

    # R7 — re-collect (no re-run). R5's run already stands at the current digest;
    # now that the incrementOther rule is expected-to-fail, collect_results
    # re-evaluates completion over that run — the two increment() rules VERIFIED and
    # the incrementOther failure forgiven — and stamps the buffer's ``prover``
    # validation, which the publish gate (check_buffer_completion) requires. No new
    # submit: the content is unchanged since R3, so re-running only reproduces R5.
    _ai(
        "Re-collecting to refresh the completion stamp now that the buggy rule is expected-to-fail.",
        _tc("collect_results", wait=True),
    ),

    # R8 — final result. The buffer is complete (two increment() rules verified,
    # incrementOther expected-to-fail) and reviewed, so the completion gate opens.
    # Commentary documents the surfaced bug so the downstream ``natspec_report`` /
    # file-on-disk autospec output flags it for the human reviewer. The
    # property→rule mapping already lives on the buffer (from R3's put_buffer).
    _ai(
        "Finalizing the component CVL.",
        _tc(
            "result",
            commentary=(
                "Formalized all three extracted safety properties as "
                "pre/post equalities. The two increment() rules verify. "
                "The incrementOther rule is left in place and marked "
                "expected-to-fail because the prover surfaced a real "
                "bug: Counter.incrementOther credits increments[msg."
                "sender] instead of increments[other]. The spec is "
                "correct; the implementation needs to be fixed."
            ),
        ),
    ),
]


# ───────────────────────────────────────────────────────────────────────────
# P5. Report grouping (build_report → call_grouping_llm)
# ───────────────────────────────────────────────────────────────────────────
# The final, best-effort phase. ``call_grouping_llm`` makes ONE structured-output
# call (``llm.with_structured_output(GroupingResult)``), so this lane has exactly
# one entry: an AIMessage whose ``GroupingResult`` tool call (the tool name is the
# pydantic model's class name) partitions every formalized property into groups.
#
# The three formalized properties this run produces (component, title):
#   ("Increment", count_increments_by_one / sender_increments_by_one /
#    other_increments_by_one).
# ``coverage.validate`` requires each appear in exactly one group, so the group
# below must cover all three with no overlap or omission. Without this lane
# the call raised ``no tape lane``, which ``build_report`` swallows into its
# fallback single-bucket grouping — so the report path ran but the grouping step
# was never actually exercised.

_REPORT_TAPE: list[BaseMessage] = [
    _ai(
        "Partitioning the formalized properties into high-level claims.",
        _tc(
            "GroupingResult",
            groups=[
                {
                    "slug": "increment-accounting",
                    "title": "Increment entry points update counters by exactly one",
                    "description": (
                        "Each increment operation advances the global counter and the "
                        "relevant per-address tally by exactly one."
                    ),
                    "members": [
                        ["Increment", "count_increments_by_one"],
                        ["Increment", "sender_increments_by_one"],
                        ["Increment", "other_increments_by_one"],
                    ],
                },
            ],
        ),
    ),
]


# ───────────────────────────────────────────────────────────────────────────
# Budget-curtailment variant lanes
# ───────────────────────────────────────────────────────────────────────────
# Alternate formalize-0 lane for the curtailment integration test, which runs the
# pipeline with the ``formalization`` cap at 0.0: the budget monitor's wrap-up
# alert fires on the first tool-result tick (0 >= 0.8 * 0), lifting the
# validation gates and stamping ``budget_curtailed`` — while the hard stop never
# fires (taped runs accrue no cost, and 0 > 0 is false). The lane therefore puts
# a typechecking draft, skips one property "for budget", and publishes WITHOUT
# ever consulting the feedback judge or the prover — the lifted gates accept it.
# No judge or CEX entries, and no live prover run, are consumed.
#
# Only formalization is curtailable now: nothing under
# ``formalization_preparation`` makes an LLM call, so that cap can no longer
# trip a monitor.

_CURTAILED_CVL_TAPE: list[BaseMessage] = [
    # W1 — put the full three-rule draft (typechecks; never sent to the prover).
    _ai(
        "Writing the component spec.",
        _tc("put_cvl_raw", cvl_file=COMPONENT_CVL),
    ),
    # The wrap-up alert lands before this turn.
    _ai(
        "Budget pressure — skipping the incrementOther property and wrapping up.",
        _tc(
            "record_skip",
            property_title="other_increments_by_one",
            reason="Budget exhausted before this property could be validated.",
        ),
    ),
    # W3 — publish the partial under the lifted gates.
    _ai(
        "Publishing the partial component spec.",
        _tc(
            "result",
            commentary=(
                "Budget-curtailed partial: the two increment() rules are drafted but "
                "unverified; other_increments_by_one was skipped."
            ),
            property_rules=[
                {"property_title": "count_increments_by_one", "rules": ["increment_increases_count"]},
                {"property_title": "sender_increments_by_one", "rules": ["increment_increases_sender_tally"]},
            ],
        ),
    ),
]


# ───────────────────────────────────────────────────────────────────────────
# Stuck-rule nag variant lanes
# ───────────────────────────────────────────────────────────────────────────
# Alternate authoring lanes for the prover-nag integration test
# (``tests/test_prover_nag_integration.py``). That test mocks ``run_prover``
# and assigns statuses by rule name (every declared rule VERIFIED except
# NAG_STUCK_RULE → SANITY_FAILED), so no prover jobs run; the spec is kept
# live-prover-honest anyway: the third rule's contradictory ``require``s make
# its body unreachable, so it typechecks (put_cvl_raw's real Typechecker gate
# still runs) and a real run would report the same SANITY_FAILED via
# ``rule_sanity: basic`` (forced by ``prover_config_overlay``) — with no
# counterexample, so no CEX-analysis entries are consumed either way.
# The author runs the spec ``STUCK_RULE_NAG_THRESHOLD`` times, nudging it with
# a trailing comment between runs: the streak detector keys on (rule, status),
# not spec digest, so the nudge doesn't reset it — while keeping every run's
# digest distinct, clear of the identical-spec re-run gate in ``verify_spec``
# (today it only fires on TIMEOUT results, but it is expected to broaden to
# the other stuck statuses). The last run trips the stuck-rule detector, which appends a
# NagMarker to ``prover_history`` and queues the reminder the author monitor
# injects as a ``<system-reminder>`` HumanMessage. The author then reacts as
# the reminder suggests — marks the rule expected-to-fail — and re-verifies
# (the skipped rule no longer blocks ``all_verified``, and must NOT be
# re-nagged). The judge round comes AFTER the streak: every put invalidates
# the feedback stamp, so it is earned once, on the final spec text.

#: The rule the nag tape gets stuck on (and then marks expected-to-fail).
NAG_STUCK_RULE = "incrementOther_credits_target_when_distinct"

# Same two passing increment() rules as COMPONENT_CVL; the third rule's
# contradictory requires make it permanently vacuous → SANITY_FAILED.
NAG_COMPONENT_CVL = """\
methods {
    function count() external returns (uint256) envfree;
    function increments(address) external returns (uint256) envfree;
    function increment() external;
    function incrementOther(address) external;
}

rule increment_increases_count {
    env e;
    mathint before = count();
    increment(e);
    assert to_mathint(count()) == before + 1,
        "increment() must increase count by exactly 1";
}

rule increment_increases_sender_tally {
    env e;
    address s = e.msg.sender;
    mathint before = increments(s);
    increment(e);
    assert to_mathint(increments(s)) == before + 1,
        "increment() must increase increments[msg.sender] by exactly 1";
}

rule incrementOther_credits_target_when_distinct {
    env e;
    address other;
    require other != e.msg.sender;
    require other == e.msg.sender;
    mathint before_other = increments(other);
    incrementOther(e, other);
    assert to_mathint(increments(other)) == before_other + 1,
        "incrementOther(other) must increase increments[other] by exactly 1 when other != msg.sender";
}
"""


def _nag_attempt_spec(i: int) -> str:
    """The spec for streak attempt ``i`` (0-based). Attempts differ only by a
    trailing comment: the streak detector keys on (rule, status), so the nudge
    doesn't reset it, while every run's spec digest stays distinct — clear of
    the identical-spec re-run gate in ``verify_spec``."""
    if i == 0:
        return NAG_COMPONENT_CVL
    return (
        f"{NAG_COMPONENT_CVL}\n"
        f"// Attempt {i + 1}: nudging the spec to retry the sanity failure.\n"
    )


def _nag_streak_turns() -> list[BaseMessage]:
    """The stuck streak: threshold-many put/verify rounds. Each run: two rules
    VERIFIED, the vacuous rule SANITY_FAILED (never VIOLATED → no CEX
    entries). The final run reaches the threshold and fires the nag; the
    author monitor injects the <system-reminder> before the next turn."""
    turns: list[BaseMessage] = [
        _ai(
            "Writing the component as a single run-target buffer covering all three properties.",
            _tc(
                "put_buffer",
                name="core",
                cvl=_nag_attempt_spec(0),
                property_rules={
                    "count_increments_by_one": ["increment_increases_count"],
                    "sender_increments_by_one": ["increment_increases_sender_tally"],
                    "other_increments_by_one": [NAG_STUCK_RULE],
                },
            ),
        ),
        _ai("Submitting the buffer for verification.", _tc("submit_buffer", name="core")),
        _ai("Collecting the results.", _tc("collect_results", wait=True)),
    ]
    for i in range(1, STUCK_RULE_NAG_THRESHOLD):
        turns.append(_ai(
            f"The sanity failure could be transient — nudging the buffer and "
            f"re-submitting (attempt {i + 1}). The nudge changes the content, so the "
            f"buffer re-launches.",
            _tc("put_buffer", name="core", cvl=_nag_attempt_spec(i)),
        ))
        turns.append(_ai(
            f"Re-submitting the buffer (attempt {i + 1}).",
            _tc("submit_buffer", name="core"),
        ))
        turns.append(_ai(
            f"Collecting the results (attempt {i + 1}).",
            _tc("collect_results", wait=True),
        ))
    return turns


_NAG_CVL_TAPE: list[BaseMessage] = [

    # NG1..NG{2×threshold} — put the component spec with the permanently-
    # vacuous third rule, then the nudge/verify streak up to the threshold.
    *_nag_streak_turns(),

    # NG-react — the turn after the nag reminder landed. React as it suggests:
    # take the stuck rule out of the verification obligation. rule_skips
    # enters only the prover stamp, so the feedback stamp survives.
    _ai(
        "The reminder is right — the rule has failed sanity identically on "
        "every run; its requires are unsatisfiable as written. Marking it "
        "expected-to-fail and moving on rather than burning more prover runs.",
        _tc(
            "expect_rule_failure",
            rule_name=NAG_STUCK_RULE,
            reason=(
                "Stuck in SANITY_FAILED across repeated identical runs (the "
                "rule body is vacuous — the requires are contradictory). "
                "Flagged by the stuck-rule reminder; excluded from the "
                "verification obligation instead of re-running."
            ),
        ),
    ),

    # NG-verify — re-verify. The skipped rule is excluded from all_verified
    # AND from the stuck-rule tally (no re-nag); the two increment() rules
    # pass, so a whole-buffer run + all_verified stamps validations["prover"] at the
    # digest of the final (attempt-nudged) spec.
    _ai("Re-submitting the buffer with the stuck rule excluded.", _tc("submit_buffer", name="core")),
    _ai("Collecting the results.", _tc("collect_results", wait=True)),

    # NG-judge — the feedback round runs AFTER the streak: every nudge put
    # invalidated any earlier feedback stamp, so it is earned once here, on
    # the final spec text (matching the prover stamp above). The judge
    # approves on property coverage — it doesn't run the prover, so the
    # vacuity goes unnoticed, deliberately.
    _ai(
        "Requesting judge feedback on the component spec.",
        _tc("feedback_tool"),
    ),
    _ai(
        "Judge: inspecting the component spec.",
        _tc("get_cvl"),
        _tc(
            "write_rough_draft",
            rough_draft=(
                "Three rules, one per extracted property, each asserting the "
                "exact post-condition. The incrementOther rule is recorded as "
                "expected-to-fail with a documented reason. Coverage is "
                "complete. Verdict: GOOD."
            ),
        ),
    ),
    _ai(
        "Judge: reading the draft.",
        _tc("read_rough_draft"),
    ),
    _ai(
        "Judge: approving the component spec.",
        _tc("result", good=True, feedback=""),
    ),

    # NG-publish — coverage maps the third property onto the vacuous rule
    # (allowed for expected-to-fail rules, mirroring the main tape's R6).
    _ai(
        "Finalizing the component CVL.",
        _tc(
            "result",
            commentary=(
                "Formalized all three extracted safety properties. The two "
                "increment() rules verify. The incrementOther rule is stuck "
                "in a sanity failure (vacuous body) and was marked "
                "expected-to-fail after the stuck-rule reminder fired; it "
                "needs a human rewrite."
            ),
        ),
    ),
]


# Design-doc discovery lane. Only consumed when the run omits the design doc
# (system_doc=None); the finder lists the project, reads the design doc, and selects
# it. Counter's design doc is ``system.md`` at the scenario root. A single flat lane:
# bare fs tools, no nested code_explorer.
_DESIGN_DOC_TAPE: list[BaseMessage] = [
    _ai(
        "Inventorying the project to locate a design document.",
        _tc("list_files"),
    ),
    _ai(
        "Reading the most likely design document.",
        _tc("get_file", path="system.md"),
    ),
    _ai(
        "system.md specifies Counter's intended behavior. Selecting it.",
        _tc(
            "result",
            selected_path="system.md",
            reason="Describes the Counter's intended behavior and invariants.",
        ),
    ),
]


# The tape, as a per-phase lane map keyed by run_task task_id. HarnessFakeLLM
# serves each LLM call from its lane's cursor, so the scripted responses stay
# correct even though the pipeline runs phases concurrently. The Counter
# scenario has one component, "Increment".
_AUTOPROVE_TAPE: dict[str, list[BaseMessage]] = {
    DESIGN_DOC_DISCOVERY_TASK_ID: _DESIGN_DOC_TAPE,
    SYSTEM_ANALYSIS_TASK_ID: _SYSTEM_ANALYSIS_TAPE,
    HARNESS_TASK_ID: _HARNESS_TAPE,
    extract_task_id(0): _BUG_TAPE,
    formalize_task_id(0): _CVL_TAPE,
    REPORT_TASK_ID: _REPORT_TAPE,
}


# The curtailment variant: identical up-front phases, budget-curtailed authoring lanes, and NO
# report lane — with zero formalized properties ``build_report`` must skip the grouping LLM call
# entirely, and a stray call fails loudly as a missing lane (the test runs with
# ``RERAISE_REPORT_FAILURES``).
_AUTOPROVE_CURTAILED_TAPE: dict[str, list[BaseMessage]] = {
    DESIGN_DOC_DISCOVERY_TASK_ID: _DESIGN_DOC_TAPE,
    SYSTEM_ANALYSIS_TASK_ID: _SYSTEM_ANALYSIS_TAPE,
    HARNESS_TASK_ID: _HARNESS_TAPE,
    extract_task_id(0): _BUG_TAPE,
    formalize_task_id(0): _CURTAILED_CVL_TAPE,
}


# The stuck-rule nag variant: identical up-front phases, minimal invariant
# authoring, and the nag-exercising formalize lane. The report lane is the
# main tape's verbatim — this variant formalizes the same five properties.
_AUTOPROVE_NAG_TAPE: dict[str, list[BaseMessage]] = {
    DESIGN_DOC_DISCOVERY_TASK_ID: _DESIGN_DOC_TAPE,
    SYSTEM_ANALYSIS_TASK_ID: _SYSTEM_ANALYSIS_TAPE,
    HARNESS_TASK_ID: _HARNESS_TAPE,
    extract_task_id(0): _BUG_TAPE,
    formalize_task_id(0): _NAG_CVL_TAPE,
    REPORT_TASK_ID: _REPORT_TAPE,
}


# ---------------------------------------------------------------------------
# Install / configuration API
# ---------------------------------------------------------------------------
#
# The CEX analyzer's response is inlined at its position within the
# invariant-cvl / formalize-0 lane (see the ``CEX.1`` entry after Q13's verify_spec).
# There is no side-channel tape — each call is routed to its phase's lane by
# ``run_task`` task_id, and within a lane responses are consumed in order.


def get_autoprove_Counter_llm(with_delay: bool = True) -> HarnessFakeLLM:
    """Return a fresh fake LLM loaded with the autoprove counter tape.

    Each call returns an independent instance with its own per-lane cursors, so
    tests can run multiple scenarios without cross-contamination.
    """
    return HarnessFakeLLM(lanes=_AUTOPROVE_TAPE, with_human_delay=with_delay)


def get_autoprove_Counter_curtailment_llm(with_delay: bool = True) -> HarnessFakeLLM:
    """The budget-curtailment variant of the Counter tape (see the curtailed lanes above)."""
    return HarnessFakeLLM(lanes=_AUTOPROVE_CURTAILED_TAPE, with_human_delay=with_delay)


def _install(fake: HarnessFakeLLM) -> HarnessFakeLLM:
    import composer.spec.agent_index as a_ind
    a_ind._UNSAFE_DISABLE_CACHE = True
    install_fake_llm(fake)
    return fake


def install_harness_tape(with_delay: bool = True) -> HarnessFakeLLM:
    """Route the autoprove pipeline's models to the Counter tape's fake LLM.

    Call this BEFORE importing the entry path — ``get_provider_for`` is imported
    by name in ``composer.spec.source.autoprove_common`` at module load, so the
    patch (``install_fake_llm``) must land first (``composer/bind.py`` is that
    hook). One fake instance backs every tier, so all lanes share one set of
    cursors, keeping the per-lane tape deterministic regardless of heavy/lite.

    Returns the fake so the caller can inspect lane state for debugging.
    """
    return _install(get_autoprove_Counter_llm(with_delay))


def install_curtailment_tape(with_delay: bool = True) -> HarnessFakeLLM:
    """``install_harness_tape``, but with the budget-curtailment tape."""
    return _install(get_autoprove_Counter_curtailment_llm(with_delay))


def autoprove_nag_lanes() -> dict[str, list[BaseMessage]]:
    """The nag-variant lane map, for callers that construct their own
    ``HarnessFakeLLM`` (e.g. the nag test's reminder-sniffing subclass)."""
    return dict(_AUTOPROVE_NAG_TAPE)


def install_nag_tape(
    with_delay: bool = True, *, fake: HarnessFakeLLM | None = None
) -> HarnessFakeLLM:
    """``install_harness_tape``, but with the stuck-rule nag tape. Pass ``fake``
    (built over ``autoprove_nag_lanes()``) to install a custom subclass instead
    of the default; ``with_delay`` only applies to the default construction."""
    return _install(
        fake if fake is not None
        else HarnessFakeLLM(lanes=_AUTOPROVE_NAG_TAPE, with_human_delay=with_delay)
    )


__all__ = [
    "BROKEN_PARSE_CVL",
    "COMPONENT_CVL",
    "PARTIAL_COMPONENT_CVL",
    "NAG_COMPONENT_CVL",
    "NAG_STUCK_RULE",
    "autoprove_nag_lanes",
    "get_autoprove_Counter_llm",
    "get_autoprove_Counter_curtailment_llm",
    "install_harness_tape",
    "install_curtailment_tape",
    "install_nag_tape",
]


# ---------------------------------------------------------------------------
# Operator notes for the interactive refinement conversation (P3b)
# ---------------------------------------------------------------------------
#
# The refinement conversation kicks in only when the auto-prove pipeline is
# invoked with ``--interactive``. The first human turn has no preceding AI
# message (state == INIT), so there is no ``[TAPE EXPECTATION]`` marker for
# it. The expected opening user prompt is:
#
#     >>> Walk me through the properties you extracted, especially
#         property 3 — I want to make sure it's right.
#
# (Or any prompt that asks the AI to discuss the properties; the AI's
# scripted P3b.1 response presupposes a question along those lines.)
#
# Subsequent human turns have ``[TAPE EXPECTATION: respond '...']`` markers
# embedded in the preceding AI message — type those verbatim to advance the
# tape.
