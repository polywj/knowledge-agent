---
name: ingest
description: Convert materials to Markdown, analyze generated page images when possible, verify conversion quality, and record provenance.
whenToUse: Load before converting any material — run the one-step converter, delegate image analysis, insert analysis blocks.
---

# Ingest

Source files live under `materials/`; Markdown outputs mirror under `md/` with `materials/` dropped (`materials/books/Foo/bar.pdf` -> `md/books/Foo/bar.md`). Scripts live in `tools/`. `<rel_dir>` is the path under `materials/` (or `.` for files directly in `materials/`).

1. **Discover & Classify Files:** Scan `materials/` recursively for convertible files or follow user scope instructions. Unless force re-ingest is requested, classify each file against `md/<rel_dir>/<name>.md` (using converter type `markitdown` for CLI conversions):
  - **Complete:** Matching source SHA-256 and converter type in provenance, finalized image-analysis model (not `pending`), and—when page images apply—matching page count in provenance, every `pNN.png` present with an analysis paragraph under it in `## Page images and analysis`, and model not `none`. Skip.
  - **Corrupt / Stale:** Missing Markdown or mismatched provenance/hash -> re-convert from scratch. If provenance matches but gallery/images are incomplete -> re-convert and analyze regenerated images.
  - **Partial:** Valid provenance and intact images, but model is `pending` or some pages lack analysis or a recorded model -> keep valid analyses, mark missing/model-less pages pending, and resume at Step 3 (if images remain) or Step 5 (if complete or no images).
2. **Convert to Markdown:** Run from workspace root using `.venv\Scripts\python.exe` in PowerShell (quote paths with spaces/special chars; adapt shell/Python path on other OSes). Scripts take an optional positional `[output.md]` (not `-o`) and default to `md/<rel_dir>/<name>.md`. PDF/PPT/DOC re-conversion wipes existing Markdown and old page images; if it fails, prior Markdown is lost and rendered images may be partial.
  - **Conversion Failure (Hard Stop):** Capture `$LASTEXITCODE` immediately after each converter command (including `markitdown.exe`) in PowerShell before running anything else. If start fails, exit code is nonzero, or expected Markdown is missing, **STOP the ingestion run immediately**: report source, command, exit code (if available), and error without updating provenance, running Steps 3–6, or marking complete—even if a prior output remains.
  - **PDF:** `& .venv\Scripts\python.exe tools\pdf_to_md.py "materials\<rel_dir>\<file.pdf>"` (MarkItDown text + PyMuPDF 150 dpi `pNN.png` in `md/<rel_dir>/<name>_media/`, `## Page images and analysis` gallery, provenance header; no PowerPoint needed).
  - **PPTX / PPT:** `& .venv\Scripts\python.exe tools\pptx_to_md.py "materials\<rel_dir>\<file.pptx|ppt>"` (Windows + desktop PowerPoint). Exports all slides including hidden via COM -> PDF -> PyMuPDF 150 dpi; MarkItDown includes hidden slide text without hidden markers. Map `pNN.png` to slide `N` only when PDF page count equals slide count; otherwise label as `PDF page N` and state slide mapping/omissions are unknown.
  - **DOCX / DOC:** `& .venv\Scripts\python.exe tools\docx_to_md.py "materials\<rel_dir>\<file.docx|doc>"` (Windows + desktop Word). Word COM -> PDF -> PyMuPDF (`pNN.png` = Word page `N`); inline images become `![Picture N]` placeholders.
  - **Other formats:** Ensure `md\<rel_dir>` exists (`New-Item -ItemType Directory -Force -Path "md\<rel_dir>" | Out-Null`), run `& .venv\Scripts\markitdown.exe "materials\<rel_dir>\<file>" -o "md\<rel_dir>\<name>.md"` (or platform equivalent), and prepend a `> **Provenance**` block (`Source: <rel_dir>/<file>`, `Source SHA-256`, `Converter: markitdown`, `Image analysis model: pending`) only after success. Note format/conversion caveats without assuming page images exist.
  - *Gate:* If `pNN.png` files exist in `md/<rel_dir>/<name>_media/`, go to Step 3 and require 100% analysis before Steps 5–6. Otherwise skip to Step 5.
3. **Select Vision Route (Hard Stop):** Call `list_subagent_models`. Prefer `deepseek-flash` if image-capable; else pick another image-capable route. If none exists, **STOP immediately**, list unanalyzed `pNN.png` paths, state that an image-capable route is required, and skip Steps 4–6.
4. **Analyze Page Images (Hard Stop):** Dispatch vision subagents in batches (e.g., 5–10 pages) for pending `pNN.png` files, preserving valid existing analyses.
  - Instruct subagents to stop immediately if `read_image` fails—never guess.
  - Describe only visible content: topic, figures (axes, curves, blocks, legible values), tables, key equations, and takeaways; flag illegible areas.
  - Place each analysis as a plain paragraph separated by a blank line right after its image link under `## Page images and analysis`.
  - On any `read_image` failure or incomplete coverage, **STOP immediately**: report failed/unanalyzed paths and errors, keep completed page analyses without finalizing, and skip Steps 5–6.
5. **Quality Check:** Run after Step 2 (no images) or after all images are analyzed in Step 4. Skim source vs. Markdown for broken math, mangled tables, reading-order errors, or dropped content; record remaining losses as caveats.
6. **Finalize Provenance:** For every conversion, ensure a provenance header/block exists and set materials-relative source (`<rel_dir>/<file>`), source SHA-256, converter name (`markitdown` for other formats), caveats, and `Image analysis model` once: use actual model name(s) when images were analyzed (including prior partial runs), or `none` when no images were generated.
