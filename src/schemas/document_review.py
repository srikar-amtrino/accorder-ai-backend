from typing import Any, Literal, Optional, Union

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from src.schemas.json_utils import loads_with_quote_repair


class ParagraphIn(BaseModel):
    text: str = Field(description="Paragraph text, exactly as extracted")
    paraindetifier: str = Field(
        validation_alias=AliasChoices("paraindetifier", "paraidentifier"),
        description="Unique paragraph ID, e.g. P0003. Document order is the order sent.",
    )


class PlaybookRule(BaseModel):
    id: Optional[str] = Field(None, description="Your rule ID. Auto-assigned (R1, R2...) if omitted")
    name: Optional[str] = Field(None, description="Short rule name")
    rule: str = Field(description="The rule the document is checked against")


_REQUEST_EXAMPLE = {
    "textinformation": [
        {
            "text": "Termination. Client may terminate this Agreement at any time upon ten (10) days' written notice. Service Provider may terminate only for Client's material breach.",
            "paraindetifier": "P0003",
        },
        {
            "text": "Indemnification. Service Provider shall indemnify, defend and hold harmless Client from any and all claims arising out of or related to the Services, without limitation.",
            "paraindetifier": "P0004",
        },
        {
            "text": "Payment. Client shall pay all undisputed invoices within ninety (90) days of receipt.",
            "paraindetifier": "P0005",
        },
    ],
    "playbook": [{"id": "R1", "name": "Liability cap", "rule": "Indemnification and liability must be capped and mutual."}],
    "perspective": "the Service Provider",
    "instructions": "Keep redlines short and usable as contract language.",
    "check_gaps": True,
}


class SegmentParagraphsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    textinformation: list[ParagraphIn]


class ParagraphsRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, json_schema_extra={"examples": [_REQUEST_EXAMPLE]})

    textinformation: list[ParagraphIn]
    playbook: Optional[list[Union[str, PlaybookRule]]] = Field(
        None,
        description='List of rule strings, or {"id","name","rule"} objects. Omit to auto-generate rules for every section.',
    )
    perspective: Optional[str] = Field(None, description='e.g. "the Controller", "the buyer"')
    instructions: Optional[str] = Field(None, description="Free-form extra guidance")
    check_gaps: bool = Field(True, description="Suggest missing topics (only when no playbook)")


class ParagraphResponse(BaseModel):
    id: str
    text: str
    label: Optional[str] = None
    in_table: bool = False
    style_level: Optional[int] = None
    num_level: Optional[int] = None
    bold: bool = False
    caps: bool = False
    level: Optional[int] = None


class SegmentResponse(BaseModel):
    segment_id: str
    label: Optional[str] = None
    heading: str
    paragraph_ids: list[str]
    text: str
    title: Optional[str] = None
    topic: Optional[str] = None
    summary: Optional[str] = None
    is_context: Optional[bool] = None
    clause: Optional[str] = None
    part: Optional[int] = None
    parts: Optional[int] = None
    annotation_failed: Optional[bool] = None


class CompletenessResponse(BaseModel):
    ok: bool
    total_paragraphs: int
    covered_paragraphs: int
    orphaned: list[str]
    duplicated: list[str]
    oversized_segments: list[str]
    skipped_empty: list[str] = Field(default_factory=list)
    id_gaps: Optional[list[str]] = None


class SegmentRequestResponse(BaseModel):
    paragraphs: list[ParagraphResponse]
    segments: list[SegmentResponse]
    completeness: CompletenessResponse


class SegmentParagraphItem(BaseModel):
    para_ids: list[str]
    text: str


class SegmentParagraphsResponse(BaseModel):
    segments: list[SegmentParagraphItem]


class BoundaryResponse(BaseModel):
    starts: list[str]


class DocumentProfile(BaseModel):
    document_type: str
    parties_or_roles: list[str]
    purpose: str


class SegmentAnnotation(BaseModel):
    title: str
    topic: str
    summary: str
    is_context: bool


class RuleRoutingResponse(BaseModel):
    segment_ids: list[str]


class RuleEvaluationResponse(BaseModel):
    status: Literal["compliant", "partial", "non_compliant"]
    explanation: str
    suggested_redline: str
    evidence_quotes: list[str]


class GeneratedRule(BaseModel):
    rule: str
    risk: Literal["low", "medium", "high"]
    assessment: str
    suggested_redline: str
    evidence_quotes: list[str]


class GeneratedRulesResponse(BaseModel):
    rules: list[GeneratedRule]


class RuleFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_title: str
    rule_instruction: str
    rule_description: str
    source_clause_number: list[str] = Field(default_factory=list)
    priority: Literal["High", "Medium", "Low"]


GeneratedRuleFields = RuleFields


class GeneratedRuleContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_instruction: str
    rule_description: str
    source_clause_number: list[str] = Field(default_factory=list)
    priority: Literal["High", "Medium", "Low"]


class GeneratedSegmentRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    segment_id: str
    rules: list[RuleFields] = Field(default_factory=list)
    clause_type: Optional[str] = None
    sub_type: Optional[str] = None
    heading: Optional[str] = None


class GeneratedRuleSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rules: list[GeneratedRuleContent] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def parse_nested_json(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value

        normalized = dict(value)
        nested_rules = normalized.get("rules")
        if isinstance(nested_rules, str):
            normalized["rules"] = loads_with_quote_repair(nested_rules)
        elif "rules" not in normalized and "rule" in normalized:
            legacy_rule = normalized.pop("rule")
            if isinstance(legacy_rule, str):
                legacy_rule = loads_with_quote_repair(legacy_rule)
            normalized["rules"] = [] if legacy_rule is None else [legacy_rule]

        return normalized


class MissingTopic(BaseModel):
    topic: str
    why_expected: str


class GapAnalysisResponse(BaseModel):
    missing: list[MissingTopic]


class PlaybookFinding(BaseModel):
    id: Optional[str] = None
    name: Optional[str] = None
    rule: str
    status: Literal["compliant", "partial", "non_compliant", "not_found"]
    explanation: str
    suggested_redline: str = ""
    segments: list[str]
    evidence_paragraph_ids: list[str]
    ungrounded_quotes: list[str]
    grounded: bool


class GeneratedFinding(BaseModel):
    rule: str
    risk: Literal["low", "medium", "high"]
    assessment: str
    suggested_redline: str
    evidence_paragraph_ids: list[str]
    ungrounded_quotes: list[str]
    grounded: bool


class GeneratedSegmentFinding(BaseModel):
    segment_id: str
    rules: list[GeneratedFinding]


class ReviewRequestResponse(BaseModel):
    mode: Literal["playbook", "generated"]
    document_profile: DocumentProfile
    completeness: CompletenessResponse
    segments: list[SegmentResponse]
    findings: list[Union[PlaybookFinding, GeneratedSegmentFinding]]
    possible_missing_topics: list[MissingTopic]
