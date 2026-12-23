from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator, model_serializer, model_validator

from src.schemas.clause_extraction_output import ClauseExtractionOutput
from src.schemas.general_review import parse_json_string
from src.schemas.playbook_format import playbook_rows, rules_from_playbook


class ParaSimilarity(BaseModel):
    """Paragraph Similarity Schema."""

    paragraph: str = Field(..., description="Paragraph of the document.")
    Similarity: float = Field(..., description="Similarity score of the given para to the rule.")


def _blank_to_none(value: Any) -> Any:
    """Treat empty or whitespace-only optional text the same as an absent field."""

    if not isinstance(value, str):
        return value
    return value.strip() or None


def _fold_label(value: str) -> str:
    return "_".join(value.strip().lower().replace("-", " ").split())


# --------------- Playbook Review Input Schemas -------------
#
# Every field added for the custom playbook specification is optional, so a
# request from a client that only knows title / instruction / description /
# rule_type is still valid and is reviewed the same way.
#
# A playbook in the legal team's own format (Rule Title, Preferred Position,
# Fallback 1 – Language, ...) is accepted too, and becomes these rules as the
# request is read; see playbook_format.


class RulePriority(str, Enum):
    """Priority the playbook gives a rule. It sets a finding's severity; it never decides whether the rule is met."""

    CRITICAL = "Critical"
    HIGH = "High"
    MEDIUM = "Medium"
    LOW = "Low"


class ReviewScope(str, Enum):
    """Which paragraphs the reviewer wants findings for. The whole document is always read."""

    ALL = "all"
    SELECTED = "selected"
    CHANGED = "changed"


