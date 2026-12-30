# Target Language Style Guide: Spanish (`es`)

## 1. Natural Syntax & Voice
- Write natural, pan-Hispanic professional Spanish (*español neutro empresarial y técnico*). Use formal **`usted`** consistently in instructions and enterprise documentation (`Seleccione`, `Verifique`, `su cuenta`)—never mix `tú`, `vos`, and `usted`.
- **Prefer Active Voice & `Pasiva Refleja` Over `ser + participio`:** English/CJK-style periphrastic passives (*«fue procesado por el servidor»*) sound wooden in Spanish; use active voice (*«el servidor procesó la solicitud»*) or `se` passive (*«se guardaron los cambios»*).
- Always include opening and closing inverted punctuation (`¿…?`, `¡…!`) where grammatically required, and follow RAE capitalization (sentence case for headings, lowercase months/days/languages).

## 2. Banned AI-isms / Translationese Lexicon
- **Ban English Gerund Calques (`Gerundio de posterioridad / adjetivo`):** Never translate English `-ing` modifiers with `-ando/-iendo` (*«un módulo conteniendo datos»* → *«un módulo que contiene datos»*; *«envió la petición, recibiendo error»* → *«envió la petición y recibió un error»*).
- Ban AI clichés & calques: *«sumergirse en / adentrarse en»* (*delve into*), *«empoderar sin fisuras»*, *«no solo…, sino también…»* padding, *«mediante la utilización de»* (→ `mediante`, `con`), and false friends (`aplicar para` → `solicitar`; `remover` → `eliminar`).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Documentation:** Smooth, articulated clauses with formal `usted` imperatives or `se` impersonal constructions.
- **Table Cells / Spec Headers / UI Buttons:** **Infinitive verbs** for buttons (`Guardar`, `Cerrar sesión`, `Descargar`) and compact noun phrases without periods for columns/labels (`Obligatorio`, `Ticket periódico`, `Datos maestros`).

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *La validación es realizada mediante la utilización de un token conteniendo permisos.* → ✅ *El sistema valida el acceso mediante un token que incluye los permisos.*
- ❌ *Esta herramienta no solo ahorra costos, sino que empodera sin fisuras a tus equipos.* → ✅ *Esta herramienta reduce costos operativos y agiliza el trabajo de su equipo.*
- ❌ *[Botón] Guarda los cambios ahora.* → ✅ *[Botón] Guardar cambios*
- ❌ *Solución automática del superior / Texto rico* → ✅ *Determinación automática del supervisor / Texto enriquecido (Rich Text)*
