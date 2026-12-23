"""The legal team's playbook format: reading it, reviewing with it, and reading the document as they send it."""

import asyncio
import copy
import json
from typing import Any, Dict, List

import pytest
from pydantic import ValidationError

from src.schemas.clause_extraction_output import ClauseExtractionOutput
from src.schemas.playbook_review import DraftedEdit, MissingClause, RuleCheckRequest, RuleInfo
from src.services.playbook_review.clause_mapping import MappingStatus, clauses_from_extraction, map_rules, plan_rule_guidance, search_passages
from src.services.playbook_review.merge_input import rules_from_payload, text_information_from_extraction, with_text_from_extraction
from src.services.playbook_review.review_logic import build_rule_groups, document_paragraphs, drop_rule_topics, render_document, render_rules
from src.services.playbook_review.rules_excel import playbook_sheet
from src.tools import playbook_review as service
from tests.test_playbook_review import FakeModel, _assessment


def _row(heading: str, instructions: str, preferred: str, **extra: str) -> Dict[str, str]:
    return {
        "Source Clause Heading": heading,
        "Rule Title": heading,
        "Instructions": instructions,
        "Preferred Position": preferred,
        "Source Clause": "14(1)",
        "Risk Level": "Medium",
        "Fallback 1 – Guidance": "Accept reasonable consent standard.",
        "Fallback 1 – Language": "Consent shall not be unreasonably withheld under Section 14.",
        "Fallback 2 – Guidance": "Allow successor assignment.",
        "Fallback 2 – Language": "Vendor may assign to a successor on notice.",
        **extra,
    }


PLAYBOOK = {
    "Playbook": [
        _row("General", "Verify Vendor assignment consent.", "Vendor assignment requires prior written consent."),
        _row("General", "Verify Texas law and exclusive Denton courts.", "Texas law governs; exclusive Denton County courts.", **{"Risk Level": "High"}),
        _row("Limitation of Liability", "Verify cap.", "Liability is capped at $1,000."),
    ],
    "Use and review": [{"Item": "Scope", "Notes": "Selective material topics."}],
}


def _clause(unit_id: str, paragraph_id: str, heading_path: List[str], text: str) -> Dict[str, Any]:
    article = unit_id.split("(")[0]
    return {"unit_id": unit_id, "label": unit_id, "article": article, "heading_path": heading_path, "paragraph_ids": [paragraph_id], "word_count": len(text.split()), "text": text}


# A Word file with paragraph ids of its own: they are random, so sorting by them would shuffle the contract.
EXTRACTION = {
    "document": {"source": "Vendor API Agreement.docx"},
    "non_clause_units": [
        {"unit_id": "front_matter-1", "kind": "front_matter", "paragraph_ids": ["7054EFAE"], "word_count": 12, "text_start": "This Agreement is made between"},
        {"unit_id": "12", "kind": "lead_in", "paragraph_ids": ["6CB12EBF"], "word_count": 3, "text_start": "The parties agree:"},
        {"unit_id": "signature-9", "kind": "signature", "paragraph_ids": ["P00093"], "word_count": 30, "text_start": "IN WITNESS WHEREOF"},
    ],
    "clauses": [
        _clause("7", "76FA958B", ["Sup p ort"], "Vendor shall support the Vendor Software at its own expense."),
        _clause("12(a)", "6EC38D91", ["Limitation of Liability", "Cap"], "Epit is liable for no more than $1,000 in aggregate."),
        _clause("12(b)", "1CEE0598", ["Limitation of Liability", "Exclusions"], "Epit is not liable for indirect damages."),
        _clause("14(a)", "45EAE4C3", ["General", "Assignment"], "Vendor may not assign this Agreement without the prior written consent of Epit."),
        _clause("14(b)", "19CDAD87", ["General", "Governing Law"], "Texas law governs and the courts of Denton County have exclusive jurisdiction."),
    ],
}
IN_ORDER = ["76FA958B", "6CB12EBF", "6EC38D91", "1CEE0598", "45EAE4C3", "19CDAD87"]


def _request(**extra: Any) -> RuleCheckRequest:
    return RuleCheckRequest.model_validate({**PLAYBOOK, "clause_extraction": EXTRACTION, "party_represented": "Epit", **extra})


# ---------------------------------------------------------------- reading the playbook


