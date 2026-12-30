# Source Language Profile: Japanese (`ja`)

## 1. Zero-Pronoun & Implicit Actor Resolution
- Japanese routinely omits grammatical subjects (`私`, `貴社`, `ユーザー`, `システム`, `管理者`). Before translating into {{TARGET_LANG}}, infer the true semantic actor from surrounding context and verb voice rather than inserting generic `"it"` or mechanical passives.
- **Intransitive (`自動詞`), Potential (`〜できる`), & Spontaneous (`〜される`) Predicates:** In `〜が収穫できる` (potential: `[one] can harvest sweet apples`), the `が`-marked noun (`甘いリンゴ`) is the **semantic object** of harvesting, NOT the agent! Never duplicate the noun as both subject and object in {{TARGET_LANG}}. Similarly, `処理が実行される` or `画面が表示される` describes normal system behavior—render as natural active or concise system prose in {{TARGET_LANG}}.

## 2. Sino-Japanese 4–6 Kanji Compounds (`四字・六字熟語的複合名詞`)
- Unpack dense Kanji compounds by analyzing internal argument structure (`[Object] + [Manner] + [Action]`) instead of concatenating dictionary readings word-for-word:
  - `上長自動解決` → `[上長を] + [自動で] + [解決(特定)する]` = *automatic lookup/resolution of the user's manager* (NEVER *"the manager automatically resolves it"*).
  - `権限移譲` → *delegation of authority/permissions*; `一括登録` → *bulk registration/import*; `書類提出依頼` → *document submission request*; `高年齢雇用継続給付` / `高年齢雇用継続給付金` → *employment continuation benefit for older workers* (statutory social-insurance benefit; never translate `雇用` with casual day-labor hiring words).

## 3. Katakana Loanwords & Enterprise False Friends
- Decode Katakana loanwords according to enterprise/IT semantics rather than everyday literal senses:
  - `チケット` / `定期チケット` (ITSM/service request / recurring ticket, NOT transport pass; however in event registration `イベント` / `参加登録` / `参加申込` / `EVT-*`, `チケット種別` = *event/participation ticket type*), `テナント` (multi-tenant organization, NOT lodger), `マスタ` (master reference data), `リッチテキスト` (Rich Text / formatted text), `ナレッジ` (knowledge article / Knowledge Base), `スマート振り分け` (smart routing/triage).
- **UI Actions & States:** Distinguish `ログアウト` (log out / sign out) strictly from `ログイン` (log in / sign in), `無効` (disabled / invalid) from `不在` (absent / out-of-office), and `必須` (required) from `任意` (optional).

## 4. Counters, Specs, Bilingual Pairs & Punctuation
- **Compound Format & Digit Specs:** Translate every component of compound labels and numeric specs completely—for example, in `記号-番号(5桁-8桁)`, translate BOTH `記号` and `番号` AND BOTH `5桁` and `8桁` (counters: `桁` = digits, `件` = records/items, `名` = persons, `式` = set/formula, `文字` = characters). Distinguish `半角` (1-byte / half-width) vs. `全角` (2-byte / full-width).
- **Bilingual Definitions (`日本語 (English)`):** When Japanese is paired with English in parentheses (e.g., `テナント (Tenant)`, `部署 (Department)`, `拠点 (Location)`, `サービスカタログ (Service Catalog)`), translate the Japanese term into idiomatic {{TARGET_LANG}} and preserve `(English)` intact for non-English targets (or output the English term once when translating into English).
- **Keigo & Punctuation Normalization:** Map honorific/humble forms (`ご確認いただけます`, `弊社`, `貴社`, `〜様`) into appropriate professional {{TARGET_LANG}} register without servile literalisms. For non-CJK target scripts, replace `・` (`U+30FB`), `「」`/`『』`/`【】`, and full-width spaces `　` (`U+3000`) with native {{TARGET_LANG}} punctuation.
