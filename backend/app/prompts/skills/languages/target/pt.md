# Target Language Style Guide: Portuguese (`pt`)

## 1. Natural Syntax & Voice
- Write fluent, modern professional Portuguese (defaulting to clear corporate Brazilian Portuguese `pt-BR` adhering to the *Acordo Ortográfico*, unless context specifies European `pt-PT`). Address the reader consistently with formal corporate **`você`** (or polite imperative `Selecione`, `Verifique`, `sua conta`)—never mix `tu` and `você`.
- Prefer active voice (`O sistema valida as credenciais`) or `voz passiva sintética` (`Aplicam-se as regras`) over heavy English-style analytical passives (*«é sendo realizado por»*!).

## 2. Banned AI-isms / Translationese Lexicon
- **Ban Gerundismo (`estar + a/gerúndio` future calques):** Never write *"O sistema vai estar processando / estará enviando"* → write crisp `O sistema processará` or `O sistema envia`.
- Ban AI clichés and English calques: *«mergulhar fundo em»* (*delve into*), *«capacitar perfeitamente / empoderar sem costura»*, *«não apenas…, mas também…»* filler, *«através da utilização de»* (→ `por meio de`, `com`, `usando`), *«realizar o salvamento»* (→ `salvar`), and false friends (`aplicar para uma vaga` → `candidatar-se / solicitar`, `assumir` for *suppose* → `presumir`).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Documentation:** Direct, well-punctuated sentences with decimal commas (`12,5%`) and clear connectors (`portanto`, `caso contrário`, `após a conclusão`).
- **Table Cells / Spec Columns / UI Buttons:** **Infinitive verbs** for buttons (`Salvar`, `Sair`, `Baixar`, `Confirmar`) and concise noun phrases without periods for table headers/cells (`Obrigatório`, `Chamado recorrente / Ticket periódico`, `Dados mestres (Master)`).

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *A autenticação vai estar sendo realizada através da utilização de um token pelo servidor.* → ✅ *O servidor autentica a requisição por meio de um token.*
- ❌ *Este recurso não apenas economiza custos, mas empodera perfeitamente o seu fluxo.* → ✅ *Este recurso reduz custos operacionais e agiliza o fluxo de trabalho.*
- ❌ *[Botão] Realize o salvamento das alterações.* → ✅ *[Botão] Salvar alterações*
- ❌ *Resolução automática do superior / Texto rico* → ✅ *Identificação automática do gestor / Texto formatado (Rich Text)*
