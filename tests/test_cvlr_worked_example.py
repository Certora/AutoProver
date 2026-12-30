"""The author's worked invocation example, substituted against the analyzed program.

Covers the two halves of ``composer.spec.cvlr.example``: reading a handler's construction off the
model (which types produce a constructor, which arguments split, which instruction gets picked), and
``cvlr/anchor_handler_shape.j2``, which renders it — including that the stand-in still exists for a
run with no component.
"""

import pytest

from composer.spec.cvlr.anchor_surface import Param, read_surface
from composer.spec.cvlr.example import (
    ExampleAccount,
    WorkedExample,
    account_construction,
    anchor_handler_shape,
    split_arg,
    worked_example,
)
from composer.spec.solana.model import (
    AccountConstraint,
    ProgramComponent,
    SolanaApplication,
    SolanaComponentInstance,
    SolanaInstruction,
    SolanaProgram,
    SolanaProgramInstance,
)
from composer.spec.types import ProgramName, PropertyFormulation, RustIdentifier


def _account(name: str, account_type: str) -> AccountConstraint:
    return AccountConstraint(name=name, account_type=account_type)


def _instruction(name: str, *, accounts: list[AccountConstraint], args: list[str] | None = None):
    return SolanaInstruction(
        name=name,
        description=f"The {name} handler.",
        accounts=accounts,
        args=args or [],
        requirements=[],
    )


def _component(*instructions: SolanaInstruction) -> SolanaComponentInstance:
    program = SolanaProgram(
        name=ProgramName("Lending"),
        program_identifier=RustIdentifier("lending"),
        description="Supplies and withdraws liquidity.",
        instructions=list(instructions),
        components=[
            ProgramComponent(
                name="Exchange Rate",
                description="Share pricing.",
                instructions=[i.name for i in instructions],
                account_types=["Lending"],
                interactions=[],
                requirements=[],
            )
        ],
    )
    app = SolanaApplication(
        application_type="Lending market", description="A lending market.", components=[program]
    )
    return SolanaComponentInstance(0, SolanaProgramInstance(0, app))


def _prop(title: str, description: str) -> PropertyFormulation:
    return PropertyFormulation(title=title, sort="invariant", description=description)


DEPOSIT = _instruction(
    "deposit_reserve_liquidity",
    accounts=[
        _account("lending", "Box<Account<'info, Lending>>"),
        _account("depositor", "Signer<'info>"),
    ],
    args=["amount: u64"],
)
WITHDRAW = _instruction(
    "withdraw", accounts=[_account("lending", "Account<'info, Lending>")], args=["shares: u64"]
)


# -- reading a type off the model ---------------------------------------------------------------


@pytest.mark.parametrize(
    "declared,expected",
    [
        ("Signer<'info>", "Signer::try_from(&accounts[2]).unwrap()"),
        ("Account<'info, Vault>", "Account::try_from(&accounts[2]).unwrap()"),
        ("AccountLoader<'info, Reserve>", "AccountLoader::try_from(&accounts[2]).unwrap()"),
        ("  Program<'info, System>  ", "Program::try_from(&accounts[2]).unwrap()"),
        # These have no fallible `try_from`.
        ("UncheckedAccount", "UncheckedAccount::try_from(&accounts[2])"),
        ("Sysvar<'info, Clock>", "Sysvar::from_account_info(&accounts[2]).unwrap()"),
        ("AccountInfo<'info>", "accounts[2].clone()"),
        ("Box<Account<'info, Lending>>", "Box::new(Account::try_from(&accounts[2]).unwrap())"),
    ],
)
def test_a_declared_type_yields_its_construction(declared: str, expected: str) -> None:
    built = account_construction(declared)
    assert built is not None and built.expression("accounts[2]") == expected


@pytest.mark.parametrize(
    "declared",
    [
        "a PDA of some seeds", "pda", "", "the token mint", "Vault",
        "Option<Account<'info, Vault>>", "CommonAccounts<'info>",
    ],
)
def test_a_type_with_no_known_construction_yields_none(declared: str) -> None:
    """The analysis is free to answer with prose, and a field may be an `Option` or another accounts
    struct. A guess would put code in the prompt that the compiler rejects, so the renderer shows
    the declaration instead."""
    assert account_construction(declared) is None


@pytest.mark.parametrize(
    "declared,expected",
    [
        ("amount: u64", Param("amount", "u64")),
        ("  shares : u128 ", Param("shares", "u128")),
        ("`amount`: `u64`", Param("amount", "u64")),
        ("seeds: Vec<u8>", Param("seeds", "Vec<u8>")),
    ],
)
def test_an_argument_splits_into_name_and_type(declared: str, expected: Param) -> None:
    assert split_arg(declared) == expected


@pytest.mark.parametrize("declared", ["amount", "the deposit amount in lamports", "u64 amount"])
def test_an_argument_that_does_not_split_is_rejected(declared: str) -> None:
    assert split_arg(declared) is None


# -- choosing the handler -----------------------------------------------------------------------


def test_the_handler_the_properties_name_is_the_one_rendered() -> None:
    component = _component(DEPOSIT, WITHDRAW)
    props = [_prop("shares_on_withdraw", "Withdrawing burns shares at the current rate.")]

    example = worked_example(component, props)

    assert example is not None
    assert example.handler == "withdraw"


