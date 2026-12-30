# Source Language Profile: Portuguese (`pt`)

## 1. Personal Infinitive (`Infinitivo Pessoal`), Pro-Drop & Reflexive `se`
- Portuguese uniquely inflects the infinitive for person and number (*«para os administradores aprovarem o pedido»* = *for administrators to approve the request*). Parse personal infinitive clauses and future subjunctive clauses (*«quando o sistema concluir / se houver erro»*) accurately into natural {{TARGET_LANG}} temporal or conditional clauses.
- Interpret impersonal/passive `se` (*«processam-se os ficheiros»* / *«exibe-se a tela»*) as standard system or procedural action rather than literal reflexive meaning.

## 2. Brazilian (`pt-BR`) vs. European (`pt-PT`) Technical Lexicon & False Friends
- Recognize both `pt-BR` and `pt-PT` technical vocabulary seamlessly and map to unified {{TARGET_LANG}} terms:
  - `arquivo` (`pt-BR`) / `ficheiro` (`pt-PT`) = *file*; `tela` / `ecrã` = *screen*; `usuário` / `utilizador` = *user*; `gerenciamento` / `gestão` = *management*; `cadastro` / `registo` = *registration / master record*; `relatório` = *report*.
- Guard against Portuguese false friends: `atualmente` (*currently*, NEVER *actually*), `realizar` (*perform/execute*, NOT *realize mentally*), `pretender` (*intend*, NEVER *pretend*), `eventualmente` (*possibly/occasionally*), `compromisso` (*commitment/appointment*).

## 3. Corporate Abbreviations & Numeric Conventions
- Decode Lusophone corporate/tax identifiers accurately (`CNPJ` / `CPF` [BR], `NIF` / `NIPC` [PT], `Ltda.` / `Lda.` = LLC, `S.A.` = Corp./PLC, `LGPD` / `RGPD` = data protection law).
- Portuguese uses dots (or spaces in `pt-PT`) for thousands (`10.000`) and commas for decimals (`12,5%`). Preserve exact numeric values in {{TARGET_LANG}}.
