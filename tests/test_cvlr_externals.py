"""The Solana Prover's external-function warnings, picked out of the alert report."""

import pytest

from composer.prover.results import AlertReport
from composer.spec.cvlr.externals import (
    ExternalFunctions,
    ExternalKind,
    ExternalWarnings,
    external_kind,
    external_warnings,
    grouped,
)

_PREFIX = (
    "The following functions are neither inlined nor summarized. They are treated as external. "
    "This is likely to affect soundness. Consult logs and documentation for details on how to fix. "
)


def _warning(names: str) -> str:
    return f"{_PREFIX}[{names}]"


def test_warnings_are_the_distinct_alert_texts_sorted():
    both = _warning("solana_account_info::AccountInfo::resize, anchor_lang::system_program::transfer")
    resize = _warning("solana_account_info::AccountInfo::resize")
    alerts = AlertReport((both, resize, resize, "unrelated [not_a_function]"))

    assert external_warnings(alerts) == ExternalWarnings(tuple(sorted({both, resize})))


def test_a_warning_is_kept_whole():
    drop = "core::ptr::drop_in_place<core::result::Result<(),anchor_lang::error::Error>>"
    array = "core::ptr::drop_in_place<[solana_account_info::AccountInfo; 3]>"
    message = _warning(f"anchor_lang::error::ErrorCode::name, {drop}, {array}")

    assert external_warnings(AlertReport((message,))) == ExternalWarnings((message,))


def test_no_alerts_means_no_warnings():
    assert external_warnings(AlertReport()) == ExternalWarnings()


def test_names_are_grouped_by_what_the_call_leaves_out():
    sort = "core::slice::sort::shared::smallsort::insertion_sort_shift_left_0"
    grow = "alloc::raw_vec::RawVecInner<A>::reserve::do_reserve_and_handle_3"
    pda = "sol_try_find_program_address"
    drop = "core::ptr::drop_in_place<core::result::Result<(),anchor_lang::error::Error>>"
    rc = "alloc::rc::Rc<T,A>::drop_slow_1"
    eq = "<anchor_lang::error::ProgramErrorWithOrigin as core::cmp::PartialEq>::eq"
    fmt = "<vault::VaultError as core::fmt::Display>::fmt"
    name = "anchor_lang::error::ErrorCode::name"
    warnings = ExternalWarnings((
        _warning(f"{sort}, {drop}, {fmt}"),
        _warning(f"{grow}, {pda}, {rc}, {eq}, {name}, {sort}"),
    ))

    assert grouped(warnings) == ExternalFunctions(
        may_write=tuple(sorted((grow, pda, sort))),
        drop=tuple(sorted((drop, rc))),
        comparison=(eq,),
        formatting=(fmt, name),
    )


def test_commas_inside_generic_arguments_do_not_split_a_name():
    array = "core::ptr::drop_in_place<(u64, [solana_account_info::AccountInfo; 3])>"
    closure = "<F as core::ops::function::FnOnce<(u8, u16)>>::call_once"
    returns = "core::ops::function::FnOnce<() -> u8>::call_once"
    functions = grouped(ExternalWarnings((_warning(f"{array}, {closure}, {returns}"),)))
    assert functions.drop == (array,)
    assert functions.may_write == tuple(sorted((closure, returns)))


def test_a_warning_without_a_name_list_is_kept_whole():
    odd = "The following functions are neither inlined nor summarized, but the list moved"
    assert grouped(ExternalWarnings((odd,))) == ExternalFunctions(unread=(odd,))


@pytest.mark.parametrize("names", ["core::ptr::drop_in_place<u8>>, driftsort_main", "a<b, driftsort_main"])
def test_a_name_list_that_does_not_balance_is_kept_whole(names: str):
    """Split wrongly, the sort would be filed under the name before it."""
    message = _warning(names)
    assert grouped(ExternalWarnings((message,))) == ExternalFunctions(unread=(message,))


def test_a_warning_with_an_empty_list_is_kept_whole():
    message = _warning("")
    assert grouped(ExternalWarnings((message,))) == ExternalFunctions(unread=(message,))


@pytest.mark.parametrize("name", ["anchor_lang::error::ErrorCode::name", "anchor_lang_error::ErrorCode::name"])
def test_the_error_name_is_formatting_in_either_anchor_layout(name: str):
    assert external_kind(name) is ExternalKind.FORMATTING


@pytest.mark.parametrize(
    "name",
    [
        "<vault::ReentrancyGuard as core::ops::drop::Drop>::drop",
        "vault::Pool::drop_slow",
        "<alloc::rc::Rc<T,A> as vault::Release<U>>::drop_slow",
    ],
)
def test_a_drop_that_can_run_program_code_may_write(name: str):
    assert external_kind(name) is ExternalKind.MAY_WRITE


@pytest.mark.parametrize(
    "name",
    [
        "core::panicking::assert_failed",
        "core::str::slice_error_fail",
        "core::str::slice_error_fail_rt",
        "core::slice::copy_from_slice_impl::len_mismatch_fail",
        "core::slice::copy_from_slice_impl::len_mismatch_fail::do_panic::runtime",
        "core::option::expect_failed_1",
        "alloc::vec::Vec<T,A>::remove::assert_failed",
        "std::panicking::begin_panic",
        "std::panicking::rust_panic_with_hook",
    ],
)
def test_a_panic_has_its_own_kind(name: str):
    """Left external, it returns, which changes what the rule checks."""
    assert external_kind(name) is ExternalKind.PANIC


@pytest.mark.parametrize(
    "name", ["std::panicking::try", "vault::audit::record_failed", "vault::panicking::reset"]
)
def test_a_name_that_only_resembles_a_panic_may_write(name: str):
    assert external_kind(name) is ExternalKind.MAY_WRITE


@pytest.mark.parametrize(
    "name",
    [
        "<vault::Key as core::cmp::PartialEq>::eq",
        "<A as core::cmp::PartialEq<B>>::ne_2",
        "core::array::equality::<impl core::cmp::PartialEq<[U; N]> for [T; N]>::eq",
        "core::cmp::impls::<impl core::cmp::PartialEq<&B> for &A>::eq",
        "core::slice::cmp::<impl core::cmp::Ord for [T]>::cmp",
        "<[A] as core::slice::cmp::SlicePartialEq<B>>::equal",
        "<A as core::slice::cmp::SliceOrd>::compare",
    ],
)
def test_a_comparison_is_recognized_in_every_form_of_its_name(name: str):
    assert external_kind(name) is ExternalKind.COMPARISON
    assert grouped(ExternalWarnings((_warning(name),))).comparison == (name,)


@pytest.mark.parametrize(
    "name",
    [
        "<vault::Pool as vault::Settle<core::cmp::PartialEq>>::eq",
        "<vault::Pool as core::cmp::PartialEq<U>>::eq::{{closure}}",
        "<T as core::cmp::Ord>::max",
    ],
)
def test_a_name_that_only_mentions_a_comparison_may_write(name: str):
    assert external_kind(name) is ExternalKind.MAY_WRITE


def test_a_name_that_says_nothing_about_its_effects_may_write():
    assert external_kind("solana_account_info::AccountInfo::resize") is ExternalKind.MAY_WRITE
    assert external_kind("core::fmt::write") is ExternalKind.FORMATTING
    assert external_kind("<Vec<u8> as core::clone::Clone>::clone_0") is ExternalKind.MAY_WRITE
