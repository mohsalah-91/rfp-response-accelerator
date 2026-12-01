"""Focused offline tests for the scoped MCP knowledge-review connector."""

import os
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from fastapi import HTTPException


os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")
os.environ.setdefault("OPENAI_API_KEY", "test-openai-key")
os.environ.setdefault("COHERE_API_KEY", "test-cohere-key")

from app.config import settings
from app.knowledge import KnowledgeService, Principal, approval_statement, revision_hash
from app.main import app
from app.router import SearchResultResponse, _hybrid_search_and_rerank


class _Context:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *_args):
        return False


class _Cursor:
    def __init__(self, rows):
        self.rows = list(rows)
        self.executed = []

    async def execute(self, sql, params=None):
        self.executed.append((sql, params))

    async def fetchone(self):
        return self.rows.pop(0) if self.rows else None


class _SearchCursor(_Cursor):
    def __init__(self, vector_rows, lexical_rows):
        super().__init__([])
        self.result_sets = [vector_rows, lexical_rows]

    async def fetchall(self):
        return self.result_sets.pop(0)


class _Connection:
    def __init__(self, cursor):
        self.cursor_value = cursor
        self.commits = 0

    def cursor(self):
        return _Context(self.cursor_value)

    async def commit(self):
        self.commits += 1


class _FailCommitConnection(_Connection):
    async def commit(self):
        self.commits += 1
        raise RuntimeError("synthetic database failure")


class _Pool:
    def __init__(self, *connections):
        self.connections = list(connections)

    def connection(self):
        return _Context(self.connections.pop(0))


class KnowledgeConnectorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.original_identities = settings.MCP_AUTH_IDENTITIES_JSON
        self.original_scopes = settings.MCP_SUPPORTED_SCOPES
        settings.MCP_AUTH_IDENTITIES_JSON = '[{"token":"sme-token","subject":"sme-user","roles":["sme"],"scopes":["global"]}]'
        settings.MCP_SUPPORTED_SCOPES = "global,opportunity-private"

    def tearDown(self):
        settings.MCP_AUTH_IDENTITIES_JSON = self.original_identities
        settings.MCP_SUPPORTED_SCOPES = self.original_scopes

    async def test_unauthorized_local_approval_is_rejected(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            response = await client.post(f"/knowledge/revisions/{uuid4()}/approve", json={"approval_statement": "anything"})
        self.assertEqual(response.status_code, 401)

    async def test_sme_can_approve_an_exact_draft(self):
        revision_id = uuid4()
        document_id = uuid4()
        content_hash = revision_hash("approved synthetic text")
        row = (revision_id, document_id, "global", "Synthetic title", "approved synthetic text", "Synthetic question?", content_hash, "draft", None, None, None, None)
        approved_at = datetime.now(timezone.utc)
        cursor = _Cursor([row, (approved_at,)])
        service = KnowledgeService(_Pool(_Connection(cursor)), {"global"})
        principal = Principal("synthetic-sme", frozenset({"sme"}), frozenset({"global"}))

        result = await service.approve(principal, str(revision_id), approval_statement(str(revision_id), content_hash))

        self.assertEqual(result, {"revision_id": str(revision_id), "status": "approved", "approved_by": "synthetic-sme", "approved_at": approved_at.isoformat()})
        self.assertTrue(any("knowledge_revision_approvals" in sql for sql, _ in cursor.executed))

    async def test_authenticated_mcp_lists_tools(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            response = await client.post("/mcp", json=request, headers={"Authorization": "Bearer sme-token"})
        self.assertEqual(response.status_code, 200)
        tool_names = {tool["name"] for tool in response.json()["result"]["tools"]}
        self.assertEqual(tool_names, {"propose_knowledge_revision", "publish_approved_revision", "search_knowledge_base"})
        search = next(tool for tool in response.json()["result"]["tools"] if tool["name"] == "search_knowledge_base")
        self.assertTrue(search["annotations"]["readOnlyHint"])

    async def test_search_tool_uses_existing_retrieval_and_default_limit(self):
        row = SearchResultResponse(id=1, title="Title", content="Evidence", chunk_index=0, rrf_score=0.1, rerank_score=0.9)
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_knowledge_base", "arguments": {"query": "Question"}}}
        with patch("app.mcp_router._hybrid_search_and_rerank", new=AsyncMock(return_value=[row])) as search:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                response = await client.post("/mcp", json=request, headers={"Authorization": "Bearer sme-token"})
        self.assertEqual(search.await_args.args[:2], ("Question", 5))
        self.assertEqual(response.json()["result"]["structuredContent"]["results"][0]["rerank_score"], 0.9)

    async def test_review_returns_revision_and_exact_challenge(self):
        revision_id = uuid4()
        content_hash = revision_hash("Synthetic answer")
        cursor = _Cursor([(revision_id, "global", "Title", "Synthetic answer", "Question?", content_hash, "draft")])
        result = await KnowledgeService(_Pool(_Connection(cursor)), {"global"}).review(str(revision_id))
        self.assertEqual(result["proposed_text"], "Synthetic answer")
        self.assertEqual(result["approval_statement"], approval_statement(str(revision_id), content_hash))

    async def test_proposal_returns_review_link(self):
        revision_id = str(uuid4())
        service = SimpleNamespace(propose=AsyncMock(return_value={"revision_id": revision_id, "approval_statement": "challenge"}))
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "propose_knowledge_revision", "arguments": {"scope": "global", "title": "Title", "text": "Answer", "originating_question": "Question?"}}}
        with patch("app.mcp_router._service", return_value=service), patch.object(settings, "APP_PUBLIC_BASE_URL", "https://public.example/"):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                response = await client.post("/mcp", json=request, headers={"Authorization": "Bearer sme-token"})
        result = response.json()["result"]["structuredContent"]
        self.assertEqual(result["approval_url"], f"https://public.example/ui/approve/{revision_id}")
        self.assertEqual(result["approval_statement"], "challenge")
        self.assertIn("human SME", result["next_step"])

    async def test_anonymous_mcp_requires_missing_header_and_never_approves(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            with patch.object(settings, "MCP_ALLOW_ANONYMOUS", False):
                self.assertEqual((await client.post("/mcp", json=request)).status_code, 401)
            with patch.object(settings, "MCP_ALLOW_ANONYMOUS", True):
                response = await client.post("/mcp", json=request)
                self.assertEqual(response.status_code, 200)
                self.assertEqual({tool["name"] for tool in response.json()["result"]["tools"]}, {"propose_knowledge_revision", "publish_approved_revision", "search_knowledge_base"})
                self.assertEqual((await client.post("/mcp", json=request, headers={"Authorization": "Bearer invalid"})).status_code, 401)
                self.assertEqual((await client.post("/mcp", json=request, headers={"Authorization": ""})).status_code, 401)
                self.assertEqual((await client.post(f"/knowledge/revisions/{uuid4()}/approve", json={"approval_statement": "anything"})).status_code, 401)

    def test_editing_text_requires_a_new_approval_challenge(self):
        revision_id = str(uuid4())
        original = approval_statement(revision_id, revision_hash("approved text"))
        edited = approval_statement(revision_id, revision_hash("edited text"))
        self.assertNotEqual(original, edited)
        self.assertIn("SHA-256", original)

    async def test_retrying_a_published_revision_returns_existing_receipt(self):
        revision_id = uuid4()
        document_id = uuid4()
        approved_at = datetime.now(timezone.utc)
        row = (revision_id, document_id, "global", "Synthetic title", "text", "Synthetic question?", revision_hash("text"), "published", None, "sme-user", approved_at, revision_hash("text"))
        cursor = _Cursor([row])
        service = KnowledgeService(_Pool(_Connection(cursor)), {"global"})
        receipt = {"revision_id": str(revision_id), "status": "published", "searchable": True}
        principal = Principal("sme-publisher", frozenset({"sme"}), frozenset({"global"}))
        with patch.object(service, "_published_receipt", new=AsyncMock(return_value=receipt)) as published_receipt, patch(
            "app.knowledge.IngestionService.chunk_text"
        ) as chunk_text:
            result = await service.publish(principal, str(revision_id))
        self.assertEqual(result, receipt)
        published_receipt.assert_awaited_once_with(revision_id)
        chunk_text.assert_not_called()

    async def test_indexing_failure_leaves_approved_revision_unpublished(self):
        revision_id = uuid4()
        document_id = uuid4()
        approved_at = datetime.now(timezone.utc)
        content_hash = revision_hash("text")
        row = (revision_id, document_id, "global", "Synthetic title", "text", "Synthetic question?", content_hash, "approved", None, "sme-user", approved_at, content_hash)
        publish_cursor = _Cursor([row])
        failure_cursor = _Cursor([])
        service = KnowledgeService(_Pool(_Connection(publish_cursor), _Connection(failure_cursor)), {"global"})
        principal = Principal("sme-publisher", frozenset({"sme"}), frozenset({"global"}))
        with patch("app.knowledge.IngestionService.chunk_text", side_effect=RuntimeError("provider payload")):
            with self.assertRaises(HTTPException) as raised:
                await service.publish(principal, str(revision_id))
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn("remains unpublished", raised.exception.detail)
        self.assertTrue(any("indexing_failed" in sql for sql, _ in failure_cursor.executed))

    async def test_failed_publish_removes_a_new_uncommitted_revision_file(self):
        revision_id = uuid4()
        document_id = uuid4()
        approved_at = datetime.now(timezone.utc)
        content_hash = revision_hash("synthetic approved body")
        row = (
            revision_id, document_id, "global", "Synthetic update", "synthetic approved body",
            "Synthetic question?", content_hash, "approved", None, "sme-user", approved_at, content_hash,
        )
        first_cursor = _Cursor([row])
        failing_cursor = _Cursor([row])
        service = KnowledgeService(
            _Pool(_Connection(first_cursor), _FailCommitConnection(failing_cursor)), {"global"}
        )
        principal = Principal("sme-publisher", frozenset({"sme"}), frozenset({"global"}))
        chunks = [{"chunk_index": 0, "content": "synthetic approved body", "enriched_content": "body"}]
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            updates = root / "corpus" / "sme-updates"
            with patch("app.knowledge.REPOSITORY_ROOT", root), patch("app.knowledge.SME_UPDATES_DIRECTORY", updates), patch(
                "app.knowledge.IngestionService.chunk_text", return_value=chunks
            ), patch("app.knowledge.IngestionService.generate_embeddings", new=AsyncMock(return_value=[[0.0]])):
                with self.assertRaises(HTTPException) as raised:
                    await service.publish(principal, str(revision_id))
        self.assertEqual(raised.exception.status_code, 503)
        self.assertFalse(any(updates.glob("*.md")))

    def test_scope_isolation_rejects_unassigned_scope_before_write(self):
        service = KnowledgeService(_Pool(), {"global", "opportunity-private"})
        principal = Principal("writer", frozenset({"proposer"}), frozenset({"global"}))
        with self.assertRaises(HTTPException) as raised:
            service._require_scope(principal, "opportunity-private")
        self.assertEqual(raised.exception.status_code, 403)

    async def test_retrieval_binds_scope_in_both_search_paths(self):
        row = (7, "Synthetic scoped title", "Synthetic scoped content", 0, None, None, None)
        cursor = _SearchCursor([row], [row])
        pool = _Pool(_Connection(cursor))
        rerank_response = SimpleNamespace(results=[SimpleNamespace(index=0, relevance_score=0.9)])
        with patch("app.router.generate_query_embedding", new=AsyncMock(return_value=[0.0])), patch(
            "app.router._rerank_with_rate_limit", new=AsyncMock(return_value=(rerank_response, 1, 0))
        ):
            results = await _hybrid_search_and_rerank("synthetic scoped query", 1, pool, scope="opportunity-private")
        self.assertEqual(results[0].title, "Synthetic scoped title")
        self.assertEqual(cursor.executed[0][1][0], "opportunity-private")
        self.assertEqual(cursor.executed[1][1][1], "opportunity-private")