@pytest.mark.parametrize("payload", [PLAYBOOK, {"rulesinformation": PLAYBOOK}, {"rulesinformation": PLAYBOOK["Playbook"]}])
def test_the_playbook_is_accepted_as_the_legal_team_exports_it(payload: Dict[str, Any]) -> None:
    rules = RuleCheckRequest.model_validate(payload).rulesinformation

    assert [(rule.rule_id, rule.title) for rule in rules] == [("R01", "General"), ("R02", "General"), ("R03", "Limitation of Liability")]
    first = rules[0]
    assert (first.instruction, first.preferred_position) == ("Verify Vendor assignment consent.", "Vendor assignment requires prior written consent.")
    assert (first.description, first.clause_heading, first.source_clause, first.priority.value) == (first.preferred_position, "General", "14(1)", "Medium")
    assert [(fallback.order, fallback.instruction, fallback.approved_language) for fallback in first.fallbacks] == [
        (1, "Accept reasonable consent standard.", "Consent shall not be unreasonably withheld under Section 14."),
        (2, "Allow successor assignment.", "Vendor may assign to a successor on notice."),
    ]


def test_a_rules_file_may_be_the_playbook_or_its_bare_rows() -> None:
    assert rules_from_payload(PLAYBOOK) == rules_from_payload(PLAYBOOK["Playbook"])
    assert len(rules_from_payload(PLAYBOOK)[0]) == 3


def test_column_headings_match_whatever_their_dashes_spacing_and_case() -> None:
    row = {key.replace("–", "-").replace(" ", "  ").upper(): value for key, value in PLAYBOOK["Playbook"][0].items()}

    assert rules_from_payload([row]) == rules_from_payload(PLAYBOOK["Playbook"][:1])


def test_a_row_that_cannot_be_reviewed_is_named_not_dropped() -> None:
    rows = [PLAYBOOK["Playbook"][0], _row("Audit", "", ""), _row("Support", "Verify support.", "Vendor supports.", **{"Risk Level": "Amber", "Fallback 2 – Language": ""})]

    with pytest.raises(ValueError) as error:
        rules_from_payload({"Playbook": rows})

    message = str(error.value)
    assert "rule 1 " not in message
    assert 'rule 2 ("Audit")' in message and "Amber" in message and "Fallback 2 has Guidance but no Language" in message
    with pytest.raises(ValidationError):
        RuleCheckRequest.model_validate({"Playbook": rows})


def test_a_shared_title_needs_ids_and_leaves_no_fallback_rule_in_doubt() -> None:
    rule = {"title": "General", "instruction": "x", "description": ""}
    RuleCheckRequest.model_validate({"rulesinformation": [{**rule, "rule_id": "A"}, {**rule, "rule_id": "B"}]})
    with pytest.raises(ValidationError, match="rule_id"):
        RuleCheckRequest.model_validate({"rulesinformation": [{**rule, "rule_id": "A"}, rule]})
    with pytest.raises(ValidationError, match="more than one primary rule"):
        RuleCheckRequest.model_validate({"rulesinformation": [{**rule, "rule_id": "A"}, {**rule, "rule_id": "B"}, {**rule, "rule_type": "Fallback"}]})


def test_the_spreadsheet_itself_is_recognised() -> None:
    headers = list(PLAYBOOK["Playbook"][0])
    rows = [["EPIT Playbook"], headers, list(PLAYBOOK["Playbook"][0].values()), [], list(PLAYBOOK["Playbook"][1].values())[:6]]

    sheet = playbook_sheet(rows)

    assert sheet is not None and [row["Instructions"] for row in sheet] == ["Verify Vendor assignment consent.", "Verify Texas law and exclusive Denton courts."]
    assert playbook_sheet([["Title", "Instruction", "Fallback 1"], ["Waiver", "x", "y"]]) is None


# ---------------------------------------------------------------- what the model is shown


def test_a_fallback_is_shown_as_an_amendment_and_the_position_once() -> None:
    groups, warnings = build_rule_groups(_request().rulesinformation)
    first = json.loads(render_rules(groups))[0]

    assert warnings == [] and len(groups) == 3
    assert first["positions"][0] == {"position": 0, "kind": "primary", "preferred_position": "Vendor assignment requires prior written consent.", "verify": "Verify Vendor assignment consent."}
    assert first["positions"][1]["kind"] == "fallback_amendment"
    assert "14(1)" not in json.dumps(first)  # the template's own numbering would mislead


def test_paragraphs_carry_their_clause_number_only_when_it_is_known() -> None:
    text = render_document({"A": "Vendor shall pay.", "B": "Second paragraph."}, {"A": "4(a) Fees > Payment"})

    assert "[A] <4(a) Fees > Payment> Vendor shall pay." in text and "[B] Second paragraph." in text
    assert "<" not in render_document({"A": "Vendor shall pay."})


