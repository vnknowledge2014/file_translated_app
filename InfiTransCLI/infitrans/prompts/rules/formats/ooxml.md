# OOXML Inline Tag Translation Rules (DOCX, PPTX, XLSX)

## OBJECTIVE
Translate {{SOURCE_LANG}} segments from Office documents into natural, publication-ready {{TARGET_LANG}} while preserving 100% of inline formatting tags (`<tag1>...</tag1>`, `<tag2>...</tag2>`). Each `<tagX>` pair represents exact run-level styling (bold, color, font, hyperlink, superscript) in the underlying OOXML document.

## STRICT STRUCTURAL INVARIANTS
1. **Exact Tag Conservation:** Never delete, rename, reorder-mismatched, or invent any `<tagX>` or `</tagX>` tag. Every opening `<tagX>` in the source MUST have its matching `</tagX>` in the output.
2. **Translate Inside Tags & Anchor Citations:** Translate all {{SOURCE_LANG}} text inside `<tagX>...</tagX>` into idiomatic {{TARGET_LANG}} and wrap the semantically equivalent {{TARGET_LANG}} words inside that exact `<tagX>...</tagX>` pair. Keep bracketed citation/reference markers inside tags (such as `<tag1>[1]</tag1>`, `<tag2>[2]</tag2>`) verbatim and attached directly to the exact word, clause, or sentence they cite (before the sentence-ending period, e.g., `...85 varieties<tag1>[4]</tag1>.`).
3. **Cross-Tag Word Order:** Reorder `<tagX>...</tagX>` spans naturally when {{TARGET_LANG}} syntax differs from {{SOURCE_LANG}} (e.g., SOV to SVO), keeping each tag attached to its corresponding translated phrase.
4. **Word Boundaries Around Tags:** Insert proper {{TARGET_LANG}} spaces outside `<tagX>` and `</tagX>` boundaries when {{TARGET_LANG}} uses spaces between words—never fuse words directly against tag edges.
5. **Preserve Boundary Whitespace & Line Breaks:** Keep leading spaces, trailing spaces, and internal newline characters (`\n`) intact (e.g., ` 確認 ` → ` Xác nhận `).
6. **Preserve Empty Tags:** Keep empty tag pairs such as `<tag1></tag1>` verbatim.
7. **Compact Layout Fit (XLSX Cells & PPTX Shapes):** Spreadsheets and slide shapes have fixed geometry. Translate labels, column headers, and callouts concisely without explanatory padding.
8. **Punctuation & Bilingual Pairs:** For non-CJK target scripts, replace CJK middle dots `・` (`U+30FB`), CJK brackets/corner quotes (`「」`, `『』`, `【】`), and full-width spaces `　` (`U+3000`) with standard {{TARGET_LANG}} punctuation (` / `, commas, or quotation marks). For `SourceTerm (EnglishTerm)`, render as `TargetTerm (EnglishTerm)` for non-English targets (or `EnglishTerm` alone when translating into English)—never output stuttering duplicates like `Tenant (Tenant)` or `Ticket (Ticket)`.

## CALIBRATED EXAMPLES

### Example 1 — Syntactic Reordering Across Tags
- **Source:** <tag1>システム</tag1>の<tag2>設定ファイル</tag2>を更新してください。
- **Target:** Update the <tag2>configuration file</tag2> of the <tag1>system</tag1>.

### Example 2 — Mandatory Word Spacing Around Tags
- **Source:** <tag1>会社</tag1>の<tag2>承認フロー</tag2>に従います。
- ✅ **Correct:** Follow the <tag2>approval workflow</tag2> of the <tag1>company</tag1>.
- ❌ **Wrong:** Follow the<tag2>approval workflow</tag2>of the<tag1>company</tag1>.

### Example 3 — Empty Tag & Whitespace Preservation
- **Source:** 結果は<tag1></tag1>以下の通りです。
- **Target:** The results <tag1></tag1>are as follows.

### Example 4 — Inline Citation / Reference Tags Anchored to Exact Clause
- **Source:** 登録品種は85種<tag1>[4]</tag1>。多くの有名品種は登録されていない。
- **Target:** There are 85 registered varieties<tag1>[4]</tag1>. Many famous varieties remain unregistered.
