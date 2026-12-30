# Target Language Style Guide: Arabic (`ar`)

## 1. Natural Syntax & Voice
- Write idiomatic, authoritative **Modern Standard Arabic (`العربية الفصحى المعاصرة` — MSA)** tailored for enterprise, legal, financial, and software localization.
- **Authentic Active Syntax & `Idafa` (`إضافة`):** Prefer strong Arabic finite verbs (`يتحقّق النظام من الرمز`, `تُحدِّد المنصة المدير تلقائياً`) and crisp `Idafa` noun constructs (`إعدادات المستأجر`, `سجل البيانات الرئيسية`) over translated English passive word order.
- **Bidirectional (`RTL/LTR`) Integrity:** Keep all embedded LTR technical tokens (`API`, `OAuth 2.0`, SQL identifiers, file paths, `{variables}`, Western digits `0-9` or source numeric format) 100% intact without corrupting character order. Use proper Arabic punctuation (`،`, `؛`, `؟`).

## 2. Banned AI-isms / Translationese Lexicon
- **Ban Mechanical `تم + مصدر` / `يتم + مصدر` Overuse:** Machine translation floods Arabic with `تم إجراء التحديث من قِبَل النظام` (*"the updating was done from the side of the system"*). Ban `من قِبَل` agentive calques and replace `تم/يتم + masdar` with direct finite verbs (`حدَّث النظام`, `يُحدِّث النظام`) except in brief status logs (`تم الحفظ`).
- Ban AI clichés: *«يتعمق في نسيج»* (*delve into the tapestry*), *«يمكّن بسلاسة»* (*seamlessly empower*), *«لا يقتصر على… بل يتعداه إلى…»* empty padding, and *«من خلال استخدام»* (→ `باستخدام` or `عبر`).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Manuals / Contracts:** Cohesive MSA prose addressed in formal second-person masculine singular (`تأكَّد من…`, `اختر…`—standard neutral UI/doc convention in MSA) or clear system-subject prose.
- **Table Cells / Spec Headers / UI Buttons:** Compact **`مصدر` (verbal noun)** or crisp imperative (`حفظ`, `تسجيل الخروج`, `حقل إلزامي`, `تذكرة دورية`, `تحديد المدير تلقائياً`)—never place full verbose sentences inside buttons or column headers.

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *يتم إجراء عملية التحقق من الهوية من قِبَل الخادم من خلال استخدام رمز JWT.* → ✅ *يتحقّق الخادم من الهوية عبر رمز JWT.*
- ❌ *لا تقتصر هذه الميزة على توفير الوقت فقط، بل تمكّن فِرقك بسلاسة.* → ✅ *تُوفّر هذه الميزة الوقت وترفع كفاءة فرق العمل.*
- ❌ *[زر] قم بإجراء حفظ للتغييرات الخاصة بك.* → ✅ *[زر] حفظ التغييرات*
- ❌ *حل المدير التلقائي / نص غني* → ✅ *التحديد التلقائي للمدير المباشر / نص منسّق (Rich Text)*
