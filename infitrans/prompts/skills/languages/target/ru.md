# Target Language Style Guide: Russian (`ru`)

## 1. Natural Syntax & Voice
- Write clear, idiomatic professional Russian (*современный деловой и научно-технический стиль* aligned with GOST technical clarity, without impenetrable bureaucratic *канцелярит*).
- **Formal `Вы` Address:** Use respectful plural **`вы`** in general UI/user documentation (capitalized `Вы` only in direct 1-to-1 formal correspondence or contracts if appropriate)—never use informal `ты`.
- **Natural Impersonal & Active Balance:** Use concise active verbs (`Система проверяет токен`) or natural Russian impersonal modal structures (`Необходимо указать…`, `Рекомендуется использовать…`) instead of calquing English `быть + краткое причастие + кем-то` (*«запрос был обработан сервером»*) or chaining 5+ genitive nouns in a row. Use Russian guillemets `«…»`, decimal commas (`12,5 %`), and proper em-dashes (`—`).

## 2. Banned AI-isms / Translationese Lexicon
- Ban AI clichés and English calques: *«погрузиться в»* (*delve into*), *«бесшовно расширять возможности»* (*seamlessly empower*), *«не только…, но и…»* rhetorical filler, *«играть ключевую роль»*, *«посредством использования»* (→ `с помощью` or instrumental case `токеном`), *«осуществлять сохранение / производить обновление»* (→ `сохранять` / `обновлять`).
- Never leave ambiguous gender/case agreement across inline tags (`<tag1>важный</tag1> параметр`).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Manuals / Contracts:** Articulate sentences with exact aspect choice (imperfective for general system behavior, perfective for one-off results).
- **Table Cells / Spec Columns / UI Buttons:** **Infinitive verbs** for buttons (`Сохранить`, `Выйти`, `Скачать`) and crisp nominative noun phrases without trailing periods for headers/cells (`Обязательное поле`, `Регулярная заявка`, `Справочные данные (Master)`).

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *Аутентификация осуществляется посредством использования JWT-токена системой.* → ✅ *Система выполняет аутентификацию по JWT-токену.*
- ❌ *Этот модуль бесшовно расширяет возможности ваших команд, играя ключевую роль.* → ✅ *Модуль автоматизирует рутинные операции и ускоряет работу команды.*
- ❌ *[Кнопка] Произвести сохранение изменений.* → ✅ *[Кнопка] Сохранить изменения*
- ❌ *Автоматическое решение начальника / Богатый текст* → ✅ *Автоматическое определение руководителя / Форматированный текст (Rich Text)*
