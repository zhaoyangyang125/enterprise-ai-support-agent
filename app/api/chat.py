from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.agent.router import AgentRouter
from app.auth.context import CurrentUser, get_current_user
from app.dependencies import get_agent_router, get_citation_service
from app.schemas.chat import ChatRequest, ChatResponse, CitationRequest
from app.schemas.rag import CitationDetail
from app.services.citation_service import CitationService, CitationUnavailableError


router = APIRouter(prefix="/api", tags=["chat"])


@router.post("/chat", response_model=ChatResponse)
def chat(
    request: ChatRequest,
    http_request: Request,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    agent_router: Annotated[AgentRouter, Depends(get_agent_router)],
) -> ChatResponse:
    """把认证用户的自然语言请求交给 Agent Router。 / Passes the authenticated user's natural-language request to the agent router."""

    result = agent_router.route(
        request.message,
        current_user,
        request.retrieval_filter,
    )
    if result.intent == "knowledge_query" and result.evidence_found is False:
        http_request.state.evidence_refused = True
    return result


# POST keeps the ID out of URLs, and so out of access logs and browser history.
@router.post("/citations", response_model=CitationDetail)
def open_citation(
    request: CitationRequest,
    response: Response,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    service: Annotated[CitationService, Depends(get_citation_service)],
) -> CitationDetail:
    """每次打开引用都重新授权后返回原文。 / Authorizes every opening before returning the evidence text."""

    response.headers["Cache-Control"] = "no-store"
    try:
        return service.open(current_user, request.citation_id)
    except PermissionError:
        raise HTTPException(403, "Citation access denied.") from None
    except CitationUnavailableError:
        raise HTTPException(404, "Citation source is unavailable.") from None
