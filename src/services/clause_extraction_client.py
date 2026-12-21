"""Async HTTP client and typed response models for the external Clause Extraction API."""

import asyncio
from typing import Annotated, Any, Dict, List, Optional, Tuple

import httpx
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from src.config.logging import get_logger
from src.config.settings import get_settings

logger = get_logger(__name__)

_DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

SafeStr = Annotated[str, BeforeValidator(lambda v: "" if v is None else str(v))]
SafeInt = Annotated[int, BeforeValidator(lambda v: 0 if v is None else int(v))]


class ExtractorBaseModel(BaseModel):
    """Base schema ignoring unknown fields added by future extractor versions."""

    model_config = ConfigDict(extra="ignore")


class ExtractedSentence(ExtractorBaseModel):
    """Sentence unit within an extracted clause."""

    id: SafeStr = ""
    text: SafeStr = ""


class DefinitionUsage(ExtractorBaseModel):
    """Defined term referenced inside a clause."""

    term: SafeStr = ""
    definition: SafeStr = ""


class ClauseReference(ExtractorBaseModel):
    """Cross-reference or attachment reference detected inside a clause."""

    text: SafeStr = ""
    label: Optional[str] = None
    resolves_to: Optional[str] = None
    note: Optional[str] = None
    first_sentence: Optional[str] = None
    found_by: Optional[str] = None


class RuleChecks(ExtractorBaseModel):
    """Deterministic hygiene checks attached to each extracted clause."""

    placeholders: List[str] = Field(default_factory=list)
    broken_references: List[str] = Field(default_factory=list)
    partly_resolved_references: List[str] = Field(default_factory=list)
    unverifiable_references: List[str] = Field(default_factory=list)


class ExtractedClause(ExtractorBaseModel):
    """Single clause or attachment clause extracted from a contract."""

    unit_id: SafeStr = ""
    label: SafeStr = ""
    article: Optional[str] = None
    heading_path: List[str] = Field(default_factory=list)
    title: SafeStr = ""
    started_by_rule: Optional[str] = None
    paragraph_ids: List[str] = Field(default_factory=list)
    word_count: SafeInt = 0
    text: SafeStr = ""
    sentences: List[ExtractedSentence] = Field(default_factory=list)
    definitions_used: List[DefinitionUsage] = Field(default_factory=list)
    references: List[ClauseReference] = Field(default_factory=list)
    rule_checks: RuleChecks = Field(default_factory=RuleChecks)


class NonClauseUnit(ExtractorBaseModel):
    """Non-clause segment such as front_matter, article lead_in, or signature block."""

    unit_id: SafeStr = ""
    kind: SafeStr = ""
    paragraph_ids: List[str] = Field(default_factory=list)
    word_count: SafeInt = 0
    text_start: SafeStr = ""
    # Populated once the extractor team exposes full text on non-clause units.
    text: Optional[str] = None


class QualityGates(ExtractorBaseModel):
    """Quality diagnostics returned by the Clause Extraction API."""

    all_paragraphs_assigned: bool = True
    clause_units: SafeInt = 0
    untitled_units: SafeInt = 0
    heading_only_units: SafeInt = 0
    units_over_600_words: SafeInt = 0
    median_words: SafeInt = 0
    units_from_weak_signals_T6_T7: SafeInt = 0
    long_units_with_a_possible_missed_boundary: List[Any] = Field(default_factory=list)
    send_to_llm_segmenter: bool = False


class DocumentMeta(ExtractorBaseModel):
    """Document-level summary metadata from the Clause Extraction API."""

    source: SafeStr = ""
    paragraphs: SafeInt = 0
    main_list: Optional[str] = None
    units: SafeInt = 0
    clauses: SafeInt = 0
    quality_gates: QualityGates = Field(default_factory=QualityGates)
    references_found: int = 0
    broken_references: List[str] = Field(default_factory=list)
    partly_resolved_references: List[str] = Field(default_factory=list)
    placeholders: List[str] = Field(default_factory=list)
    attachments: List[Any] = Field(default_factory=list)


class ExtractedDocument(ExtractorBaseModel):
    """Top-level JSON contract returned by POST /v1/extract/docx."""

    document: DocumentMeta = Field(default_factory=DocumentMeta)
    non_clause_units: List[NonClauseUnit] = Field(default_factory=list)
    clauses: List[ExtractedClause] = Field(default_factory=list)
    attachment_clauses: List[ExtractedClause] = Field(default_factory=list)


class ClauseExtractionError(RuntimeError):
    """Raised when the external Clause Extraction API call fails or returns invalid data."""


class ClauseExtractionClient:
    """HTTP client calling the external Clause Extraction API concurrently for comparisons."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.clause_extractor_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.clause_extractor_api_key
        self.timeout = timeout if timeout is not None else settings.clause_extractor_timeout

    def _headers(self) -> Dict[str, str]:
        if self.api_key:
            return {"X-API-Key": self.api_key}
        return {}

    async def extract_docx(
        self,
        client: httpx.AsyncClient,
        file_bytes: bytes,
        filename: str,
        *,
        ignore_word_numbering: bool = False,
        include_steps: bool = False,
    ) -> ExtractedDocument:
        """Upload a single .docx file to /v1/extract/docx and validate the response."""

        url = f"{self.base_url}/v1/extract/docx"
        params = {
            "ignore_word_numbering": str(ignore_word_numbering).lower(),
            "include_steps": str(include_steps).lower(),
        }
        files = {"file": (filename or "document.docx", file_bytes, _DOCX_CONTENT_TYPE)}

        try:
            response = await client.post(url, params=params, files=files, headers=self._headers())
            response.raise_for_status()
            payload = response.json()
            return ExtractedDocument.model_validate(payload)
        except httpx.HTTPError as exc:
            raise ClauseExtractionError(f"Clause extraction request failed for '{filename}' ({url}): {exc}") from exc
        except Exception as exc:
            raise ClauseExtractionError(f"Invalid clause extraction response for '{filename}': {exc}") from exc

    async def extract_both(
        self,
        file_a_bytes: bytes,
        filename_a: str,
        file_b_bytes: bytes,
        filename_b: str,
    ) -> Tuple[ExtractedDocument, ExtractedDocument]:
        """Extract both documents in parallel using a shared connection pool."""

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            doc_a, doc_b = await asyncio.gather(
                self.extract_docx(client, file_a_bytes, filename_a),
                self.extract_docx(client, file_b_bytes, filename_b),
            )
        return doc_a, doc_b
