"""Mapping playbook rules to extracted clauses by heading path, merging rules with an extraction into one request, and the review pointed by the mapping."""

import asyncio
import copy
import io
import json
from typing import Any, Callable, Dict, List

import pytest

from src.schemas.clause_extraction_output import ClauseExtractionOutput
from src.schemas.playbook_review import MissingClausesResult, PositionVerdict, ReviewOutcome, RuleAssessment, RuleCheckRequest, RuleInfo, RulesAssessment, RulesDraft
from src.services.playbook_review.clause_mapping import (
    FOUND_BY_HEADING,
    FOUND_BY_SEARCH,
    MappingStatus,
    clauses_from_extraction,
    clean_heading_path,
    extraction_warnings,
    map_rules,
    plan_rule_guidance,
    search_passages,
    title_parts,
)
from src.services.playbook_review.merge_input import build_merged_request, rules_from_payload, text_information_from_extraction
from src.services.playbook_review.review_logic import build_rule_groups, document_paragraphs
from src.tools import playbook_review as service


def _clause(unit_id: str, paragraph_ids: List[str], text: str, heading_path: List[str], **extra: Any) -> Dict[str, Any]:
    clause = {
        "unit_id": unit_id,
        "label": unit_id,
        "article": unit_id.split("(")[0].split(".")[0],
        "heading_path": heading_path,
        "title": heading_path[-1] if len(heading_path) > 1 else None,
        "paragraph_ids": paragraph_ids,
        "word_count": len(text.split()),
        "text": text,
        "sentences": [{"id": "S1", "text": text}],
        "references": [],
        "definitions_used": [],
        "clause_type": None,
    }
    clause.update(extra)
    return clause


EXTRACTION = {
    "document": {"source": "Test MSA.docx", "paragraphs": 13},
    "non_clause_units": [
        {"unit_id": "front", "kind": "front_matter", "paragraph_ids": ["P00001"], "word_count": 40, "text_start": "This Master Services Agreement is made between"},
        {"unit_id": "5", "kind": "lead_in", "paragraph_ids": ["P00005"], "word_count": 2, "text_start": "Company will:"},
    ],
    "clauses": [
        _clause("1(d)", ["P00002"], "“Confidential Information” means any non-public information disclosed by a party.", ["Definitions", "“Confidential Information”"]),
        _clause("4(a)", ["P00003"], "Company will invoice Client monthly and Client shall pay within 30 days.", ["Fees and Payment", "Invoicing"]),
        _clause("4(b)", ["P00004"], "Late amounts bear interest at 1% per month.", ["Fees and Payment", "Late Payment"]),
        _clause("5(a)", ["P00006"], "perform the Services with due care;", ["Company Obligations"]),
        _clause("5(b)", ["P00007"], "comply with all applicable laws.", ["Company Obligations"]),
        _clause(
            "9(a)",
            ["P00008", "P00009"],
            "Company shall process personal data only on Client's instructions. Breaches are handled under Clause 9(b).",
            ["Data Protection", "Processing"],
            references=[{"text": "Clause 9(b)", "label": "9(b)", "resolves_to": None}],
        ),
        _clause("9(b)", ["P00010"], "Company shall notify Client within 48 hours of a data incident.", ["Data Protection", "Security Incidents"]),
        _clause("11", ["P00011"], "Each party shall keep the other's information confidential.", ["Confidentiality", "Confidentiality"]),
        _clause("14", ["P00012"], "Each party's liability is capped at the fees paid in the preceding 12 months.", ["Limitation of Liability", "Cap on Liability"]),
        _clause("15", ["P00013"], "Neither party is liable for delay caused by events beyond its control.", []),
    ],
}


def _rule(title: str, **extra: Any) -> Dict[str, Any]:
    return {"title": title, "instruction": f"The contract must address {title.lower()}.", "description": f"{title} position.", **extra}


def _mappings(rules: List[Dict[str, Any]], extraction: Dict[str, Any] = EXTRACTION) -> List[Any]:
    groups, _ = build_rule_groups([RuleInfo.model_validate(rule) for rule in rules])
    return map_rules(groups, clauses_from_extraction(ClauseExtractionOutput.model_validate(extraction)))


