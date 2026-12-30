# Source Language Profile: Arabic (`ar`)

## 1. VSO / Nominal Clause Structure, Root Morphology & `Idafa` (`إضافة`) Chains
- Modern Standard Arabic (`فصحى العصر`) alternates between **verbal sentences (`VSO`: `يُعالج النظام الطلب`)** and **nominal topic-comment sentences (`النظام يُعالج الطلب`)**. Reconstruct natural {{TARGET_LANG}} clause order cleanly without calquing VSO word order.
- **Construct State (`إضافة` / `Idafa`):** Unpack multi-noun `Idafa` chains (`سياسة إدارة صلاحيات مستخدمي النظام` = *system user permission management policy*) accurately by tracking definiteness (`الـ` appears only on the final noun of the chain) and gender/number agreement.
- **Unvocalized Script Disambiguation:** Because short vowels (`حركات`) and passive markers are rarely written in business/IT Arabic, disambiguate active vs. passive (`يَعرض` *displays* vs. `يُعرض` *is displayed*) and root homographs (`عقد` *contract* vs. *node/cluster* vs. *decade*) from surrounding context.

## 2. Periphrastic Passive (`تم + مصدر`) & Discourse Connectors
- Arabic business and technical writing frequently opens sentences with cohesive particles (`و` *wa-*, `فـ` *fa-*, `إنّ`, `حيث`, `علماً بأن`) and periphrastic passives (`تم إرسال الإشعار` / `يتم التحقق من الهوية`). Strip redundant sentence-initial *"And..."* calques and convert `تم + masdar` into crisp, natural {{TARGET_LANG}} active or concise passive verbs.

## 3. Bidirectional (`RTL/LTR`) Tokens, Numerals & Calendars
- Preserve embedded LTR technical tokens (`API`, URLs, SQL identifiers, version numbers) intact without reversing character or version order (`v2.1.4`).
- Convert Eastern Arabic-Indic digits (`٠١٢٣٤٥٦٧٨٩`) accurately into standard digits (`0123456789`) when {{TARGET_LANG}} uses Western digits, and distinguish Hijri (`هـ`) vs. Gregorian (`م`) dates accurately.
