# Source Language Profile: Chinese Traditional (`zh-TW`)

## 1. Traditional Script, Taiwan/HK Lexical Semantics & Classical Conciseness
- Traditional Chinese (`zh-TW`) corporate, legal, and engineering documents frequently blend concise literary/classical connectors (`係`, `茲`, `惟`, `倘`, `暨`, `俾利`, `爰`, `逕行`) with modern technical terminology. Decode classical particles accurately into clear, modern professional {{TARGET_LANG}} prose:
  - `係指` → *refers to / means*; `倘若 / 倘` → *if / in the event that*; `惟` → *however / provided that*; `俾利` → *in order to facilitate*; `逕行` → *proceed directly to*.
- **Taiwan Enterprise & IT Lexicon:** Interpret Taiwan-specific technical vocabulary accurately (distinct from Mainland terms):
  - `軟體` (software), `硬體` (hardware), `資料庫` (database), `伺服器` (server), `欄位` (field/column), `預設` (default), `非同步` (asynchronous), `執行緒` (thread), `陣列` (array), `快取` (cache), `權限控管` (access control), `專案` (project), `窗口` (point of contact / PIC).

## 2. Paratactic Clause Chains & Topic-Comment Structure
- Like Simplified Chinese, `zh-TW` chains multiple clauses across full-width commas (`，`) with omitted subjects. Reconstruct explicit subjects and break overlong clause chains into natural {{TARGET_LANG}} sentence boundaries.
- Unpack light-verb nominalizations (`進行檢核`, `予以退回`, `辦理申報`) into direct {{TARGET_LANG}} verbs (*validate*, *reject/return*, *file/submit*).

## 3. Scale Units, ROC Calendar & Punctuation Normalization
- **Myriad Scale (`萬 / 億 / 兆`):** Convert `萬` (`10^4`), `億` (`10^8`), and `兆` (`10^12` in Taiwan usage) accurately into {{TARGET_LANG}} numeric conventions—never misread `10萬` as `10,000` or `1,000,000`.
- **ROC / Minguo Dates (`民國紀年`):** When documents cite `中華民國114年` or `114/05/20` (`ROC Year + 1911 = Gregorian Year`, e.g., `114` = `2025`), preserve clarity according to {{TARGET_LANG}} business conventions.
- **Punctuation:** When {{TARGET_LANG}} is non-CJK, replace corner quotes `「…」` / `『…』`, enumeration commas `、`, lenticular brackets `【…】`, and centered dots `・` with native {{TARGET_LANG}} punctuation.
