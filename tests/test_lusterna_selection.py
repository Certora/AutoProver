"""Choosing the properties to hand to Lusterna when rules time out."""

from dataclasses import replace
from pathlib import PurePosixPath

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from composer.spec.blocker import Blocker, BlockerKind
from composer.spec.lusterna import select
from composer.spec.lusterna.functions import FunctionIndex, functions_in
from composer.spec.lusterna.select import (
    Candidate,
    LeftOpen,
    Obstacle,
    ProverOutlook,
    TimedOutRule,
    OpenWork,
    Triage,
    TriageReport,
    Unsuited,
    choose,
    shown_functions,
    triage,
    validate_triage,
)
from composer.spec.types import PropertyFormulation

_STATE = """
use crate::math::mul_div;
// fn commented_out() {}
impl<'a, T: Fn(u64) -> u64> Pool<'a, T> {
    pub fn shares_for_deposit(&self, amount: u64) -> u64 { mul_div(amount, self.shares, self.total) }
    pub fn new() -> Self { todo!() }
}
impl Default for Pool { fn default() -> Self { Self::new() } }
#[cfg(test)]
mod tests { fn helper() {} }
"""
_MATH = "pub fn mul_div(a: u64, b: u64, c: u64) -> u64 { round(a * b / c) }\nfn round(x: u64) -> u64 { deep(x) }\nfn deep(x: u64) -> u64 { deepest(x) }\nfn deepest(x: u64) -> u64 { x }\n"
_HANDLER = "pub fn deposit(ctx: Context<Deposit>, amount: u64) -> Result<()> { shares_for_deposit(amount); Ok(()) }"


def _program() -> FunctionIndex:
    return FunctionIndex.of_sources({
        PurePosixPath("state/pool.rs"): _STATE,
        PurePosixPath("math/mod.rs"): _MATH,
        PurePosixPath("handlers.rs"): _HANDLER,
    })


def _run(harness: str, edited: FunctionIndex | None = None) -> OpenWork:
    return OpenWork(
        properties=[
            PropertyFormulation(
                title="no_overmint", sort="safety_property", description="never mints too many"
            )
        ],
        harness=harness,
        timed_out=[TimedOutRule("rule_mint", None)],
        left_open=[],
        program=_program(),
        edited=edited or FunctionIndex([]),
    )


def _candidate(*functions: str, importance=50, outlook=ProverOutlook.UNCERTAIN) -> Candidate:
    return Candidate(
        kind="candidate", functions=list(functions), claim="c", left_out=None,
        importance=importance, outlook=outlook,
    )


def _triage(title: str, decision, *rules: str) -> Triage:
    return Triage(property_title=title, rules=list(rules), decision=decision)


def test_functions_are_named_by_module_and_impl_type():
    paths = [f.path for f in functions_in(PurePosixPath("state/pool.rs"), _STATE)]
    assert paths == [
        "crate::state::pool::Pool::shares_for_deposit",
        "crate::state::pool::Pool::new",
        "crate::state::pool::Pool::default",
    ]


def test_a_method_is_named_by_the_compiler_after_the_module_of_its_type():
    index = FunctionIndex.of_sources({
        PurePosixPath("account.rs"): "pub struct Account<T> { t: T }",
        PurePosixPath("market.rs"): """
        // This generic impl covers every borrowed form.
        impl<T: Deref<[u8]>>
            Account<T>
        { fn seat(&self) {} }
        impl Display for Account<u8> { fn fmt(&self) {} }
        fn free(x: impl Into<u64>) { }
        """,
    })
    seat, fmt, free = (index.named(n)[0] for n in ("seat", "fmt", "free"))
    assert seat.path == "crate::market::Account::seat"
    assert index.compiler_path(seat) == "crate::account::Account::seat"
    assert index.compiler_path(free) == "crate::market::free"
    assert (seat.of_trait, fmt.of_trait, free.of_trait) == (False, True, False)


def test_a_crate_root_and_a_mod_file_add_no_segment():
    assert functions_in(PurePosixPath("lib.rs"), "fn a() {}")[0].path == "crate::a"
    assert functions_in(PurePosixPath("math/mod.rs"), "mod x { fn a() {} }")[0].path == "crate::math::x::a"


def test_a_declaration_without_a_body_is_not_a_function():
    assert functions_in(PurePosixPath("lib.rs"), "trait T { fn a(&self); }") == []


@pytest.mark.parametrize(
    ("signature", "expected"),
    [
        ("fn f(a: &AccountInfo) ", True),
        ("fn f(ctx: Context<Deposit>) ", True),
        ("fn f(a: &Account<'_, Mint>) ", True),
        ("fn f(n: u64, account_index: usize) ", False),
    ],
)
def test_a_signature_with_an_account_type_takes_accounts(signature, expected):
    (function,) = functions_in(PurePosixPath("lib.rs"), signature + "{}")
    assert function.takes_accounts is expected


def test_a_method_of_an_accounts_struct_takes_accounts():
    source = """
    #[derive(Accounts)]
    #[instruction(amount: u64)]
    pub struct Deposit<'info> { vault: Account<'info, Vault> }
    impl Deposit<'_> { fn validate(&self) {} fn fee(n: u64) -> u64 { n } }
    """
    found = functions_in(PurePosixPath("lib.rs"), source)
    assert [(f.name, f.takes_accounts) for f in found] == [("validate", True), ("fee", False)]


