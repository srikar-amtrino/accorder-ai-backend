import io
import json
from typing import Any, Optional

from docx import Document
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

# from src.api.session_utils import get_session_id
from src.core.auth import get_session_id
from src.core.container import get_bedrock_model
from src.schemas.contract_analyzer import ContractAnalyzerRequest, ContractAnalyzerResponse
from src.schemas.describe_draft import DescribeDraftRequest, DescribeDraftResponse
from src.schemas.doc_chat import DocChatResponse, DocuChatRequest
from src.schemas.general_review import GeneralReviewRequest, GeneralReviewResponse
from src.schemas.playbook_review import PlayBookReviewFinalResponse, RuleCheckRequest
from src.services.playbook_review.merge_input import build_merged_request
from src.services.playbook_review.review_logic import PlaybookReviewError
from src.tools.comparision import compare_documents_stream_service, run as compare_documents_service
from src.tools.contract_analyzer_2call import analyze_contract_2call, build_para_map, get_key_information_stream as get_2call_stream
from src.tools.describe_draft import describe_draft_service, describe_draft_stream_service
from src.tools.doc_chat import document_chat_service, document_chat_stream_service
from src.tools.general_review import general_review_service, general_review_streaming_service
from src.tools.key_information import get_key_information_generate, get_key_information_stream
from src.tools.playbook_review import playbook_review_service, playbook_review_stream_service

router = APIRouter(tags=["agents"])


# @router.get("/generate-access-token")
# def get_access_token() -> Any:
#     """Generate an access token for the application."""

#     access_token = generate_access_token()

#     return access_token


@router.post("/describe-draft", response_model=DescribeDraftResponse)
async def generate_draft(request: DescribeDraftRequest, session_id: str = Depends(get_session_id)) -> DescribeDraftResponse:
    """Draft an document from user query."""
    return await describe_draft_service(session_id=session_id, request=request)


@router.post("/describe-draft/stream", response_class=StreamingResponse, status_code=status.HTTP_200_OK)
async def generate_draft_stream_endpoint(request: DescribeDraftRequest, session_id: str = Depends(get_session_id)) -> StreamingResponse:
    "Draft an document from user query."

    headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-cache", "Connection": "keep-alive"}
    return StreamingResponse(describe_draft_stream_service(session_id=session_id, request=request), media_type="text/event-stream", headers=headers)


@router.post("/compare-documents")
async def compare_documents_endpoint(file_a: UploadFile, file_b: UploadFile, session_id: str = Depends(get_session_id)) -> Any:
    """Compare two documents clause-wise and return their differences."""

    bytes_a = await file_a.read()
    bytes_b = await file_b.read()

    comparison_result = await compare_documents_service(
        session_id=session_id,
        file_a_bytes=bytes_a,
        filename_a=file_a.filename or "document_a.docx",
        file_b_bytes=bytes_b,
        filename_b=file_b.filename or "document_b.docx",
    )
    return comparison_result


@router.post("/compare-documents/stream", response_class=StreamingResponse, status_code=status.HTTP_200_OK)
async def compare_documents_stream_endpoint(file_a: UploadFile, file_b: UploadFile, session_id: str = Depends(get_session_id)) -> StreamingResponse:
    """Compare two documents clause-wise and stream the detected changes as they arrive."""

    bytes_a = await file_a.read()
    bytes_b = await file_b.read()

    headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-cache", "Connection": "keep-alive"}
    return StreamingResponse(
        compare_documents_stream_service(
            session_id=session_id,
            file_a_bytes=bytes_a,
            filename_a=file_a.filename or "document_a.docx",
            file_b_bytes=bytes_b,
            filename_b=file_b.filename or "document_b.docx",
        ),
        media_type="text/event-stream",
        headers=headers,
    )


# @router.post("/general-review", response_model=GeneralReviewResponse)
# async def review_contract(request: GeneralReviewRequest, session_id: str = Depends(get_session_id)) -> GeneralReviewResponse:
#     """Run the general review agent against an ingested document."""

#     try:
#         if request.selected_clause and request.selected_clause.strip():
#             return await clause_review(
#                 session_id=session_id,
#                 clause_text=request.selected_clause,
#                 user_prompt=request.prompt,
#                 clause_title=(request.clause_title or "Selected Clause").strip() or "Selected Clause",
#             )

#         return await full_document_review(
#             session_id=session_id,
#             user_prompt=request.prompt,
#         )

#     except ValueError as err:
#         raise HTTPException(status_code=400, detail=str(err))
#     except Exception as err:
#         raise HTTPException(status_code=500, detail=f"General review error: {str(err)}")


@router.post("/general-review", response_model=GeneralReviewResponse)
async def general_review_endpoint(request: GeneralReviewRequest, session_id: str = Depends(get_session_id)) -> GeneralReviewResponse:
    """Review the full document, or only the selected clauses the frontend sent."""

    try:
        return await general_review_service(request=request, session_id=session_id)
    except ValidationError:
        # A malformed LLM response is a server-side failure — never expose pydantic internals as a 400.
        raise HTTPException(status_code=500, detail="General review error: the model returned an invalid response. Please try again.")
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"General review error: {str(err)}")