def test_a_handler_named_with_spaces_still_counts_as_mentioned() -> None:
    """Properties are prose: they say "deposit reserve liquidity", not the snake_case symbol."""
    component = _component(WITHDRAW, DEPOSIT)
    props = [_prop("supply", "A deposit reserve liquidity call credits the depositor's position.")]

    example = worked_example(component, props)

    assert example is not None
    assert example.handler == "deposit_reserve_liquidity"


def test_no_mention_falls_back_to_declared_order() -> None:
    component = _component(WITHDRAW, DEPOSIT)

    example = worked_example(component, [_prop("solvency", "Assets cover liabilities.")])

    assert example is not None
    assert example.handler == "withdraw"


def test_an_unrenderable_handler_is_skipped_rather_than_failing_the_substitution() -> None:
    """A handler whose recorded arguments do not split cannot be written as a call, but the
    component's other handlers still teach the mechanics."""
    unparseable = _instruction(
        "redeem", accounts=[_account("lending", "Account<'info, Lending>")], args=["the amount"]
    )
    component = _component(unparseable, DEPOSIT)

    example = worked_example(component, [_prop("redeem_rate", "Redeem burns at the rate.")])

    assert example is not None
    assert example.handler == "deposit_reserve_liquidity"


def test_a_component_with_nothing_renderable_yields_no_example() -> None:
    component = _component(_instruction("initialize", accounts=[]))

    assert worked_example(component, []) is None


def test_the_struct_name_follows_anchors_convention() -> None:
    example = worked_example(_component(DEPOSIT), [])

    assert example is not None
    assert example.accounts_struct == "DepositReserveLiquidity"
    assert example.program_module == "lending"


# -- rendering ----------------------------------------------------------------------------------


def _render(example: WorkedExample | None) -> str:
    return anchor_handler_shape(example)


def test_the_rendered_example_names_this_program() -> None:
    rendered = _render(worked_example(_component(DEPOSIT), []))

    assert "crate::DepositReserveLiquidity {" in rendered
    assert "lending: Box::new(Account::try_from(&accounts[0]).unwrap())," in rendered
    assert "depositor: Signer::try_from(&accounts[1]).unwrap()," in rendered
    assert "let amount: u64 = nondet();" in rendered
    assert "crate::lending::deposit_reserve_liquidity(ctx, amount).unwrap();" in rendered
    # The stand-in program is gone, not merely appended to.
    assert "vault_program" not in rendered


def test_a_struct_with_more_accounts_than_one_array_holds_draws_on_a_second() -> None:
    """`accounts[16]` compiles against the slice and panics on every path."""
    accounts = [_account(f"a{n}", "Signer<'info>") for n in range(33)]
    rendered = _render(worked_example(_component(_instruction("big", accounts=accounts, args=[])), []))

    assert "a15: Signer::try_from(&accounts[15]).unwrap()," in rendered
    assert "a16: Signer::try_from(&accounts_2[0]).unwrap()," in rendered
    assert "a32: Signer::try_from(&accounts_3[0]).unwrap()," in rendered
    assert rendered.count("Box::leak(Box::new(cvlr_deserialize_nondet_accounts()))") == 3
    assert "One call returns 16 accounts" in rendered

    sixteen = _component(_instruction("fits", accounts=accounts[:16], args=[]))
    assert "accounts_2" not in _render(worked_example(sixteen, []))


def test_an_account_with_no_constructor_renders_as_the_note_it_is() -> None:
    component = _component(
        _instruction(
            "settle",
            accounts=[_account("position", "a PDA of (b\"position\", user)")],
            args=[],
        )
    )

    rendered = _render(worked_example(component, []))

    assert 'position: /* declared as "a PDA of (b"position", user)"' in rendered


def test_a_declared_type_cannot_close_the_comment_it_is_rendered_in() -> None:
    """`*/` in the analysis's free text would otherwise end the comment and spill prose into the
    example as code."""
    component = _component(
        _instruction("settle", accounts=[_account("position", "unknown */ leak")], args=[])
    )

    example = worked_example(component, [])

    assert example is not None
    assert "*/" not in example.accounts[0].declared
    block = _render(example).split("```rust")[1].split("```")[0]
    inside, after = block.split("*/", 1)
    assert "leak" in inside
    assert "leak" not in after


def test_no_component_keeps_the_stand_in_example() -> None:
    """A run with no analyzed component still needs a worked example, and the prompt's own is it."""
    rendered = _render(None)

    assert "crate::vault_program::deposit(ctx, amount).unwrap();" in rendered
    assert "The names in that example are the example's" in rendered


def test_the_substituted_branch_states_what_the_model_could_not_know() -> None:
    """The struct name is Anchor's convention rather than a fact, and a green example that hid that
    would send the author at a name the compiler rejects with nothing saying why."""
    rendered = _render(worked_example(_component(DEPOSIT), []))

    assert "Anchor's" in rendered and "PascalCase" in rendered
    assert "The names in that example are the example's" not in rendered


def test_both_branches_keep_the_shared_mechanics() -> None:
    for example in (worked_example(_component(DEPOSIT), []), None):
        rendered = _render(example)
        assert "The context borrows the\naccounts struct" in rendered
        assert "A zero-copy `AccountLoader` field behaves differently" in rendered
        # Anchor's naming rules belong to Anchor, not to whether we could read this program.
        assert "`<AccountsStruct>Bumps`" in rendered
