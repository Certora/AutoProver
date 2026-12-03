"""`prove --precise-bitwise` and `--heap-size`: per-job conf settings, defaults unchanged."""

import pytest

from composer.cli.certora_cvlr import build_parser
from composer.spec.cvlr.conf import BASE_CONF, TunableConf, conf_history, tunable_conf


def test_the_default_conf_keeps_the_integer_encoding():
    assert tunable_conf(TunableConf())["prover_args"] == BASE_CONF["prover_args"]


def test_precise_bitwise_swaps_the_integer_encoding_for_bit_vectors():
    args = tunable_conf(TunableConf(precise_bitwise=True))["prover_args"]
    assert "-smt_preciseBitwiseOps" in args
    assert "-solanaTACMathInt false" in args
    assert "-solanaTACMathInt true" not in args
    # Every other fixed flag stays.
    rest = [a for a in BASE_CONF["prover_args"] if not a.startswith("-solanaTACMathInt ")]
    assert all(a in args for a in rest)


def test_precise_bitwise_changes_the_conf_stamp():
    assert conf_history(TunableConf(precise_bitwise=True)) != conf_history(TunableConf())


def test_precise_bitwise_is_a_plain_flag():
    parser = build_parser()
    base = ["prove", ".", "--component", "m"]
    assert parser.parse_args(base).precise_bitwise is False
    assert parser.parse_args([*base, "--precise-bitwise"]).precise_bitwise is True


def test_the_heap_bound_defaults_to_the_base_and_can_be_raised():
    assert tunable_conf(TunableConf())["prover_args"] == BASE_CONF["prover_args"]
    args = tunable_conf(TunableConf(heap_size=4194304))["prover_args"]
    assert "-solanaHeapSize 4194304" in args
    assert not [a for a in args if a.startswith("-solanaHeapSize ") and a != "-solanaHeapSize 4194304"]
    assert conf_history(TunableConf(heap_size=4194304)) != conf_history(TunableConf())


def test_the_heap_bound_and_precise_bitwise_combine():
    args = tunable_conf(TunableConf(heap_size=4194304, precise_bitwise=True))["prover_args"]
    assert "-solanaHeapSize 4194304" in args
    assert "-smt_preciseBitwiseOps" in args
    assert "-solanaTACMathInt true" not in args


@pytest.mark.parametrize("value", ["0", "-1", "lots"])
def test_a_heap_bound_below_one_byte_is_refused_before_the_build(value: str):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["prove", ".", "--component", "m", "--heap-size", value])


def test_a_group_id_must_be_a_uuid():
    parser = build_parser()
    base = ["prove", ".", "--component", "m", "--group-id"]
    group = "0b7a3c3e-2f43-4f5e-9a51-6d1c1f6e2b10"
    assert str(parser.parse_args([*base, group]).group_id) == group
    with pytest.raises(SystemExit):
        parser.parse_args([*base, "https://prover.certora.com/output/1/abc"])


def test_a_conf_s_prover_args_are_its_own():
    tunable_conf(TunableConf())["prover_args"].append("-extra")
    assert "-extra" not in BASE_CONF["prover_args"]
    assert "-extra" not in tunable_conf(TunableConf())["prover_args"]