# ----------------------------------------------------------------------------
# Mapping by heading path
# ----------------------------------------------------------------------------


def test_heading_paths_are_cleaned_before_matching() -> None:
    assert clean_heading_path(["Insurance", "Insurance"]) == ("Insurance",)
    assert clean_heading_path(["Relationship Documents", "The Relationship Documents govern the provision of the Services to the Customer"]) == ("Relationship Documents",)
    assert clean_heading_path(["", " Fees ", "Invoicing"]) == ("Fees", "Invoicing")


def test_rule_maps_by_both_levels_of_the_heading_path() -> None:
    # "Fees and Invoicing" is no clause's heading, but "Fees and Payment > Invoicing" covers it.
    [mapping] = _mappings([_rule("Fees and Invoicing")])

    assert mapping.status is MappingStatus.MAPPED
    assert mapping.unit_ids == ["4(a)"]
    assert mapping.matches[0].clause.name == "4(a) Fees and Payment > Invoicing"
    assert not mapping.needs_search


def test_rule_naming_an_article_maps_its_clauses_before_a_definition_that_mentions_it() -> None:
    [mapping] = _mappings([_rule("Confidentiality")])

    assert mapping.unit_ids == ["11", "1(d)"]


def test_rule_maps_to_the_clause_heading_that_names_its_kind() -> None:
    [mapping] = _mappings([_rule("Data Incident Notification")])

    assert mapping.unit_ids == ["9(b)"]


def test_article_without_clause_headings_is_mapped_by_its_own_heading() -> None:
    [mapping] = _mappings([_rule("Company Obligations")])

    assert mapping.unit_ids == ["5(a)", "5(b)"]


def test_a_title_word_no_heading_uses_blocks_the_match_and_leaves_a_near_miss() -> None:
    # "Actions" is in no heading, so "Limitation of Actions" must not land on "Limitation of Liability".
    [mapping] = _mappings([_rule("Limitation of Actions")])

    assert mapping.status is MappingStatus.NO_CLAUSE
    assert mapping.needs_search
    assert [match.clause.unit_id for match in mapping.near_misses] == ["14"]


def test_compound_title_is_mapped_part_by_part_when_no_heading_covers_it_whole() -> None:
    [mapping] = _mappings([_rule("Confidentiality & Data Protection")])

    assert mapping.status is MappingStatus.MAPPED
    assert set(mapping.unit_ids) == {"11", "1(d)", "9(a)", "9(b)"}
    assert title_parts("Governing Law & Dispute Resolution") == ["Governing Law", "Dispute Resolution"]
    assert title_parts("Confidentiality") == []


def test_a_whole_title_match_is_not_widened_by_its_parts() -> None:
    # "Fees and Invoicing" is covered whole by 4(a), so the part "Fees" does not pull in 4(b) Late Payment.
    [mapping] = _mappings([_rule("Fees and Invoicing")])

    assert mapping.unit_ids == ["4(a)"]


def test_words_contracts_use_for_the_same_party_match() -> None:
    extraction = copy.deepcopy(EXTRACTION)
    extraction["clauses"][3]["heading_path"] = ["Client Obligations"]
    extraction["clauses"][4]["heading_path"] = ["Client Obligations"]

    [mapping] = _mappings([_rule("Customer Obligations")], extraction=extraction)

    assert mapping.unit_ids == ["5(a)", "5(b)"]


def test_tags_are_not_matched_against_headings() -> None:
    [mapping] = _mappings([_rule("Price Adjustment", tags=["Late Payment"])])

    assert mapping.status is MappingStatus.NO_CLAUSE


def test_extraction_without_headings_maps_nothing() -> None:
    headless = copy.deepcopy(EXTRACTION)
    for clause in headless["clauses"]:
        clause.update(heading_path=[], title=None)

    [mapping] = _mappings([_rule("Fees and Invoicing")], extraction=headless)

    assert mapping.status is MappingStatus.NO_HEADINGS
    clauses = clauses_from_extraction(ClauseExtractionOutput.model_validate(headless))
    assert any("found no headings" in warning for warning in extraction_warnings(clauses))


def test_clause_without_a_heading_is_reported() -> None:
    clauses = clauses_from_extraction(ClauseExtractionOutput.model_validate(EXTRACTION))

    assert any("1 extracted clause(s) have no heading" in warning and "15" in warning for warning in extraction_warnings(clauses))


