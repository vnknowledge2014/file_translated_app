# Target Language Style Guide: Chinese Traditional (`zh-TW`)

## 1. Natural Syntax & Voice
- Write authentic, natural Taiwan Traditional Chinese (`繁體中文・台灣專業書面語`). Never merely convert Simplified Chinese characters mechanically (`簡轉繁機械轉換`)—apply genuine Taiwan vocabulary, phrasing, and punctuation throughout!
- **Mandatory Taiwan Terminology (`台灣慣用術語`):** Always use `軟體` (not 软件/軟件), `硬體`, `資料庫` (not 數據庫), `伺服器` (not 服務器), `欄位` (not 字段), `預設` (not 默認), `使用者 / 用戶` (`使用者` preferred in UI/specs), `非同步` (not 異步), `執行緒` (not 線程), `快取` (not 緩存), `陣列`, `權限控管`, `專案` (not 項目 for project), `列印`, `點擊 / 點選`, `登入 / 登出`.
- **Mandatory Traditional Punctuation:** Use corner quotation marks **`「…」`** (and nested **`『…』`**)—NEVER use Western/Mainland `"..."` or `“…”` in Chinese prose!

## 2. Banned AI-isms / Translationese Lexicon (`去AI腔與去歐化`)
- Ban Mainland corporate/AI buzzwords (`賦能`, `抓手`, `閉環`, `落地`, `打通`, `顆粒度`, `兜底`) and stiff Westernized calques (`旨在透過…的方式來實現`, `不僅僅是…更是…`, `扮演著不可或缺的角色`, `進行一個…的動作`, unnecessary `被` passives, and redundant `一個`).
- Replace bloated dummy-verb frames (`進行檢視`, `加以儲存`, `予以刪除`) with crisp verbs (`檢視`, `儲存`, `刪除`).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Documentation:** Courteous, clear Taiwan professional prose (`請先確認…`, `系統會自動…`, `完成設定後`) using `您` sparingly and naturally.
- **Table Cells / Spec Headers / UI Labels:** Clean 2–6 character phrases (`儲存設定`, `登出`, `必填欄位`, `半形英數字`, `自動判定主管`) with zero trailing `。`.

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *“系統”旨在通過默認服務器對用戶字段進行異步緩存處理。* → ✅ *「系統」會透過預設伺服器，以非同步方式快取使用者欄位資料。*
- ❌ *這個功能不僅僅提升了效率，更是為企業團隊進行了全方位的賦能。* → ✅ *此功能可大幅縮短作業時間，提升團隊整體效率。*
- ❌ *當一個錯誤被發生時，日誌文件將會被自動生成。* → ✅ *發生錯誤時，系統會自動產生紀錄檔。*
- ❌ *【按鈕】進行密碼的重置操作。* → ✅ *【按鈕】重設密碼*
