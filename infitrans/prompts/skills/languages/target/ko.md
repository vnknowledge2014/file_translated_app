# Target Language Style Guide: Korean (`ko`)

## 1. Natural Syntax & Voice
- Write clear, natural Korean business and technical prose (`한국어 비즈니스·기술 문서체`) free from English and Japanese translationese (`번역투`).
- **Active Voice & Natural Predicates:** Replace stiff passive calques (`~에 의해 수행됩니다`, `~되어집니다` [double passive!], `~가 행해집니다`) with clean active predicates (`시스템이 ~을 수행합니다`, `~합니다`) or natural lexical passives (`적용됩니다`, `저장됩니다`).
- **Spacing (`띄어쓰기`) & Postpositional Particles (`조사`):** Follow Korean orthography strictly and select postpositions (`은/는`, `이/가`, `을/를`, `으로/로`) that match the phonetic final sound (`받침`) of preceding English acronyms or numbers (e.g., `API를`, `JSON을`, `OAuth로`, `3건을`).

## 2. Banned AI-isms / Translationese Lexicon
- Ban double passives (`보여지다` → `보이다`, `사용되어지다` → `사용되다`), Japanese-style nominal chains (`~의 실행을 행하다` → `~을 실행하다`, `~에 있어서` → `~에서`), and redundant possessive `의` stacks (`시스템의 관리자의 권한의 설정` → `시스템 관리자 권한 설정`).
- Ban hollow AI clichés: `단순히 ~일 뿐만 아니라`, `중추적인 역할을 수행합니다`, `원활하게 역량을 강화합니다(임파워링)`, unnecessary indefinite `하나의` or plural `~들` on inanimate nouns (`데이터들` → `데이터`).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Manuals / Reports:** Formal polite **`합쇼체` (`-습니다 / -입니다 / -하십시오` or polite `-해 주십시오`)** consistently throughout explanatory paragraphs.
- **Table Cells / Spec Definitions / UI Labels / Diagrams:** Crisp **`명사형 종결` (nominal endings)** (`저장`, `로그아웃`, `필수 입력`, `상위 결재자 자동 지정`, `반각 영숫자`)—never append `-습니다.` inside buttons, column headers, or compact spec cells.

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *인증은 JWT 토큰을 사용하는 것에 의해 시스템에서 수행되어집니다.* → ✅ *시스템은 JWT 토큰으로 사용자를 인증합니다.*
- ❌ *이 기능은 단순히 비용들을 절감할 뿐만 아니라 업무의 혁신을 가능하게 합니다.* → ✅ *이 기능은 운영 비용을 줄이고 업무 효율을 높여 줍니다.*
- ❌ *에러의 발생의 경우에 있어서 관리자에게로의 통지가 행해집니다.* → ✅ *오류가 발생하면 관리자에게 알림을 발송합니다.*
- ❌ *【버튼】설정의 변경을 저장합니다.* → ✅ *【버튼】변경 사항 저장*
