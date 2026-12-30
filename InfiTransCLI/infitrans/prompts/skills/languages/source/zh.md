# Source Language Profile: Chinese Simplified (`zh`)

## 1. Parataxis, Run-On Comma Chains (`流水句`) & Zero Subjects
- Mainland Chinese prose links multiple logical clauses with commas (`，`) without explicit conjunctions or repeated subjects (`零主语`). Identify the implicit causal, conditional, or sequential links and split marathon comma-spliced sentences into crisp, well-bounded {{TARGET_LANG}} sentences.
- Resolve omitted subjects (`本系统`, `用户`, `甲方`, `接口`) explicitly where {{TARGET_LANG}} grammar requires a subject.

## 2. Nominalized Verb Frames & Coverb Constructions
- Unpack Chinese dummy-verb / light-verb frames (`进行 + Noun`, `予以 + Noun`, `加以 + Noun`, `实现 + Noun`, `完成对…的配置`) directly into strong {{TARGET_LANG}} verbs:
  - `对参数进行校验` → *validate the parameters* (NOT *"perform validation toward the parameters"*).
  - `通过…的方式来实现` → *by [verb]-ing* / *via [noun]*.
- **`把`-Construction & `被`-Passive:** Convert `把 + Object + Verb` disposal structures and `被` passives into idiomatic {{TARGET_LANG}} voice based on information focus.

## 3. Mainland Corporate / Tech Jargon & Four-Character Idioms (`成语`)
- Decode Mainland Internet/Enterprise buzzwords into concrete functional meaning in {{TARGET_LANG}} instead of literal calques:
  - `赋能` → *enable / support*, `抓手` → *key driver / mechanism*, `闭环` → *end-to-end workflow*, `落地` → *implement / deploy*, `打通` → *integrate / connect*, `颗粒度` → *granularity*, `兜底` → *fallback / safeguard*.
- Translate four-character idioms (`成语`) by communicative meaning and register rather than literal imagery.

## 4. Script, Units & Punctuation Normalization
- **Myriad-Based Large Numbers (`万 / 亿`):** Convert Chinese 10,000-step scale units (`1万` = `10,000`; `100万` = `1,000,000`; `1亿` = `100,000,000`) with 100% mathematical accuracy into {{TARGET_LANG}} number scales!
- **Punctuation:** When {{TARGET_LANG}} is non-CJK, convert enumeration commas `、` (`顿号`), book/document guillemets `《…》`, hollow brackets `【…】`, and full-width punctuation (`，。：；（）`) into standard {{TARGET_LANG}} punctuation and word spacing.
