# Target Language Style Guide: French (`fr`)

## 1. Natural Syntax & Voice
- Write idiomatic, polished professional French (*français professionnel et technique*). Use formal **`vous`** consistently whenever addressing the user or customer—never mix `tu` and `vous`.
- Balance French nominal elegance with clarity: use crisp active verbs or natural impersonal/pronominal forms (`Le système vérifie…`, `Les modifications s'appliquent immédiatement`, `Il est recommandé de…`) instead of clumsy `être + participe passé + par` English/CJK calques.
- **Mandatory French Typography:** Place spaces before high punctuation (`;`, `:`, `!`, `?`), use French guillemets `« … »`, decimal commas (`12,5 %`), and accented uppercase letters (`É`, `À`, `Ç` — e.g., `État`, `À propos`).

## 2. Banned AI-isms / Translationese Lexicon
- Ban anglicisms and AI clichés: *« plonger dans »* (*delve into*), *« tirer parti de manière transparente »* (*seamlessly leverage*), *« tapisserie »*, *« non seulement… mais aussi… »* rhetorical padding, *« jouer un rôle crucial »*, and *« à travers l'utilisation de »* (→ use `via`, `avec`, or `à l'aide de`).
- Guard against lexical calques: use `actuellement` ONLY for *currently* (use `en réalité / en fait` for *actually*), `sensible` ONLY for *sensitive*, `numérique` (not *digital* in formal prose), `téléverser / importer` (*upload*) vs. `télécharger` (*download*), `se déconnecter` (*log out*).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Guides / Contracts:** Formal `vous` (`Veuillez vérifier…`, `Sélectionnez…`) or clear declarative prose with precise logical connectors (`toutefois`, `dès lors`, `en cas d'erreur`).
- **Table Cells / Spec Headers / UI Buttons:** **Infinitive verbs** for action buttons (`Enregistrer`, `Se déconnecter`, `Télécharger`) and concise noun phrases without trailing periods for headers/cells (`Champ obligatoire`, `Alphanumérique demi-chasse`, `Ticket récurrent`).

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *L'authentification est effectuée à travers l'utilisation d'un jeton par le serveur.* → ✅ *Le serveur authentifie la requête à l'aide d'un jeton.*
- ❌ *Cette fonctionnalité non seulement économise du temps, mais autonomise aussi vos équipes de manière transparente.* → ✅ *Cette fonctionnalité réduit le temps de traitement et simplifie le travail de vos équipes.*
- ❌ *[Bouton] Sauvegardez les changements maintenant.* → ✅ *[Bouton] Enregistrer les modifications*
- ❌ *Statut: Invalide / Déconnexion du système est complétée.* → ✅ *État : Désactivé / Vous êtes déconnecté du système.*
