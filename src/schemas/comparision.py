from typing import List, Literal, Optional

from pydantic import BaseModel, Field

ChangeType = Literal["added", "removed", "modified", "reordered"]
RiskLevel = Literal["high", "medium", "low"]
DiffOp = Literal["equal", "delete", "insert"]


class InlineDiffToken(BaseModel):
    """Word-level redline token between Doc A and Doc B."""

    op: DiffOp = Field(description="Operation: equal | delete | insert")
    text: str = Field(description="Word or phrase span for this operation")


class HolisticChange(BaseModel):
    """One change emitted by the clause-comparison LLM call.

    Internal plumbing — references `region_id` so Python attaches the exact verbatim
    clause texts, paragraph IDs, heading paths, and inline word diffs locally without
    burning LLM output tokens.
    """

    region_id: int = Field(description="1-based integer ID from '=== Change region N ==='.")
    clause_name: str = Field(description="Short title of the clause/section where the change occurs (e.g. 'Limitation of Liability', 'Term').")
    section: Optional[str] = Field(None, description="Parent article/section heading if clear, else null.")
    change_type: ChangeType = Field(description="added | removed | modified | reordered")
    modification_type: Optional[str] = Field(None, description="For 'modified' only: value, language, scope, structural, rewritten. Null otherwise.")
    risk_level: RiskLevel = Field(description="high | medium | low")
    affected_party: Optional[str] = Field(None, description="Party whose position materially changes, 'Both', or null.")
    summary: str = Field(description="One concrete sentence: what changed, stated as before -> after.")
    is_substantive: bool = Field(description="True for meaningful changes; false for purely cosmetic ones.")


class HolisticCompareResponse(BaseModel):
    """Structured output schema for a batch of classified comparison regions."""

    changes: List[HolisticChange] = Field(description="Every classified change region in this batch.")


class ChangeEntry(BaseModel):
    """A single change between two documents (public response item)."""

    clause_name: str
    section: Optional[str] = None
    change_type: str
    modification_type: Optional[str] = None
    risk_level: Optional[str] = None
    affected_party: Optional[str] = None
    confidence: str = "high"
    text_from_doc_a: Optional[str] = None
    text_from_doc_b: Optional[str] = None
    summary: Optional[str] = None
    is_substantive: bool = True

    # Clause-extractor structural & legal-graph enrichments
    unit_id_a: Optional[str] = None
    unit_id_b: Optional[str] = None
    heading_path: List[str] = Field(default_factory=list)
    paragraph_ids_a: List[str] = Field(default_factory=list)
    paragraph_ids_b: List[str] = Field(default_factory=list)
    inline_diff: List[InlineDiffToken] = Field(default_factory=list)
    indirect_definition_impacts: List[str] = Field(default_factory=list)
    reference_warnings: List[str] = Field(default_factory=list)


class SectionGroup(BaseModel):
    """A group of changes under the same section heading."""

    section_name: str = Field(description="Name of the section or heading that groups these changes")
    changes: List[ChangeEntry] = Field(description="List of changes that fall under this section")


class CompareSummary(BaseModel):
    """Summary statistics for the comparison."""

    total_changes: int = Field(description="Total number of changes detected between the two documents")
    added: int = Field(description="Number of clauses that were added in Document B compared to Document A")
    removed: int = Field(description="Number of clauses that were removed in Document B compared to Document A")
    modified: int = Field(description="Number of clauses that were modified between Document A and Document B")
    reordered: int = Field(description="Number of clauses that were reordered between Document A and Document B")
    overall_risk: str = Field(description="Overall risk level based on the changes")
    high_risk_count: int = Field(description="Number of changes classified as high risk")
    llm_calls_made: int = Field(description="Number of LLM calls made for the comparison")
    llm_calls_skipped: int = Field(default=0, description="Number of changes for which LLM analysis was skipped")
    renumbered_count: int = Field(default=0, description="Number of unchanged clauses whose section number shifted due to insertions/removals")
    indirect_impacts_count: int = Field(default=0, description="Number of unchanged clauses indirectly impacted by modified definitions")
    broken_references_added: List[str] = Field(default_factory=list, description="Broken cross-references newly introduced in Document B")
    extraction_source: str = Field(default="clause_extractor_api", description="Extraction source used for this comparison")


class CompareResponse(BaseModel):
    """Top-level response for the compare endpoint."""

    success: bool = Field(description="Indicates whether the comparison was successful")
    error: Optional[str] = Field(None, description="Error message if the comparison failed")
    message: Optional[str] = Field(None, description="Additional information about the comparison")
    summary: Optional[CompareSummary] = Field(None, description="Summary statistics for the comparison")
    sections: List[SectionGroup] = Field(description="List of section groups containing the changes")