def test_fallback_rule_shares_its_primary_rules_mapping() -> None:
    rules = [_rule("Fees and Invoicing"), _rule("Fees and Invoicing", rule_type="Fallback", instruction="Payment within 45 days.")]

    [mapping] = _mappings(rules)

    assert mapping.unit_ids == ["4(a)"]


def test_referenced_clauses_are_linked() -> None:
    [mapping] = _mappings([_rule("Data Processing")])

    assert mapping.unit_ids == ["9(a)"]
    assert mapping.linked_unit_ids == ["9(b)"]


def test_lead_in_is_attached_to_the_clauses_after_it() -> None:
    clauses = {clause.unit_id: clause for clause in clauses_from_extraction(ClauseExtractionOutput.model_validate(EXTRACTION))}

    assert clauses["5(a)"].lead_in == "Company will:"
    assert clauses["5(b)"].lead_in == "Company will:"
    assert clauses["5(a)"].lead_in_complete
    assert clauses["4(a)"].lead_in is None


def test_extraction_with_nulls_and_unknown_fields_is_accepted() -> None:
    payload = {"clauses": [{"unit_id": "1", "text": "x", "references": None, "heading_path": None, "rule_checks": {"a": 1}}], "non_clause_units": None}

    extraction = ClauseExtractionOutput.model_validate(payload)

    assert extraction.clauses[0].references == []
    assert extraction.clauses[0].heading_path == []
    assert extraction.non_clause_units == []


# ----------------------------------------------------------------------------
# Merging
# ----------------------------------------------------------------------------


def test_rules_file_may_be_wrapped_or_bare() -> None:
    rules = [_rule("Fees")]

    assert rules_from_payload(rules) == (rules, {})
    assert rules_from_payload({"rulesinformation": rules, "playbook_id": "PB1"}) == (rules, {"playbook_id": "PB1"})
    with pytest.raises(ValueError):
        rules_from_payload({"rules": rules})


def test_text_is_rebuilt_from_the_extraction_in_document_order() -> None:
    paragraphs, warnings = text_information_from_extraction(ClauseExtractionOutput.model_validate(EXTRACTION))

    ids = [paragraph["paraindetifier"] for paragraph in paragraphs]
    assert ids == ["P00002", "P00003", "P00004", "P00005", "P00006", "P00007", "P00008", "P00010", "P00011", "P00012", "P00013"]
    assert paragraphs[3]["text"] == "Company will:"
    assert any("9(a)" in warning for warning in warnings)
    assert any("front_matter" in warning for warning in warnings)


def test_merged_request_is_a_valid_review_request() -> None:
    rules_file = {"rulesinformation": [_rule("Fees")], "playbook_id": "PB1"}

    request, _ = build_merged_request(rules_file, EXTRACTION, {"party_represented": "Company", "agreement_type": "MSA", "playbook_version": None})

    parsed = RuleCheckRequest.model_validate(request)
    assert parsed.playbook_id == "PB1"
    assert parsed.party_represented == "Company"
    assert parsed.agreement_type == "MSA"
    assert parsed.clause_extraction is not None and len(parsed.clause_extraction.clauses) == len(EXTRACTION["clauses"])
    assert request["clause_extraction"] is EXTRACTION


def test_text_in_the_rules_file_is_kept() -> None:
    text = [{"paraindetifier": "W1", "text": "Word paragraph"}]

    request, warnings = build_merged_request({"rulesinformation": [_rule("Fees")], "textinformation": text}, EXTRACTION)

    assert request["textinformation"] == text
    assert warnings == []


# ----------------------------------------------------------------------------
# Pointing the review
# ----------------------------------------------------------------------------


def _paragraphs_from_extraction() -> Dict[str, str]:
    paragraphs, _ = text_information_from_extraction(ClauseExtractionOutput.model_validate(EXTRACTION))
    return {paragraph["paraindetifier"]: paragraph["text"] for paragraph in paragraphs}


def _guidance(rules: List[Dict[str, Any]], paragraphs: Dict[str, str]) -> Any:
    groups, _ = build_rule_groups([RuleInfo.model_validate(rule) for rule in rules])
    return plan_rule_guidance(groups, ClauseExtractionOutput.model_validate(EXTRACTION), paragraphs)


