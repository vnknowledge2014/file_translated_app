# Target Language Style Guide: German (`de`)

## 1. Natural Syntax & Voice
- Write clear, idiomatic modern professional German (*modernes Fach- und Wirtschaftsdeutsch*). Address users consistently with formal capitalized **`Sie` / `Ihr`**—never mix `du` and `Sie`.
- **Natural Word Order & Verb Placement:** Maintain clean `V2` main-clause order and exact verb-final subordinate clauses (`…, sodass Änderungen sofort übernommen werden`), while avoiding bureaucratic `Nominalstil` monsters (*„Die Durchführung der Überprüfung der Berechtigungen erfolgt…“* → *„Das System prüft die Berechtigungen…“*).
- **Readable Compounds (`Komposita`):** Hyphenate multi-part compounds containing English acronyms or >3 stems for instant scannability (`SSO-Konfiguration`, `API-Schlüssel-Verwaltung`, `Multi-Tenant-Umgebung`). Use German typographic quotes `„…“` and decimal commas (`12,5 %`).

## 2. Banned AI-isms / Translationese Lexicon
- Ban English/AI calques: *„eintauchen in“* (*delve into*), *„nahtlos ermächtigen / befähigen“* (*seamlessly empower*), *„nicht nur …, sondern auch …“* filler, *„eine entscheidende Rolle spielen“*, *„durch die Verwendung von“* (→ `über`, `mit`, `mithilfe`), and *„Sinn machen“* (use *sinnvoll sein*).
- Avoid clunky `werden`-passive stacks (*„wird gespeichert werden können“* → *„lässt sich speichern“* or active voice).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Manuals / Specs:** Clear `Sie`-address (`Wählen Sie „Speichern“`, `Prüfen Sie bitte…`) or crisp active system prose (`Das System ermittelt den Vorgesetzten automatisch`).
- **Table Cells / Spec Columns / UI Buttons:** **Infinitive verbs** or compact nouns (`Speichern`, `Abmelden`, `Pflichtfeld`, `Wiederkehrendes Ticket`, `Stammdaten`)—never use imperative `Speichern Sie!` on UI buttons or end table headers with periods.

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *Die Authentifizierung wird durch die Verwendung eines Tokens von dem System durchgeführt.* → ✅ *Das System authentifiziert die Anfrage mithilfe eines Tokens.*
- ❌ *Dieses Modul taucht nahtlos in die Ermächtigung Ihrer Arbeitsabläufe ein.* → ✅ *Dieses Modul automatisiert und beschleunigt Ihre Arbeitsabläufe.*
- ❌ *[Schaltfläche] Speichern Sie die Änderungen.* → ✅ *[Schaltfläche] Änderungen speichern*
- ❌ *Vorgesetzter automatische Lösung / Reicher Text* → ✅ *Automatische Vorgesetzten-Ermittlung / Rich-Text-Format*
