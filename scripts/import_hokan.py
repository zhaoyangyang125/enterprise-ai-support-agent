"""保安基準・細目告示の条文PDF(H032.pdf / S042.pdf など)を一括取り込みする。 / Batch-imports 保安基準 / 細目告示 article PDFs.

Usage (repo root, venv active):
    python -m scripts.import_hokan [--dir ..\\legal-docs\\hokan] [--dry-run]
--dry-run parses only and prints chunk statistics (no DB writes, no embedding calls).
"""
import argparse
import sys
from pathlib import Path

from app.document_processing.law_article_parser import LawArticleParser
from scripts.chunk_preview import write_preview

_FILE_GLOB = "[HS][0-9][0-9][0-9]*.pdf"


def _describe(path: Path, blocks) -> tuple[str, str]:
    """(タイトル, 版ラベル) を条文の先頭 Chunk から作る。 / Title and version label from the first chunk."""
    first = blocks[0]
    law = "道路運送車両の保安基準" if first.chapter == "保安基準" else "道路運送車両の保安基準の細目を定める告示"
    title = f"{law} {first.section_no} {first.heading or ''}".rstrip()
    return title, f"{first.revised_at} 改正"


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", type=Path, default=Path(__file__).resolve().parents[2] / "legal-docs" / "hokan")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-preview", action="store_true")
    ap.add_argument("--user", default="U001", help="user id granted read access")
    args = ap.parse_args()
    files = sorted(args.dir.glob(_FILE_GLOB))
    if not files:
        raise SystemExit(f"no article PDFs found in {args.dir}")
    parser = LawArticleParser()
    parsed = {path: parser.parse(path) for path in files}
    for path, blocks in parsed.items():
        sizes = [len(b.content) for b in blocks]
        print(f"{path.name}: {len(blocks)} chunks, max {max(sizes)}, min {min(sizes)}, revised {blocks[0].revised_at}")
        if not args.no_preview:
            write_preview(path, blocks)
    if args.dry_run:
        return
    from app.db.session import SessionFactory
    from app.dependencies import get_document_service, get_vector_repository
    with SessionFactory() as session:
        service = get_document_service(session, get_vector_repository())
        for path, blocks in parsed.items():
            title, label = _describe(path, blocks)
            result = service.ingest(
                source_path=path, document_id=f"HOKAN-{path.stem}", title=title,
                document_version_id=f"HOKAN-{path.stem}-v1", version_label=label,
                grant_read_to_user_id=args.user)
            print(f"{path.name}: {result.chunk_count} chunks indexed")


if __name__ == "__main__":
    main()