class FallbackPosition(BaseModel):
    """An approved fallback position of a rule, tried in order after the primary position.

    With approved_language the fallback is an amendment to the primary position: instruction names the concession,
    and everything the concession does not touch must still be met. Without it, the fallback stands on its own.
    """

    instruction: str = Field(..., description="What the contract must provide to meet this fallback position; with approved_language, the concession the fallback makes")
    approved_language: Optional[str] = Field(default=None, description="The company's approved wording for the concession")
    fallback_id: Optional[str] = Field(default=None, description="Identifier of the fallback in the playbook")
    description: Optional[str] = Field(default=None, description="Business purpose of the fallback")
    order: Optional[int] = Field(default=None, description="Order of preference among the rule's fallbacks, lowest first. List order is used when absent")

    @field_validator("instruction")
    @classmethod
    def _instruction_present(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a fallback position needs an instruction")
        return value.strip()

    @field_validator("fallback_id", "description", "approved_language", mode="before")
    @classmethod
    def _optional_text(cls, value: Any) -> Any:
        return _blank_to_none(value)


class RuleInfo(BaseModel):
    title: str = Field(..., description="Title of the rule")
    instruction: str = Field(..., description="Instruction for the rule")
    description: str = Field(..., description="Detailed description of the rule")
    tags: Optional[List[str]] = Field(None, description="List of tags for the rule")
    rule_type: Optional[str] = Field("Primary", description="Primary, or Fallback for a fallback position sent as a rule of its own under the same title as its primary rule")
    rule_id: Optional[str] = Field(default=None, description="Identifier of the rule in the playbook, for example TR000001")
    priority: Optional[RulePriority] = Field(default=None, description="Critical, High, Medium or Low. Sets the severity of a finding on this rule")
    fallbacks: List[FallbackPosition] = Field(default_factory=list, description="Approved fallback positions of this rule, in order of preference")
    guidance: Optional[str] = Field(default=None, description="Reviewer guidance stored with the rule; returned unchanged")
    comments: Optional[str] = Field(default=None, description="Internal comments stored with the rule; returned unchanged")
    clause_heading: Optional[str] = Field(default=None, description="The heading of the clause the rule is about, matched against the contract's headings. The title is used when absent")
    preferred_position: Optional[str] = Field(default=None, description="The position the company wants in the contract. With it, instruction says what to verify")
    source_clause: Optional[str] = Field(default=None, description="Where the position sits in the company's own template; returned unchanged and never used to find a clause")

    @field_validator("title")
    @classmethod
    def _title_present(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a rule needs a title")
        return value.strip()

    @field_validator("rule_id", "guidance", "comments", "clause_heading", "preferred_position", "source_clause", mode="before")
    @classmethod
    def _optional_text(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("priority", mode="before")
    @classmethod
    def _fold_priority(cls, value: Any) -> Any:
        value = _blank_to_none(value)
        return value.strip().capitalize() if isinstance(value, str) else value

    @field_validator("fallbacks", mode="before")
    @classmethod
    def _no_fallbacks(cls, value: Any) -> Any:
        return [] if value is None else value

    @model_validator(mode="after")
    def _has_criteria(self) -> "RuleInfo":
        if not self.instruction.strip() and not self.description.strip():
            raise ValueError(f'rule "{self.title}" has neither an instruction nor a description to review against')
        if self.is_fallback and self.fallbacks:
            raise ValueError(f'rule "{self.title}" is itself a fallback, so it cannot carry fallbacks of its own')
        return self

    @property
    def is_fallback(self) -> bool:
        return (self.rule_type or "").strip().lower().startswith("fallback")

    @property
    def heading(self) -> str:
        """What the clause is called: the name looked for among the contract's headings."""

        return self.clause_heading or self.title

    @property
    def label(self) -> str:
        """How the rule is named in a message. Titles can repeat, so the id goes with it."""

        return f"{self.title} ({self.rule_id})" if self.rule_id else self.title


def _title_key(title: str) -> str:
    return " ".join(title.lower().split())


class TextInfo(BaseModel):
    text: str = Field(..., description="Text content of the paragraph")
    paraindetifier: str = Field(..., description="Identifier for the paragraph")


class RuleCheckRequest(BaseModel):
    rulesinformation: List[RuleInfo] = Field(..., description="The rules to check against. Rows in the legal team's playbook format are accepted as they are, here or under a top-level Playbook key")
    textinformation: List[TextInfo] = Field(
        default_factory=list,
        description="The whole document, as paragraphs in document order. May be left out when clause_extraction is sent: the paragraphs are then built from the extraction",
    )
    playbook_id: Optional[str] = Field(default=None, description="Identifier of the playbook; returned unchanged")
    playbook_version: Optional[str] = Field(default=None, description="Published version of the playbook this run is pinned to; returned unchanged")
    playbook_type: Optional[str] = Field(default=None, description="Negotiation, Clause Review, Compliance or Risk")
    agreement_type: Optional[str] = Field(default=None, description="Kind of agreement under review, for example NDA, MSA or SOW")
    party_represented: Optional[str] = Field(default=None, description="Which party to the contract the reviewer represents")
    review_scope: ReviewScope = Field(default=ReviewScope.ALL, description="all, selected or changed")
    scope_para_ids: List[str] = Field(default_factory=list, description="For a selected or changed scope: the identifiers of the paragraphs in scope")
    clause_extraction: Optional[ClauseExtractionOutput] = Field(default=None, description="The Clause Extraction API's output for the document, used to map rules to clauses by heading path")
    include_details: bool = Field(default=False, description="Add to every result how it was reached: priority, finding type, linked paragraphs, the rule's own fields and the clause mapping")

    @model_validator(mode="before")
    @classmethod
    def _read_playbook(cls, value: Any) -> Any:
        """Accept a playbook in the legal team's format, sent as rulesinformation or as the exported {"Playbook": [...]} itself."""

        if not isinstance(value, dict):
            return value
        rows = playbook_rows(value["rulesinformation"]) if "rulesinformation" in value else playbook_rows(value)
        return value if rows is None else {**value, "rulesinformation": rules_from_playbook(rows)}

    @field_validator("playbook_id", "playbook_version", "playbook_type", "agreement_type", "party_represented", mode="before")
    @classmethod
    def _optional_text(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("review_scope", mode="before")
    @classmethod
    def _fold_scope(cls, value: Any) -> Any:
        value = _blank_to_none(value)
        if value is None:
            return ReviewScope.ALL
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("scope_para_ids", "textinformation", mode="before")
    @classmethod
    def _no_scope_ids(cls, value: Any) -> Any:
        return [] if value is None else value

    @model_validator(mode="after")
    def _consistent(self) -> "RuleCheckRequest":
        """Reject the conflicts that make a review ambiguous: repeated ids, rules that cannot be told apart, a scope with nothing in it.

        Two primary rules may share a title (a playbook can hold several rules on one clause) as long as each has an
        id. A fallback sent as a rule of its own names its primary rule by title, so that title must be unique.
        """

        seen_ids: set = set()
        primaries: Dict[str, List[RuleInfo]] = {}
        for rule in self.rulesinformation:
            if rule.rule_id:
                if rule.rule_id in seen_ids:
                    raise ValueError(f'rule_id "{rule.rule_id}" is used by more than one rule')
                seen_ids.add(rule.rule_id)
            if not rule.is_fallback:
                primaries.setdefault(_title_key(rule.title), []).append(rule)
        fallback_titles = {_title_key(rule.title) for rule in self.rulesinformation if rule.is_fallback}
        for key, rules in primaries.items():
            if len(rules) < 2:
                continue
            if not all(rule.rule_id for rule in rules):
                raise ValueError(f'more than one primary rule is titled "{rules[0].title}"; give each a rule_id so their results can be told apart')
            if key in fallback_titles:
                raise ValueError(f'a fallback rule titled "{rules[0].title}" could belong to more than one primary rule; send it inside its rule, under fallbacks')
        if self.review_scope is not ReviewScope.ALL and not self.scope_para_ids:
            raise ValueError(f"review_scope is {self.review_scope.value} but scope_para_ids is empty")
        return self


# --------------- Rule Matching Result Schema -------------


class RuleResult(BaseModel):
    title: str
    instruction: str
    description: str
    paragraphidentifier: str
    paragraphcontext: str
    similarity_scores: List[float] = []


# --------------- Missing Clauses Schema -------------


class MissingClauseStatus(str, Enum):
    """Status of the missing clause."""

    absent = "absent"
    incomplete = "incomplete"
    ambiguous = "ambiguous"


class MissingClauseImportance(str, Enum):
    """Importance of the missing clause."""

    low = "low"
    medium = "medium"
    high = "high"


class MissingClause(BaseModel):
    clause_name: str = Field(..., description="Name of the missing clause")
    status: MissingClauseStatus = Field(..., description="absent, incomplete or ambiguous")
    importance: MissingClauseImportance = Field(..., description="low, medium or high")
    explanation: str = Field(..., description="Explanation of why the clause is missing or incomplete")

    @field_validator("status", "importance", mode="before")
    @classmethod
    def _fold_case(cls, value: Any) -> Any:
        """Accept "High" for "high": one capitalised label must not fail the whole response."""

        return value.strip().lower() if isinstance(value, str) else value


class MissingClausesLLMResponse(BaseModel):
    missing_clauses: List[MissingClause] = Field(..., description="List of identified missing clauses")
    total_missing: int = Field(..., description="Total number of missing clauses identified")
    summary: str = Field(..., description="Summary of the missing clauses and their implications")


# ------------- Playbook Review Output Schemas -------------


class ResponseStatus(str, Enum):
    """Severity shown for a rule's result. Good means the rule is met."""

    CRITICAL = "Critical"
    HIGH = "High"
    MEDIUM = "Medium"
    LOW = "Low"
    GOOD = "Good"
    NOT_FOUND = "Not Found"
    ERROR = "Error"


class ReviewOutcome(str, Enum):
    """What the review concluded for a rule."""

    COMPLIANT = "compliant"  # the position is met
    MEETS_FALLBACK = "meets_fallback"  # the primary position is not met, an approved fallback is
    ISSUE = "issue"  # the contract addresses the topic and meets no approved position
    NOT_FOUND = "not_found"  # nothing in the contract addresses the topic
    ERROR = "error"  # the rule could not be evaluated; nothing is known about it


class FindingType(str, Enum):
    """The kind of shortfall, when the primary position is not met."""

    DEVIATION = "deviation"
    OMISSION = "omission"
    CONTRADICTION = "contradiction"
    UNACCEPTABLE_POSITION = "unacceptable_position"


class ParagraphEdit(BaseModel):
    """A replacement for one more paragraph, when the fix cannot be made in the anchored paragraph alone."""

    para_identifier: str = Field(..., description="The paragraph to replace")
    suggested_fix: str = Field(..., description="Its complete replacement")


class FallbackReview(BaseModel):
    """Where the contract stands on one fallback position, and the wording that would bring it there."""

    position: int = Field(..., description="Which fallback: 1 is the first, 2 the second")
    fallback_id: Optional[str] = Field(default=None, description="The fallback's identifier, when the playbook gave one")
    verdict: str = Field(..., description="met or not_met")
    reason: str = Field(default="", description="Why the contract does or does not meet this fallback")
    approved_language: Optional[str] = Field(default=None, description="The playbook's approved wording for the fallback, as sent")
    suggested_fix: str = Field(default="", description="Replacement for the anchored paragraph that brings the contract to this fallback. Empty when it is met already or none was drafted")
    other_edits: List[ParagraphEdit] = Field(default_factory=list, description="Replacements for other paragraphs that this fallback also needs")


class ReviewDetails(BaseModel):
    """How the result was reached. Sent only when the request asks for details (include_details), for checking and debugging."""

    position: str = Field(default="primary", description="The position this result judges: primary, or fallback_N for a fallback sent as a rule of its own")
    priority: Optional[RulePriority] = Field(default=None, description="The rule's priority, as sent")
    finding_type: Optional[FindingType] = Field(default=None, description="deviation, omission, contradiction or unacceptable_position")
    linked_para_identifiers: List[str] = Field(default_factory=list, description="Other paragraphs read together with the anchored one to reach the finding")
    guidance: Optional[str] = None
    comments: Optional[str] = None
    clause_heading: Optional[str] = None
    preferred_position: Optional[str] = None
    source_clause: Optional[str] = None
    mapping_status: Optional[str] = Field(default=None, description="mapped, no_clause or no_headings, when a clause extraction was sent")
    mapped_clauses: List[str] = Field(default_factory=list, description="The extracted clauses whose heading paths match the rule, best first")
    found_by: Optional[str] = Field(default=None, description="heading_path, or search when no clause heading matched the rule")


class RuleReviewResult(BaseModel):
    """The review of one rule. The first seven fields are the ones every client already reads."""

    rule_index: int = Field(..., description="Index of the rule in the input list.")
    para_identifiers: List[str] = Field(..., description="The paragraph the finding is anchored on: the one to edit. Empty when nothing in the contract addresses the rule.")
    matched_clause_name: str = Field(..., description="Name of the clause in the contract that was matched to the rule (e.g., 'Return of Advances'). Empty string if status is 'Not Found'.")
    status: ResponseStatus = Field(..., description="Good when the rule is met; otherwise the rule's priority (Critical, High, Medium, Low), Not Found, or Error")
    reason: str = Field(..., description="Why the rule is or is not met.")
    suggestion: str = Field(..., description="What the suggested fix changes, and any other clause it changes. Empty when the rule is met.")
    suggested_fix: str = Field(..., description="Complete replacement for the anchored paragraph that brings it to the preferred position. Empty when the rule is met.")

    rule_id: Optional[str] = Field(default=None, description="The rule's identifier, as sent")
    outcome: ReviewOutcome = Field(default=ReviewOutcome.ERROR, description="compliant, meets_fallback, issue, not_found or error")
    matched_position: Optional[str] = Field(default=None, description="The most preferred position the contract meets: primary, fallback_1, fallback_2. Absent when it meets none")
    confidence: Optional[float] = Field(default=None, description="Share of the independent assessments that reached this outcome, from 0 to 1. Below 1 means the call was close: a lawyer should look")
    quote: str = Field(default="", description="The words of the anchored paragraph the finding rests on, copied from the contract")
    other_edits: List[ParagraphEdit] = Field(default_factory=list, description="Replacements for other paragraphs the preferred position also needs, so the contract does not contradict itself")
    fallbacks: List[FallbackReview] = Field(
        default_factory=list, description="Each fallback position: whether the contract meets it, why, and the wording that would. Empty when the preferred position is met or the topic is absent"
    )
    suggested_clause: str = Field(default="", description="For a rule nothing in the contract addresses: a new clause that would satisfy it")
    in_scope: bool = Field(default=True, description="False when the finding lies outside the selected or changed paragraphs; such a result carries no suggested fix")
    details: Optional[ReviewDetails] = Field(default=None, description="How the result was reached; only when the request sets include_details")

    @model_serializer(mode="wrap")
    def _omit_absent_details(self, handler: Any) -> Dict[str, Any]:
        data: Dict[str, Any] = handler(self)
        if data.get("details") is None:
            data.pop("details", None)
        return data


class PlayBookReviewLLMResponse(BaseModel):
    results: List[RuleReviewResult] = Field(..., description="List of review results for each rule and its associated paragraphs.")
    missing_clauses: List[MissingClause] = Field(..., description="List of identified missing clauses related to the rule, if any.")


class PlayBookReviewResponse(BaseModel):
    """Schema for AI review reponse for the given rules and paras."""

    rule_title: str = Field(..., description="Title of the rule that was considered.")
    rule_type: Optional[str] = Field("primary", description="Primary or Fallback, as sent.")
    rule_instruction: str = Field(..., description="Rule Instruction that was considered.")
    rule_description: str = Field(..., description="Rule Description that was considered.")
    content: RuleReviewResult = Field(..., description="Content of the review for the given rule and paragraphs.")


class ReviewSummary(BaseModel):
    """Totals for the run. Each primary rule is counted once, under exactly one outcome or as out of scope."""

    total_rules: int = Field(default=0, description="Primary rules reviewed")
    compliant: int = Field(default=0, description="Rules whose primary position is met")
    meets_fallback: int = Field(default=0, description="Rules met only at an approved fallback position")
    issues: int = Field(default=0, description="Rules the contract addresses but meets at no approved position")
    not_found: int = Field(default=0, description="Rules nothing in the contract addresses")
    errors: int = Field(default=0, description="Rules that could not be evaluated")
    out_of_scope: int = Field(default=0, description="Rules whose finding lies outside the selected or changed paragraphs")
    findings_by_priority: Dict[str, int] = Field(default_factory=dict, description="Rules not met at their primary position, counted by priority")
    paragraphs_processed: int = Field(default=0, description="Paragraphs of the document that were read")
    clauses_matched: int = Field(default=0, description="Distinct paragraphs that findings are anchored on")
    linked_clause_count: int = Field(default=0, description="Distinct paragraphs read as dependencies of the anchored ones")
    rules_by_mapping: Dict[str, int] = Field(default_factory=dict, description="When a clause extraction was sent: rules counted by how they were mapped to its clauses")


class PlayBookReviewFinalResponse(BaseModel):
    """Schema for the final response of the playbook review."""

    rules_review: List[PlayBookReviewResponse] = Field(..., description="One review per rule sent, in the order sent.")
    missing_clauses: List[MissingClause] = Field(default_factory=list, description="Core clauses the agreement lacks that no rule covers.")
    summary: ReviewSummary = Field(default_factory=ReviewSummary, description="Totals for the run")
    playbook_id: Optional[str] = Field(default=None, description="The playbook identifier, as sent")
    playbook_version: Optional[str] = Field(default=None, description="The playbook version this run was pinned to, as sent")
    warnings: List[str] = Field(default_factory=list, description="Things the reviewer should know about this run: rules outside the playbook limits, parts that could not be completed")


class Clause(BaseModel):
    """Schema for a contract clause."""

    title: str = Field(description="Title of the clause")
    content: str = Field(description="Content of the clause")


class ClauseExtractionResponse(BaseModel):
    """Response model for clause extraction."""

    clauses: List[Clause] = Field(description="List of extracted clauses")


# ------------- Model-facing schemas -------------
#
# The review makes two kinds of model call and neither chooses a severity:
#
#   1. Assessment: for each rule the model says, position by position, whether
#      the contract meets it, and points to the paragraph and the words that
#      decide it. Several independent assessments are taken; the majority decides.
#   2. Drafting: for each rule left unmet, the model redrafts the anchored paragraph.
#
# These types are internal and never leave the server.

MET = "met"
NOT_MET = "not_met"
NOT_ADDRESSED = "not_addressed"

_VERDICT_SYNONYMS = {"yes": MET, "compliant": MET, "no": NOT_MET, "partly_met": NOT_MET, "partially_met": NOT_MET, "unclear": NOT_MET}
_VERDICT_SYNONYMS.update({"absent": NOT_ADDRESSED, "not_found": NOT_ADDRESSED, "missing": NOT_ADDRESSED})
_FINDING_TYPES = {member.value for member in FindingType}
_MODEL_SEVERITIES = ("Critical", "Medium", "Low")


def _as_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


class PositionVerdict(BaseModel):
    """Whether the contract meets one position of a rule."""

    position: int = Field(description="The position's number exactly as given: 0 is the primary position, 1 the first fallback")
    verdict: str = Field(description="met, not_met or not_addressed")
    reason: str = Field(default="", description="Why, in a lawyer's words: what the clause does, the departures, and the consequence for the client")

    @field_validator("verdict", mode="before")
    @classmethod
    def _normalize_verdict(cls, value: Any) -> Any:
        """Fold casing and near-synonyms; an unknown label counts as not met, so it is looked at rather than passed."""

        folded = _fold_label(_as_text(value))
        folded = _VERDICT_SYNONYMS.get(folded, folded)
        return folded if folded in (MET, NOT_MET, NOT_ADDRESSED) else NOT_MET

    @field_validator("reason", mode="before")
    @classmethod
    def _text(cls, value: Any) -> Any:
        return _as_text(value)


class RuleAssessment(BaseModel):
    """The model's assessment of one rule against the contract."""

    rule_index: int = Field(description="The rule's number exactly as given")
    para_identifier: str = Field(default="", description="The id of the one paragraph that governs the rule's topic and would be edited to meet it. Empty when the contract does not address the topic")
    matched_clause_name: str = Field(default="", description="The heading or short name of the clause that paragraph belongs to. Empty when there is none")
    quote: str = Field(default="", description="The words of that paragraph the verdict rests on, copied exactly, 40 words at most. Empty when there is none")
    linked_para_identifiers: List[str] = Field(default_factory=list, description="Ids of the other paragraphs that had to be read with it to judge the rule. Empty when there are none")
    # Written before the verdicts, so each verdict follows from a comparison instead of being justified afterwards. Never returned to a client.
    analysis: str = Field(
        default="", description="Your working, 120 words at most: each element of position 0 against what the contract provides, then whether each fallback's concession accounts for every departure"
    )
    positions: List[PositionVerdict] = Field(default_factory=list, description="One verdict for every position of the rule, in the order given")
    finding_type: str = Field(default="", description="deviation, omission, contradiction or unacceptable_position when position 0 is not met; none when it is met")
    severity: str = Field(default="Medium", description="Critical, Medium or Low: how serious the shortfall is. Low when position 0 is met")

    @field_validator("para_identifier", "matched_clause_name", "quote", "analysis", mode="before")
    @classmethod
    def _text(cls, value: Any) -> Any:
        return _as_text(value)

    @field_validator("linked_para_identifiers", mode="before")
    @classmethod
    def _ids_as_list(cls, value: Any) -> Any:
        """Accept a single id or a comma-separated string in place of a list."""

        if value is None:
            return []
        if isinstance(value, str) and value.strip().startswith("["):
            value = parse_json_string(value)
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return [_as_text(item) for item in value if _as_text(item)]

    @field_validator("positions", mode="before")
    @classmethod
    def _no_positions(cls, value: Any) -> Any:
        return [] if value is None else parse_json_string(value)

    @field_validator("finding_type", mode="before")
    @classmethod
    def _normalize_finding_type(cls, value: Any) -> Any:
        folded = _fold_label(_as_text(value))
        return folded if folded in _FINDING_TYPES else ""

    @field_validator("severity", mode="before")
    @classmethod
    def _normalize_severity(cls, value: Any) -> Any:
        folded = _as_text(value).capitalize()
        folded = {"High": "Critical"}.get(folded, folded)
        return folded if folded in _MODEL_SEVERITIES else "Medium"


class RulesAssessment(BaseModel):
    """The model's structured output for one assessment call."""

    results: List[RuleAssessment] = Field(default_factory=list, description="One assessment for every rule given, in the order given")

    @field_validator("results", mode="before")
    @classmethod
    def _no_results(cls, value: Any) -> Any:
        # The model now and then sends the list as a JSON string; read it rather than fail the call.
        return [] if value is None else parse_json_string(value)


class DraftedEdit(BaseModel):
    """A replacement for one more paragraph of the contract."""

    para_identifier: str = Field(description="The id of the paragraph to replace")
    suggested_fix: str = Field(default="", description="The complete replacement paragraph")

    @field_validator("para_identifier", "suggested_fix", mode="before")
    @classmethod
    def _text(cls, value: Any) -> Any:
        return _as_text(value)


class DraftedPosition(BaseModel):
    """The contract redrafted to meet one position of a rule."""

    position: int = Field(description="The position's number exactly as given")
    suggested_fix: str = Field(default="", description="The complete replacement for paragraph_to_redraft, ready to go into the contract as written")
    other_edits: List[DraftedEdit] = Field(
        default_factory=list, description="Complete replacements for any other paragraph the position also needs changed, so the contract does not contradict itself. Usually empty"
    )

    @field_validator("suggested_fix", mode="before")
    @classmethod
    def _text(cls, value: Any) -> Any:
        return _as_text(value)

    @field_validator("other_edits", mode="before")
    @classmethod
    def _no_edits(cls, value: Any) -> Any:
        return [] if value is None else parse_json_string(value)


class RuleDraft(BaseModel):
    """The model's redraft for one rule."""

    rule_index: int = Field(description="The rule's number exactly as given")
    suggestion: str = Field(default="", description="What the redraft to position 0 changes, and any other clause that must change with it")
    positions: List[DraftedPosition] = Field(default_factory=list, description="One redraft for every position asked for")
    suggested_clause: str = Field(default="", description="Only for a rule marked as not addressed: a complete new clause that satisfies position 0. Empty otherwise")

    @field_validator("suggestion", "suggested_clause", mode="before")
    @classmethod
    def _text(cls, value: Any) -> Any:
        return _as_text(value)

    @field_validator("positions", mode="before")
    @classmethod
    def _no_positions(cls, value: Any) -> Any:
        return [] if value is None else parse_json_string(value)


class RulesDraft(BaseModel):
    """The model's structured output for one drafting call."""

    results: List[RuleDraft] = Field(default_factory=list, description="One redraft for every rule given, in the order given")

    @field_validator("results", mode="before")
    @classmethod
    def _no_results(cls, value: Any) -> Any:
        # The model now and then sends the list as a JSON string; read it rather than fail the call.
        return [] if value is None else parse_json_string(value)


class MissingClausesResult(BaseModel):
    """The model's structured output for the missing-clauses call."""

    missing_clauses: List[MissingClause] = Field(default_factory=list, description="Core clauses the agreement lacks that no playbook rule covers. Empty when there are none")

    @field_validator("missing_clauses", mode="before")
    @classmethod
    def _no_clauses(cls, value: Any) -> Any:
        # The model now and then sends the list as a JSON string; read it rather than fail the call.
        return [] if value is None else parse_json_string(value)
