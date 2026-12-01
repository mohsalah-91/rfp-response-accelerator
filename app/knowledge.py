"""Scoped, auditable knowledge-revision workflow used by the private MCP connector."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import hashlib
import logging
from pathlib import Path
import re
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException, status
import frontmatter

from app.ingest import IngestionService


APPROVAL_PREFIX = "I approve this exact revision"
REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
SME_UPDATES_DIRECTORY = REPOSITORY_ROOT / "corpus" / "sme-updates"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Principal:
    """Identity derived from a validated bearer credential, never MCP arguments."""

    subject: str
    roles: frozenset[str]
    scopes: frozenset[str]


def revision_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def approval_statement(revision_id: str, content_sha256: str) -> str:
    """Human challenge text that binds approval to one immutable revision."""
    return f"{APPROVAL_PREFIX} {revision_id} with SHA-256 {content_sha256}."


def approved_file_path(title: str, revision_id: UUID) -> Path:
    """Return a controlled, traceable path without accepting caller filesystem paths."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "approved-update"
    return SME_UPDATES_DIRECTORY / f"{slug[:80]}-{str(revision_id).replace('-', '')[:8]}.md"


def approved_markdown(
    *, revision_id: UUID, approver: str, approved_at: datetime, scope: str, originating_question: str, content: str
) -> str:
    """Render the exact approved body with auditable YAML frontmatter."""
    escaped_question = originating_question.replace('"', '\\"').replace("\n", " ")
    return (
        "---\n"
        f"revision_id: {revision_id}\n"
        f"approver_subject: {approver}\n"
        f"approval_timestamp: {approved_at.isoformat()}\n"
        f"scope: {scope}\n"
        f'originating_question: "{escaped_question}"\n'
        "---\n\n"
        f"{content.rstrip()}\n"
    )


