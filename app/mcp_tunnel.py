"""Restricted OAuth-protected listener for Secure MCP Tunnel only."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request

from app.database import get_db_pool, lifespan as database_lifespan
from app.mcp_router import _error, _result, _service, _tool_list
from app.oauth_auth import oauth_principal, protected_resource_metadata


@asynccontextmanager
async def tunnel_lifespan(app: FastAPI):
    protected_resource_metadata()  # Fail closed before accepting tunnel traffic.
    async with database_lifespan(app):
        yield


app = FastAPI(title="RFP MCP Tunnel", lifespan=tunnel_lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/.well-known/oauth-protected-resource", include_in_schema=False)
async def oauth_protected_resource() -> dict[str, Any]:
    return protected_resource_metadata()


@app.post("/mcp", include_in_schema=False)
async def tunnel_mcp(request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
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
        tools = _tool_list()
        for tool in tools:
            scope = "rfp:propose" if tool["name"] == "propose_knowledge_revision" else "rfp:publish"
            tool["securitySchemes"] = [{"type": "oauth2", "scopes": [scope]}]
            tool.setdefault("_meta", {})["securitySchemes"] = tool["securitySchemes"]
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools}}
    if method != "tools/call":
        return _error(request_id, -32601, "Unsupported MCP method.")
    params = body.get("params", {})
    name = params.get("name") if isinstance(params, dict) else None
    arguments = params.get("arguments", {}) if isinstance(params, dict) else {}
    required_permission = "rfp:propose" if name == "propose_knowledge_revision" else "rfp:publish"
    principal = await oauth_principal(authorization, required_permission)
    pool = await get_db_pool()
    service = _service(pool)
    try:
        if name == "propose_knowledge_revision":
            response = await service.propose(principal, scope=arguments["scope"], title=arguments["title"], content=arguments["text"], originating_question=arguments["originating_question"], document_id=arguments.get("document_id"))
        elif name == "publish_approved_revision":
            response = await service.publish(principal, arguments["revision_id"])
        else:
            return _error(request_id, -32602, "Unsupported MCP tool.")
    except KeyError:
        return _error(request_id, -32602, "Required tool arguments are missing.")
    except HTTPException as error:
        return _error(request_id, -32000, str(error.detail))
    return {"jsonrpc": "2.0", "id": request_id, "result": _result(response)}
