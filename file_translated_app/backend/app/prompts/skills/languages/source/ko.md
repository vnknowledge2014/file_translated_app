# Source Language Profile: Korean (`ko`)

## 1. SOV Clause Architecture, Long Left-Branching Modifiers & Zero Subjects
- Korean places the main predicate at the very end of the sentence (`SOV`) and stacks long relative/participial modifier clauses (`~하는 / ~된 / ~기 위한`) before head nouns. Restructure into natural {{TARGET_LANG}} clause order from the main predicate outward rather than translating left-to-right stiffly.
- Infer omitted subjects (`당사`, `귀사`, `사용자`, `시스템`) from honorific suffixes (`-(으)시-`), speech levels (`합쇼체` / `해요체` / `해라체`), and discourse context.

## 2. Sino-Korean Compounds (`한자어`), Konglish & IT Loanwords
- **Dense Noun Stacks:** Unpack unspaced Sino-Korean technical noun clusters (`사용자권한관리`, `자동결재선지정`, `일괄등록처리`) by identifying each constituent morpheme accurately.
- **Passive/Causative Suffixes (`~되다`, `~시키다`, `~해지다`) & Translationese:** Korean specs often overuse `~에 의해 수행되다` or `~이 가능하다`. Convert into crisp, idiomatic {{TARGET_LANG}} active verbs or modal verbs (*can*, *supports*) rather than wordy passives.
- **Konglish / Enterprise Terms:** Decode Korean-specific loanword usages accurately: `형상관리` (configuration/version control), `고도화` (system enhancement/modernization, NOT *"altitude increase"*), `현업` (business user / operations team), `매뉴얼` (user guide), `아이디` (user ID / username), `포털` (portal).

## 3. Speech Levels, Scale Units & Punctuation
- Map formal deferential endings (`-습니다/-입니다`, `-하시기 바랍니다`) and administrative nominal endings (`~함`, `~음`, `~건` in bullet specs and tables) into matching {{TARGET_LANG}} prose vs. compact table microcopy.
- **Myriad Scale (`만 / 억 / 조`):** Convert `만` (`10,000`), `억` (`100,000,000`), and `조` (`10^12`) with exact arithmetic precision into {{TARGET_LANG}} numbers.
- Normalize Korean middle dots (`ㆍ` / `·`), brackets (`「」`, `『』`, `【】`), and wave dashes (`~`) to native {{TARGET_LANG}} conventions.
