"""Build a local document-text SQLite index. No query server or network calls."""
import argparse
import hashlib
from io import BytesIO
import json
import math
import struct
import os
from pathlib import Path
import sqlite3
import tempfile

from pdf_text import pdf_search_pages

IMAGES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
SUPPORTED = {".pdf", ".docx", ".xlsx", ".pptx", ".txt", ".md", ".eml", ".msg"} | IMAGES
SCHEMA = """
PRAGMA user_version=2;
CREATE TABLE documents (path TEXT PRIMARY KEY, sha256 TEXT, status TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE sections (path TEXT NOT NULL REFERENCES documents(path), section INTEGER NOT NULL,
    location TEXT NOT NULL, text TEXT NOT NULL, needs_ocr INTEGER NOT NULL,
    PRIMARY KEY(path, section));
CREATE VIRTUAL TABLE fulltext USING fts5(path UNINDEXED, location UNINDEXED, text, tokenize='unicode61');
"""

def ocr_sections(data, suffix, rows, engine):
    from local_ocr import Document
    from pdf_text import _with_joined
    doc = Document(data, suffix, engine.max_dimension if engine else 2500)
    try:
        if rows is None:
            rows = [(f"page:{n}", "", True) for n in range(1, doc.pages+1)]
        if engine is None:
            return rows
        result = []
        for n, (locator, native, pending) in enumerate(rows, 1):
            if pending:
                try:
                    known = {line.strip().casefold() for line in native.splitlines()}
                    lines = []
                    for image in doc.tiles(n):
                        try:
                            found = engine.recognize(image)
                        finally:
                            image.close()
                        for line in found.splitlines():
                            key = line.strip().casefold()
                            if key and key not in known:
                                lines.append(line.strip())
                                known.add(key)
                    if lines:
                        native = "\n".join(filter(None, (native, _with_joined("\n".join(lines)))))
                        pending = False
                except Exception:
                    # Retain embedded text and mark OCR as outstanding.
                    pending = True
            result.append((locator, native, pending))
        return result
    finally:
        doc.close()

def extract(data, suffix, ocr=None):
    if suffix in IMAGES:
        return ocr_sections(data, suffix, None, ocr)
    if suffix in {".eml", ".msg"}:
        from mail_text import mail_pages
        return [("message", mail_pages(data, suffix)[0]["text"], False)]
    if suffix == ".pdf":
        pages, missing = pdf_search_pages(data)
        unrecognized = set(missing)
        rows = [(f"page:{i}", body, i in unrecognized) for i, body in enumerate(pages, 1)]
        return ocr_sections(data, suffix, rows, ocr) if ocr and missing else rows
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

def init_vectors(db, embedder):
    import sqlite_vec
    if embedder.dims != 384:
        raise ValueError("Unexpected E5 embedding dimension")
    db.enable_load_extension(True)
    try:
        sqlite_vec.load(db)
    finally:
        db.enable_load_extension(False)
    db.executescript("""
        CREATE TABLE embedding_model (model_id TEXT NOT NULL, dimensions INTEGER NOT NULL);
        CREATE TABLE embeddings (
            id INTEGER PRIMARY KEY, path TEXT NOT NULL, section INTEGER NOT NULL,
            chunk INTEGER NOT NULL, text TEXT NOT NULL, embedding BLOB NOT NULL,
            FOREIGN KEY(path,section) REFERENCES sections(path,section),
            UNIQUE(path,section,chunk));
        CREATE VIRTUAL TABLE vector_index USING vec0(embedding float[384] distance_metric=cosine);
    """)
    db.execute("INSERT INTO embedding_model VALUES (?,?)", (embedder.model_id, embedder.dims))

def insert_vectors(db, embedder, key, section, text):
    from embeddings import chunk_page
    chunks = chunk_page(text)
    for start in range(0,len(chunks),16):
        batch = chunks[start:start+16]
        vectors = embedder.embed_passages(batch)
        if len(vectors) != len(batch):
            raise ValueError("Unexpected embedding count")
        for n,(chunk, vector) in enumerate(zip(batch,vectors),start):
            if len(vector) != 384 or not all(math.isfinite(x) for x in vector):
                raise ValueError("Invalid embedding")
            blob = struct.pack("<384f",*vector)
            rowid = db.execute("INSERT INTO embeddings(path,section,chunk,text,embedding) VALUES (?,?,?,?,?)",
                               (key,section,n,chunk,blob)).lastrowid
            db.execute("INSERT INTO vector_index(rowid,embedding) VALUES (?,?)", (rowid,blob))
    return len(chunks)

def build(source, output, replace=False, *, embedder=None, ocr=None):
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
    counts = dict(documents=0, sections=0, needs_ocr=0, errors=0, vectors=0)
    try:
        db = sqlite3.connect(tmp)
        try:
            with db:
                db.executescript("PRAGMA application_id=1112688974; PRAGMA foreign_keys=ON;" + SCHEMA)
                if embedder:
                    init_vectors(db, embedder)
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
                            rows = extract(data,suffix,ocr)
                            status = "needs_ocr" if any(r[2] for r in rows) else "indexed" if any(r[1].strip() for r in rows) else "empty"
                        except Exception as exc:
                            status, detail = "error", type(exc).__name__
                            counts["errors"] += 1
                        counts["documents"] += 1
                        db.execute("INSERT INTO documents VALUES (?,?,?,?)",(key,digest,status,detail))
                        for i,(location,body,needs_ocr) in enumerate(rows,1):
                            counts["sections"] += 1
                            counts["needs_ocr"] += int(needs_ocr)
                            db.execute("INSERT INTO sections VALUES (?,?,?,?,?)",(key,i,location,body,int(needs_ocr)))
                            if body.strip():
                                db.execute("INSERT INTO fulltext VALUES (?,?,?)",(key,location,body))
                                if embedder:
                                    counts["vectors"] += insert_vectors(db,embedder,key,i,body)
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
    ap.add_argument("--model-dir",type=Path,help="Verified local E5 model and tokenizer directory")
    ap.add_argument("--ocr",choices=("windows","tesseract"),help="Run the selected local OCR engine")
    ap.add_argument("--ocr-lang",default="eng",help="Tesseract language list, e.g. kor+eng")
    args=ap.parse_args()
    try:
        embedder = None
        if args.model_dir:
            from embeddings import load_embedder
            embedder = load_embedder(args.model_dir)
        ocr = None
        if args.ocr:
            from local_ocr import TesseractEngine, WindowsEngine
            ocr = WindowsEngine() if args.ocr == "windows" else TesseractEngine(args.ocr_lang)
        counts=build(args.source,args.output,args.replace,embedder=embedder,ocr=ocr)
    except (ValueError,OSError,sqlite3.Error,ImportError,RuntimeError) as exc:
        ap.exit(1,f"indexer: {exc}\n")
    print(json.dumps(counts))
    return 2 if counts["errors"] else 0

if __name__=="__main__":
    raise SystemExit(main())