@router.post("/general-review/stream", response_class=StreamingResponse, status_code=status.HTTP_200_OK)
async def general_review_stream_endpoint(request: GeneralReviewRequest, session_id: str = Depends(get_session_id)) -> StreamingResponse:
    """Stream the general review as SSE fragments that concatenate into one JSON response."""

    headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-cache", "Connection": "keep-alive"}
    return StreamingResponse(general_review_streaming_service(request=request, session_id=session_id), media_type="text/event-stream", headers=headers)


@router.post("/contract-analyzer", response_model=ContractAnalyzerResponse, status_code=status.HTTP_200_OK)
async def contract_analyzer_endpoint(file: UploadFile, session_id: str = Depends(get_session_id)) -> ContractAnalyzerResponse:
    """Analyze a contract document and extract key information."""

    document = Document(io.BytesIO(await file.read()))
    document_data = "\n".join([para.text for para in document.paragraphs if para.text.strip() != ""])

    analysis_result: ContractAnalyzerResponse = await get_key_information_generate(content=document_data, session_id=session_id)
    return analysis_result


@router.post("/contract-analyzer/stream", response_class=StreamingResponse, status_code=status.HTTP_200_OK)
async def contract_analyzer_stream_endpoint(file: UploadFile, session_id: str = Depends(get_session_id)) -> StreamingResponse:
    """Analyze a contract document and stream the extracted key information as it arrives."""

    document = Document(io.BytesIO(await file.read()))
    document_data = "\n".join([para.text for para in document.paragraphs if para.text.strip() != ""])

    headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-cache", "Connection": "keep-alive"}
    return StreamingResponse(get_key_information_stream(content=document_data, session_id=session_id), media_type="text/event-stream", headers=headers)


@router.post("/v1/contract-analyzer", response_model=ContractAnalyzerResponse, status_code=status.HTTP_200_OK)
async def contract_analyzer_v1_endpoint(request: ContractAnalyzerRequest, session_id: str = Depends(get_session_id)) -> ContractAnalyzerResponse:
    """Analyze a contract document and extract key information."""

    # document = Document(io.BytesIO(await file.read()))
    # document_data = "\n".join([para.text for para in document.paragraphs if para.text.strip() != ""])

    document_data = "\n".join(f"[{para.paraindetifier}] {para.text}" for para in request.textinformation)

    analysis_result: ContractAnalyzerResponse = await get_key_information_generate(content=document_data, session_id=session_id)
    return analysis_result


@router.post("/v1/contract-analyzer/stream", response_class=StreamingResponse, status_code=status.HTTP_200_OK)
async def contract_analyzer_stream_v1_endpoint(request: ContractAnalyzerRequest, session_id: str = Depends(get_session_id)) -> StreamingResponse:
    """Analyze a contract document and stream the extracted key information as it arrives."""

    # document = Document(io.BytesIO(await file.read()))
    # document_data = "\n".join([para.text for para in document.paragraphs if para.text.strip() != ""])

    document_data = "\n".join(f"[{para.paraindetifier}] {para.text}" for para in request.textinformation)

    headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-cache", "Connection": "keep-alive"}
    return StreamingResponse(get_key_information_stream(content=document_data, session_id=session_id), media_type="text/event-stream", headers=headers)


@router.post("/v1/contract-analyzer/2call", response_model=ContractAnalyzerResponse, status_code=status.HTTP_200_OK)
async def contract_analyzer_2call_endpoint(request: ContractAnalyzerRequest, session_id: str = Depends(get_session_id)) -> ContractAnalyzerResponse:
    """Analyze a contract in two calls: sections, then a self-verified risk list."""

    document_data = "\n".join(para.text for para in request.textinformation if para.text.strip())
    para_map = build_para_map(request.textinformation)
    result, _timings = await analyze_contract_2call(get_bedrock_model(), document_data, session_id, para_map)
    return result


@router.post("/v1/contract-analyzer/2call/stream", response_class=StreamingResponse, status_code=status.HTTP_200_OK)
async def contract_analyzer_2call_stream_endpoint(request: ContractAnalyzerRequest, session_id: str = Depends(get_session_id)) -> StreamingResponse:
    """Stream sections live, then splice in the self-verified risk list."""

    document_data = "\n".join(para.text for para in request.textinformation if para.text.strip())
    para_map = build_para_map(request.textinformation)

    headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-cache", "Connection": "keep-alive"}
    return StreamingResponse(get_2call_stream(get_bedrock_model(), document_data, session_id, para_map), media_type="text/event-stream", headers=headers)


