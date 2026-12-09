"""The run source's main entities: one or several, each once, and the single-main accessors."""

import pytest

from composer.spec.context import MainTarget, SeveralMainsError, SourceFields
from composer.spec.types import SourceIdentifier

VAULT = MainTarget(SourceIdentifier("Vault"), "src/Vault.sol")
TOKEN = MainTarget(SourceIdentifier("Token"), "src/Token.sol")


def _source(*mains: MainTarget) -> SourceFields:
    return SourceFields(project_root="/p", mains=mains, forbidden_read="")


def test_a_run_of_one_main_gives_its_name_and_path() -> None:
    source = _source(VAULT)
    assert source.main == VAULT
    assert source.contract_name == "Vault"
    assert source.relative_path == "src/Vault.sol"


def test_a_run_of_several_mains_lists_them_in_order() -> None:
    assert _source(VAULT, TOKEN).mains == (VAULT, TOKEN)


@pytest.mark.parametrize("read", ["main", "contract_name", "relative_path"])
def test_a_run_of_several_mains_has_no_single_main(read: str) -> None:
    with pytest.raises(SeveralMainsError, match="Vault, Token"):
        getattr(_source(VAULT, TOKEN), read)


def test_a_run_names_at_least_one_main() -> None:
    with pytest.raises(ValueError, match="at least one"):
        _source()


def test_a_run_names_each_main_once() -> None:
    with pytest.raises(ValueError, match="more than once"):
        _source(VAULT, MainTarget(SourceIdentifier("Vault"), "src/other/Vault.sol"))
