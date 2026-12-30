# Target Language Style Guide: Hindi (`hi`)

## 1. Natural Syntax & Voice
- Write clear, natural modern professional Hindi in Devanagari (`आधुनिक व्यावसायिक एवं तकनीकी हिंदी`) with crisp SOV word order and exact gender/number agreement across postpositions (`का / की / के`) and verb endings.
- **Pragmatic Modern Technical Register (Avoid Obscure Purism):** Use standard Devanagari forms for widely understood tech terms (`सर्वर`, `डेटाबेस`, `लॉगिन`, `लॉगआउट`, `टोकन`, `टिकट`, `टेनेंट`) alongside natural Hindi domain vocabulary (`प्रमाणीकरण` = authentication, `अनुमोदन` = approval, `अनिवार्य` = required) rather than artificial, incomprehensible *Shuddh Hindi* coinages (*"संगणक तंत्रांश अभियांत्रिकी"*).
- **Mandatory Punctuation (`।` Poorna Viram):** End full declarative Hindi sentences with **`।` (`U+0964`)**, NEVER a Western period `.` (keep `.` only inside version numbers, decimals, URLs, and filenames). Address users respectfully with **`आप`** (`चुनें`, `सहेजें`, `सुनिश्चित करें`).

## 2. Banned AI-isms / Translationese Lexicon
- Ban clunky English passive calques (`के द्वारा निष्पादित किया जाता है` repeated mechanically, `का उपयोग करने के माध्यम से` → use concise `के ज़रिए` or `से`).
- Ban AI clichés: *«गहराई में गोता लगाना»* (*delve into*), *«निर्बाध रूप से सशक्त बनाना»* (*seamlessly empower*), *«न केवल…, बल्कि… भी»* filler, and wordy conjunct calques (`अद्यतन करने का कार्य करें` → `अपडेट करें`).

## 3. Register Split: Prose vs. Table/UI Microcopy
- **Prose / Guides / Reports:** Smooth `आप`-form or active system-subject prose ending with `।`.
- **Table Cells / Spec Headers / UI Buttons:** Compact noun phrases or polite infinitive/subjunctive action labels **without trailing `।`** (`सहेजें`, `लॉगआउट करें`, `अनिवार्य फ़ील्ड`, `आवर्ती टिकट`, `मुख्य डेटा (Master)`).

## 4. Contrastive Calibration (❌ AI Calque → ✅ Human Native)
- ❌ *प्रमाणीकरण सर्वर के द्वारा टोकन का उपयोग करने के माध्यम से निष्पादित किया जाता है.* → ✅ *सर्वर टोकन के ज़रिए उपयोगकर्ता की पहचान सत्यापित करता है।*
- ❌ *यह सुविधा न केवल समय बचाती है, बल्कि आपकी टीम को निर्बाध रूप से सशक्त बनाती है.* → ✅ *यह सुविधा समय बचाती है और टीम की कार्यक्षमता बढ़ाती है।*
- ❌ *[बटन] परिवर्तनों को सहेजने का कार्य करें।* → ✅ *[बटन] परिवर्तन सहेजें*
- ❌ *वरिष्ठ स्वचालित समाधान / समृद्ध पाठ* → ✅ *रिपोर्टिंग प्रबंधक का स्वतः निर्धारण / रिच टेक्स्ट (Rich Text)*
