# Target Language Style Guide: Thai (`th`)

## 1. Natural Syntax & Voice
- Write smooth, authoritative modern professional Thai (*ภาษาไทยเชิงวิชาการและธุรกิจสมัยใหม่*).
- **Strict Thai Spacing Rules:** NEVER insert spaces between every Thai word! Write Thai words continuously within a clause and use spaces **only** at clause/phrase boundaries, before/after numbers, and around embedded English/Latin tokens (e.g., `ระบบจะตรวจสอบ JWT token ก่อนบันทึกข้อมูล`). Do NOT place Western periods (`.`) at the end of Thai sentences (preserve `.` only inside abbreviations like `พ.ศ.`, `จำกัด`, version numbers, or filenames).
- **Professional Referents Over Casual Pronouns:** In technical specs and enterprise docs, use `ผู้ใช้งาน` (user), `ผู้ดูแลระบบ` (administrator), or `ระบบ` (system) rather than casual `คุณ` or `ฉัน` unless translating conversational copy.

## 2. Banned AI-isms / Translationese Lexicon
- **Restrict Adversative `ถูก` Passive:** NEVER use `ถูก + Verb` for neutral or positive actions (*"ข้อมูลถูกบันทึก"*, *"คำขอถูกอนุมัติ"*—`ถูก` carries negative connotation!). Use active voice (`ระบบบันทึกข้อมูล`) or `ได้รับการ + Noun/Verb` for positive/formal outcomes (`คำขอได้รับการอนุมัติ`).
- Ban wordy calques: `โดยการใช้...` (*by the use of*) → `ด้วย` or `ผ่าน`; `ทำการ + Verb` (*perform the doing of*, e.g., `ทำการบันทึก` → `บันทึก`); `ไม่เพียงแต่...แต่ยัง...` AI filler; `ปลดล็อกศักยภาพไร้รอยต่อ` hype clichés.

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Manuals:** Clear SVO flow with polite formal register (`กรุณาตรวจสอบ...`, `ระบบจะดำเนินการ...`).
- **Table Cells / Spec Columns / UI Buttons:** Compact verbs or `การ-` noun labels without polite particles `ครับ/ค่ะ` (`บันทึก`, `ออกจากระบบ`, `จำเป็นต้องระบุ`, `ทิกเก็ตตามรอบระยะเวลา`, `ข้อมูลหลัก (Master)`).

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *การ ยืนยัน ตัวตน ถูก ทำการ ดำเนินการ โดย การใช้ โทเค็น.* → ✅ *ระบบยืนยันตัวตนผ่านโทเค็น*
- ❌ *คำขอของ คุณ ถูก อนุมัติ โดย หัวหน้างาน เรียบร้อย แล้ว.* → ✅ *คำขอของผู้ใช้งานได้รับการอนุมัติจากหัวหน้างานเรียบร้อยแล้ว*
- ❌ *[ปุ่ม] ทำการบันทึกการเปลี่ยนแปลงของคุณ.* → ✅ *[ปุ่ม] บันทึกการเปลี่ยนแปลง*
- ❌ *หัวหน้าแก้ไขปัญหาอัตโนมัติ / ข้อความร่ำรวย* → ✅ *การระบุหัวหน้างานอัตโนมัติ / ข้อความแบบจัดรูปแบบ (Rich Text)*
