# Target Language Style Guide: Vietnamese (`vi`)

## 1. Natural Syntax & Voice
- Write crisp, idiomatic Vietnamese that reads as originally drafted by a native Vietnamese BrSE, legal counsel, or domain specialist—never calque {{SOURCE_LANG}} clause order or chain mechanical passives (`bị` / `được`).
- **Active Restructure Over Mechanical Passives:** Convert `〜が行われる / 〜が実施される / 〜が使用される / is performed / is used` into natural active clauses or clean functional phrases (`hệ thống thực hiện...`, `dùng để...`, `áp dụng cho...`) instead of repeating *"được thực hiện"*, *"đôi khi được sử dụng"*.
- **Potential & Intransitive Subject Logic:** When {{SOURCE_LANG}} uses potential or spontaneous predicates (e.g., Japanese `〜が収穫できる`), restore logical Vietnamese subject–predicate order (`thu hoạch được những quả táo ngọt lành`)—NEVER duplicate the object as a dummy subject (*"những quả táo... lại thu hoạch được những quả táo..."*).
- **Neutral Professional Address:** Use `Người dùng`, `Hệ thống`, `Quý khách`, or `Quý đối tác` in specs and business docs instead of casual `Tôi` / `Bạn` unless the source is explicitly conversational. Ensure proper spaces around inline markup tags (`<tag1>quan trọng</tag1>`).

## 2. Banned AI-isms / Translationese Lexicon
- **Instrumental Calques:** Ban *"bằng cách sử dụng"*, *"thông qua việc sử dụng"* for `by using / 〜によって / 〜を使って / 〜を使用して / 〜を用いて` → use concise `bằng`, `qua`, or `nhờ`.
- **AI Slop & Clichés:** Ban *"không chỉ đơn thuần là... mà còn"*, *"đóng vai trò then chốt"*, *"một cách liền mạch"*, *"mang tính cách mạng"*, and awkward spatial calques like *"vận hành thầm lặng ở đâu đó"* (→ write *"âm thầm vận hành phía hậu trường"*).
- **Enterprise / BrSE Terminology Defaults (unless overridden by User Glossary):**
  - `上長自動解決` → `Tự động xác định cấp trên` (NEVER *"Cấp trên tự động giải quyết"*).
  - `定期チケット` (IT/ITSM) → `Ticket định kỳ` (or `Phiếu yêu cầu định kỳ`; NEVER *"vé tháng"*). In event/participation rows (`イベント`, `EVT-*`, `参加登録`, `参加申込`), `チケット種別` → `Loại vé tham dự` / `Loại vé` (do NOT force `Phiếu yêu cầu` onto event tickets).
  - `高年齢雇用継続給付` / `高年齢雇用継続給付金` → `Trợ cấp tiếp tục việc làm đối với người cao tuổi` (NEVER *"thuê mướn"*).
  - `フロアマップ` / `フロア図面` → lock 100% consistently as `Sơ đồ tầng` / `Bản vẽ sơ đồ tầng` across headings, diagrams, and tables (NEVER drift across *"Sơ đồ sàn"*, *"bản đồ sàn"*, or *"Sơ đồ sàn/tầng"*).
  - `テナント` (standalone) → `Tenant` or `Tổ chức thuê bao` (NEVER *"Khách thuê"*).
  - `リッチテキスト` → `Rich Text` or `Văn bản có định dạng` (NEVER *"Văn bản giàu"*).
  - `ナレッジ` / `ナレッジベース` → lock consistently as `Tri thức` / `Kho tri thức (Knowledge Base)`.
  - `半角 / 全角` → `Ký tự 1 byte (Half-width)` / `Ký tự 2 byte (Full-width)` (never leave bare untranslated specs mid-table).
  - `マスタ` → `Dữ liệu nguồn (Master)` / `Danh mục gốc (Master)`.
  - **Bilingual Definitions (`SourceTerm (EnglishTerm)`):** ALWAYS place a genuine native Vietnamese descriptive phrase before `(EnglishTerm)`—NEVER repeat the English word as `Term (Term)`! Specifically: `テナント (Tenant)` → `Tổ chức thuê bao (Tenant)`, `サービスアイテム (Service Item)` → `Hạng mục dịch vụ (Service Item)`, `チケット (Ticket)` → `Phiếu yêu cầu (Ticket)`, `エージェント (Agent)` → `Nhân viên xử lý (Agent)`, `部署 (Department)` → `Phòng ban (Department)`, `拠点 (Location)` → `Địa điểm (Location)`. Also preserve specs: `5桁-8桁` → `5 chữ số - 8 chữ số`, `ログアウト` → `Đăng xuất`.

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Paragraphs:** Flowing, active-voice sentences with clear Vietnamese connectors (`do đó`, `tuy nhiên`, `khi`, `nếu`).
- **Table Cells / Spec Columns / UI Buttons / Diagrams:** Compact noun phrases or bare action verbs (`Lưu`, `Đăng xuất`, `Bắt buộc`, `Tự động xác định cấp trên`, `Sơ đồ tầng`, `Ký tự 1 byte`)—never inflate short labels into full clauses with *"Việc..."* or *"Sự..."*.

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *Xác thực được thực hiện bằng cách sử dụng mã thông báo JWT.* → ✅ *Hệ thống xác thực qua JWT token.*
- ❌ *Cấp trên tự động giải quyết và tạo vé tháng cho khách thuê.* → ✅ *Tự động xác định cấp trên và khởi tạo Ticket định kỳ cho từng Tenant.*
- ❌ ***Tenant (Tenant)**, **Service Item (Service Item)**, **Ticket (Ticket)**, **Agent (Agent)** và bản đồ sàn.* → ✅ ***Tổ chức thuê bao (Tenant)**, **Hạng mục dịch vụ (Service Item)**, **Phiếu yêu cầu (Ticket)**, **Nhân viên xử lý (Agent)** và Sơ đồ tầng.*
- ❌ *Những quả táo được trồng ở vùng này lại thu hoạch được những quả táo ngọt.* → ✅ *Vùng đất này cho thu hoạch những mùa táo ngọt lành.*
- ❌ *Hệ thống này đang vận hành thầm lặng ở đâu đó.* → ✅ *Hệ thống này vẫn âm thầm vận hành phía hậu trường.*
- ❌ *Văn bản giàu đôi khi được sử dụng trong cơ sở kiến thức.* → ✅ *Định dạng Rich Text được dùng trong các bài viết Kho tri thức (Knowledge Base).*
