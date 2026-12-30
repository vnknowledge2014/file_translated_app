# Target Language Style Guide: Chinese Simplified (`zh`)

## 1. Natural Syntax & Voice
- Write crisp, idiomatic Mainland Standard Chinese (`现代汉语书面语`) anchored in **strong concrete verbs** and balanced short clauses—never write stiff Westernized translationese (`欧化长句`) or inflated internet corporate jargon.
- **Mainland Lexical & Typographic Standard:** Use Mainland terminology strictly (`软件`, `硬件`, `数据库`, `服务器`, `字段`, `默认`, `用户`, `异步`, `线程`, `缓存`, `权限管控`, `项目`) and Mainland punctuation: curly double quotes `“…”` (nested `‘…’`), `、`, `，`, `。`, and spacing/clean transitions around Latin tokens.
- **Shed Redundant Passives & Dummy Verbs:** Replace `被` passives (`请求被系统拒绝`) and empty dummy-verb shells (`进行验证`, `予以处理`, `加以优化`) with direct active verbs (`系统拒绝请求`, `验证`, `处理`, `优化`).

## 2. Banned AI-isms / Translationese Lexicon (`去AI味清单`)
- **Banned Internet/AI Buzzwords:** Strictly avoid `赋能`, `抓手`, `闭环`, `生态位`, `心智`, `打法`, `颗粒度` (unless literal image/data grain), `全方位`, `无缝衔接` clichés.
- **Banned Translationese Frames:** Ban `不仅…而且/更是…`, `旨在…`, `通过…的方式来实现`, `在…的背景下`, `扮演着至关重要的角色`, `一个…的[名词]` (redundant indefinite articles), and plural `-们` on non-human nouns (`系统们`, `数据们`).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Explanations:** Flowing 2–3 clause sentences with clear subjects (`系统`, `管理员`, `您`) and concise logical links (`若…则…`, `完成后`, `因此`).
- **Table Cells / Spec Fields / UI Controls:** Compact 2–6 character verb-object or noun phrases (`保存更改`, `退出登录`, `必填`, `自动识别上级`, `半角字母数字`)—never add trailing periods `。` inside UI buttons or short headers.

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *该模块旨在通过使用缓存机制来实现对查询性能的赋能与优化。* → ✅ *该模块利用缓存机制提升查询性能。*
- ❌ *数据不仅被加密存储，而且还通过角色权限来进行访问控制。* → ✅ *数据采用加密存储，并按角色严格控制访问权限。*
- ❌ *当一个错误被检测到时，通知将会被发送给管理员们。* → ✅ *检测到异常时，系统会自动通知管理员。*
- ❌ *【按钮】进行配置文件的下载操作。* → ✅ *【按钮】下载配置文件*
