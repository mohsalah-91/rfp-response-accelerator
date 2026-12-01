"""Remove connector-managed SME updates without touching the tracked baseline corpus."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from app.database import pool
from app.knowledge import REPOSITORY_ROOT, SME_UPDATES_DIRECTORY


CORPUS_ROOT = REPOSITORY_ROOT / "corpus"
TITLE_PREFIX = "sme-updates/"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Reset demo-only SME knowledge updates.")
    parser.add_argument("--dry-run", action="store_true", help="Print affected files and records without deleting them.")
    return parser.parse_args()


def guarded_update_directory() -> Path:
    updates = SME_UPDATES_DIRECTORY.resolve()
    corpus = CORPUS_ROOT.resolve()
    if updates.parent != corpus or updates.name != "sme-updates":
        raise RuntimeError("Refusing to reset a directory outside corpus/sme-updates.")
    return updates


async def reset(dry_run: bool) -> None:
    updates = guarded_update_directory()
    files = sorted(path for path in updates.rglob("*") if path.is_file()) if updates.exists() else []
    for path in files:
        if updates not in path.resolve().parents:
            raise RuntimeError("Refusing to delete a file outside corpus/sme-updates.")

    await pool.open()
    try:
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT title, COUNT(*) FROM document_chunks WHERE title LIKE %s GROUP BY title ORDER BY title;",
                    (f"{TITLE_PREFIX}%",),
                )
                chunks = await cur.fetchall()
                await cur.execute("SELECT document_id::text, title FROM knowledge_documents ORDER BY document_id;")
                documents = await cur.fetchall()
                await cur.execute("SELECT revision_id::text FROM knowledge_revisions ORDER BY revision_id;")
                revisions = await cur.fetchall()

                print("Files:")
                for path in files:
                    print(f"  {path.relative_to(CORPUS_ROOT).as_posix()}")
                print("Indexed chunks:")
                for title, count in chunks:
                    print(f"  {title}: {count}")
                print("Knowledge documents:")
                for document_id, title in documents:
                    print(f"  {document_id}: {title}")
                print("Knowledge revisions:")
                for (revision_id,) in revisions:
                    print(f"  {revision_id}")
                print(f"Counts: files={len(files)}, chunk_titles={len(chunks)}, chunks={sum(count for _, count in chunks)}, documents={len(documents)}, revisions={len(revisions)}")

                if dry_run:
                    print("Dry run only; nothing was deleted.")
                    return

                await cur.execute("DELETE FROM document_chunks WHERE title LIKE %s;", (f"{TITLE_PREFIX}%",))
                await cur.execute("DELETE FROM knowledge_revision_publications;")
                await cur.execute("DELETE FROM knowledge_revision_approvals;")
                await cur.execute("DELETE FROM knowledge_revisions;")
                await cur.execute("DELETE FROM knowledge_documents;")
                await conn.commit()
        for path in files:
            path.unlink()
        if updates.exists() and not any(updates.iterdir()):
            updates.rmdir()
        print("Reset complete. Only corpus/sme-updates files, their indexed chunks, and connector audit records were removed.")
    finally:
        await pool.close()


if __name__ == "__main__":
    arguments = parse_args()
    asyncio.run(reset(arguments.dry_run))
