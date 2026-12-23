"""Playbook review: request validation, rule grouping, the majority decision, and the service end to end against a stand-in model."""

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional

import pytest
from pydantic import ValidationError

from src.schemas.playbook_review import MissingClausesResult, PositionVerdict, ResponseStatus, ReviewOutcome, RuleAssessment, RuleCheckRequest, RulesAssessment, RulesDraft
from src.services.playbook_review.review_logic import Decision, PlaybookReviewError, build_rule_groups, decide, document_paragraphs, paragraph_owners
from src.tools import playbook_review as service

PARAGRAPHS = [
    {"paraindetifier": "P1", "text": "7. Limitation of Liability. Each party's total liability shall not exceed the fees paid in the preceding twenty-four months."},
    {"paraindetifier": "P2", "text": "8. Indemnification. Supplier shall indemnify Customer against third-party IP claims."},
    {"paraindetifier": "P3", "text": "12. Survival. Confidentiality and payment obligations survive termination."},
]


def _rule(title: str, **extra: Any) -> Dict[str, Any]:
    return {"title": title, "instruction": f"Check {title}.", "description": f"Why {title} matters.", **extra}


def _request(rules: List[Dict[str, Any]], **extra: Any) -> RuleCheckRequest:
    return RuleCheckRequest.model_validate({"rulesinformation": rules, "textinformation": PARAGRAPHS, **extra})


def _assessment(rule_index: int, verdicts: List[str], para: str = "P1", **extra: Any) -> RuleAssessment:
    positions = [PositionVerdict(position=index, verdict=verdict, reason=f"reason {index} {verdict}") for index, verdict in enumerate(verdicts)]
    return RuleAssessment(rule_index=rule_index, para_identifier=para, matched_clause_name="Limitation of Liability", positions=positions, **extra)


class FakeModel:
    """Stands in for Bedrock. `assess` maps a rule index and the call number for that rule to an assessment, or None to leave the rule out."""

    def __init__(self, assess: Callable[[int, int], Optional[RuleAssessment]], missing: Any = None) -> None:
        self.assess = assess
        self.missing = missing if missing is not None else {"missing_clauses": []}
        self.calls: Dict[str, int] = {}
        self.assess_calls_per_rule: Dict[int, int] = {}
        self.draft_requests: List[Dict[str, Any]] = []

    async def warm_prompt_cache(self, *args: Any, **kwargs: Any) -> None:
        self.calls["warm"] = self.calls.get("warm", 0) + 1

    async def generate(self, prompt: str, context: Dict[str, Any], response_model: Any, session_id: str, **kwargs: Any) -> Any:
        assert kwargs["cached_prefix"].startswith("CONTRACT PARAGRAPHS"), "the document must travel as the cached prefix"
        self.calls[response_model.__name__] = self.calls.get(response_model.__name__, 0) + 1
        if response_model is MissingClausesResult:
            if isinstance(self.missing, Exception):
                raise self.missing
            return MissingClausesResult.model_validate(self.missing)
        rules = json.loads(context["rules"])
        if response_model is RulesAssessment:
            results = []
            for rule in rules:
                index = rule["rule_index"]
                call_number = self.assess_calls_per_rule.get(index, 0)
                self.assess_calls_per_rule[index] = call_number + 1
                result = self.assess(index, call_number)
                if result is not None:
                    results.append(result)
            return RulesAssessment(results=results)
        assert response_model is RulesDraft
        self.draft_requests.extend(rules)
        results = []
        for rule in rules:
            if rule.get("not_addressed"):
                results.append({"rule_index": rule["rule_index"], "suggestion": "Adds the clause.", "suggested_clause": "New clause text."})
            else:
                drafted = [{"position": position["position"], "suggested_fix": f"redraft to position {position['position']}"} for position in rule["positions"]]
                results.append({"rule_index": rule["rule_index"], "suggestion": "Brings the cap to twelve months.", "positions": drafted})
        return RulesDraft.model_validate({"results": results})