def test_mapped_rule_is_pointed_at_its_clauses() -> None:
    guidance = _guidance([_rule("Fees and Invoicing")], _paragraphs_from_extraction())

    assert guidance.hints[0] == {"found_by": FOUND_BY_HEADING, "clauses": ["4(a) Fees and Payment > Invoicing"], "paragraphs": ["P00003"]}
    assert guidance.result_fields()[0] == {"mapping_status": "mapped", "mapped_clauses": ["4(a) Fees and Payment > Invoicing"], "found_by": FOUND_BY_HEADING}


def test_referenced_clauses_are_pointed_at_too() -> None:
    guidance = _guidance([_rule("Data Processing")], _paragraphs_from_extraction())

    assert guidance.hints[0]["paragraphs"] == ["P00008"]
    assert guidance.hints[0]["referenced_paragraphs"] == ["P00010"]
    assert guidance.pointed[0] == ["P00008", "P00010"]


def test_unmapped_rule_is_pointed_at_near_misses_then_at_what_the_search_finds() -> None:
    guidance = _guidance([_rule("Limitation of Actions"), _rule("Delay Events"), _rule("Modern Slavery")], _paragraphs_from_extraction())

    assert guidance.hints[0] == {"found_by": FOUND_BY_SEARCH, "paragraphs": ["P00012"]}
    # Clause 15 has no heading: only the search finds it.
    assert guidance.hints[1] == {"found_by": FOUND_BY_SEARCH, "paragraphs": ["P00013"]}
    assert guidance.hints[2] == {"found_by": FOUND_BY_SEARCH, "paragraphs": []}


def test_search_needs_the_rules_subject_not_just_its_instruction_words() -> None:
    rule = RuleInfo.model_validate(_rule("Modern Slavery", instruction="Verify that Client shall pay within 30 days."))

    assert search_passages(rule, _paragraphs_from_extraction()) == []


def test_clauses_are_found_by_their_text_when_the_document_has_word_ids() -> None:
    word_paragraphs = {f"W{index}": text for index, text in enumerate(_paragraphs_from_extraction().values())}

    guidance = _guidance([_rule("Fees and Invoicing")], word_paragraphs)

    assert guidance.hints[0]["paragraphs"] == ["W1"]
    assert not any("could not be matched" in warning for warning in guidance.warnings)