# ---------------------------------------------------------------- reading the document


def test_random_word_ids_do_not_shuffle_the_contract() -> None:
    extraction = ClauseExtractionOutput.model_validate(EXTRACTION)
    paragraphs, warnings = text_information_from_extraction(extraction)

    assert [paragraph["paraindetifier"] for paragraph in paragraphs] == IN_ORDER
    assert any("front_matter" in warning and "include_steps=true" in warning for warning in warnings)
    assert [clause.lead_in for clause in clauses_from_extraction(extraction)] == [None, "The parties agree:", "The parties agree:", None, None]


def test_the_extractors_working_completes_the_front_matter() -> None:
    extraction = copy.deepcopy(EXTRACTION)
    order = ["front_matter-1", "7", "12", "12(a)", "12(b)", "14(a)", "14(b)", "signature-9"]
    full = {"front_matter-1": "This Agreement is made between Epit and Vendor. Customers may be added without approval.", "signature-9": "IN WITNESS WHEREOF the parties have signed."}
    extraction["steps"] = {"step_05_clause_units": [{"unit_id": unit_id, "kind": "x", "text": full.get(unit_id, "")} for unit_id in order]}

    paragraphs, warnings = text_information_from_extraction(ClauseExtractionOutput.model_validate(extraction))

    assert [paragraph["paraindetifier"] for paragraph in paragraphs] == ["7054EFAE", *IN_ORDER, "P00093"]
    assert paragraphs[0]["text"].endswith("without approval.") and warnings == []


def test_exhibits_are_read_after_the_body() -> None:
    extraction = {**EXTRACTION, "attachment_clauses": [_clause("ExA-1", "0A0A0A0A", ["Exhibit A"], "Service levels.")]}

    paragraphs, _ = text_information_from_extraction(ClauseExtractionOutput.model_validate(extraction))

    assert paragraphs[-1] == {"paraindetifier": "0A0A0A0A", "text": "Service levels."}


# ---------------------------------------------------------------- mapping


def test_rules_on_one_article_are_each_pointed_first_at_their_own_clause() -> None:
    request, _ = with_text_from_extraction(_request())
    groups, _ = build_rule_groups(request.rulesinformation)
    guidance = plan_rule_guidance(groups, request.clause_extraction, document_paragraphs(request))

    assert guidance.hints[0]["clauses"][0] == "14(a) General > Assignment"
    assert guidance.hints[1]["clauses"][0] == "14(b) General > Governing Law"
    assert guidance.labels["45EAE4C3"] == "14(a) General > Assignment"


def test_a_heading_broken_by_pdf_conversion_still_matches() -> None:
    groups, _ = build_rule_groups([RuleInfo(title="Support", instruction="Verify support.", description="")])

    mapping = map_rules(groups, clauses_from_extraction(ClauseExtractionOutput.model_validate(EXTRACTION)))[0]

    assert mapping.status is MappingStatus.MAPPED and mapping.unit_ids == ["7"]


def test_search_reads_liable_as_liability_and_a_generic_heading_by_its_instruction() -> None:
    paragraphs = {"A": "Vendor pays the fees monthly.", "B": "Epit is not liable for losses.", "C": "Texas law governs this Agreement."}

    assert search_passages(RuleInfo(title="Liability", instruction="x", description=""), paragraphs) == ["B"]
    assert search_passages(_request().rulesinformation[1], paragraphs)[0] == "C"


# ---------------------------------------------------------------- the review


def test_review_returns_each_fallback_with_its_finding_and_approved_language(monkeypatch: pytest.MonkeyPatch) -> None:
    verdicts = {0: ["not_met", "met", "not_met"], 1: ["met", "met", "met"], 2: ["not_met", "not_met", "not_met"]}
    anchors = {0: "45EAE4C3", 1: "19CDAD87", 2: "6EC38D91"}
    model = FakeModel(lambda index, call: _assessment(index, verdicts[index], para=anchors[index]))
    monkeypatch.setattr(service, "get_bedrock_model", lambda: model)

    response = asyncio.run(service.playbook_review_service("session", _request(include_details=True)))

    consent, law, cap = (review.content for review in response.rules_review)
    assert [content.rule_id for content in (consent, law, cap)] == ["R01", "R02", "R03"]
    assert (consent.outcome.value, consent.matched_position, consent.details.source_clause, consent.details.clause_heading) == ("meets_fallback", "fallback_1", "14(1)", "General")
    assert [(fallback.position, fallback.verdict, fallback.reason) for fallback in consent.fallbacks] == [
        (1, "met", "reason 1 met"),
        (2, "met", "Not needed: the contract already meets fallback 1, which the client prefers to this one."),
    ]
    assert law.outcome.value == "compliant" and law.fallbacks == []  # nothing to fall back to
    assert [(fallback.position, fallback.approved_language, fallback.suggested_fix) for fallback in cap.fallbacks] == [
        (1, "Consent shall not be unreasonably withheld under Section 14.", "redraft to position 1"),
        (2, "Vendor may assign to a successor on notice.", "redraft to position 2"),
    ]
    assert "analysis" not in json.dumps(response.model_dump(mode="json"))
    assert not any("party_represented" in warning for warning in response.warnings)


