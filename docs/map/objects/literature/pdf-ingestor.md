---
type: object
cluster: literature
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/literature/pdf_ingestor.py
---

# PDF ingestion (user-uploaded papers)

`berb/literature/pdf_ingestor.py`, `ingest_pdfs` turns uploaded PDFs into candidate rows for stage 4. Uploaded papers are "tier 0": they are always added to the candidates.

## Why this shape

Three tiers, so a missing LLM does not block ingestion: PDF metadata, then text heuristics for title, author and abstract, then LLM extraction only if the title or abstract is still empty; the last resort is the filename as the title. Each PDF is isolated: a bad file is logged and skipped.

## Shape

- Row keys match `candidates.jsonl`, with `source: "upload"`, `year: 0`, `venue: "Uploaded PDF"`, `is_uploaded: true`, and the local path as `url`.
- `cite_key` is the surname, the CURRENT year and the first title word, not the paper's year (`pdf_to_paper`), so it differs from the rule in [[paper-model]].
- Because `year` is 0 and there is no citation count, an uploaded paper is invisible to year filters and ranks last wherever citations matter.
- Fed from `research.uploaded_file_paths`, set by `berb run`, `berb literature` and the server (`berb/server/routes/pipeline.py`, `start_pipeline`).

## Connected to

- **joins:** [[literature-stages]] (stage 4 adds the rows, skipping a title already present).
- **looks-like-but-is-not:** `berb/literature/full_text.py` (parked), and the separate extractor `berb/web/pdf_extractor.py`.

## If you change this

- **Hits:** the stage 4 row format; `tests/test_berb_pdf_ingestor.py`.
- **Does not hit:** `references.bib`, when the academic search returned BibTeX. Uploaded rows then get no entry, and stage 17 offers the draft only papers that have one, so an uploaded paper is not citable. Only when the search returned no BibTeX does stage 4 write entries for them.

## See

- Source: `berb/literature/pdf_ingestor.py`
