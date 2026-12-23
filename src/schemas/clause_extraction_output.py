"""The output of the Clause Extraction API (POST /v1/extract/docx), as the playbook review reads it.

Called with ?include_steps=true the extractor also returns its working, which
holds two things the plain output lacks: every unit in document order, and the
full text of the units that are not clauses (the plain output cuts those at 100
characters). Both are used when they are there.

The extractor is a separate service, so these models accept its output as it
is: unknown fields are ignored and every field the review does not depend on
is optional.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore")


def _none_to_list(value: Any) -> Any:
    return [] if value is None else value


class ExtractedSentence(_Lenient):
    id: str = Field(..., description="Sentence id within its clause, e.g. S1")
    text: str = Field(default="", description="The sentence, copied from the clause")


class ExtractedReference(_Lenient):
    text: str = Field(default="", description="The reference as written, e.g. 'Clause 9.1'")
    label: Optional[str] = Field(default=None, description="The label of the clause it points to, e.g. '9.1'")
    resolves_to: Optional[str] = Field(default=None, description="What the extractor resolved it to")


class ExtractedDefinition(_Lenient):
    term: str
    definition: str = ""


class ExtractedClause(_Lenient):
    unit_id: str = Field(..., description="The clause's number as the extractor identifies it, e.g. '3(b)' or '14.2'")
    label: Optional[str] = None
    article: Optional[str] = Field(default=None, description="The top-level article the clause belongs to, e.g. '3'")
    heading_path: List[str] = Field(
        default_factory=list, description="The clause's headings, outermost first: the article's heading (e.g. 'Fees and Payment'), then the clause's own (e.g. 'Invoicing')"
    )
    title: Optional[str] = None
    paragraph_ids: List[str] = Field(default_factory=list)
    word_count: Optional[int] = None
    text: str = ""
    sentences: List[ExtractedSentence] = Field(default_factory=list)
    references: List[ExtractedReference] = Field(default_factory=list)
    definitions_used: List[ExtractedDefinition] = Field(default_factory=list)

    @field_validator("heading_path", "paragraph_ids", "sentences", "references", "definitions_used", mode="before")
    @classmethod
    def _lists(cls, value: Any) -> Any:
        return _none_to_list(value)


class NonClauseUnit(_Lenient):
    """Text the extractor kept out of the clauses: front matter, lead-ins such as "Company will:", signature blocks."""

    unit_id: str
    kind: Optional[str] = None
    paragraph_ids: List[str] = Field(default_factory=list)
    word_count: Optional[int] = None
    text_start: str = Field(default="", description="The opening of the unit's text; the extractor cuts it at about 100 characters")

    @field_validator("paragraph_ids", mode="before")
    @classmethod
    def _lists(cls, value: Any) -> Any:
        return _none_to_list(value)

    @property
    def text_is_complete(self) -> bool:
        """Whether text_start holds the whole unit (the extractor sends only its opening)."""

        return self.word_count is not None and len(self.text_start.split()) >= self.word_count


def natural_key(identifier: str) -> Tuple:
    """Sort key for clause numbers and paragraph ids: runs of digits compare as numbers, so 2(b) < 10(a) and P9 < P10."""

    return tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in re.split(r"(\d+)", identifier) if part)


class ClauseExtractionOutput(_Lenient):
    """The whole extractor response. Only `clauses` is required."""

    document: Dict[str, Any] = Field(default_factory=dict)
    clauses: List[ExtractedClause]
    non_clause_units: List[NonClauseUnit] = Field(default_factory=list)
    attachment_clauses: List[ExtractedClause] = Field(default_factory=list)
    steps: Optional[Dict[str, Any]] = Field(default=None, description="The extractor's working, sent with ?include_steps=true: gives the document order and the full text of every unit")

    @model_validator(mode="after")
    def _complete_units(self) -> "ClauseExtractionOutput":
        """Fill in the full text of the non-clause units when the extractor's working carries it."""

        full_text = {step.get("unit_id"): step.get("text") for step in self._step_units()}
        for unit in self.non_clause_units:
            text = full_text.get(unit.unit_id)
            if isinstance(text, str) and len(text) > len(unit.text_start):
                unit.text_start = text
                unit.word_count = len(text.split())
        return self

    def _step_units(self) -> List[Dict[str, Any]]:
        units = (self.steps or {}).get("step_05_clause_units")
        return [unit for unit in units if isinstance(unit, dict)] if isinstance(units, list) else []

    def document_order(self) -> Dict[str, int]:
        """Where each unit stands in the document, by unit_id.

        The extractor's working says so directly. Without it, its own
        paragraph ids (P00001, ...) do, when it numbered every unit. A Word
        file that carries paragraph ids of its own gives random ones, which
        say nothing about order: then the clauses stand in the order they were
        sent, with the front matter before them, the signature block after
        them, and any other unit where its number puts it.
        """

        working = [str(unit.get("unit_id")) for unit in self._step_units()]
        members: List[NonClauseUnit | ExtractedClause] = [*self.non_clause_units, *self.clauses]
        units = {unit.unit_id: unit for unit in members}
        if working and set(units) <= set(working):
            return {unit_id: position for position, unit_id in enumerate(working)}

        first_ids = {unit_id: unit.paragraph_ids[0] for unit_id, unit in units.items() if unit.paragraph_ids}
        if len(first_ids) == len(units) and all(re.fullmatch(r"P\d+", paragraph_id) for paragraph_id in first_ids.values()):
            return {unit_id: position for position, unit_id in enumerate(sorted(units, key=lambda unit_id: natural_key(first_ids[unit_id])))}

        ordered = [clause.unit_id for clause in self.clauses]
        articles = {clause.unit_id: clause.article for clause in self.clauses}
        front, back = [], []
        for unit in self.non_clause_units:
            kind = (unit.kind or "").strip().lower()
            if kind == "front_matter":
                front.append(unit.unit_id)
                continue
            # A lead-in carries its article's number and comes right before the article's first clause.
            place = next((position for position, unit_id in enumerate(ordered) if articles.get(unit_id) == unit.unit_id), None)
            if place is None and unit.unit_id[:1].isdigit():
                place = next((position for position, unit_id in enumerate(ordered) if natural_key(unit_id) > natural_key(unit.unit_id)), None)
            if place is None:
                back.append(unit.unit_id)
            else:
                ordered.insert(place, unit.unit_id)
        return {unit_id: position for position, unit_id in enumerate([*front, *ordered, *back])}

    @field_validator("non_clause_units", "attachment_clauses", "document", mode="before")
    @classmethod
    def _empty(cls, value: Any, info: Any) -> Any:
        if value is None:
            return {} if info.field_name == "document" else []
        return value