def test_review_says_when_it_was_not_told_which_party_it_acts_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "get_bedrock_model", lambda: FakeModel(lambda index, call: _assessment(index, ["met"], para="45EAE4C3")))

    response = asyncio.run(service.playbook_review_service("session", _request(party_represented=None)))

    assert any("party_represented" in warning for warning in response.warnings)


def test_a_rule_titled_general_does_not_hide_a_missing_clause() -> None:
    groups, _ = build_rule_groups(_request().rulesinformation)
    missing = [MissingClause(clause_name=name, status="absent", importance="high", explanation="x") for name in ("General Indemnity", "Limitation of Liability Cap")]

    assert [clause.clause_name for clause in drop_rule_topics(missing, groups)] == ["General Indemnity"]


def test_one_template_gives_each_task_the_shared_core_and_only_its_own_instructions() -> None:
    systems = {"assess": service._ASSESS_SYSTEM, "draft": service._DRAFT_SYSTEM, "missing": service._MISSING_SYSTEM}
    headings = {"assess": "ASSESS EACH RULE", "draft": "DRAFT THE FIXES", "missing": "FIND MISSING CORE CLAUSES"}

    for task, system in systems.items():
        assert system.startswith("You are senior commercial counsel") and "If the contract already contains a fallback's concession" in system
        assert [heading for heading in headings.values() if heading in system] == [headings[task]]
        assert "{{" not in system and "PLAYBOOK RULES" not in system


def test_a_fix_can_change_more_than_one_paragraph_and_bad_edits_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    model = FakeModel(lambda index, call: _assessment(index, ["not_met", "not_met", "not_met"], para="45EAE4C3"))
    original_generate = model.generate

    async def generate(prompt: str, context: Dict[str, Any], response_model: Any, session_id: str, **kwargs: Any) -> Any:
        result = await original_generate(prompt, context, response_model, session_id, **kwargs)
        if response_model.__name__ == "RulesDraft":
            for draft in result.results:
                draft.positions[0].other_edits = [
                    DraftedEdit(para_identifier="19CDAD87", suggested_fix="Texas law governs."),
                    DraftedEdit(para_identifier="NOPE", suggested_fix="A paragraph the contract does not have."),
                    DraftedEdit(para_identifier="45EAE4C3", suggested_fix="The anchored paragraph again."),
                ]
        return result

    model.generate = generate  # type: ignore[method-assign]
    monkeypatch.setattr(service, "get_bedrock_model", lambda: model)

    response = asyncio.run(service.playbook_review_service("session", _request()))

    content = response.rules_review[0].content
    assert [(edit.para_identifier, edit.suggested_fix) for edit in content.other_edits] == [("19CDAD87", "Texas law governs.")]
    assert content.fallbacks[0].other_edits == []