class _Model:
    """Stands in for Bedrock, recording the rules each assessment call was sent."""

    def __init__(self, assess: Callable[[Dict[str, Any]], RuleAssessment]) -> None:
        self.assess = assess
        self.rules_sent: List[Dict[str, Any]] = []

    async def warm_prompt_cache(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def generate(self, prompt: str, context: Dict[str, Any], response_model: Any, session_id: str, **kwargs: Any) -> Any:
        if response_model is MissingClausesResult:
            return MissingClausesResult.model_validate({"missing_clauses": []})
        rules = json.loads(context["rules"])
        if response_model is RulesAssessment:
            self.rules_sent.extend(rules)
            return RulesAssessment(results=[self.assess(rule) for rule in rules])
        assert response_model is RulesDraft
        return RulesDraft.model_validate({"results": []})


def _verdict(rule: Dict[str, Any], verdict: str, para: str) -> RuleAssessment:
    positions = [PositionVerdict(position=position["position"], verdict=verdict, reason=f"{verdict}.") for position in rule["positions"]]
    return RuleAssessment(rule_index=rule["rule_index"], para_identifier=para, matched_clause_name="", positions=positions)


def _review(monkeypatch: pytest.MonkeyPatch, request: RuleCheckRequest, model: _Model) -> Any:
    monkeypatch.setattr(service, "get_bedrock_model", lambda: model)
    return asyncio.run(service.playbook_review_service("session", request))


def test_review_with_an_extraction_is_pointed_by_the_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = [_rule("Fees and Invoicing"), _rule("Data Processing"), _rule("Modern Slavery")]
    request_payload, _ = build_merged_request({"rulesinformation": rules}, EXTRACTION, {"include_details": True})
    request = RuleCheckRequest.model_validate(request_payload)
    answers = {"Fees and Invoicing": ("met", "P00003"), "Data Processing": ("not_addressed", ""), "Modern Slavery": ("not_addressed", "")}
    model = _Model(lambda rule: _verdict(rule, *answers[rule["title"]]))

    response = _review(monkeypatch, request, model)

    sent = {rule["title"]: rule["where_to_look"] for rule in model.rules_sent}
    assert sent["Fees and Invoicing"]["found_by"] == FOUND_BY_HEADING
    assert sent["Modern Slavery"]["found_by"] == FOUND_BY_SEARCH

    fees, processing, slavery = (result.content for result in response.rules_review)
    assert (fees.outcome, fees.details.mapping_status, fees.details.mapped_clauses) == (ReviewOutcome.COMPLIANT, "mapped", ["4(a) Fees and Payment > Invoicing"])
    assert (slavery.outcome, slavery.details.mapping_status, slavery.details.found_by) == (ReviewOutcome.NOT_FOUND, "no_clause", FOUND_BY_SEARCH)
    assert processing.outcome is ReviewOutcome.NOT_FOUND
    assert response.summary.rules_by_mapping == {"mapped": 2, "no_clause": 1}
    assert any("not found although a clause with a matching heading was extracted: Data Processing" in warning for warning in response.warnings)


def test_review_reads_the_document_from_the_extraction_when_no_text_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    request = RuleCheckRequest.model_validate({"rulesinformation": [_rule("Fees and Invoicing")], "clause_extraction": EXTRACTION, "include_details": True})
    assert request.textinformation == []
    model = _Model(lambda rule: _verdict(rule, "met", "P00003"))

    response = _review(monkeypatch, request, model)

    content = response.rules_review[0].content
    assert (content.outcome, content.details.mapping_status) == (ReviewOutcome.COMPLIANT, "mapped")
    assert content.para_identifiers == ["P00003"]
    assert any("front_matter" in warning for warning in response.warnings)


def test_review_with_neither_text_nor_extraction_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    request = RuleCheckRequest.model_validate({"rulesinformation": [_rule("Fees")]})

    with pytest.raises(ValueError, match="send textinformation, clause_extraction, or both"):
        _review(monkeypatch, request, _Model(lambda rule: _verdict(rule, "met", "")))


def _upload(payload: Any, name: str) -> Any:
    from starlette.datastructures import UploadFile

    content = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    return UploadFile(file=io.BytesIO(content), filename=name)


def _review_files(monkeypatch: pytest.MonkeyPatch, rules_file: Any, extraction_file: Any, model: _Model) -> Any:
    from src.api.endpoints.agents import main as agents_api

    monkeypatch.setattr(service, "get_bedrock_model", lambda: model)

    async def call() -> Any:
        request = await agents_api._request_from_files(
            rules_file=_upload(rules_file, "rules.json"),
            extraction_file=_upload(extraction_file, "extraction.json"),
            party_represented="Client",
            agreement_type="MSA",
            playbook_id=None,
            playbook_version=None,
            playbook_type=None,
            include_details=True,
        )
        return await agents_api.playbook_review_files_endpoint(request=request, session_id="session")

    return asyncio.run(call())


def test_files_endpoint_reviews_the_rules_and_extraction_files_as_they_are(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _Model(lambda rule: _verdict(rule, "met", "P00003"))

    response = _review_files(monkeypatch, {"rulesinformation": [_rule("Fees and Invoicing")], "playbook_id": "PB1"}, EXTRACTION, model)

    assert response.playbook_id == "PB1"
    content = response.rules_review[0].content
    assert (content.outcome, content.details.mapped_clauses) == (ReviewOutcome.COMPLIANT, ["4(a) Fees and Payment > Invoicing"])
    assert model.rules_sent[0]["where_to_look"]["found_by"] == FOUND_BY_HEADING


def test_files_endpoint_rejects_a_file_that_is_not_json_or_not_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    model = _Model(lambda rule: _verdict(rule, "met", ""))
    with pytest.raises(HTTPException) as not_json:
        _review_files(monkeypatch, b"not json", EXTRACTION, model)
    assert not_json.value.status_code == 400 and "rules_file" in not_json.value.detail

    with pytest.raises(HTTPException) as invalid:
        _review_files(monkeypatch, [{"title": "Fees"}], EXTRACTION, model)
    assert invalid.value.status_code == 422

    with pytest.raises(HTTPException) as no_clauses:
        _review_files(monkeypatch, [_rule("Fees")], {"document": {}}, model)
    assert no_clauses.value.status_code == 422
    assert model.rules_sent == []


def _stream(monkeypatch: pytest.MonkeyPatch, request: RuleCheckRequest, model: _Model) -> List[Any]:
    """The events of a streamed review, in order; the closing [DONE] as the string itself."""

    monkeypatch.setattr(service, "get_bedrock_model", lambda: model)

    async def collect() -> List[str]:
        return [chunk async for chunk in service.playbook_review_stream_service("session", request)]

    events = []
    for chunk in asyncio.run(collect()):
        assert chunk.startswith("data: ") and chunk.endswith("\n\n")
        body = chunk.removeprefix("data: ").removesuffix("\n\n")
        events.append(body if body == "[DONE]" else json.loads(body))
    return events


def test_stream_runs_the_same_review_and_sends_each_rule_as_it_is_decided(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = [_rule("Fees and Invoicing"), _rule("Data Processing"), _rule("Modern Slavery")]
    request = RuleCheckRequest.model_validate({"rulesinformation": rules, "clause_extraction": EXTRACTION})
    answers = {"Fees and Invoicing": ("met", "P00003"), "Data Processing": ("not_addressed", ""), "Modern Slavery": ("not_addressed", "")}

    events = _stream(monkeypatch, request, _Model(lambda rule: _verdict(rule, *answers[rule["title"]])))
    expected = _review(monkeypatch, request, _Model(lambda rule: _verdict(rule, *answers[rule["title"]])))

    started, *rule_events, complete, done = events
    assert started["event"] == "started" and started["total_rules"] == 3
    assert started["rules_by_mapping"] == {"mapped": 2, "no_clause": 1}
    assert started["mapping"][0] == {
        "rule_index": 0,
        "rule_title": "Fees and Invoicing",
        "rule_id": None,
        "mapping_status": "mapped",
        "mapped_clauses": ["4(a) Fees and Payment > Invoicing"],
        "found_by": FOUND_BY_HEADING,
    }
    assert [event["event"] for event in rule_events] == ["rule_result"] * 3
    assert sorted(event["result"]["content"]["rule_index"] for event in rule_events) == [0, 1, 2]
    assert complete["event"] == "complete"
    assert complete["response"] == expected.model_dump(mode="json")
    assert done == "[DONE]"


def test_stream_reports_a_review_nothing_could_assess_as_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    request = RuleCheckRequest.model_validate({"rulesinformation": [_rule("Fees")], "clause_extraction": EXTRACTION})

    events = _stream(monkeypatch, request, _Model(lambda rule: RuleAssessment(rule_index=99, para_identifier="", matched_clause_name="", positions=[])))

    assert events[-2]["event"] == "error" and "no usable assessment" in events[-2]["error"]
    assert events[-1] == "[DONE]"
    assert not any(event.get("event") == "complete" for event in events if isinstance(event, dict))


def test_stream_without_rules_completes_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _stream(monkeypatch, RuleCheckRequest.model_validate({"rulesinformation": [], "clause_extraction": EXTRACTION}), _Model(lambda rule: _verdict(rule, "met", "")))

    assert [event if event == "[DONE]" else event["event"] for event in events] == ["complete", "[DONE]"]
    assert events[0]["response"]["rules_review"] == []


def test_review_without_an_extraction_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    request = RuleCheckRequest.model_validate({"rulesinformation": [_rule("Fees")], "textinformation": [{"paraindetifier": "W1", "text": "Client shall pay within 30 days."}], "include_details": True})
    model = _Model(lambda rule: _verdict(rule, "met", "W1"))

    response = _review(monkeypatch, request, model)

    assert "where_to_look" not in model.rules_sent[0]
    content = response.rules_review[0].content
    assert (content.details.mapping_status, content.details.found_by, content.details.mapped_clauses) == (None, None, [])
    assert response.summary.rules_by_mapping == {}
    assert document_paragraphs(request) == {"W1": "Client shall pay within 30 days."}
