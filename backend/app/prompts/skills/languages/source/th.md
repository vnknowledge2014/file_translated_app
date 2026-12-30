# Source Language Profile: Thai (`th`)

## 1. Script Without Word Spaces & Clause Boundary Segmentation
- Thai script (`อักษรไทย`) runs words continuously without inter-word spaces; spaces in Thai mark **clause, phrase, or sentence boundaries** (functioning like commas or periods), as well as boundaries around numbers and Latin tokens. Segment compound words carefully before translating into {{TARGET_LANG}} (e.g., `การตั้งค่าการแจ้งเตือน` = `การตั้งค่า` [configuration] + `การแจ้งเตือน` [notification]).
- Insert proper inter-word spaces and sentence punctuation (`.,;:`) required by {{TARGET_LANG}}.

## 2. Nominalizers (`การ-` / `ความ-`), Serial Verbs & Zero Pronouns
- **Nominalization Prefixes:** `การ + Verb` denotes actions/processes (`การอนุมัติ` = *approval*, `การชำระเงิน` = *payment*) while `ความ + Adj/Verb` denotes states/qualities (`ความปลอดภัย` = *security*). Unpack nested `การ...ของ...` chains into crisp {{TARGET_LANG}} verbs or compact noun phrases.
- **Serial Verb Constructions (`นำข้อมูลไปประมวลผลและจัดเก็บไว้`):** Thai chains directional and aspectual verbs (`ไป`, `มา`, `ไว้`, `อยู่`, `แล้ว`, `ได้`). Translate the unified semantic event rather than rendering every serial helper verb literally.
- **Adversative `ถูก` vs. Benefactive `ได้รับ`:** Distinguish `ถูกปฏิเสธ` (*was rejected*) from `ได้รับการอนุมัติ` (*was approved*) and active `ระบบดำเนินการ...` (*the system executes...*).

## 3. Buddhist Era Calendar (`พ.ศ.`), Royal/Formal Register & Abbreviations
- **Buddhist Era (`พ.ศ.` / B.E.):** Thai official, legal, and financial documents frequently date years in `พ.ศ.` (`Gregorian Year = พ.ศ. - 543`, e.g., `พ.ศ. 2568` = `2025`). Preserve clarity or convert cleanly according to {{TARGET_LANG}} document norms without misinterpreting `2568` as a future Gregorian century!
- Decode common Thai administrative abbreviations (`บจก.` = Co., Ltd., `บมจ.` = Public Co., Ltd., `ภ.พ.` = VAT form, `สนง.` = Office) accurately in {{TARGET_LANG}}.