@router.post("/playbook-review", response_model=PlayBookReviewFinalResponse)
async def playbook_review_endpoint(request: RuleCheckRequest, session_id: str = Depends(get_session_id)) -> PlayBookReviewFinalResponse:
    """Review the document against the playbook rules sent with it."""

    try:
        return await playbook_review_service(session_id=session_id, request=request)
    except PlaybookReviewError as err:
        # No rule could be assessed. Say so, rather than return an empty review that reads as a clean contract.
        raise HTTPException(status_code=502, detail=str(err))
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Playbook review error: {str(err)}")


async def _json_upload(upload: UploadFile, field: str) -> Any:
    """The parsed content of an uploaded JSON file; 400 when it is not JSON."""

    try:
        return json.loads((await upload.read()).decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise HTTPException(status_code=400, detail=f"{field} is not a valid JSON file: {err}")


async def _request_from_files(
    rules_file: UploadFile = File(..., description='The playbook as JSON: the legal team\'s format ({"Playbook": [...]}), a list of rules, or an object with a "rulesinformation" list'),
    extraction_file: UploadFile = File(..., description="The Clause Extraction API's JSON output for the same document, best called with ?include_steps=true so the front matter is read in full"),
    party_represented: Optional[str] = Form(default=None, description="Which party to the contract the reviewer represents"),
    agreement_type: Optional[str] = Form(default=None, description="Kind of agreement under review, for example MSA"),
    playbook_id: Optional[str] = Form(default=None),
    playbook_version: Optional[str] = Form(default=None),
    playbook_type: Optional[str] = Form(default=None),
    include_details: Optional[bool] = Form(default=None, description="Add to every result how it was reached: priority, finding type, linked paragraphs, the rule's fields and the clause mapping"),
) -> RuleCheckRequest:
    """The review request built from the rules file and the clause extraction file as they are.

    The document is read from the extraction, so no merging is needed. Values sent here override the same fields in the rules file.
    """

    rules_payload = await _json_upload(rules_file, "rules_file")
    extraction_payload = await _json_upload(extraction_file, "extraction_file")
    overrides = {
        "party_represented": party_represented,
        "agreement_type": agreement_type,
        "playbook_id": playbook_id,
        "playbook_version": playbook_version,
        "playbook_type": playbook_type,
        "include_details": include_details,
    }
    try:
        merged, _ = build_merged_request(rules_payload, extraction_payload, overrides, include_text=False)
        return RuleCheckRequest.model_validate(merged)
    except ValidationError as err:
        raise HTTPException(status_code=422, detail=err.errors(include_url=False, include_context=False))
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@router.post("/playbook-review/files", response_model=PlayBookReviewFinalResponse)
async def playbook_review_files_endpoint(request: RuleCheckRequest = Depends(_request_from_files), session_id: str = Depends(get_session_id)) -> PlayBookReviewFinalResponse:
    """Review a document against a playbook, from the rules file and the clause extraction file as they are."""

    return await playbook_review_endpoint(request=request, session_id=session_id)


def _stream_review(request: RuleCheckRequest, session_id: str) -> StreamingResponse:
    # Refuse a request with no document before the stream starts, while a status code can still say so.
    if not request.textinformation and request.clause_extraction is None and request.rulesinformation:
        raise HTTPException(status_code=400, detail="No document text was provided to review: send textinformation, clause_extraction, or both.")
    headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-cache", "Connection": "keep-alive"}
    return StreamingResponse(playbook_review_stream_service(session_id=session_id, request=request), media_type="text/event-stream", headers=headers)


@router.post("/playbook-review/stream", response_class=StreamingResponse, status_code=status.HTTP_200_OK)
async def playbook_review_stream_endpoint(request: RuleCheckRequest, session_id: str = Depends(get_session_id)) -> StreamingResponse:
    """The same review as POST /playbook-review, streamed: a "started" event with the mapping, a "rule_result" event per rule, then "complete" with the whole response."""

    return _stream_review(request, session_id)


@router.post("/playbook-review/files/stream", response_class=StreamingResponse, status_code=status.HTTP_200_OK)
async def playbook_review_files_stream_endpoint(request: RuleCheckRequest = Depends(_request_from_files), session_id: str = Depends(get_session_id)) -> StreamingResponse:
    """The streamed review, from the rules file and the clause extraction file as they are."""

    return _stream_review(request, session_id)


@router.post("/query-document", response_model=DocChatResponse)
async def query_document_endpoint(request: DocuChatRequest, session_id: str = Depends(get_session_id)) -> DocChatResponse:
    """Query the document chunks based on the given query and session ID."""

    llm_result = await document_chat_service(session_id=session_id, payload=request)
    return llm_result


@router.post("/query-document/stream", response_class=StreamingResponse, status_code=status.HTTP_200_OK)
async def query_document_stream_endpoint(request: DocuChatRequest, session_id: str = Depends(get_session_id)) -> StreamingResponse:
    """Run playbook validation checks."""

    headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-cache", "Connection": "keep-alive"}
    return StreamingResponse(document_chat_stream_service(session_id=session_id, payload=request), media_type="text/event-stream", headers=headers)