def test_the_listing_reaches_two_calls_down_and_sets_handlers_apart():
    shown = shown_functions(_run("rule! { deposit(ctx, 1) }"))
    assert [f.path for f in shown.takes_accounts] == ["crate::handlers::deposit"]
    assert shown.nameable == {
        "crate::state::pool::Pool::shares_for_deposit", "crate::math::mul_div",
    }


def test_a_function_only_the_edits_define_is_shown_but_not_nameable():
    edited = FunctionIndex(
        functions_in(PurePosixPath("handlers.rs"), "fn deposit_core(a: u64) -> u64 { mul_div(a, 1, 1) }")
    )
    shown = shown_functions(_run("deposit_core(3)", edited))
    assert [f.name for f in shown.only_in_edits] == ["deposit_core"]
    assert "crate::handlers::deposit_core" not in shown.nameable
    assert "crate::math::mul_div" in shown.nameable


def test_a_shared_name_counts_only_where_its_type_is_named_too():
    index = _program()
    assert index.used_by("let p = new();") != []
    twice = FunctionIndex(
        functions_in(PurePosixPath("a.rs"), "impl A { fn new() {} } impl B { fn new() {} }")
    )
    assert twice.used_by("new()") == []
    assert [f.path for f in twice.used_by("A::new()")] == ["crate::a::A::new"]


def test_triage_must_account_for_every_rule_with_offered_names():
    check = dict(titles={"p", "q"}, timed_out={"r1", "r2"}, nameable={"crate::f"})
    ok = TriageReport(triaged=[
        _triage("p", _candidate("crate::f"), "r1"),
        _triage("q", Unsuited(kind="unsuited", obstacle=Obstacle.ACCOUNTS, why="w"), "r2"),
    ])
    assert validate_triage(ok, **check) is None
    bad = TriageReport(triaged=[
        _triage("p", _candidate("crate::g"), "r1", "r9"),
        _triage("p", _candidate()),
        _triage("z", _candidate("crate::f")),
    ])
    err = validate_triage(bad, **check)
    assert err is not None
    for said in ("crate::g", "'r9'", "more than once", "names no function", "'z'", "'r2'"):
        assert said in err


def test_a_property_left_open_must_be_decided_and_its_functions_are_shown():
    blocker = Blocker(kind=BlockerKind.TIMEOUT, functions=["crate::math::mul_div"])
    work = replace(
        _run("nothing()"), timed_out=[], left_open=[LeftOpen("no_overmint", "gave up", blocker)]
    )
    assert "crate::math::mul_div" in shown_functions(work).nameable
    err = validate_triage(
        TriageReport(triaged=[]), titles={"no_overmint"}, timed_out=(), nameable=(),
        left_open={"no_overmint"},
    )
    assert err is not None and "no_overmint" in err


def test_a_call_the_prover_does_not_model_is_not_lifted_in_lean():
    def lifted(kind: BlockerKind) -> bool:
        return LeftOpen("p", "r", Blocker(kind=kind, functions=["crate::f"])).lifted_in_lean

    assert lifted(BlockerKind.TIMEOUT) and lifted(BlockerKind.LOOP_BOUND)
    assert not lifted(BlockerKind.UNMODELED_CALL) and not lifted(BlockerKind.OTHER)


def test_candidates_are_ordered_by_importance_with_likely_prover_wins_last():
    report = TriageReport(triaged=[
        _triage("a", _candidate("f", importance=90, outlook=ProverOutlook.LIKELY)),
        _triage("b", _candidate("f", importance=40)),
        _triage("c", _candidate("f", importance=70, outlook=ProverOutlook.UNLIKELY)),
        _triage("d", Unsuited(kind="unsuited", obstacle=Obstacle.ACCOUNTS, why="w")),
    ])
    assert [c.title for c in choose(report)] == ["c", "b", "a"]
    assert [c.title for c in choose(report, excluding={"c"})] == ["b", "a"]


@pytest.mark.asyncio
async def test_a_refused_answer_is_sent_back_with_the_problem(monkeypatch):
    good = TriageReport(
        triaged=[_triage("no_overmint", _candidate("crate::math::mul_div"), "rule_mint")]
    )
    answers = [TriageReport(triaged=[]), good]
    asked = []

    def answer(messages):
        asked.append(messages)
        return answers.pop(0)

    monkeypatch.setattr(select, "with_structured_output", lambda *_: RunnableLambda(answer))
    llm = GenericFakeChatModel(messages=iter([AIMessage(content="")]))
    assert await triage(llm, _run("mul_div(1, 2, 3)")) == good
    assert "rule_mint" in asked[1][-1].content
    assert "fn mul_div" in asked[0][1].content and "never mints too many" in asked[0][1].content

    answers[:] = [TriageReport(triaged=[])] * 2
    with pytest.raises(ValueError, match="rule_mint"):
        await triage(llm, _run("mul_div(1, 2, 3)"))
