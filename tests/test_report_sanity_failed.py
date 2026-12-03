from prover_output_utility.models import CheckResult, NodeStatus, NodeType

from composer.spec.source.report.render import outcome_glyph, outcome_label
from composer.spec.source.report.schema import Outcome, ReportBackend
from composer.spec.source.report_prover import fetch_run_verdicts

LINK = "https://prover.certora.com/output/1/abc"


class _Api:
    def __init__(self, checks: list[CheckResult]) -> None:
        self._checks = checks

    def get_all_checks(self, link: str) -> list[CheckResult]:
        return self._checks


def _check(rule: str, status: NodeStatus) -> CheckResult:
    return CheckResult(rule_name=rule, method_name="", assert_message="", status=status,
                       node_type=NodeType.ROOT)


def test_a_vacuous_rule_keeps_its_own_outcome() -> None:
    api = _Api([_check("vacuous", NodeStatus.SANITY_FAILED), _check("unknown", NodeStatus.UNKNOWN)])
    verdicts = fetch_run_verdicts(api, LINK, "vault.spec")  # pyright: ignore[reportArgumentType]
    assert verdicts["vacuous"].outcome is Outcome.SANITY_FAILED
    assert verdicts["unknown"].outcome is Outcome.UNKNOWN


def test_every_outcome_has_a_label_on_every_backend_and_a_glyph() -> None:
    backends: list[ReportBackend] = ["prover", "foundry", "none"]
    for outcome in Outcome:
        assert outcome_glyph(outcome)
        for backend in backends:
            assert outcome_label(backend, outcome)
    assert outcome_label("prover", Outcome.SANITY_FAILED) == "Sanity failed"
