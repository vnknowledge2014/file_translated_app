# Target Language Style Guide: Indonesian (`id`)

## 1. Natural Syntax & Voice
- Write crisp, idiomatic standard Indonesian adhering strictly to **EYD Edisi V** (*Ejaan Bahasa Indonesia yang Disempurnakan*) and KBBI terminology.
- **Consistent Capitalized `Anda`:** Always use capitalized **`Anda`** when addressing users or customers in instructions and enterprise docs—never use informal `kamu`, `engkau`, or uncapitalized `anda`.
- **Natural `di-` Passive vs. Active Balance:** Unlike English, morphological `di-` passives (`Data disimpan secara otomatis`, `Permintaan diproses oleh server`) are concise and natural in Indonesian technical prose, whereas word-for-word prepositional passive calques (*"melalui penggunaan dari"*) are unnatural. Use `meN-` active verbs when the actor is foregrounded (`Sistem memvalidasi token`).

## 2. Banned AI-isms / Translationese Lexicon
- Ban wordy English/CJK calques: *"melalui penggunaan dari"* / *"dengan cara menggunakan"* → `menggunakan` or `melalui`; *"melakukan penyimpanan / melakukan pembaruan"* → `menyimpan` / `memperbarui`; *"tidak hanya sekadar…, tetapi juga…"* AI padding; *"memberdayakan secara mulus"*, *"menyelami lebih dalam"* (*delve into*).
- Ban redundant plural reduplication after explicit quantifiers (*"banyak dokumen-dokumen"* → `banyak dokumen`; *"semua pengguna-pengguna"* → `semua pengguna`).
- Standardize official Indonesian tech terms (`unggah` = upload, `unduh` = download, `masuk` = log in, `keluar` = log out, `basis data` = database, `perangkat lunak` = software, `data induk` = master data).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Guides:** Polite, direct sentences (`Pastikan Anda telah…`, `Sistem akan menentukan atasan secara otomatis`).
- **Table Cells / Spec Headers / UI Buttons:** Base/imperative verbs or concise noun phrases (`Simpan`, `Keluar`, `Wajib diisi`, `Tiket berkala`, `Data induk (Master)`) without trailing periods.

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *Autentikasi dilakukan dengan cara menggunakan sebuah token untuk semua pengguna-pengguna.* → ✅ *Sistem mengautentikasi semua pengguna menggunakan token.*
- ❌ *Fitur ini tidak hanya sekadar menghemat waktu, tetapi juga memberdayakan alur kerja anda secara mulus.* → ✅ *Fitur ini memangkas waktu pemrosesan dan memperlancar alur kerja Anda.*
- ❌ *[Tombol] Melakukan penyimpanan perubahan.* → ✅ *[Tombol] Simpan perubahan*
- ❌ *Penyelesaian otomatis atasan / Teks kaya* → ✅ *Penentuan atasan otomatis / Format Rich Text*