class KnowledgeService:
    """Create, approve, and publish file-backed knowledge revisions with a PostgreSQL audit."""

    def __init__(self, pool: Any, supported_scopes: set[str]) -> None:
        self.pool = pool
        self.supported_scopes = supported_scopes

    def _require_scope(self, principal: Principal, scope: str, required_role: str | None = None) -> None:
        if scope not in self.supported_scopes:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unsupported knowledge scope.")
        if scope not in principal.scopes:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized for this knowledge scope.")
        if required_role and required_role not in principal.roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This action requires an authorized SME role.")

    async def propose(
        self,
        principal: Principal,
        *,
        scope: str,
        title: str,
        content: str,
        originating_question: str,
        document_id: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(principal, scope)
        if not title.strip() or not content.strip() or not originating_question.strip():
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Title, originating question, and proposed text are required.")
        if len(title) > 255:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Title is too long.")

        revision_id = uuid4()
        try:
            resolved_document_id = UUID(document_id) if document_id else uuid4()
        except (ValueError, TypeError):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Document ID is invalid.")
        content_sha256 = revision_hash(content)
        try:
            async with self.pool.connection() as conn:
                async with conn.cursor() as cur:
                    if document_id:
                        await cur.execute(
                            "SELECT scope FROM knowledge_documents WHERE document_id = %s FOR UPDATE;",
                            (resolved_document_id,),
                        )
                        existing = await cur.fetchone()
                        if not existing:
                            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge document was not found.")
                        if existing[0] != scope:
                            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Document scope does not match the proposed scope.")
                    else:
                        await cur.execute(
                            """INSERT INTO knowledge_documents (document_id, scope, title, created_by)
                               VALUES (%s, %s, %s, %s);""",
                            (resolved_document_id, scope, title.strip(), principal.subject),
                        )
                    await cur.execute(
                        """INSERT INTO knowledge_revisions
                           (revision_id, document_id, scope, title, content, originating_question, content_sha256, status, proposed_by)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, 'draft', %s);""",
                        (revision_id, resolved_document_id, scope, title.strip(), content, originating_question.strip(), content_sha256, principal.subject),
                    )
                    await conn.commit()
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Knowledge draft storage is unavailable.")

        return {
            "document_id": str(resolved_document_id),
            "revision_id": str(revision_id),
            "scope": scope,
            "title": title.strip(),
            "proposed_text": content,
            "originating_question": originating_question.strip(),
            "content_sha256": content_sha256,
            "status": "draft",
            "approval_statement": approval_statement(str(revision_id), content_sha256),
        }

    async def review(self, revision_id: str) -> dict[str, Any]:
        try:
            parsed_id = UUID(revision_id)
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail="Revision ID is invalid.")
        async with self.pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT revision_id, scope, title, content, originating_question, content_sha256, status FROM knowledge_revisions WHERE revision_id = %s;",
                    (parsed_id,),
                )
                row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Knowledge revision was not found.")
        revision, scope, title, content, question, content_hash, revision_status = row
        return {"revision_id": str(revision), "scope": scope, "title": title, "proposed_text": content,
                "originating_question": question, "content_sha256": content_hash, "status": revision_status,
                "approval_statement": approval_statement(str(revision), content_hash)}

    async def _revision_for_scope(self, cur: Any, revision_id: UUID) -> tuple[Any, ...]:
        await cur.execute(
            """SELECT r.revision_id, r.document_id, r.scope, r.title, r.content, r.originating_question,
                      r.content_sha256, r.status, r.file_path,
                      a.approved_by, a.approved_at, a.content_sha256
               FROM knowledge_revisions r
               LEFT JOIN knowledge_revision_approvals a ON a.revision_id = r.revision_id
               WHERE r.revision_id = %s FOR UPDATE OF r;""",
            (revision_id,),
        )
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge revision was not found.")
        return row

    async def approve(self, principal: Principal, revision_id: str, statement: str) -> dict[str, Any]:
        try:
            parsed_revision_id = UUID(revision_id)
        except (ValueError, TypeError):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Revision ID is invalid.")
        try:
            async with self.pool.connection() as conn:
                async with conn.cursor() as cur:
                    row = await self._revision_for_scope(cur, parsed_revision_id)
                    _, document_id, scope, _, _, _, content_sha256, revision_status, _, approved_by, approved_at, approved_hash = row
                    self._require_scope(principal, scope, "sme")
                    expected_statement = approval_statement(str(parsed_revision_id), content_sha256)
                    if statement != expected_statement:
                        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Approval statement does not match this exact revision.")
                    if approved_by:
                        if approved_by != principal.subject or approved_hash != content_sha256:
                            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This revision already has a different recorded approval.")
                        return {"revision_id": revision_id, "status": revision_status, "approved_by": approved_by, "approved_at": approved_at.isoformat()}
                    if revision_status != "draft":
                        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only a draft revision can be approved.")
                    await cur.execute(
                        """INSERT INTO knowledge_revision_approvals
                           (revision_id, document_id, scope, content_sha256, approved_by, approval_statement)
                           VALUES (%s, %s, %s, %s, %s, %s) RETURNING approved_at;""",
                        (parsed_revision_id, document_id, scope, content_sha256, principal.subject, statement),
                    )
                    approved_at = (await cur.fetchone())[0]
                    await cur.execute("UPDATE knowledge_revisions SET status = 'approved' WHERE revision_id = %s;", (parsed_revision_id,))
                    await conn.commit()
        except HTTPException:
            raise
        except Exception as error:
            logger.error("Knowledge approval storage failed (%s)", type(error).__name__)
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Knowledge approval storage is unavailable.")
        return {"revision_id": revision_id, "status": "approved", "approved_by": principal.subject, "approved_at": approved_at.isoformat()}

    async def _record_index_failure(self, revision_id: UUID) -> None:
        try:
            async with self.pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        """UPDATE knowledge_revisions SET status = 'indexing_failed', index_error = 'indexing unavailable'
                           WHERE revision_id = %s AND status <> 'published';""",
                        (revision_id,),
                    )
                    await conn.commit()
        except Exception:
            pass

    async def publish(self, principal: Principal, revision_id: str) -> dict[str, Any]:
        try:
            parsed_revision_id = UUID(revision_id)
        except (ValueError, TypeError):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Revision ID is invalid.")

        try:
            async with self.pool.connection() as conn:
                async with conn.cursor() as cur:
                    row = await self._revision_for_scope(cur, parsed_revision_id)
                    await conn.commit()
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Knowledge publication is unavailable.")

        _, document_id, scope, title, content, originating_question, content_sha256, revision_status, file_path, approved_by, approved_at, approved_hash = row
        self._require_scope(principal, scope, "sme")
        if revision_status == "published":
            return await self._published_receipt(parsed_revision_id)
        if revision_status not in {"approved", "indexing_failed"} or not approved_by or approved_hash != content_sha256:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="An exact SME approval is required before publication.")

        created_file: Path | None = None
        database_committed = False
        target_path = Path(file_path) if file_path else approved_file_path(title, parsed_revision_id)
        if target_path.parent != SME_UPDATES_DIRECTORY:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Revision file path is invalid.")
        markdown = approved_markdown(
            revision_id=parsed_revision_id, approver=approved_by, approved_at=approved_at,
            scope=scope, originating_question=originating_question, content=content,
        )
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if target_path.exists():
                if target_path.read_text(encoding="utf-8") != markdown:
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Revision file does not match the approved text.")
            else:
                temporary_path = target_path.with_suffix(".tmp")
                temporary_path.write_text(markdown, encoding="utf-8")
                temporary_path.replace(target_path)
                created_file = target_path
            approved_content = frontmatter.load(target_path).content
            chunks = IngestionService.chunk_text(approved_content, doc_id=str(document_id), source_path=target_path.as_posix())
            embeddings = await IngestionService.generate_embeddings([chunk["enriched_content"] for chunk in chunks])
            if not chunks or len(chunks) != len(embeddings):
                raise RuntimeError("incomplete indexing result")
        except HTTPException:
            if created_file:
                created_file.unlink(missing_ok=True)
            raise
        except Exception:
            if created_file:
                created_file.unlink(missing_ok=True)
            await self._record_index_failure(parsed_revision_id)
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Knowledge indexing did not complete; the approved revision remains unpublished.")

        try:
            async with self.pool.connection() as conn:
                async with conn.cursor() as cur:
                    locked = await self._revision_for_scope(cur, parsed_revision_id)
                    _, locked_document_id, locked_scope, locked_title, locked_content, locked_question, locked_hash, locked_status, locked_file_path, locked_approver, locked_approved_at, locked_approval_hash = locked
                    self._require_scope(principal, locked_scope, "sme")
                    if locked_status == "published":
                        await conn.commit()
                        return await self._published_receipt(parsed_revision_id)
                    if locked_status not in {"approved", "indexing_failed"} or locked_hash != locked_approval_hash:
                        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The approved revision is no longer publishable.")
                    title_path = target_path.relative_to(REPOSITORY_ROOT / "corpus").as_posix()
                    if locked_file_path and locked_file_path != title_path:
                        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Revision file path is invalid.")
                    for chunk, vector in zip(chunks, embeddings):
                        await cur.execute(
                            """INSERT INTO document_chunks
                               (title, chunk_index, content, embedding, scope, document_id, approved_revision_id, approved_by, approved_at)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);""",
                            (title_path, chunk["chunk_index"], chunk["content"], vector, locked_scope,
                             locked_document_id, parsed_revision_id, locked_approver, locked_approved_at),
                        )
                    await cur.execute("UPDATE knowledge_revisions SET status = 'published', index_error = NULL, file_path = %s WHERE revision_id = %s;", (title_path, parsed_revision_id))
                    await cur.execute("UPDATE knowledge_documents SET current_revision_id = %s WHERE document_id = %s;", (parsed_revision_id, locked_document_id))
                    await cur.execute(
                        """INSERT INTO knowledge_revision_publications
                           (revision_id, document_id, scope, published_by, chunk_count, file_path)
                           VALUES (%s, %s, %s, %s, %s, %s);""",
                        (parsed_revision_id, locked_document_id, locked_scope, principal.subject, len(chunks), title_path),
                    )
                    await conn.commit()
                    database_committed = True
        except HTTPException:
            if created_file and not database_committed:
                created_file.unlink(missing_ok=True)
            raise
        except Exception:
            if created_file and not database_committed:
                created_file.unlink(missing_ok=True)
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Knowledge publication is unavailable.")
        return {
            "revision_id": revision_id,
            "document_id": str(document_id),
            "scope": scope,
            "status": "published",
            "approved_by": approved_by,
            "approved_at": approved_at.isoformat(),
            "published_by": principal.subject,
            "chunk_count": len(chunks),
            "title": title_path,
            "searchable": True,
        }

    async def _published_receipt(self, revision_id: UUID) -> dict[str, Any]:
        try:
            async with self.pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        """SELECT p.document_id, p.scope, p.published_by, p.published_at, p.chunk_count, p.file_path,
                                  a.approved_by, a.approved_at
                           FROM knowledge_revision_publications p
                           JOIN knowledge_revision_approvals a ON a.revision_id = p.revision_id
                           WHERE p.revision_id = %s;""",
                        (revision_id,),
                    )
                    row = await cur.fetchone()
            if not row:
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Published revision receipt is unavailable.")
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Published revision receipt is unavailable.")
        document_id, scope, published_by, published_at, chunk_count, file_path, approved_by, approved_at = row
        return {
            "revision_id": str(revision_id), "document_id": str(document_id), "scope": scope,
            "status": "published", "approved_by": approved_by, "approved_at": approved_at.isoformat(),
            "published_by": published_by, "published_at": published_at.isoformat(),
            "chunk_count": chunk_count, "title": file_path, "searchable": True,
        }
