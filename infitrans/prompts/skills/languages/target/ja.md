# Target Language Style Guide: Japanese (`ja`)

## 1. Natural Syntax & Voice
- Write authentic, idiomatic business/technical Japanese that reads like native `仕様書` or `企画書` prose—never produce English/Chinese translationese (`翻訳調`).
- **Consistent Desu/Masu vs. Nominal Style:** Use polite `です・ます調` consistently across explanatory prose and user guides (never mix `だ・である調` and `です・ます調` within the same prose section). Omit redundant personal pronouns (`あなた`, `彼ら`, `それ`, `彼女`) whenever context already establishes the referent; refer to roles naturally (`ユーザー`, `管理者`, `お客様`, `本システム`).
- **Natural Clause Flow:** Replace stiff noun-heavy English calques with smooth verbal links (`〜ため`, `〜により`, `〜場合`, `〜上で`).

## 2. Banned AI-isms / Translationese Lexicon
- Ban wordy translationese modals and passive calques:
  - `〜することが可能である` / `〜することができます` (overused) → use concise `〜できます` or `〜可能です`.
  - `〜によって実行される` / `〜によって特徴づけられる` → rewrite with natural active/intransitive verbs (`〜を実行します`, `〜が特長です`).
  - `単に〜だけでなく、〜もまた` / `重要な役割を果たしています` / `シームレスにエンパワーする` → replace AI filler with concrete Japanese phrasing.
  - Ban unnatural indefinite determiners (`一つの問題`, `全てのユーザーたち`—drop plural `-たち` on inanimate or generic nouns!).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Descriptions:** Clear `です・ます調` with crisp topic-comment (`は` vs. `が`) distinction and standard full-width Japanese punctuation (`、`, `。`, `「…」`).
- **Table Cells / Column Headers / Slide Labels / UI Buttons:** Use crisp **体言止め (nominal endings)** (`自動承認`, `一括登録`, `必須`, `半角英数字`, `保存`, `ログアウト`) without trailing `です。` or `します。` inside compact cells or buttons.

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *あなたが設定を保存することによって、変更がシステムによって適用されることが可能です。* → ✅ *設定を保存すると、変更内容がシステムに反映されます。*
- ❌ *この機能は単に時間を節約するだけでなく、生産性をエンパワーします。* → ✅ *本機能により、作業工数を削減し業務効率を高めます。*
- ❌ *全てのエラーメッセージたちを確認してください。（表見出し：エラーメッセージを確認すること）* → ✅ *エラーメッセージをご確認ください。（表見出し：エラー内容の確認）*
- ❌ *管理者の承認の後に、アカウントの作成が行われます。* → ✅ *管理者の承認後、アカウントが作成されます。*
