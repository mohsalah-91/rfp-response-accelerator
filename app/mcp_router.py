"""Minimal authenticated JSON-RPC MCP surface for scoped knowledge revisions."""

from __future__ import annotations

import hmac
import json
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.config import settings
from app.database import get_db_pool
from app.knowledge import KnowledgeService, Principal
from app.router import _hybrid_search_and_rerank


router = APIRouter(tags=["knowledge-mcp"])


class LocalApprovalRequest(BaseModel):
    approval_statement: str = Field(min_length=1, max_length=256)


def _configured_principals() -> list[tuple[str, Principal]]:
    try:
        configured = json.loads(settings.MCP_AUTH_IDENTITIES_JSON)
    except json.JSONDecodeError:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="MCP authentication is unavailable.")
    if not isinstance(configured, list):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="MCP authentication is unavailable.")
    identities = []
    for item in configured:
        if not isinstance(item, dict):
            continue
        token = item.get("token")
        subject = item.get("subject")
        roles = item.get("roles", [])
        scopes = item.get("scopes", [])
        if isinstance(token, str) and token and isinstance(subject, str) and isinstance(roles, list) and isinstance(scopes, list):
            identities.append((token, Principal(subject=subject, roles=frozenset(roles), scopes=frozenset(scopes))))
    return identities


def _supported_scopes() -> set[str]:
    return {scope.strip() for scope in settings.MCP_SUPPORTED_SCOPES.split(",") if scope.strip()}


async def authenticated_principal(authorization: str | None = Header(default=None)) -> Principal:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="A valid MCP credential is required.")
    presented = authorization.removeprefix("Bearer ")
    for configured_token, principal in _configured_principals():
        if hmac.compare_digest(presented, configured_token):
            return principal
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="A valid MCP credential is required.")


async def mcp_principal(authorization: str | None = Header(default=None)) -> Principal:
    if authorization is None and settings.MCP_ALLOW_ANONYMOUS:
        return Principal(subject="chatgpt-connector", roles=frozenset({"proposer", "sme"}), scopes=frozenset({"global"}))
    return await authenticated_principal(authorization)


def _service(pool: Any) -> KnowledgeService:
    return KnowledgeService(pool, _supported_scopes())


def _tool_list() -> list[dict[str, Any]]:
    return [
        {
            "name": "search_knowledge_base",
            "description": "Search the RFP knowledge base for what the company has already documented on a topic. Use this before drafting a new answer, to check whether approved language already exists.",
            "annotations": {"readOnlyHint": True},
            "inputSchema": {"type": "object", "properties": {
                "query": {"type": "string", "minLength": 3},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
            }, "required": ["query"]},
        },
        {
            "name": "propose_knowledge_revision",
            "description": (
                "Save a subject matter expert's drafted answer as approved language in the RFP "
                "knowledge base, so it can be reused for future RFP questions. Use this when the "
                "user has written an answer and wants it added to the knowledge base. Returns a "
                "revision ID. The draft is NOT searchable until a human approves it separately "
                "and it is then published."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "string",
                        "description": 'Knowledge scope. Use "global" unless the user specifies otherwise.',
                    },
                    "title": {
                        "type": "string",
                        "description": 'Short descriptive title for the document, e.g. "Kubernetes admission controller support".',
                    },
                    "text": {
                        "type": "string",
                        "description": "The full approved answer, in markdown.",
                    },
                    "originating_question": {
                        "type": "string",
                        "description": "The RFP question this answer resolves, verbatim.",
                    },
                    "document_id": {
                        "type": "string",
                        "description": "Optional. Existing knowledge document UUID when revising an existing document rather than creating a new one.",
                    },
                },
                "required": ["scope", "title", "text", "originating_question"],
            },
        },
        {
            "name": "publish_approved_revision",
            "description": (
                "Make an approved revision searchable in the RFP knowledge base. Use this only "
                "after a subject matter expert has approved the revision outside this "
                "conversation. Requires the revision ID returned by propose_knowledge_revision. "
                "Fails if the revision has not been approved."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "revision_id": {
                        "type": "string",
                        "description": "The revision ID returned by propose_knowledge_revision.",
                    }
                },
                "required": ["revision_id"],
            },
        },
    ]


def _result(payload: Any) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "structuredContent": payload}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


@router.post("/mcp", include_in_schema=False)
async def mcp_endpoint(request: Request, principal: Principal = Depends(mcp_principal), pool: Any = Depends(get_db_pool)) -> dict[str, Any]:
    """Serve the limited JSON-RPC methods needed by a private MCP connection."""
    try:
        body = await request.json()
    except Exception:
        return _error(None, -32700, "Invalid JSON-RPC request.")
    request_id = body.get("id") if isinstance(body, dict) else None
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return _error(request_id, -32600, "Invalid JSON-RPC request.")
    method = body.get("method")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "rfp-knowledge-review", "version": "1.0"}}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": _tool_list()}}
    if method != "tools/call":
        return _error(request_id, -32601, "Unsupported MCP method.")
    params = body.get("params", {})
    name = params.get("name") if isinstance(params, dict) else None
    arguments = params.get("arguments", {}) if isinstance(params, dict) else {}
    if not isinstance(arguments, dict):
        return _error(request_id, -32602, "Tool arguments must be an object.")
    service = _service(pool)
    try:
        if name == "search_knowledge_base":
            query = arguments["query"]
            top_k = arguments.get("top_k", 5)
            if not isinstance(query, str) or len(query.strip()) < 3 or type(top_k) is not int or not 1 <= top_k <= 10:
                return _error(request_id, -32602, "Query must contain at least three characters and top_k must be an integer from 1 to 10.")
            service._require_scope(principal, "global")
            results = await _hybrid_search_and_rerank(query, top_k, pool)
            response = {"results": [result.model_dump(mode="json") for result in results]}
        elif name == "propose_knowledge_revision":
            response = await service.propose(
                principal, scope=arguments["scope"], title=arguments["title"], content=arguments["text"],
                originating_question=arguments["originating_question"], document_id=arguments.get("document_id"),
            )
            response["approval_url"] = f"{settings.APP_PUBLIC_BASE_URL.rstrip('/')}/ui/approve/{response['revision_id']}"
            response["next_step"] = "Give the user the approval URL. A human SME must review and approve there before publication."
        elif name == "publish_approved_revision":
            response = await service.publish(principal, arguments["revision_id"])
        else:
            return _error(request_id, -32602, "Unsupported MCP tool.")
    except KeyError:
        return _error(request_id, -32602, "Required tool arguments are missing.")
    except HTTPException as error:
        return _error(request_id, -32000, str(error.detail))
    return {"jsonrpc": "2.0", "id": request_id, "result": _result(response)}


@router.get("/knowledge/revisions/{revision_id}", include_in_schema=False)
async def review_revision(revision_id: str, pool: Any = Depends(get_db_pool)) -> dict[str, Any]:
    return await _service(pool).review(revision_id)


@router.post("/knowledge/revisions/{revision_id}/approve", include_in_schema=False)
async def approve_revision_locally(
    revision_id: str,
    payload: LocalApprovalRequest,
    principal: Principal = Depends(authenticated_principal),
    pool: Any = Depends(get_db_pool),
) -> dict[str, Any]:
    """Small authenticated local approval step when MCP cannot attest human intent."""
    return await _service(pool).approve(principal, revision_id, payload.approval_statement)