def _run(monkeypatch: pytest.MonkeyPatch, request: RuleCheckRequest, model: FakeModel) -> Any:
    monkeypatch.setattr(service, "get_bedrock_model", lambda: model)
    return asyncio.run(service.playbook_review_service("session", request))


# ---------------------------------------------------------------- request validation


def test_request_from_an_existing_client_is_still_valid() -> None:
    request = _request([_rule("Confidentiality"), _rule("Confidentiality", rule_type="Fallback")])
    assert request.review_scope.value == "all"
    assert request.rulesinformation[0].priority is None
    assert request.rulesinformation[1].is_fallback


def test_priority_and_scope_are_read_whatever_their_case() -> None:
    request = _request([_rule("Term", priority="critical")], review_scope="Selected", scope_para_ids=["P1"])
    assert request.rulesinformation[0].priority.value == "Critical"
    assert request.review_scope.value == "selected"


@pytest.mark.parametrize(
    "rules, extra",
    [
        ([_rule("Term"), _rule("term ")], {}),  # two primary rules under one title
        ([_rule("Term", rule_id="TR1"), _rule("Notices", rule_id="TR1")], {}),  # one id used twice
        ([_rule("Term")], {"review_scope": "selected"}),  # a scope with nothing in it
        ([_rule("Term", rule_type="Fallback", fallbacks=[{"instruction": "x"}])], {}),  # a fallback with fallbacks
        ([{"title": "Term", "instruction": " ", "description": ""}], {}),  # nothing to review against
        ([_rule("Term", fallbacks=[{"instruction": "  "}])], {}),  # an empty fallback
    ],
)
def test_conflicting_requests_are_rejected(rules: List[Dict[str, Any]], extra: Dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _request(rules, **extra)


# ---------------------------------------------------------------- rule groups


def test_fallbacks_join_their_primary_rule_in_order_of_preference() -> None:
    rules = [
        _rule("Cap", fallbacks=[{"instruction": "second", "order": 2}, {"instruction": "first", "order": 1}]),
        _rule("Notices"),
        _rule("cap", rule_type="Fallback", instruction="sent as a rule"),
        _rule("Orphan", rule_type="Fallback"),
    ]
    groups, warnings = build_rule_groups(_request(rules).rulesinformation)

    assert [group.rule.title for group in groups] == ["Cap", "Notices", "Orphan"]
    assert [position.instruction for position in groups[0].positions] == ["Check Cap.", "first", "second", "sent as a rule"]
    assert [position.rule_index for position in groups[0].positions] == [0, None, None, 2]
    assert len(warnings) == 1 and "Orphan" in warnings[0]


# ---------------------------------------------------------------- the decision


def _decide(samples: List[RuleAssessment], fallbacks: int = 0) -> Any:
    request = _request([_rule("Cap", fallbacks=[{"instruction": f"fallback {n}"} for n in range(fallbacks)])])
    groups, _ = build_rule_groups(request.rulesinformation)
    return decide(groups[0], samples, document_paragraphs(request))


def test_the_majority_decides_and_its_share_is_the_confidence() -> None:
    decision = _decide([_assessment(0, ["not_met"]), _assessment(0, ["met"]), _assessment(0, ["not_met"])])
    assert decision.outcome is ReviewOutcome.ISSUE
    assert decision.confidence == 0.67
    assert decision.reasons[0] == "reason 0 not_met"


def test_an_even_split_goes_to_the_less_favourable_outcome() -> None:
    decision = _decide([_assessment(0, ["met"]), _assessment(0, ["not_met"])])
    assert decision.outcome is ReviewOutcome.ISSUE
    assert decision.confidence == 0.5


def test_a_tie_between_fallbacks_goes_to_the_less_favourable_one() -> None:
    decision = _decide([_assessment(0, ["not_met", "met", "met"]), _assessment(0, ["not_met", "not_met", "met"])], fallbacks=2)
    assert decision.outcome is ReviewOutcome.MEETS_FALLBACK
    assert decision.matched_position == 2


def test_samples_that_were_lost_lower_the_confidence() -> None:
    request = _request([_rule("Cap")])
    groups, _ = build_rule_groups(request.rulesinformation)
    decision = decide(groups[0], [_assessment(0, ["not_met"])], document_paragraphs(request), expected=3)
    assert decision.outcome is ReviewOutcome.ISSUE
    assert decision.confidence == 0.33


def test_only_redrafted_rules_own_their_paragraph() -> None:
    decisions = {
        0: Decision(outcome=ReviewOutcome.COMPLIANT, para_identifier="P5"),
        1: Decision(outcome=ReviewOutcome.ISSUE, para_identifier="P7"),
    }
    assert paragraph_owners(decisions, drafted=[1]) == {"P7": {1}}


def test_the_most_preferred_fallback_met_is_reported() -> None:
    samples = [_assessment(0, ["not_met", "not_met", "met"]) for _ in range(3)]
    decision = _decide(samples, fallbacks=2)
    assert decision.outcome is ReviewOutcome.MEETS_FALLBACK
    assert decision.matched_position == 2
    assert decision.verdicts == {0: "not_met", 1: "not_met", 2: "met"}


def test_only_what_is_in_the_document_is_kept() -> None:
    real = _assessment(0, ["not_met"], quote="shall not exceed the fees paid in the  preceding twenty-four months", linked_para_identifiers=["P2", "P9", "P1", "P2"])
    decision = _decide([real])
    assert decision.para_identifier == "P1"
    assert decision.quote == "shall not exceed the fees paid in the  preceding twenty-four months"
    assert decision.linked_para_identifiers == ["P2"]

    invented = _assessment(0, ["not_met"], para="P77", quote="words that are not in the contract")
    decision = _decide([invented])
    assert decision.para_identifier == "" and decision.quote == ""


def test_no_usable_assessment_is_an_error_not_a_pass() -> None:
    assert _decide([]).outcome is ReviewOutcome.ERROR
    assert _decide([RuleAssessment(rule_index=0, positions=[])]).outcome is ReviewOutcome.ERROR


# ---------------------------------------------------------------- the service


def test_existing_client_gets_one_result_per_rule_in_the_shape_it_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request([_rule("Cap"), _rule("Survival")])
    model = FakeModel(lambda index, call: _assessment(index, ["not_met"], severity="Critical") if index == 0 else _assessment(index, ["met"], para="P3"))
    response = _run(monkeypatch, request, model)

    assert [review.rule_title for review in response.rules_review] == ["Cap", "Survival"]
    cap, survival = (review.content for review in response.rules_review)
    assert (cap.rule_index, cap.para_identifiers, cap.status) == (0, ["P1"], ResponseStatus.CRITICAL)  # no priority sent: the model's severity stands in
    assert cap.suggested_fix == "redraft to position 0" and cap.suggestion
    assert (survival.status, survival.suggested_fix, survival.suggestion) == (ResponseStatus.GOOD, "", "")
    assert set(response.model_dump()["rules_review"][0]) == {"rule_title", "rule_type", "rule_instruction", "rule_description", "content"}
    # Without include_details the result carries what a reviewer reads, and nothing about how it was reached.
    assert set(response.model_dump()["rules_review"][0]["content"]) == {
        *("rule_index", "para_identifiers", "matched_clause_name", "status", "reason", "suggestion", "suggested_fix"),
        *("rule_id", "outcome", "matched_position", "confidence", "quote", "other_edits", "fallbacks", "suggested_clause", "in_scope"),
    }
    assert model.calls["RulesAssessment"] == 3 and model.calls["RulesDraft"] == 1


def test_severity_comes_from_the_rule_priority_not_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request([_rule("Cap", priority="Low", rule_id="TR000001", guidance="GC approval needed", comments="internal")], playbook_id="PB1", playbook_version="v3", include_details=True)
    response = _run(monkeypatch, request, FakeModel(lambda index, call: _assessment(index, ["not_met"], severity="Critical", finding_type="deviation")))

    content = response.rules_review[0].content
    assert content.status is ResponseStatus.LOW
    assert (content.rule_id, content.details.guidance, content.details.comments, content.details.priority.value) == ("TR000001", "GC approval needed", "internal", "Low")
    assert content.details.finding_type.value == "deviation" and content.confidence == 1.0
    assert (response.playbook_id, response.playbook_version) == ("PB1", "v3")
    assert response.summary.findings_by_priority == {"Low": 1}


def test_fallback_met_is_reported_with_a_redraft_to_the_primary_position(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request([_rule("Cap", priority="High", fallbacks=[{"instruction": "18 months", "fallback_id": "F1"}, {"instruction": "24 months", "fallback_id": "F2"}])])
    model = FakeModel(lambda index, call: _assessment(index, ["not_met", "not_met", "met"]))
    response = _run(monkeypatch, request, model)

    content = response.rules_review[0].content
    assert (content.outcome, content.matched_position, content.status) == (ReviewOutcome.MEETS_FALLBACK, "fallback_2", ResponseStatus.HIGH)
    assert content.suggested_fix == "redraft to position 0"
    # A redraft only for the fallback preferred to the one already met.
    assert [(fallback.position, fallback.fallback_id, fallback.verdict, fallback.suggested_fix) for fallback in content.fallbacks] == [
        (1, "F1", "not_met", "redraft to position 1"),
        (2, "F2", "met", ""),
    ]
    assert response.summary.meets_fallback == 1


def test_fallback_sent_as_its_own_rule_gets_its_own_result(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request([_rule("Cap", priority="Critical"), _rule("Cap", rule_type="Fallback")], include_details=True)
    response = _run(monkeypatch, request, FakeModel(lambda index, call: _assessment(index, ["not_met", "met"])))

    primary, fallback = (review.content for review in response.rules_review)
    assert (primary.rule_index, primary.outcome, primary.status) == (0, ReviewOutcome.MEETS_FALLBACK, ResponseStatus.CRITICAL)
    assert (fallback.rule_index, fallback.details.position, fallback.outcome, fallback.status) == (1, "fallback_1", ReviewOutcome.COMPLIANT, ResponseStatus.GOOD)
    assert response.summary.total_rules == 1


def test_rule_nothing_addresses_gets_a_clause_to_insert(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request([_rule("Security Incident Notice", priority="Critical")], include_details=True)
    response = _run(monkeypatch, request, FakeModel(lambda index, call: _assessment(index, ["not_addressed"], para="")))

    content = response.rules_review[0].content
    assert (content.outcome, content.status, content.para_identifiers) == (ReviewOutcome.NOT_FOUND, ResponseStatus.NOT_FOUND, [])
    assert content.details.finding_type.value == "omission" and content.fallbacks == []
    assert content.suggested_fix == "" and content.suggested_clause == "New clause text."


def test_rule_the_model_skips_is_asked_again_then_reported_as_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request([_rule("Cap"), _rule("Survival"), _rule("Notices")])

    def assess(index: int, call: int) -> Optional[RuleAssessment]:
        if index == 1:
            return _assessment(index, ["met"], para="P3") if call >= 3 else None  # answered only when asked again
        return None if index == 2 else _assessment(index, ["met"])  # rule 2 is never answered

    model = FakeModel(assess)
    response = _run(monkeypatch, request, model)

    outcomes = [review.content.outcome for review in response.rules_review]
    assert outcomes == [ReviewOutcome.COMPLIANT, ReviewOutcome.COMPLIANT, ReviewOutcome.ERROR]
    assert response.rules_review[2].content.status is ResponseStatus.ERROR
    assert response.summary.errors == 1 and any("could not be evaluated" in warning for warning in response.warnings)
    assert model.assess_calls_per_rule[2] == 6  # three samples, then three more


def test_review_fails_loudly_when_nothing_could_be_assessed(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(PlaybookReviewError):
        _run(monkeypatch, _request([_rule("Cap")]), FakeModel(lambda index, call: None))


def test_missing_clauses_survive_a_capitalised_label_and_a_failed_check(monkeypatch: pytest.MonkeyPatch) -> None:
    missing = {"missing_clauses": [{"clause_name": "Governing Law", "status": "Absent", "importance": "High", "explanation": "None stated."}]}
    response = _run(monkeypatch, _request([_rule("Cap")]), FakeModel(lambda index, call: _assessment(index, ["met"]), missing=missing))
    assert response.missing_clauses[0].importance.value == "high"

    response = _run(monkeypatch, _request([_rule("Cap")]), FakeModel(lambda index, call: _assessment(index, ["met"]), missing=RuntimeError("throttled")))
    assert response.missing_clauses == [] and any("missing clauses" in warning for warning in response.warnings)
    assert response.rules_review[0].content.outcome is ReviewOutcome.COMPLIANT


def test_missing_clause_on_a_rule_subject_is_left_to_that_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    names = ["Governing Law \u2013 Blank Jurisdiction", "Limitation of Liability \u2013 Liability Cap", "Insurance", "Termination for Convenience"]
    missing = {"missing_clauses": [{"clause_name": name, "status": "absent", "importance": "high", "explanation": "x"} for name in names]}
    request = _request([_rule("Governing Law"), _rule("Limitation of Liability"), _rule("Term of the Agreement")])
    response = _run(monkeypatch, request, FakeModel(lambda index, call: _assessment(index, ["met"]), missing=missing))
    assert [clause.clause_name for clause in response.missing_clauses] == ["Insurance", "Termination for Convenience"]


def test_selected_scope_keeps_linked_findings_and_drafts_nothing_outside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request([_rule("Cap"), _rule("Indemnity"), _rule("Notices")], review_scope="selected", scope_para_ids=["P3"])

    def assess(index: int, call: int) -> RuleAssessment:
        if index == 0:
            return _assessment(index, ["not_met"], para="P1", linked_para_identifiers=["P3"])  # anchored outside, depends on a paragraph in scope
        return _assessment(index, ["not_met"], para="P2") if index == 1 else _assessment(index, ["not_addressed"], para="")

    model = FakeModel(assess)
    response = _run(monkeypatch, request, model)

    cap, indemnity, notices = (review.content for review in response.rules_review)
    assert cap.in_scope and cap.suggested_fix
    assert not indemnity.in_scope and indemnity.suggested_fix == ""
    assert not notices.in_scope
    assert [rule["rule_index"] for rule in model.draft_requests] == [0]
    assert (response.summary.issues, response.summary.out_of_scope) == (1, 2)


def test_summary_totals_add_up(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = [_rule(f"Rule {n}", priority="Medium", fallbacks=[{"instruction": "fallback"}]) for n in range(10)]
    verdicts = {0: ["met", "met"], 1: ["not_met", "met"], 2: ["not_met", "not_met"], 3: ["not_addressed", "not_addressed"]}

    def assess(index: int, call: int) -> Optional[RuleAssessment]:
        if index == 9:
            return None
        chosen = verdicts.get(index, ["met", "met"])
        return _assessment(index, chosen, para="" if chosen[0] == "not_addressed" else "P1", linked_para_identifiers=["P2"])

    response = _run(monkeypatch, _request(rules), FakeModel(assess))
    summary = response.summary

    assert len(response.rules_review) == 10
    assert (summary.total_rules, summary.compliant, summary.meets_fallback, summary.issues, summary.not_found, summary.errors) == (10, 6, 1, 1, 1, 1)
    assert summary.compliant + summary.meets_fallback + summary.issues + summary.not_found + summary.errors + summary.out_of_scope == summary.total_rules
    assert summary.findings_by_priority == {"Medium": 3}
    assert (summary.paragraphs_processed, summary.clauses_matched, summary.linked_clause_count) == (3, 1, 1)


def test_no_rules_returns_an_empty_review_without_calling_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    model = FakeModel(lambda index, call: None)
    response = _run(monkeypatch, _request([]), model)
    assert response.rules_review == [] and model.calls == {}
