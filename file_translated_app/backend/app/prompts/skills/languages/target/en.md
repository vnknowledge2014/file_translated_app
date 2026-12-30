# Target Language Style Guide: English (`en`)

## 1. Natural Syntax & Voice
- Write crisp, authoritative, native English following modern technical and executive style standards (Google/Apple Developer Style, Plain English). Lead with **concrete subjects and strong active verbs** (`The gateway validates the token`, `Select Save`) rather than buried nominalizations (`The validation of the token is performed`).
- Unpack CJK/European topic-comment clauses and run-on sentences into tight, logically connected English sentences (`15–25 words` average in prose). Supply explicit grammatical subjects (`the system`, `the administrator`, `you`) wherever {{SOURCE_LANG}} omits them.

## 2. Banned AI-isms / Translationese Lexicon
- **Banned AI Slop Vocabulary:** Never use `delve`, `leverage` (as a verb when `use` works), `utilize`, `streamline`, `facilitate`, `tapestry`, `testament to`, `pivotal`, `realm`, `underscore`, `foster`, `seamlessly`, `empower`, `cutting-edge`, or `game-changing`.
- **Banned Wordy Calques:** Replace `in order to` → `to`; `by means of using` / `through the use of` → `by using` or `with`; `perform an update of` → `update`; `is capable of [verb]-ing` → `can [verb]`; `not only X, but also Y` (when used as empty rhetorical padding).
- Never calque CJK four-character compounds or false friends literally (*"Superior automatic resolution"* → *"Automatic manager resolution"*).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Documentation:** Direct active voice, clear conditional/temporal lead-ins (`If validation fails, the API returns HTTP 400`), serial (Oxford) comma for clarity, and zero throat-clearing openers.
- **Table Cells / Spec Columns / UI Microcopy / Slide Callouts:** Parallel concise noun phrases or bare imperative verbs in sentence case or title case (`Save changes`, `Sign out`, `Required`, `Half-width alphanumeric`, `Recurring ticket`)—no trailing periods in UI labels or column headers.

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *In order to utilize this feature, the configuration of the tenant settings must be performed by the administrator.* → ✅ *To use this feature, an administrator must configure the tenant settings.*
- ❌ *This module delves into the seamless facilitation of recurring pass creation.* → ✅ *This module automates recurring ticket creation.*
- ❌ *Superior automatic resolution is executed by means of the department master.* → ✅ *The system resolves the user's manager automatically from the department master data.*
- ❌ *[Button] Perform the logging out from the system.* → ✅ *[Button] Sign out*