def test_a_fix_does_not_rewrite_a_paragraph_another_rule_redrafts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two rules offering different wording for one paragraph would leave the lawyer with conflicting redlines."""

    model = FakeModel(lambda index, call: _assessment(index, ["not_met", "not_met", "not_met"], para="45EAE4C3" if index == 0 else "19CDAD87"))
    original_generate = model.generate

    async def generate(prompt: str, context: Dict[str, Any], response_model: Any, session_id: str, **kwargs: Any) -> Any:
        result = await original_generate(prompt, context, response_model, session_id, **kwargs)
        if response_model.__name__ == "RulesDraft":
            for draft in result.results:
                if draft.rule_index == 0:
                    draft.positions[0].other_edits = [DraftedEdit(para_identifier="19CDAD87", suggested_fix="Texas law governs.")]
        return result

    model.generate = generate  # type: ignore[method-assign]
    monkeypatch.setattr(service, "get_bedrock_model", lambda: model)

    response = asyncio.run(service.playbook_review_service("session", _request()))

    # The drafter is told, and code holds the line if it does not listen.
    first = next(rule for rule in model.draft_requests if rule["rule_index"] == 0)
    assert first["redrafted_by_other_rules"] == ["19CDAD87"]
    # Rules anchored at the same paragraph share it; each is kept off the other's.
    assert all(rule["redrafted_by_other_rules"] == ["45EAE4C3"] for rule in model.draft_requests if rule["rule_index"] != 0)
    assert response.rules_review[0].content.other_edits == []
    assert response.rules_review[1].content.suggested_fix


def test_a_sample_outvoted_on_the_outcome_does_not_vote_on_the_fallbacks() -> None:
    """A sample that finds position 0 met marks every fallback met; that must not tip a later fallback to met."""

    from src.services.playbook_review.review_logic import decide

    groups, _ = build_rule_groups(_request().rulesinformation)
    samples = [
        _assessment(0, ["not_met", "met", "met"], para="45EAE4C3"),
        _assessment(0, ["not_met", "met", "not_met"], para="45EAE4C3"),
        _assessment(0, ["met", "met", "met"], para="45EAE4C3"),
    ]

    decision = decide(groups[0], samples, document_paragraphs(_request()))

    assert (decision.outcome.value, decision.matched_position) == ("meets_fallback", 1)
    assert decision.verdicts == {0: "not_met", 1: "met", 2: "met"}
    assert decision.reasons[1] == "reason 1 met"
    # A later fallback is met because an earlier one is, never because an outvoted sample said so.
    assert decision.reasons[2] == "Not needed: the contract already meets fallback 1, which the client prefers to this one."


def test_a_suggestion_keeps_to_the_contract() -> None:
    from src.services.playbook_review.review_logic import clean_suggestion

    text = "Restores injunctive relief in Section 10(a). Section 12 is addressed by another rule. Position 1 adds a reasonable-efforts commitment."
    assert clean_suggestion(text) == "Restores injunctive relief in Section 10(a)."
    assert clean_suggestion("Cuts the cure period to fifteen days.") == "Cuts the cure period to fifteen days."


def test_a_figure_the_playbook_never_gave_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    model = FakeModel(lambda index, call: _assessment(index, ["not_met", "not_met", "not_met"], para="45EAE4C3"))
    original_generate = model.generate

    async def generate(prompt: str, context: Dict[str, Any], response_model: Any, session_id: str, **kwargs: Any) -> Any:
        result = await original_generate(prompt, context, response_model, session_id, **kwargs)
        if response_model.__name__ == "RulesDraft":
            for draft in result.results:
                if draft.rule_index == 0:
                    # "One year" is "twelve months"; the ten days and the fee are the drafter's own.
                    draft.positions[0].suggested_fix = "You may not assign within twelve (12) months. You must certify within ten (10) days and pay US$250."
        return result

    model.generate = generate  # type: ignore[method-assign]
    monkeypatch.setattr(service, "get_bedrock_model", lambda: model)
    request = _request()
    request.rulesinformation[0].preferred_position += " Consent lasts one year."

    response = asyncio.run(service.playbook_review_service("session", request))

    flagged = [warning for warning in response.warnings if "neither the playbook nor the contract clause" in warning]
    label = request.rulesinformation[0].label
    assert flagged == [f"{label}: the suggested wording sets ten (10) days, US$250, which neither the playbook nor the contract clause states. Check it before the fix is used."]


def test_lists_the_model_sends_as_json_strings_are_read() -> None:
    from src.schemas.playbook_review import RulesDraft

    drafted = RulesDraft.model_validate(
        {"results": json.dumps([{"rule_index": 0, "suggestion": "Adds consent.", "positions": json.dumps([{"position": 0, "suggested_fix": 'The "Vendor" may not assign.', "other_edits": "[]"}])}])}
    )

    assert drafted.results[0].positions[0].suggested_fix == 'The "Vendor" may not assign.'
    assert drafted.results[0].positions[0].other_edits == []


def test_a_fix_keeps_the_paragraph_own_numbering() -> None:
    from src.services.playbook_review.review_logic import _own_numbering

    assert _own_numbering("7 Support. You are responsible.", "Support. You are responsible for support.") == "Support. You are responsible."
    assert _own_numbering("4(b) Submissions. Text.", "Submissions. Old text.") == "Submissions. Text."
    assert _own_numbering("7 Support. New text.", "7 Support. Old text.") == "7 Support. New text."
    assert _own_numbering("30 days after notice, You will pay.", "Within thirty days, You will pay.") == "30 days after notice, You will pay."
