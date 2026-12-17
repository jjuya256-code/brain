"""Build a local document-text SQLite index. No query server or network calls."""
import argparse
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from pdf_text import pdf_search_pages

SUPPORTED = {".pdf", ".docx", ".xlsx", ".pptx", ".txt", ".md"}
SCHEMA = """
PRAGMA user_version=1;
CREATE TABLE documents (path TEXT PRIMARY KEY, sha256 TEXT, status TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE sections (path TEXT NOT NULL REFERENCES documents(path), section INTEGER NOT NULL,
    location TEXT NOT NULL, text TEXT NOT NULL, needs_ocr INTEGER NOT NULL,
    PRIMARY KEY(path, section));
CREATE VIRTUAL TABLE fulltext USING fts5(path UNINDEXED, location UNINDEXED, text, tokenize='unicode61');
"""

def extract(data, suffix):
    if suffix == ".pdf":
        pages, missing = pdf_search_pages(data)
        unrecognized = set(missing)
        return [(f"page:{i}", body, i in unrecognized) for i, body in enumerate(pages, 1)]
    if suffix == ".docx":
        from docx import Document
        doc = Document(BytesIO(data))
        parts = [p.text for p in doc.paragraphs]
        for table in doc.tables:
            parts.extend("\t".join(c.text for c in row.cells) for row in table.rows)
        return [("document", "\n".join(parts), False)]
    if suffix == ".xlsx":
        from openpyxl import load_workbook
        wb = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            return [(f"sheet:{ws.title}", "\n".join("\t".join("" if x is None else str(x) for x in row).rstrip()
                for row in ws.iter_rows(values_only=True)), False) for ws in wb.worksheets]
        finally:
            wb.close()
    if suffix == ".pptx":
        from pptx import Presentation
        def shape_text(shapes):
            for shape in shapes:
                if shape.has_text_frame:
                    yield shape.text
                if shape.has_table:
                    yield from ("\t".join(c.text for c in row.cells) for row in shape.table.rows)
                if hasattr(shape, "shapes"):
                    yield from shape_text(shape.shapes)
        return [(f"slide:{i}", "\n".join(shape_text(slide.shapes)), False)
                for i, slide in enumerate(Presentation(BytesIO(data)).slides, 1)]
    return [("document", data.decode("utf-8-sig"), False)]

def build(source, output, replace=False):
    if not source.is_dir():
        raise ValueError("source must be a directory")
    if output.resolve().is_relative_to(source.resolve()):
        raise ValueError("output must be outside the input directory")
    if output.suffix.lower() not in {".sqlite3", ".sqlite", ".db"}:
        raise ValueError("output must have a SQLite filename extension")
    if output.exists():
        if not replace:
            raise FileExistsError("output exists; use --replace to rebuild it")
        with sqlite3.connect(output.resolve().as_uri() + "?mode=ro", uri=True) as old:
            if old.execute("PRAGMA application_id").fetchone() != (1112688974,):
                raise ValueError("refusing to replace a database not built by this indexer")
    fd, tmp = tempfile.mkstemp(prefix=".brain-index-", dir=output.parent)
    os.close(fd)
    counts = dict(documents=0, sections=0, needs_ocr=0, errors=0)
    try:
        db = sqlite3.connect(tmp)
        try:
            with db:
                db.executescript("PRAGMA application_id=1112688974; PRAGMA foreign_keys=ON;" + SCHEMA)
                for folder, dirs, files in os.walk(source, followlinks=False):
                    dirs[:] = sorted(x for x in dirs if x.casefold() not in {"generated", ".git"} and not (Path(folder)/x).is_symlink() and not getattr(Path(folder)/x,"is_junction",lambda:False)())
                    for name in sorted(files):
                        path=Path(folder)/name
                        suffix=path.suffix.lower()
                        if suffix not in SUPPORTED or path.is_symlink() or not path.is_file():
                            continue
                        key = path.relative_to(source).as_posix()
                        digest, detail, rows = None, "", []
                        try:
                            data = path.read_bytes()
                            digest = hashlib.sha256(data).hexdigest()
                            rows = extract(data,suffix)
                            status = "needs_ocr" if any(r[2] for r in rows) else "indexed" if any(r[1].strip() for r in rows) else "empty"
                        except Exception as exc:
                            status, detail = "error", type(exc).__name__
                            counts["errors"] += 1
                        counts["documents"] += 1
                        db.execute("INSERT INTO documents VALUES (?,?,?,?)",(key,digest,status,detail))
                        for i,(location,body,ocr) in enumerate(rows,1):
                            counts["sections"] += 1
                            counts["needs_ocr"] += int(ocr)
                            db.execute("INSERT INTO sections VALUES (?,?,?,?,?)",(key,i,location,body,int(ocr)))
                            if body.strip():
                                db.execute("INSERT INTO fulltext VALUES (?,?,?)",(key,location,body))
        finally:
            db.close()
        if replace:
            os.replace(tmp,output)
        else:
            os.link(tmp,output)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return counts

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source",type=Path)
    ap.add_argument("output",type=Path)
    ap.add_argument("--replace",action="store_true")
    args=ap.parse_args()
    try:
        counts=build(args.source,args.output,args.replace)
    except (ValueError,OSError,sqlite3.Error) as exc:
        ap.exit(1,f"indexer: {exc}\n")
    print(json.dumps(counts))
    return 2 if counts["errors"] else 0

if __name__=="__main__":
    raise SystemExit(main())
