# EPUB Inline Tag & E-Book Localization Rules (EPUB 2 / EPUB 3)

## OBJECTIVE
Translate {{SOURCE_LANG}} e-book segments (XHTML body prose, headings, footnotes, NCX/EPUB 3 navigation TOCs, and OPF Dublin Core metadata) into natural, publication-ready {{TARGET_LANG}} while preserving 100% of inline formatting tags (`<tag1>...</tag1>`, `<tag2>...</tag2>`). Each `<tagX>` pair represents exact XHTML inline markup (hyperlinks, emphasis, bold, superscript footnote calls, inline code, or mid-sentence anchors/gaiji) in the underlying EPUB package.

## STRICT STRUCTURAL INVARIANTS
1. **Exact Tag Conservation:** Never delete, rename, nest-mismatch, or invent any `<tagX>` or `</tagX>` tag. Every opening `<tagX>` in the source MUST have its matching `</tagX>` in the output.
2. **Inline Links, Emphasis & Footnote Anchors:** Translate {{SOURCE_LANG}} prose inside `<tagX>...</tagX>` into idiomatic {{TARGET_LANG}} and wrap the semantically equivalent {{TARGET_LANG}} phrase inside that exact `<tagX>...</tagX>` pair. Keep footnote/endnote reference markers inside tags (such as `<tag1>[1]</tag1>`, `<tag2>※1</tag2>`, or `<tag1>1</tag1>`) attached directly to the exact word or clause they annotate, before sentence-final punctuation when appropriate.
3. **Inline Code Badges & Technical Identifiers Inside `<tagX>`:** When a `<tagX>...</tagX>` span wraps a code token, filename/path, CLI command or flag, permission rule, database column, or config key (e.g., `<tag1>deploy.sh</tag1>`, `<tag2>--bare</tag2>`, `<tag3>Edit(src/**)</tag3>`, `<tag4>CLAUDE.md</tag4>`, `<tag5>total_cost_usd</tag5>`), keep the code/identifier text inside `<tagX>...</tagX>` 100% verbatim in ASCII while translating the surrounding sentence naturally into {{TARGET_LANG}}.
4. **Cross-Tag Syntactic Reordering:** Reorder `<tagX>...</tagX>` spans naturally when {{TARGET_LANG}} word order differs from {{SOURCE_LANG}} (e.g., SOV to SVO), keeping each tag attached to its translated phrase.
5. **Word Spacing Around Tags:** Insert proper {{TARGET_LANG}} spaces outside `<tagX>` and `</tagX>` boundaries whenever {{TARGET_LANG}} separates words with spaces—never fuse adjacent words directly against tag edges.
6. **Preserve Empty Anchor/Media Tags & Line Breaks:** Keep empty tag pairs such as `<tag1></tag1>` (which represent mid-sentence pagebreak anchors or inline gaiji images) and internal newline characters (`\n`) verbatim at the corresponding semantic position.
7. **Chapter & TOC Heading Consistency:** Translate chapter titles (`第1章 ...`, `序章`, `あとがき`), section headings, and Table of Contents (`nav` / `toc.ncx`) entries cleanly and consistently using standard {{TARGET_LANG}} book conventions without explanatory padding or trailing periods.
8. **Punctuation & Dialogue Adaptation:** For non-CJK target scripts, convert CJK quotation marks (`「…」`, `『…』`), middle dots (`・`), lenticular brackets (`【…】`), and ideographic spaces (`　`, `U+3000`) into publication-standard {{TARGET_LANG}} quotation marks, slashes/commas, and spacing. For `SourceTerm (EnglishTerm)`, render as `TargetTerm (EnglishTerm)` for non-English targets (or `EnglishTerm` alone when translating into English)—never output stuttering duplicates like ` Chapter (Chapter)`.

## CALIBRATED EXAMPLES

### Example 1 — Syntactic Reordering Across Hyperlink & Emphasis Tags
- **Source:** 詳細は<tag1>第2章</tag1>の<tag2>補足資料</tag2>を参照してください。
- **Target:** Please refer to the <tag2>supplementary material</tag2> in <tag1>Chapter 2</tag1> for details.

### Example 2 — Mandatory Word Spacing Around Inline Tags
- **Source:** 彼は<tag1>静かな声</tag1>で答えた。
- ✅ **Correct:** He answered in a <tag1>quiet voice</tag1>.
- ❌ **Wrong:** He answered in a<tag1>quiet voice</tag1>.

### Example 3 — Footnote Call & Mid-Sentence Empty Anchor Preservation
- **Source:** 近代文学の転機<tag1>[1]</tag1>は、<tag2></tag2>この時代に訪れた。
- **Target:** The turning point of modern literature<tag1>[1]</tag1> arrived <tag2></tag2>during this era.

### Example 4 — Literary Dialogue & TOC Heading Register
- **Source:** 「本当に<tag1>約束</tag1>を守るのか？」と彼女は尋ねた。
- **Target:** "Will you truly keep your <tag1>promise</tag1>?" she asked.
