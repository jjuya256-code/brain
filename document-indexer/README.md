# WIKIpdf document indexer

A standalone local command for extracting document text and building a SQLite
FTS5 index. No UI, search command, account, cloud inference, or wiki generation. Model files are supplied separately; indexing itself runs locally.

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
  CAD glyphs is also indexed in joined form. Use optional OCR below for scans, mixed pages and common image files.
- DOCX: document paragraphs and table text. XLSX: per-sheet cached cell values.
  PPTX: per-slide text and tables. TXT and Markdown: UTF-8. Layout, embedded
  images inside Office files and legacy Office are not handled.
- EML and Outlook MSG: subject, addresses, date, plain text and attachment names. Attachment contents are not indexed; compressed-RTF-only MSG bodies may not be available. Remote content is not fetched.
- SQLite tables: `documents` (relative path, SHA-256, status and error type),
  `sections` (relative path, section, locator, text, OCR flag), and `fulltext`
  (Unicode FTS5 index). This is not the WIKIpdf app's internal database format.
- Exit codes: 0 indexed, 2 index created with unreadable files recorded, 1 fatal
  error. Blank and OCR-needed sections are tracked separately from parse errors.

## Optional E5 vector indexing and OCR

Install extras: `python -m pip install -r requirements-embeddings.txt`.
Download the two files from [embedding-model.json](embedding-model.json) to a
local model directory using the manifest filenames. The manifest pins the MIT
Multilingual E5 Small INT8 model revision and SHA-256 of each file. No automatic
download or model binaries are included. Supply `--model-dir` to index 384-element
E5 vectors as well as FTS5. The output has section/chunk provenance and a
SQLite-vec cosine index (`vector_index`); a future reader must load SQLite-vec.

For Windows OCR use `python -m pip install -r requirements-windows-ocr.txt`
and add a Windows OCR language in Settings. Use `--ocr windows`. Alternatively,
install Tesseract separately and use `--ocr tesseract --ocr-lang eng` (or
`kor+eng` after installing Korean data). If OCR is omitted or no text is
recognized, the affected pages remain flagged `needs_ocr`.

Example with all features on Windows:
```console
python indexer.py "C:/Docs" "C:/Indexes/docs.sqlite3" --model-dir "C:/Models/e5" --ocr windows
```

PDF, mail, OCR rendering, and E5 code adapted from WIKIpdf / Drawing-Wiki snapshot `13d44e5`;
the folder reader and schema are standalone. No original documents, private app
settings, or generated databases are included. Test fixtures are generated in a
temporary folder by `test_indexer.py` (requires reportlab for tests only).

```console
python -m pip install reportlab -r requirements-embeddings.txt
python -m unittest -v
```
