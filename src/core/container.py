from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from src.services.ingestion.ingestion import IngestionService
from src.services.llm.bedrock_model import BedrockModel
from src.services.retrieval.retrieval import RetrievalService
from src.services.session_manager import SessionManager
from src.services.vector_store.faiss_db import FAISSVectorStore

if TYPE_CHECKING:
    from src.services.vector_store.embeddings.embedding_service import HuggingFaceEmbeddingService


@dataclass
class AppContainer:
    """Dependency injection container for the application."""

    bedrock_model: Optional[BedrockModel] = None
    session_manager: Optional[SessionManager] = None
    embedding_service: Optional[HuggingFaceEmbeddingService] = None
    retrieval_service: Optional[RetrievalService] = None
    ingestion_service: Optional[IngestionService] = None
    faiss_store: Optional[FAISSVectorStore] = None

    def initialize(self) -> None:
        """Initialize lightweight components; load ML dependencies on first use."""

        self.bedrock_model = BedrockModel()
        self.session_manager = SessionManager()
        self.embedding_service = None
        self.retrieval_service = None
        self.ingestion_service = None
        self.faiss_store = None


container = AppContainer()


def get_bedrock_model() -> BedrockModel:
    """Get the BedrockModel instance from the container."""

    if container.bedrock_model is None:
        container.bedrock_model = BedrockModel()
    return container.bedrock_model


def get_session_manager() -> SessionManager:
    """Get the SessionManager instance from the container."""

    if container.session_manager is None:
        container.session_manager = SessionManager()
    return container.session_manager


def get_embedding_service() -> HuggingFaceEmbeddingService:
    """Get the HuggingFaceEmbeddingService instance from the container."""

    if container.embedding_service is None:
        from src.services.vector_store.embeddings.embedding_service import (
            HuggingFaceEmbeddingService,
        )

        container.embedding_service = HuggingFaceEmbeddingService()
    return container.embedding_service


def get_retrieval_service() -> RetrievalService:
    """Get the RetrievalService instance from the container."""

    if container.retrieval_service is None:
        container.retrieval_service = RetrievalService()

    return container.retrieval_service


def get_ingestion_service() -> IngestionService:
    """Get the IngestionService instance from the container."""

    if container.ingestion_service is None:
        container.ingestion_service = IngestionService()

    return container.ingestion_service


def get_faiss_store() -> FAISSVectorStore:
    """Get the FAISSVectorStore instance from the container."""

    if container.faiss_store is None:
        embedding_dimension = get_embedding_service().get_embedding_dimensions()
        container.faiss_store = FAISSVectorStore(embedding_dimension=embedding_dimension)

    return container.faiss_store
