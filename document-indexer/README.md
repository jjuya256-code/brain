# WIKIpdf document indexer

A standalone local command for extracting document text and building a SQLite
FTS5 index. No UI, search command, AI, account, network requests, or wiki generation.

## Run

Python 3.11+ with SQLite FTS5; run from this directory:

```console
python -m pip install -r requirements.txt
python indexer.py "path/to/documents" "path/to/index.sqlite3"
```

The output must be outside the input directory. Use `--replace` to rebuild an
index previously created by this tool. The input files are read-only to this tool.
Keep the output private: it contains extracted text and relative filenames.

- PDF: physical page, PDFium with pypdf fallback. Text split into individual
  CAD glyphs is also indexed in joined form. Pages flagged for OCR are recorded;
  OCR is not run by this standalone tool.
- DOCX: document paragraphs and table text. XLSX: per-sheet cached cell values.
  PPTX: per-slide text and tables. TXT and Markdown: UTF-8. Layout, embedded
  images, legacy Office, and mail are not handled.
- SQLite tables: `documents` (relative path, SHA-256, status and error type),
  `sections` (relative path, section, locator, text, OCR flag), and `fulltext`
  (Unicode FTS5 index). This is not the WIKIpdf app's internal database format.
- Exit codes: 0 indexed, 2 index created with unreadable files recorded, 1 fatal
  error. Blank and OCR-needed sections are tracked separately from parse errors.

PDF extraction adapted from WIKIpdf / Drawing-Wiki snapshot `13d44e5`;
the folder reader and schema are standalone. No original documents, private app
settings, or generated databases are included. Test fixtures are generated in a
temporary folder by `test_indexer.py` (requires reportlab for tests only).

```console
python -m pip install reportlab
python -m unittest -v
```
