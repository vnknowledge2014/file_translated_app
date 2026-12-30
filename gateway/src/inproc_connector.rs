#![forbid(unsafe_code)]
#![deny(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

//! Native in-process & standalone `stdio://` / `cli` Rust connector for InfiTrans (`FED-013`, `FED-021`, `CMP-060`).
//!
//! Zero external protocol shims (Strict Zero-MCP): implements [`gap_ngc_sdk::connector::Connector`]
//! directly so the same core logic runs in:
//! - **Model A (In-process Subgraph):** mounted via `EmbeddedGatewayBuilder::with_branch_config(...)`
//!   with 0 child processes, 0 sockets, and 0 serialization overhead.
//! - **Model B (Serverless `stdio://` Subgraph):** compiled into the standalone `infitrans-peer-stdio`
//!   Rust binary that executes natively inside macOS Seatbelt (`sandbox-exec -p`) and Linux `bwrap`
//!   and exits cleanly after `idle_ttl_ms`.
//! - **Pure CLI Adapter (`protocol = "cli"`):** invoked via `infitrans-peer-stdio cli <subcommand>`
//!   under `gap-ngc-cli` with SHA-256 allowlist pinning (`SEC-061`).

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::future::{Future, ready};

use futures_util::stream;
use gap_core::artifact::{ArtifactRef, CostBudgetCap, CostGateDecision, validate_artifact_uri};
use gap_core::config::{A2aRuntimeProfile, A2aSectionConfig, BranchSpec, ConfigError};
use gap_core::error::{NgcErrorCode, NgcErrorInfo};
use gap_core::ids::BranchId;
use gap_core::snapshot::TrustTier;
use gap_ngc_sdk::connector::{BoxStream, CallScope, Connector, NgcResult};
use gap_ngc_sdk::error::NgcErrorExt;
use gap_ngc_sdk::json::{from_json_value, to_json_value};
use gap_proto::NGC_WIRE_VERSION;
use gap_proto::ngc::v1::{
    Capabilities, Complete, ConnectorDescription, DescribeRequest, DescribeResponse,
    ExplainResponse, HealthRequest, HealthResponse, Limits, OpKind, OperationDescriptor,
    Protocol as ProtoProtocol, QueryRequest, QueryResponse, RowSetChunk, ServingStatus,
    SideEffectHint, SketchRequest, SketchResponse, query_response,
};
use gap_sec::authn::crypto::{blake3_hash, hex_encode};
use gap_server::ServerConfigError;
use serde_json::{Map, Value, json};

/// Default LLM model name mirroring `InfiTransCLI/infitrans/config.py`.
pub const DEFAULT_MODEL_NAME: &str = "gemma4:31b-cloud";

#[derive(Debug, Clone, Copy)]
struct LanguageMeta {
    code: &'static str,
    name: &'static str,
    native_name: &'static str,
    script: &'static str,
    has_spaces: bool,
    flag_emoji: &'static str,
}

const LANGUAGES: &[LanguageMeta] = &[
    LanguageMeta {
        code: "ja",
        name: "Japanese",
        native_name: "日本語",
        script: "cjk",
        has_spaces: false,
        flag_emoji: "🇯🇵",
    },
    LanguageMeta {
        code: "vi",
        name: "Vietnamese",
        native_name: "Tiếng Việt",
        script: "latin",
        has_spaces: true,
        flag_emoji: "🇻🇳",
    },
    LanguageMeta {
        code: "zh",
        name: "Chinese (Simplified)",
        native_name: "简体中文",
        script: "cjk",
        has_spaces: false,
        flag_emoji: "🇨🇳",
    },
    LanguageMeta {
        code: "zh-TW",
        name: "Chinese (Traditional)",
        native_name: "繁體中文",
        script: "cjk",
        has_spaces: false,
        flag_emoji: "🇹🇼",
    },
    LanguageMeta {
        code: "ko",
        name: "Korean",
        native_name: "한국어",
        script: "hangul",
        has_spaces: true,
        flag_emoji: "🇰🇷",
    },
    LanguageMeta {
        code: "en",
        name: "English",
        native_name: "English",
        script: "latin",
        has_spaces: true,
        flag_emoji: "🇬🇧",
    },
    LanguageMeta {
        code: "fr",
        name: "French",
        native_name: "Français",
        script: "latin",
        has_spaces: true,
        flag_emoji: "🇫🇷",
    },
    LanguageMeta {
        code: "de",
        name: "German",
        native_name: "Deutsch",
        script: "latin",
        has_spaces: true,
        flag_emoji: "🇩🇪",
    },
    LanguageMeta {
        code: "es",
        name: "Spanish",
        native_name: "Español",
        script: "latin",
        has_spaces: true,
        flag_emoji: "🇪🇸",
    },
    LanguageMeta {
        code: "th",
        name: "Thai",
        native_name: "ภาษาไทย",
        script: "thai",
        has_spaces: false,
        flag_emoji: "🇹🇭",
    },
    LanguageMeta {
        code: "id",
        name: "Indonesian",
        native_name: "Bahasa Indonesia",
        script: "latin",
        has_spaces: true,
        flag_emoji: "🇮🇩",
    },
    LanguageMeta {
        code: "ru",
        name: "Russian",
        native_name: "Русский",
        script: "cyrillic",
        has_spaces: true,
        flag_emoji: "🇷🇺",
    },
    LanguageMeta {
        code: "pt",
        name: "Portuguese",
        native_name: "Português",
        script: "latin",
        has_spaces: true,
        flag_emoji: "🇵🇹",
    },
    LanguageMeta {
        code: "ar",
        name: "Arabic",
        native_name: "العربية",
        script: "arabic",
        has_spaces: true,
        flag_emoji: "🇸🇦",
    },
    LanguageMeta {
        code: "hi",
        name: "Hindi",
        native_name: "हिन्दी",
        script: "devanagari",
        has_spaces: true,
        flag_emoji: "🇮🇳",
    },
];

#[derive(Debug, Clone, Copy)]
struct DomainMeta {
    code: &'static str,
    name: &'static str,
    preserve_english_terms: bool,
    built_in_terms_count: usize,
    keywords: &'static [&'static str],
}

const DOMAINS: &[DomainMeta] = &[
    DomainMeta {
        code: "general",
        name: "General",
        preserve_english_terms: false,
        built_in_terms_count: 0,
        keywords: &[],
    },
    DomainMeta {
        code: "it",
        name: "IT & Software",
        preserve_english_terms: true,
        built_in_terms_count: 101,
        keywords: &[
            "api",
            "rest",
            "graphql",
            "sdk",
            "cli",
            "json",
            "yaml",
            "docker",
            "kubernetes",
            "rust",
            "python",
            "typescript",
            "oauth",
            "jwt",
            "tls",
            "server",
            "database",
            "sql",
        ],
    },
    DomainMeta {
        code: "medical",
        name: "Medical & Healthcare",
        preserve_english_terms: false,
        built_in_terms_count: 15,
        keywords: &[
            "dna",
            "rna",
            "mri",
            "ecg",
            "clinical",
            "patient",
            "diagnosis",
            "hospital",
            "symptom",
            "therapy",
            "vaccine",
        ],
    },
    DomainMeta {
        code: "legal",
        name: "Legal",
        preserve_english_terms: false,
        built_in_terms_count: 0,
        keywords: &[
            "contract",
            "agreement",
            "liability",
            "indemnification",
            "governing law",
            "clause",
            "jurisdiction",
            "compliance",
            "warranty",
        ],
    },
    DomainMeta {
        code: "finance",
        name: "Finance & Business",
        preserve_english_terms: false,
        built_in_terms_count: 15,
        keywords: &[
            "gdp",
            "roi",
            "ebitda",
            "kpi",
            "revenue",
            "profit",
            "audit",
            "invoice",
            "tax",
            "swift",
            "iban",
            "equity",
        ],
    },
    DomainMeta {
        code: "marketing",
        name: "Marketing",
        preserve_english_terms: false,
        built_in_terms_count: 0,
        keywords: &[
            "campaign",
            "brand",
            "launch",
            "conversion",
            "audience",
            "seo",
            "tagline",
            "discount",
            "newsletter",
        ],
    },
];

fn validate_prefix(prefix: &str) -> Result<String, String> {
    let trimmed = prefix.trim();
    let mut chars = trimmed.chars();
    let Some(first) = chars.next() else {
        return Err("connector prefix must not be empty".to_owned());
    };
    if !first.is_ascii_lowercase()
        || trimmed.len() > 24
        || !chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
    {
        return Err(format!(
            "invalid connector prefix `{prefix}`: expected ^[a-z][a-zA-Z0-9_]{{0,23}}$"
        ));
    }
    Ok(trimmed.to_owned())
}

fn pascal_case_prefix(prefix: &str) -> String {
    let mut out = String::with_capacity(prefix.len());
    let mut capitalize = true;
    for ch in prefix.chars() {
        if ch == '_' {
            capitalize = true;
            continue;
        }
        if capitalize {
            out.push(ch.to_ascii_uppercase());
            capitalize = false;
        } else {
            out.push(ch);
        }
    }
    out
}

fn lang_to_json(lang: &LanguageMeta) -> Value {
    json!({
        "code": lang.code,
        "name": lang.name,
        "nativeName": lang.native_name,
        "script": lang.script,
        "hasSpaces": lang.has_spaces,
        "flagEmoji": lang.flag_emoji,
    })
}

fn domain_to_json(dom: &DomainMeta) -> Value {
    json!({
        "code": dom.code,
        "name": dom.name,
        "preserveEnglishTerms": dom.preserve_english_terms,
        "builtInTermsCount": dom.built_in_terms_count,
    })
}

fn normalize_domain_code(raw: &str) -> String {
    let lowered = raw.trim().to_ascii_lowercase();
    if lowered.is_empty() {
        "general".to_owned()
    } else if lowered == "it_software" {
        "it".to_owned()
    } else {
        lowered
    }
}

/// Lists supported InfiTrans languages (`code` filter is case-insensitive).
///
/// # Errors
///
/// Returns an error string when an unknown language `code` is provided.
pub fn list_languages(code: Option<&str>) -> Result<Vec<Value>, String> {
    if let Some(raw) = code.map(str::trim).filter(|s| !s.is_empty()) {
        let found = LANGUAGES
            .iter()
            .find(|l| l.code.eq_ignore_ascii_case(raw))
            .ok_or_else(|| format!("unsupported language code `{raw}`"))?;
        return Ok(vec![lang_to_json(found)]);
    }
    Ok(LANGUAGES.iter().map(lang_to_json).collect())
}

/// Lists supported InfiTrans domains (`"it_software"` normalizes to `"it"`).
///
/// # Errors
///
/// Returns an error string when an unknown domain `code` is provided.
pub fn list_domains(code: Option<&str>) -> Result<Vec<Value>, String> {
    if let Some(raw) = code.map(str::trim).filter(|s| !s.is_empty()) {
        let norm = normalize_domain_code(raw);
        let found = DOMAINS
            .iter()
            .find(|d| d.code == norm)
            .ok_or_else(|| format!("unsupported domain code `{raw}`"))?;
        return Ok(vec![domain_to_json(found)]);
    }
    Ok(DOMAINS.iter().map(domain_to_json).collect())
}

/// Resolves the active LLM model route using the exact 5-tier cascade from `model_router.py`.
#[must_use]
pub fn resolve_model_route(
    source_lang: &str,
    target_lang: &str,
    domain: Option<&str>,
    routes: &BTreeMap<String, String>,
    default_model: &str,
) -> Value {
    let src_raw = source_lang.trim();
    let tgt_raw = target_lang.trim();
    let dom_norm = normalize_domain_code(domain.unwrap_or("general"));
    let src_key = src_raw.to_ascii_lowercase().replace('-', "_");
    let tgt_key = tgt_raw.to_ascii_lowercase().replace('-', "_");
    let candidates = [
        format!("{src_key}_{tgt_key}_{dom_norm}"),
        format!("{src_key}_{tgt_key}"),
        src_key.clone(),
        format!("domain_{dom_norm}"),
    ];
    for key in &candidates {
        if let Some(model) = routes.get(key) {
            return json!({
                "sourceLang": src_raw,
                "targetLang": tgt_raw,
                "domain": dom_norm,
                "model": model,
                "defaultModel": default_model,
                "isOverride": true,
            });
        }
    }
    json!({
        "sourceLang": src_raw,
        "targetLang": tgt_raw,
        "domain": dom_norm,
        "model": default_model,
        "defaultModel": default_model,
        "isOverride": false,
    })
}

fn contains_keyword_word_boundary(haystack: &str, keyword: &str) -> bool {
    if keyword.is_empty() {
        return false;
    }
    let h = haystack.as_bytes();
    let k = keyword.as_bytes();
    let mut start = 0;
    while let Some(rel) = haystack[start..].find(keyword) {
        let pos = start + rel;
        let end = pos + k.len();
        let left_ok = pos == 0 || !h[pos - 1].is_ascii_alphanumeric();
        let right_ok = end == h.len() || !h[end].is_ascii_alphanumeric();
        if left_ok && right_ok {
            return true;
        }
        start = pos + 1;
    }
    false
}

/// Deterministic zero-token System-1 domain classifier (`outputTokens == 0`).
#[must_use]
pub fn decide_domain(text: &str) -> Value {
    let lowered = text.to_ascii_lowercase();
    let mut best_code = "general";
    let mut best_hits: usize = 0;
    let mut total_hits: usize = 0;
    let mut scores = Map::new();

    for dom in DOMAINS {
        let mut hits: usize = 0;
        for kw in dom.keywords {
            if contains_keyword_word_boundary(&lowered, kw) {
                hits += 1;
            }
        }
        total_hits += hits;
        if hits > best_hits {
            best_hits = hits;
            best_code = dom.code;
        }
        scores.insert(dom.code.to_owned(), json!(hits));
    }
    let confidence = if total_hits == 0 {
        0.5_f64
    } else {
        let ratio = (best_hits as f64) / (total_hits as f64);
        (0.5 + 0.5 * ratio).min(0.99)
    };
    let scores_json = Value::Object(scores).to_string();
    json!({
        "domain": best_code,
        "confidence": (confidence * 10_000.0).round() / 10_000.0,
        "scoresJson": scores_json,
        "outputTokens": 0,
    })
}

fn extract_digit_tokens(text: &str) -> BTreeSet<String> {
    let mut out = BTreeSet::new();
    let mut cur = String::new();
    for ch in text.chars() {
        if ch.is_ascii_digit() {
            cur.push(ch);
        } else if !cur.is_empty() {
            out.insert(std::mem::take(&mut cur));
        }
    }
    if !cur.is_empty() {
        out.insert(cur);
    }
    out
}

/// Deterministic zero-token translation quality evaluator (`outputTokens == 0`).
#[must_use]
pub fn decide_quality(source_text: &str, translated_text: &str) -> Value {
    let src = source_text.trim();
    let tgt = translated_text.trim();
    let mut score: f64 = 1.0;
    let mut issues: Vec<&'static str> = Vec::new();

    if tgt.is_empty() {
        score = 0.0;
        issues.push("empty_translation");
    } else {
        if !src.is_empty() && src.eq_ignore_ascii_case(tgt) && src.chars().count() >= 4 {
            score -= 0.45;
            issues.push("identical_to_source");
        }
        let src_len = src.chars().count();
        let tgt_len = tgt.chars().count();
        if src_len >= 10 {
            let ratio = (tgt_len as f64) / (src_len as f64);
            if !(0.25..=4.0).contains(&ratio) {
                score -= 0.30;
                issues.push("length_ratio_outlier");
            }
        }
        let src_nums = extract_digit_tokens(src);
        let tgt_nums = extract_digit_tokens(tgt);
        if !src_nums.is_empty() && !src_nums.is_subset(&tgt_nums) {
            score -= 0.25;
            issues.push("missing_numeric_token");
        }
    }

    let clamped = (score.clamp(0.0, 1.0) * 10_000.0).round() / 10_000.0;
    let passed = clamped >= 0.7 && !issues.contains(&"empty_translation");
    json!({
        "score": clamped,
        "passed": passed,
        "issues": issues,
        "outputTokens": 0,
    })
}

/// Canonical GAP protocol version advertised by InfiTrans (`Milestone M22+M23`).
pub const GAP_VERSION: &str = "2.2.0";

/// Returns live adaptive-engine metadata for this in-process / stdio Rust connector.
#[must_use]
pub fn engine_status(transport_label: &str) -> Value {
    let logical_cores = std::thread::available_parallelism()
        .map(std::num::NonZeroUsize::get)
        .unwrap_or(1);
    json!({
        "gapVersion": GAP_VERSION,
        "transport": transport_label,
        "adaptiveEngine": true,
        "negativeOnlyFilters": true,
        "artifactRefEnvelope": true,
        "costBudgetCap": true,
        "adapterDocsEnabled": true,
        "unoBridgeSupported": true,
        "logicalCores": logical_cores,
        "cacheable": false,
    })
}

/// Returns active `[a2a]` dual-tier runtime profile posture (`PROF-001`..`PROF-008`).
#[must_use]
pub fn a2a_profile_status(a2a: &A2aSectionConfig) -> Value {
    let eff = a2a.effective_fleet_introspection_enabled();
    let mut extensions = vec!["https://gap-protocol.org/ext/runtime-profile/v1"];
    if eff {
        extensions.push("https://gap-protocol.org/ext/fleet-introspection/v1");
    }
    let profile = match a2a.runtime_profile {
        A2aRuntimeProfile::Lite => "lite",
        A2aRuntimeProfile::Enterprise => "enterprise",
    };
    let tier = match a2a.fleet_introspection.max_trust_tier {
        TrustTier::T0 => "T0",
        TrustTier::T1 => "T1",
        TrustTier::T2 => "T2",
    };
    json!({
        "gapVersion": GAP_VERSION,
        "runtimeProfile": profile,
        "fleetIntrospectionEnabled": eff,
        "requireMtlsOrIpc": a2a.fleet_introspection.require_mtls_or_ipc,
        "maxTrustTier": tier,
        "maxEntries": a2a.fleet_introspection.max_entries,
        "extensions": extensions,
    })
}

/// Returns `gap-ngc-docs` (`adapter-docs`) capability metadata (`DOC-001`..`DOC-016`).
#[must_use]
pub fn docs_adapter_status() -> Value {
    json!({
        "gapVersion": GAP_VERSION,
        "adapterDocsEnabled": true,
        "supportedKinds": ["obsidian", "docs", "pdf", "office"],
        "retrievalMode": "vectorless",
        "allowOfficeWriteDefault": false,
        "unoBridgeSupported": true,
        "operations": [
            "doc_outline", "doc_search", "doc_section", "doc_links",
            "vault_open_tasks", "vault_canvas_graph", "office_read_sheet",
            "office_convert", "office_recalculate", "office_live_status",
            "office_live_read", "office_live_apply", "office_write_workbook",
            "office_write_deck", "vault_create_note", "vault_append_note",
            "vault_update_section", "vault_toggle_task"
        ],
        "mutationOperations": [
            "office_write_workbook", "office_write_deck", "office_live_apply",
            "vault_create_note", "vault_append_note", "vault_update_section",
            "vault_toggle_task"
        ],
    })
}

/// Validates an [`ArtifactRef`] JSON payload strictly via `gap_core::artifact` (`MED-001`..`MED-003`).
///
/// # Errors
///
/// Returns a sanitized error message if deserialization or validation fails.
pub fn validate_artifact_ref_json(payload: &Value) -> Result<Value, String> {
    let artifact: ArtifactRef = serde_json::from_value(payload.clone())
        .map_err(|e| format!("invalid ArtifactRef payload: {e}"))?;
    artifact.validate().map_err(|e| e.to_string())?;
    json!({
        "valid": true,
        "artifactId": artifact.artifact_id,
        "uri": artifact.uri,
        "mimeType": artifact.mime_type,
        "byteSize": artifact.byte_size,
        "blake3Digest": artifact.blake3_digest,
        "ttlSecs": artifact.ttl_secs,
    })
    .pipe_ok()
}

/// Evaluates an estimated job cost against [`CostBudgetCap`] (`MED-005`).
///
/// # Errors
///
/// Returns a sanitized error string if the cap configuration is invalid or cost exceeds `max_cost_micros`.
pub fn check_cost_budget(
    cost_micros: u64,
    max_cost_micros: u64,
    require_approval_above_micros: u64,
) -> Result<Value, String> {
    let cap = CostBudgetCap {
        max_cost_micros,
        require_approval_above_micros,
    };
    let decision = cap.check_cost(cost_micros).map_err(|e| e.to_string())?;
    let decision_str = match decision {
        CostGateDecision::Allowed => "allowed",
        CostGateDecision::RequiresApproval => "requires_approval",
    };
    Ok(json!({
        "decision": decision_str,
        "costMicros": cost_micros,
        "maxCostMicros": max_cost_micros,
        "requireApprovalAboveMicros": require_approval_above_micros,
        "requiresApproval": decision == CostGateDecision::RequiresApproval,
    }))
}

trait PipeOk: Sized {
    fn pipe_ok<E>(self) -> Result<Self, E> {
        Ok(self)
    }
}
impl PipeOk for Value {}

/// Collects ONLY `MODEL` and `MODEL_*` routing entries from an env iterator (never reads secrets).
#[must_use]
pub fn collect_model_routes_from_env<I, K, V>(env_vars: I) -> (BTreeMap<String, String>, String)
where
    I: IntoIterator<Item = (K, V)>,
    K: AsRef<str>,
    V: AsRef<str>,
{
    let mut routes = BTreeMap::new();
    let mut default_model = DEFAULT_MODEL_NAME.to_owned();
    for (k, v) in env_vars {
        let key = k.as_ref();
        let val = v.as_ref().trim();
        if val.is_empty() {
            continue;
        }
        if key == "MODEL" {
            default_model = val.to_owned();
        } else if let Some(rest) = key.strip_prefix("MODEL_")
            && !rest.is_empty()
        {
            routes.insert(rest.to_ascii_lowercase(), val.to_owned());
        }
    }
    (routes, default_model)
}

/// Dispatches pure-CLI subcommands for `gap-ngc-cli` (`protocol = "cli"`, `CMP-060`).
///
/// Supported subcommands:
/// - `list-languages [--code <code>]`
/// - `list-domains [--code <code>]`
/// - `resolve-route --source <src> --target <tgt> [--domain <dom>]`
/// - `decide-domain --text <text>`
/// - `decide-quality --source <src> --target <tgt>`
/// - `engine-status`
///
/// # Errors
///
/// Returns an error string on unknown subcommands, unknown flags, missing required arguments,
/// or invalid language/domain codes.
pub fn run_cli_subcommand(
    args: &[String],
    routes: &BTreeMap<String, String>,
    default_model: &str,
) -> Result<Value, String> {
    let Some((cmd, rest)) = args.split_first() else {
        return Err("missing cli subcommand".to_owned());
    };
    let take_flag = |idx: &mut usize, flag: &str| -> Result<String, String> {
        *idx += 1;
        let val = rest
            .get(*idx)
            .ok_or_else(|| format!("missing value for `{flag}`"))?;
        Ok(val.clone())
    };
    let take_opt_flag = |idx: &mut usize| -> Option<String> {
        let next = rest.get(*idx + 1)?;
        if next.starts_with("--") {
            return None;
        }
        *idx += 1;
        let trimmed = next.trim();
        if trimmed.is_empty() {
            None
        } else {
            Some(trimmed.to_owned())
        }
    };
    match cmd.as_str() {
        "list-languages" => {
            let mut code: Option<String> = None;
            let mut i = 0;
            while i < rest.len() {
                if rest[i] == "--code" {
                    code = take_opt_flag(&mut i);
                } else {
                    return Err(format!("unknown flag `{}` for list-languages", rest[i]));
                }
                i += 1;
            }
            Ok(Value::Array(list_languages(code.as_deref())?))
        }
        "list-domains" => {
            let mut code: Option<String> = None;
            let mut i = 0;
            while i < rest.len() {
                if rest[i] == "--code" {
                    code = take_opt_flag(&mut i);
                } else {
                    return Err(format!("unknown flag `{}` for list-domains", rest[i]));
                }
                i += 1;
            }
            Ok(Value::Array(list_domains(code.as_deref())?))
        }
        "resolve-route" => {
            let mut source: Option<String> = None;
            let mut target: Option<String> = None;
            let mut domain: Option<String> = None;
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--source" => source = Some(take_flag(&mut i, "--source")?),
                    "--target" => target = Some(take_flag(&mut i, "--target")?),
                    "--domain" => domain = take_opt_flag(&mut i),
                    other => return Err(format!("unknown flag `{other}` for resolve-route")),
                }
                i += 1;
            }
            let src = source.ok_or_else(|| "resolve-route requires --source".to_owned())?;
            let tgt = target.ok_or_else(|| "resolve-route requires --target".to_owned())?;
            Ok(resolve_model_route(
                &src,
                &tgt,
                domain.as_deref(),
                routes,
                default_model,
            ))
        }
        "decide-domain" => {
            let mut text: Option<String> = None;
            let mut i = 0;
            while i < rest.len() {
                if rest[i] == "--text" {
                    text = Some(take_flag(&mut i, "--text")?);
                } else {
                    return Err(format!("unknown flag `{}` for decide-domain", rest[i]));
                }
                i += 1;
            }
            let t = text.ok_or_else(|| "decide-domain requires --text".to_owned())?;
            Ok(decide_domain(&t))
        }
        "decide-quality" => {
            let mut source: Option<String> = None;
            let mut target: Option<String> = None;
            let mut i = 0;
            while i < rest.len() {
                match rest[i].as_str() {
                    "--source" => source = Some(take_flag(&mut i, "--source")?),
                    "--target" => target = Some(take_flag(&mut i, "--target")?),
                    other => return Err(format!("unknown flag `{other}` for decide-quality")),
                }
                i += 1;
            }
            let src = source.ok_or_else(|| "decide-quality requires --source".to_owned())?;
            let tgt = target.ok_or_else(|| "decide-quality requires --target".to_owned())?;
            Ok(decide_quality(&src, &tgt))
        }
        "engine-status" => {
            if !rest.is_empty() {
                return Err(format!("engine-status accepts no flags (got `{}`)", rest[0]));
            }
            Ok(engine_status("cli"))
        }
        "a2a-profile" => {
            if !rest.is_empty() {
                return Err(format!("a2a-profile accepts no flags (got `{}`)", rest[0]));
            }
            Ok(a2a_profile_status(&A2aSectionConfig::default()))
        }
        "docs-status" => {
            if !rest.is_empty() {
                return Err(format!("docs-status accepts no flags (got `{}`)", rest[0]));
            }
            Ok(docs_adapter_status())
        }
        other => Err(format!("unknown cli subcommand `{other}`")),
    }
}

/// Builds a Strict Zero-MCP [`BranchSpec`] (`protocol = "peer"`) for mounting an in-process
/// [`InfiTransInprocConnector`] via `EmbeddedGatewayBuilder::with_branch_config(...)` (`FED-013`).
///
/// # Errors
///
/// Returns [`ServerConfigError`] if serializing or validating the generated branch spec fails.
pub fn build_inproc_branch_spec(
    id: BranchId,
    trust: TrustTier,
) -> Result<BranchSpec, ServerConfigError> {
    let trust_str = match trust {
        TrustTier::T0 => "T0",
        TrustTier::T1 => "T1",
        TrustTier::T2 => "T2",
    };
    let spec_json = json!({
        "id": id.as_str(),
        "protocol": "peer",
        "trust": trust_str,
        "peer": {
            "transport": "unix",
            "endpoint": format!("unix:///in-process/{}.sock", id.as_str()),
        }
    });
    serde_json::from_value::<BranchSpec>(spec_json).map_err(|err| {
        ServerConfigError::Config(ConfigError::InvalidEntry {
            path: "branches[]".to_owned(),
            reason: format!("failed to build in-process peer BranchSpec: {err}"),
        })
    })
}

/// Native Rust InfiTrans [`Connector`] reusable for both Model A (in-process) and Model B (`stdio://`).
#[derive(Debug, Clone)]
pub struct InfiTransInprocConnector {
    prefix: String,
    type_prefix: String,
    transport_label: String,
    routes: BTreeMap<String, String>,
    default_model: String,
    schema_sdl: String,
    spec_hash: String,
}

impl InfiTransInprocConnector {
    /// Creates a new connector with validated field `prefix` and explicit routing table.
    ///
    /// # Errors
    ///
    /// Returns an error string if `prefix` fails `^[a-z][a-zA-Z0-9_]{0,23}$`.
    pub fn new(
        prefix: &str,
        transport_label: &str,
        routes: BTreeMap<String, String>,
        default_model: String,
    ) -> Result<Self, String> {
        let norm_prefix = validate_prefix(prefix)?;
        let type_prefix = pascal_case_prefix(&norm_prefix);
        let schema_sdl = format!(
            "type {tp}Language {{\n\
             \x20 code: String!\n\
             \x20 name: String!\n\
             \x20 nativeName: String!\n\
             \x20 script: String!\n\
             \x20 hasSpaces: Boolean!\n\
             \x20 flagEmoji: String!\n\
             }}\n\
             type {tp}Domain {{\n\
             \x20 code: String!\n\
             \x20 name: String!\n\
             \x20 preserveEnglishTerms: Boolean!\n\
             \x20 builtInTermsCount: Int!\n\
             }}\n\
             type {tp}ModelRoute {{\n\
             \x20 sourceLang: String!\n\
             \x20 targetLang: String!\n\
             \x20 domain: String!\n\
             \x20 model: String!\n\
             \x20 defaultModel: String!\n\
             \x20 isOverride: Boolean!\n\
             }}\n\
             type {tp}DomainDecision {{\n\
             \x20 domain: String!\n\
             \x20 confidence: Float!\n\
             \x20 scoresJson: String!\n\
             \x20 outputTokens: Int!\n\
             }}\n\
             type {tp}QualityDecision {{\n\
             \x20 score: Float!\n\
             \x20 passed: Boolean!\n\
             \x20 issues: [String!]!\n\
             \x20 outputTokens: Int!\n\
             }}\n\
             type {tp}EngineStatus {{\n\
             \x20 gapVersion: String!\n\
             \x20 transport: String!\n\
             \x20 adaptiveEngine: Boolean!\n\
             \x20 negativeOnlyFilters: Boolean!\n\
             \x20 artifactRefEnvelope: Boolean!\n\
             \x20 costBudgetCap: Boolean!\n\
             \x20 adapterDocsEnabled: Boolean!\n\
             \x20 unoBridgeSupported: Boolean!\n\
             \x20 logicalCores: Int!\n\
             \x20 cacheable: Boolean!\n\
             }}\n\
             type {tp}A2aProfile {{\n\
             \x20 gapVersion: String!\n\
             \x20 runtimeProfile: String!\n\
             \x20 fleetIntrospectionEnabled: Boolean!\n\
             \x20 requireMtlsOrIpc: Boolean!\n\
             \x20 maxTrustTier: String!\n\
             \x20 maxEntries: Int!\n\
             \x20 extensions: [String!]!\n\
             }}\n\
             type {tp}DocsStatus {{\n\
             \x20 gapVersion: String!\n\
             \x20 adapterDocsEnabled: Boolean!\n\
             \x20 supportedKinds: [String!]!\n\
             \x20 retrievalMode: String!\n\
             \x20 allowOfficeWriteDefault: Boolean!\n\
             \x20 unoBridgeSupported: Boolean!\n\
             \x20 operations: [String!]!\n\
             \x20 mutationOperations: [String!]!\n\
             }}\n\
             type {tp}ArtifactCheck {{\n\
             \x20 valid: Boolean!\n\
             \x20 uri: String!\n\
             \x20 artifactId: String!\n\
             }}\n\
             type {tp}CostBudgetCheck {{\n\
             \x20 decision: String!\n\
             \x20 costMicros: Int!\n\
             \x20 maxCostMicros: Int!\n\
             \x20 requireApprovalAboveMicros: Int!\n\
             \x20 requiresApproval: Boolean!\n\
             }}\n\
             type Query {{\n\
             \x20 {p}ListLanguages(code: String): [{tp}Language!]! @cost(weight: 1)\n\
             \x20 {p}ListDomains(code: String): [{tp}Domain!]! @cost(weight: 1)\n\
             \x20 {p}ResolveModelRoute(sourceLang: String!, targetLang: String!, domain: String): {tp}ModelRoute! @cost(weight: 1)\n\
             \x20 {p}DecideDomain(text: String!): {tp}DomainDecision! @cost(weight: 1)\n\
             \x20 {p}DecideQuality(sourceText: String!, translatedText: String!): {tp}QualityDecision! @cost(weight: 1)\n\
             \x20 {p}EngineStatus: {tp}EngineStatus! @cost(weight: 1)\n\
             \x20 {p}A2aProfile: {tp}A2aProfile! @cost(weight: 1)\n\
             \x20 {p}DocsStatus: {tp}DocsStatus! @cost(weight: 1)\n\
             \x20 {p}ValidateArtifactUri(uri: String!): {tp}ArtifactCheck! @cost(weight: 1)\n\
             \x20 {p}CheckCostBudget(costMicros: Int!, maxCostMicros: Int!, requireApprovalAboveMicros: Int!): {tp}CostBudgetCheck! @cost(weight: 1)\n\
             }}\n",
            p = norm_prefix,
            tp = type_prefix,
        );
        let hash_input = format!("infitrans:{norm_prefix}:{transport_label}:{schema_sdl}");
        let spec_hash = hex_encode(&blake3_hash(hash_input.as_bytes()));
        Ok(Self {
            prefix: norm_prefix,
            type_prefix,
            transport_label: transport_label.to_owned(),
            routes,
            default_model,
            schema_sdl,
            spec_hash,
        })
    }

    /// Creates a connector reading ONLY `MODEL` and `MODEL_*` keys from `env_vars`.
    ///
    /// # Errors
    ///
    /// Returns an error string if `prefix` is invalid.
    pub fn from_env_iter<I, K, V>(
        prefix: &str,
        transport_label: &str,
        env_vars: I,
    ) -> Result<Self, String>
    where
        I: IntoIterator<Item = (K, V)>,
        K: AsRef<str>,
        V: AsRef<str>,
    {
        let (routes, default_model) = collect_model_routes_from_env(env_vars);
        Self::new(prefix, transport_label, routes, default_model)
    }

    fn op_name(&self, suffix: &str) -> String {
        format!("{}{suffix}", self.prefix)
    }

    fn str_arg(args: &Map<String, Value>, key: &str) -> Option<String> {
        args.get(key)
            .and_then(Value::as_str)
            .map(std::borrow::ToOwned::to_owned)
    }

    fn execute_op(&self, operation: &str, args: &Map<String, Value>) -> NgcResult<Vec<Value>> {
        let Some(suffix) = operation.strip_prefix(&self.prefix) else {
            return Err(NgcErrorInfo::new(
                NgcErrorCode::NotFound,
                format!("unknown operation `{operation}`"),
            ));
        };
        match suffix {
            "ListLanguages" => {
                let code = Self::str_arg(args, "code");
                list_languages(code.as_deref())
                    .map_err(|msg| NgcErrorInfo::new(NgcErrorCode::InvalidArgument, msg))
            }
            "ListDomains" => {
                let code = Self::str_arg(args, "code");
                list_domains(code.as_deref())
                    .map_err(|msg| NgcErrorInfo::new(NgcErrorCode::InvalidArgument, msg))
            }
            "ResolveModelRoute" => {
                let src = Self::str_arg(args, "sourceLang").ok_or_else(|| {
                    NgcErrorInfo::new(
                        NgcErrorCode::InvalidArgument,
                        "ResolveModelRoute requires `sourceLang`",
                    )
                })?;
                let tgt = Self::str_arg(args, "targetLang").ok_or_else(|| {
                    NgcErrorInfo::new(
                        NgcErrorCode::InvalidArgument,
                        "ResolveModelRoute requires `targetLang`",
                    )
                })?;
                let dom = Self::str_arg(args, "domain");
                Ok(vec![resolve_model_route(
                    &src,
                    &tgt,
                    dom.as_deref(),
                    &self.routes,
                    &self.default_model,
                )])
            }
            "DecideDomain" => {
                let text = Self::str_arg(args, "text").ok_or_else(|| {
                    NgcErrorInfo::new(
                        NgcErrorCode::InvalidArgument,
                        "DecideDomain requires `text`",
                    )
                })?;
                Ok(vec![decide_domain(&text)])
            }
            "DecideQuality" => {
                let src = Self::str_arg(args, "sourceText").ok_or_else(|| {
                    NgcErrorInfo::new(
                        NgcErrorCode::InvalidArgument,
                        "DecideQuality requires `sourceText`",
                    )
                })?;
                let tgt = Self::str_arg(args, "translatedText").ok_or_else(|| {
                    NgcErrorInfo::new(
                        NgcErrorCode::InvalidArgument,
                        "DecideQuality requires `translatedText`",
                    )
                })?;
                Ok(vec![decide_quality(&src, &tgt)])
            }
            "EngineStatus" => Ok(vec![engine_status(&self.transport_label)]),
            "A2aProfile" => Ok(vec![a2a_profile_status(&A2aSectionConfig::default())]),
            "DocsStatus" => Ok(vec![docs_adapter_status()]),
            "ValidateArtifactUri" => {
                let uri = Self::str_arg(args, "uri").ok_or_else(|| {
                    NgcErrorInfo::new(
                        NgcErrorCode::InvalidArgument,
                        "ValidateArtifactUri requires `uri`",
                    )
                })?;
                validate_artifact_uri(&uri)
                    .map_err(|e| NgcErrorInfo::new(NgcErrorCode::InvalidArgument, e.to_string()))?;
                Ok(vec![json!({
                    "valid": true,
                    "uri": uri,
                    "artifactId": "",
                })])
            }
            "CheckCostBudget" => {
                let get_u64 = |k: &str| -> NgcResult<u64> {
                    args.get(k)
                        .and_then(|v| v.as_u64().or_else(|| v.as_f64().filter(|f| *f >= 0.0 && f.fract() == 0.0).map(|f| f as u64)))
                        .ok_or_else(|| {
                            NgcErrorInfo::new(
                                NgcErrorCode::InvalidArgument,
                                format!("CheckCostBudget requires non-negative integer `{k}`"),
                            )
                        })
                };
                let cost = get_u64("costMicros")?;
                let max_cost = get_u64("maxCostMicros")?;
                let approve_above = get_u64("requireApprovalAboveMicros")?;
                check_cost_budget(cost, max_cost, approve_above)
                    .map(|v| vec![v])
                    .map_err(|msg| NgcErrorInfo::new(NgcErrorCode::InvalidArgument, msg))
            }
            _ => Err(NgcErrorInfo::new(
                NgcErrorCode::NotFound,
                format!("unknown operation `{operation}`"),
            )),
        }
    }

    fn build_op_descriptor(
        &self,
        suffix: &str,
        description: &str,
        return_kind: &str,
        key_fields: &[&str],
    ) -> OperationDescriptor {
        let mut annotations = HashMap::new();
        annotations.insert("synopsis".to_owned(), description.to_owned());
        annotations.insert("returnKind".to_owned(), return_kind.to_owned());
        annotations.insert("transport".to_owned(), self.transport_label.clone());
        OperationDescriptor {
            name: self.op_name(suffix),
            kind: OpKind::Query as i32,
            description: description.to_owned(),
            side_effect_hint: SideEffectHint::SeNone as i32,
            idempotent_hint: true,
            cost_weight: 1,
            key_fields: key_fields.iter().map(|s| (*s).to_owned()).collect(),
            annotations,
            ..OperationDescriptor::default()
        }
    }

    fn description(&self) -> ConnectorDescription {
        ConnectorDescription {
            connector_id: format!("infitrans_{}", self.prefix),
            connector_version: env!("CARGO_PKG_VERSION").to_owned(),
            ngc_version: NGC_WIRE_VERSION.to_owned(),
            protocol: ProtoProtocol::Custom as i32,
            spec_hash: self.spec_hash.clone(),
            capabilities: Some(Capabilities {
                foreach_batch: true,
                explain: true,
                sketch: true,
                idempotency: true,
                ..Capabilities::default()
            }),
            limits: Some(Limits {
                max_batch_size: 64,
                max_in_flight: 64,
                max_page_size: 200,
                default_timeout_ms: 10_000,
                max_response_bytes: 1_048_576,
            }),
            schema_sdl: self.schema_sdl.clone(),
            operations: vec![
                self.build_op_descriptor(
                    "ListLanguages",
                    "List supported InfiTrans ISO 639-1 translation languages.",
                    "list",
                    &["code"],
                ),
                self.build_op_descriptor(
                    "ListDomains",
                    "List supported InfiTrans translation domains and terminology counts.",
                    "list",
                    &["code"],
                ),
                self.build_op_descriptor(
                    "ResolveModelRoute",
                    "Resolve the active LLM model route using the 5-tier cascade.",
                    "object",
                    &[],
                ),
                self.build_op_descriptor(
                    "DecideDomain",
                    "Deterministic zero-token System-1 domain classifier (outputTokens == 0).",
                    "object",
                    &[],
                ),
                self.build_op_descriptor(
                    "DecideQuality",
                    "Deterministic zero-token translation quality checker (outputTokens == 0).",
                    "object",
                    &[],
                ),
                self.build_op_descriptor(
                    "EngineStatus",
                    "Return live adaptive-engine and transport status for this connector.",
                    "object",
                    &[],
                ),
                self.build_op_descriptor(
                    "A2aProfile",
                    "Return active A2A dual-tier runtime profile posture (lite/enterprise).",
                    "object",
                    &[],
                ),
                self.build_op_descriptor(
                    "DocsStatus",
                    "Return gap-ngc-docs (vectorless PDF/Office/Obsidian + UNO bridge) status.",
                    "object",
                    &[],
                ),
                self.build_op_descriptor(
                    "ValidateArtifactUri",
                    "Validate an ArtifactRef URI against MED-002 (forbids data:/javascript:/about:/blob:).",
                    "object",
                    &[],
                ),
                self.build_op_descriptor(
                    "CheckCostBudget",
                    "Evaluate estimated cost against CostBudgetCap (MED-005).",
                    "object",
                    &[],
                ),
            ],
            meta: None,
            auth: None,
        }
    }

    #[must_use]
    pub fn type_prefix(&self) -> &str {
        &self.type_prefix
    }
}

impl Connector for InfiTransInprocConnector {
    fn describe(
        &self,
        request: DescribeRequest,
        _scope: CallScope,
    ) -> impl Future<Output = NgcResult<DescribeResponse>> + Send {
        let not_modified =
            !request.known_spec_hash.is_empty() && request.known_spec_hash == self.spec_hash;
        let resp = if not_modified {
            DescribeResponse {
                not_modified: true,
                description: None,
            }
        } else {
            DescribeResponse {
                not_modified: false,
                description: Some(self.description()),
            }
        };
        ready(Ok(resp))
    }

    fn query(
        &self,
        request: QueryRequest,
        scope: CallScope,
    ) -> impl Future<Output = NgcResult<BoxStream<QueryResponse>>> + Send {
        let this = self.clone();
        async move {
            if scope.cancel.is_cancelled() {
                return Err(NgcErrorInfo::new(
                    NgcErrorCode::Cancelled,
                    "in-process query cancelled",
                ));
            }
            if std::time::Instant::now() >= scope.deadline.into_std() {
                return Err(NgcErrorInfo::new(
                    NgcErrorCode::DeadlineExceeded,
                    "in-process query deadline exceeded",
                ));
            }
            let req_json = to_json_value(&request)?;
            let base_args = req_json
                .get("arguments")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let foreach_items = req_json
                .get("foreach")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            if request.foreach.len() > 64 {
                return Err(NgcErrorInfo::new(
                    NgcErrorCode::InvalidArgument,
                    format!(
                        "foreach batch size {} exceeds max_batch_size 64",
                        request.foreach.len()
                    ),
                ));
            }
            let mut seen_indices: BTreeSet<u32> = BTreeSet::new();
            for var_set in &request.foreach {
                if !seen_indices.insert(var_set.index) {
                    return Err(NgcErrorInfo::new(
                        NgcErrorCode::InvalidArgument,
                        format!("duplicate foreach VariableSet.index {}", var_set.index),
                    ));
                }
            }

            let mut frames: Vec<NgcResult<QueryResponse>> = Vec::new();
            let mut rows_total: u64 = 0;
            if request.foreach.is_empty() {
                let rows = this.execute_op(&request.operation, &base_args)?;
                rows_total = rows_total.saturating_add(rows.len() as u64);
                let chunk: RowSetChunk = from_json_value(json!({
                    "foreachIndex": 0,
                    "rows": rows,
                    "lastForIndex": true,
                }))?;
                frames.push(Ok(QueryResponse {
                    chunk: Some(query_response::Chunk::Rows(chunk)),
                }));
            } else {
                for (pos, var_set) in request.foreach.iter().enumerate() {
                    if scope.cancel.is_cancelled() {
                        return Err(NgcErrorInfo::new(
                            NgcErrorCode::Cancelled,
                            "in-process foreach query cancelled",
                        ));
                    }
                    if std::time::Instant::now() >= scope.deadline.into_std() {
                        return Err(NgcErrorInfo::new(
                            NgcErrorCode::DeadlineExceeded,
                            "in-process foreach query deadline exceeded",
                        ));
                    }
                    // Read index directly from protobuf struct because canonical JSON uses
                    // skip_default_fields(true), which omits index == 0.
                    let idx = var_set.index;
                    let mut merged = base_args.clone();
                    if let Some(vals) = foreach_items
                        .get(pos)
                        .and_then(|entry| entry.get("values"))
                        .and_then(Value::as_object)
                    {
                        for (k, v) in vals {
                            merged.insert(k.clone(), v.clone());
                        }
                    }
                    let chunk = match this.execute_op(&request.operation, &merged) {
                        Ok(rows) => {
                            rows_total = rows_total.saturating_add(rows.len() as u64);
                            from_json_value(json!({
                                "foreachIndex": idx,
                                "rows": rows,
                                "lastForIndex": true,
                            }))?
                        }
                        Err(ngc_err) => RowSetChunk {
                            foreach_index: idx,
                            rows: Vec::new(),
                            last_for_index: true,
                            error: Some(ngc_err.to_proto()),
                        },
                    };
                    frames.push(Ok(QueryResponse {
                        chunk: Some(query_response::Chunk::Rows(chunk)),
                    }));
                }
            }
            frames.push(Ok(QueryResponse {
                chunk: Some(query_response::Chunk::Complete(Complete {
                    rows_total,
                    upstream_calls: 1,
                    ..Complete::default()
                })),
            }));
            Ok(Box::pin(stream::iter(frames)) as BoxStream<QueryResponse>)
        }
    }

    fn sketch(
        &self,
        request: SketchRequest,
        scope: CallScope,
    ) -> impl Future<Output = NgcResult<SketchResponse>> + Send {
        let this = self.clone();
        async move {
            const MAX_SKETCH_SAMPLE_SIZE: u32 = 100_000;
            if scope.cancel.is_cancelled() {
                return Err(NgcErrorInfo::new(
                    NgcErrorCode::Cancelled,
                    "in-process sketch cancelled",
                ));
            }
            if std::time::Instant::now() >= scope.deadline.into_std() {
                return Err(NgcErrorInfo::new(
                    NgcErrorCode::DeadlineExceeded,
                    "in-process sketch deadline exceeded",
                ));
            }
            if request.salt.is_empty() {
                return Err(NgcErrorInfo::new(
                    NgcErrorCode::InvalidArgument,
                    "SketchRequest.salt must be non-empty (NGC-050)",
                ));
            }
            if request.sample_size == 0 || request.sample_size > MAX_SKETCH_SAMPLE_SIZE {
                return Err(NgcErrorInfo::new(
                    NgcErrorCode::InvalidArgument,
                    format!(
                        "SketchRequest.sample_size must be in 1..={MAX_SKETCH_SAMPLE_SIZE} (NGC-050)"
                    ),
                ));
            }
            let field = request.field_path.trim();
            if field.is_empty() {
                return Err(NgcErrorInfo::new(
                    NgcErrorCode::InvalidArgument,
                    "SketchRequest.field_path must be non-empty",
                ));
            }
            let req_json = to_json_value(&request)?;
            let args = req_json
                .get("arguments")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let rows = this.execute_op(&request.operation, &args)?;
            let sample_cap = request.sample_size as usize;
            let exact = rows.len() <= sample_cap;
            let total = rows.len().min(sample_cap);
            let k = if request.bottom_k == 0 {
                1024usize
            } else {
                (request.bottom_k as usize).min(4096)
            };
            let mut hashes: Vec<u64> = Vec::new();
            let mut distinct: BTreeSet<String> = BTreeSet::new();
            let mut nulls: usize = 0;
            let mut seen_str = false;
            let mut seen_int = false;
            let mut seen_other = false;
            for row in rows.iter().take(total) {
                match row.get(field) {
                    Some(Value::String(s)) => {
                        seen_str = true;
                        distinct.insert(s.clone());
                        let mut input = Vec::with_capacity(request.salt.len() + s.len());
                        input.extend_from_slice(&request.salt);
                        input.extend_from_slice(s.as_bytes());
                        let digest = blake3_hash(&input);
                        let mut buf = [0u8; 8];
                        buf.copy_from_slice(&digest[..8]);
                        hashes.push(u64::from_le_bytes(buf));
                    }
                    Some(Value::Null) | None => nulls += 1,
                    Some(Value::Number(n)) => {
                        if n.is_i64() || n.is_u64() {
                            seen_int = true;
                        } else {
                            seen_other = true;
                        }
                        let s = n.to_string();
                        distinct.insert(s.clone());
                        let mut input = Vec::with_capacity(request.salt.len() + s.len());
                        input.extend_from_slice(&request.salt);
                        input.extend_from_slice(s.as_bytes());
                        let digest = blake3_hash(&input);
                        let mut buf = [0u8; 8];
                        buf.copy_from_slice(&digest[..8]);
                        hashes.push(u64::from_le_bytes(buf));
                    }
                    Some(other) => {
                        seen_other = true;
                        let s = other.to_string();
                        distinct.insert(s.clone());
                        let mut input = Vec::with_capacity(request.salt.len() + s.len());
                        input.extend_from_slice(&request.salt);
                        input.extend_from_slice(s.as_bytes());
                        let digest = blake3_hash(&input);
                        let mut buf = [0u8; 8];
                        buf.copy_from_slice(&digest[..8]);
                        hashes.push(u64::from_le_bytes(buf));
                    }
                }
            }
            let value_kind = if seen_str && !seen_int && !seen_other {
                "string"
            } else if seen_int && !seen_str && !seen_other {
                "integer"
            } else {
                "other"
            };
            hashes.sort_unstable();
            hashes.dedup();
            hashes.truncate(k);
            let non_null = total.saturating_sub(nulls);
            let null_ratio = if total == 0 {
                0.0
            } else {
                (nulls as f64) / (total as f64)
            };
            let uniqueness_ratio = if non_null == 0 {
                0.0
            } else {
                (distinct.len() as f64) / (non_null as f64)
            };
            Ok(SketchResponse {
                distinct_estimate: distinct.len() as u64,
                null_ratio,
                uniqueness_ratio,
                bottom_k_hashes: hashes,
                sample_count: u32::try_from(total).unwrap_or(u32::MAX),
                value_kind: value_kind.to_owned(),
                exact,
            })
        }
    }

    fn health(
        &self,
        _request: HealthRequest,
        _scope: CallScope,
    ) -> impl Future<Output = NgcResult<HealthResponse>> + Send {
        ready(Ok(HealthResponse {
            status: ServingStatus::Serving as i32,
            version: NGC_WIRE_VERSION.to_owned(),
            details: None,
        }))
    }

    fn explain(
        &self,
        request: QueryRequest,
        _scope: CallScope,
    ) -> impl Future<Output = NgcResult<ExplainResponse>> + Send {
        let native_query = format!(
            "INFITRANS_{}({})",
            self.transport_label.to_ascii_uppercase(),
            request.operation
        );
        ready(Ok(ExplainResponse {
            native_query,
            details: None,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use gap_core::config::BranchProtocol;

    #[test]
    fn cli_subcommand_dispatch_and_validation() -> Result<(), String> {
        assert_eq!(DEFAULT_MODEL_NAME, "gemma4:31b-cloud");
        let mut routes = BTreeMap::new();
        routes.insert("ja_vi_legal".to_owned(), "qwen-ja-vi-legal".to_owned());

        let langs = run_cli_subcommand(&["list-languages".to_owned()], &routes, DEFAULT_MODEL_NAME)?;
        assert_eq!(langs.as_array().map(Vec::len), Some(15));
        let langs_eof = run_cli_subcommand(
            &["list-languages".to_owned(), "--code".to_owned()],
            &routes,
            DEFAULT_MODEL_NAME,
        )?;
        assert_eq!(langs_eof.as_array().map(Vec::len), Some(15));

        let dom = run_cli_subcommand(
            &[
                "list-domains".to_owned(),
                "--code".to_owned(),
                "it_software".to_owned(),
            ],
            &routes,
            DEFAULT_MODEL_NAME,
        )?;
        assert_eq!(dom[0]["code"], "it");
        assert_eq!(dom[0]["builtInTermsCount"], 101);

        let route = run_cli_subcommand(
            &[
                "resolve-route".to_owned(),
                "--source".to_owned(),
                "ja".to_owned(),
                "--target".to_owned(),
                "vi".to_owned(),
                "--domain".to_owned(),
                "legal".to_owned(),
            ],
            &routes,
            DEFAULT_MODEL_NAME,
        )?;
        assert_eq!(route["model"], "qwen-ja-vi-legal");
        assert_eq!(route["isOverride"], true);

        for tail in [
            vec!["--domain".to_owned()],
            vec!["--domain".to_owned(), String::new()],
        ] {
            let mut argv = vec![
                "resolve-route".to_owned(),
                "--source".to_owned(),
                "ja".to_owned(),
                "--target".to_owned(),
                "vi".to_owned(),
            ];
            argv.extend(tail);
            let r_def = run_cli_subcommand(&argv, &routes, DEFAULT_MODEL_NAME)?;
            assert_eq!(r_def["domain"], "general");
            assert_eq!(r_def["model"], "gemma4:31b-cloud");
        }

        let dec = run_cli_subcommand(
            &[
                "decide-domain".to_owned(),
                "--text".to_owned(),
                "GraphQL REST API Docker SDK".to_owned(),
            ],
            &routes,
            DEFAULT_MODEL_NAME,
        )?;
        assert_eq!(dec["domain"], "it");
        assert_eq!(dec["outputTokens"], 0);

        // Word-boundary check: "capital" must NOT match "api"
        let dec_cap = run_cli_subcommand(
            &[
                "decide-domain".to_owned(),
                "--text".to_owned(),
                "capital".to_owned(),
            ],
            &routes,
            DEFAULT_MODEL_NAME,
        )?;
        assert_eq!(dec_cap["domain"], "general");

        let qual = run_cli_subcommand(
            &[
                "decide-quality".to_owned(),
                "--source".to_owned(),
                "Server port 8080 ready".to_owned(),
                "--target".to_owned(),
                "Cong may chu 8080 san sang".to_owned(),
            ],
            &routes,
            DEFAULT_MODEL_NAME,
        )?;
        assert_eq!(qual["passed"], true);
        assert_eq!(qual["outputTokens"], 0);

        let st = run_cli_subcommand(&["engine-status".to_owned()], &routes, DEFAULT_MODEL_NAME)?;
        assert_eq!(st["gapVersion"], "2.2.0");
        assert_eq!(st["cacheable"], false);
        assert_eq!(st["artifactRefEnvelope"], true);
        assert_eq!(st["costBudgetCap"], true);
        assert_eq!(st["adapterDocsEnabled"], true);
        assert_eq!(st["unoBridgeSupported"], true);

        let a2a = run_cli_subcommand(&["a2a-profile".to_owned()], &routes, DEFAULT_MODEL_NAME)?;
        assert_eq!(a2a["runtimeProfile"], "lite");
        assert_eq!(a2a["fleetIntrospectionEnabled"], false);
        assert_eq!(a2a["extensions"].as_array().map(Vec::len), Some(1));

        let docs = run_cli_subcommand(&["docs-status".to_owned()], &routes, DEFAULT_MODEL_NAME)?;
        assert_eq!(docs["adapterDocsEnabled"], true);
        assert_eq!(docs["retrievalMode"], "vectorless");
        assert_eq!(docs["unoBridgeSupported"], true);

        let digest = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
        let valid_ref = validate_artifact_ref_json(&json!({
            "artifact_id": "job-1-vi-pdf",
            "uri": "artifact://acme/job-1-vi.pdf",
            "mime_type": "application/pdf",
            "byte_size": 1024,
            "blake3_digest": digest,
            "ttl_secs": 3600,
            "trust_tier": "T1",
        }))?;
        assert_eq!(valid_ref["valid"], true);
        assert!(validate_artifact_ref_json(&json!({
            "artifact_id": "bad-data",
            "uri": "data:application/pdf;base64,AAAA",
            "mime_type": "application/pdf",
            "byte_size": 4,
            "blake3_digest": digest,
            "ttl_secs": 3600,
            "trust_tier": "T1",
        })).is_err());

        let cb_ok = check_cost_budget(500, 1_000, 500)?;
        assert_eq!(cb_ok["decision"], "allowed");
        let cb_app = check_cost_budget(501, 1_000, 500)?;
        assert_eq!(cb_app["decision"], "requires_approval");
        assert!(check_cost_budget(1_001, 1_000, 500).is_err());

        let mut ent_a2a = A2aSectionConfig {
            runtime_profile: A2aRuntimeProfile::Enterprise,
            ..Default::default()
        };
        ent_a2a.fleet_introspection.enabled = true;
        ent_a2a.validate().map_err(|e| e.to_string())?;
        assert_eq!(a2a_profile_status(&ent_a2a)["fleetIntrospectionEnabled"], true);
        assert_eq!(a2a_profile_status(&ent_a2a)["extensions"].as_array().map(Vec::len), Some(2));

        use gap_core::config::{DocsBranchKind, DocsBranchSpec, LibreOfficeUnoConfigSpec};
        let docs_cfg = DocsBranchSpec {
            kind: DocsBranchKind::Office,
            root_dir: "docs".to_owned(),
            retrieval_mode: gap_core::config::RetrievalMode::Vectorless,
            allow_office_write: false,
            libreoffice_bin: None,
            libreoffice_sandbox: true,
            uno_bridge: Some(LibreOfficeUnoConfigSpec {
                endpoint: "unix:///tmp/lo-uno.sock".to_owned(),
                auth_secret: gap_core::config::SecretRef::Env {
                    var: "GAP_UNO_TOKEN".to_owned(),
                },
                allow_live_write: false,
                timeout_ms: Some(5_000),
                allow_loopback_http: false,
            }),
            denied_globs: vec!["**/.env*".to_owned()],
            denied_tags: Vec::new(),
            max_file_bytes: Some(52_428_800),
            max_zip_ratio: Some(100),
        };
        assert_eq!(docs_cfg.kind, DocsBranchKind::Office);
        assert!(docs_cfg.uno_bridge.is_some());

        assert!(run_cli_subcommand(&["unknown".to_owned()], &routes, DEFAULT_MODEL_NAME).is_err());
        assert!(
            run_cli_subcommand(
                &["list-domains".to_owned(), "--bogus".to_owned()],
                &routes,
                DEFAULT_MODEL_NAME
            )
            .is_err()
        );
        assert!(
            run_cli_subcommand(&["decide-domain".to_owned()], &routes, DEFAULT_MODEL_NAME).is_err()
        );
        Ok(())
    }

    #[test]
    fn inproc_branch_spec_is_zero_mcp_peer() -> Result<(), String> {
        let id = BranchId::new("infitrans_inproc").map_err(|e| e.to_string())?;
        let spec = build_inproc_branch_spec(id, TrustTier::T1).map_err(|e| e.to_string())?;
        assert_eq!(spec.protocol, BranchProtocol::Peer);
        assert!(spec.peer.is_some());
        assert!(spec.mcp.is_none());
        assert_eq!(spec.trust, Some(TrustTier::T1));
        Ok(())
    }

    fn prost_str_struct(pairs: &[(&str, &str)]) -> prost_types::Struct {
        prost_types::Struct {
            fields: pairs
                .iter()
                .map(|(k, v)| {
                    (
                        (*k).to_owned(),
                        prost_types::Value {
                            kind: Some(prost_types::value::Kind::StringValue((*v).to_owned())),
                        },
                    )
                })
                .collect(),
        }
    }

    #[tokio::test]
    async fn query_foreach_index_zero_limits_error_chunk_cancel_deadline_and_rows_total()
    -> Result<(), String> {
        use futures_util::StreamExt;
        use gap_proto::ngc::v1::VariableSet;
        use std::time::Duration;

        let mut routes = BTreeMap::new();
        routes.insert("ja_vi_legal".to_owned(), "qwen-ja-vi-legal".to_owned());
        let conn = InfiTransInprocConnector::new(
            "inproc",
            "in_process",
            routes,
            DEFAULT_MODEL_NAME.to_owned(),
        )?;

        let future_scope = || CallScope::for_test(tokio::time::Instant::now() + Duration::from_secs(10));

        // Out-of-order foreach indices including index 0 + failing index 9
        let req = QueryRequest {
            operation: "inprocResolveModelRoute".to_owned(),
            foreach: vec![
                VariableSet {
                    index: 5,
                    values: Some(prost_str_struct(&[
                        ("sourceLang", "ja"),
                        ("targetLang", "vi"),
                        ("domain", "legal"),
                    ])),
                },
                VariableSet {
                    index: 0,
                    values: Some(prost_str_struct(&[
                        ("sourceLang", "en"),
                        ("targetLang", "vi"),
                    ])),
                },
                VariableSet {
                    index: 9,
                    values: Some(prost_str_struct(&[("sourceLang", "en")])),
                },
            ],
            ..QueryRequest::default()
        };
        let mut s = conn
            .query(req, future_scope())
            .await
            .map_err(|e| format!("{e:?}"))?;
        let mut seen_indices = Vec::new();
        let mut error_indices = Vec::new();
        let mut complete_rows_total = None;
        while let Some(item) = s.next().await {
            let resp = item.map_err(|e| format!("{e:?}"))?;
            match resp.chunk {
                Some(query_response::Chunk::Rows(chunk)) => {
                    assert!(chunk.last_for_index);
                    seen_indices.push(chunk.foreach_index);
                    if chunk.error.is_some() {
                        assert!(chunk.rows.is_empty());
                        error_indices.push(chunk.foreach_index);
                    } else {
                        assert_eq!(chunk.rows.len(), 1);
                    }
                }
                Some(query_response::Chunk::Complete(done)) => {
                    complete_rows_total = Some(done.rows_total);
                }
                None => return Err("unexpected empty QueryResponse chunk".to_owned()),
            }
        }
        assert_eq!(seen_indices, vec![5, 0, 9]);
        assert_eq!(error_indices, vec![9]);
        assert_eq!(complete_rows_total, Some(2));

        // Batch size 65 exceeds max_batch_size 64
        let oversized = QueryRequest {
            operation: "inprocListDomains".to_owned(),
            foreach: (0..65)
                .map(|i| VariableSet {
                    index: i,
                    values: None,
                })
                .collect(),
            ..QueryRequest::default()
        };
        let err = match conn.query(oversized, future_scope()).await {
            Ok(_) => return Err("expected InvalidArgument for foreach len 65".to_owned()),
            Err(e) => e,
        };
        assert_eq!(err.code, NgcErrorCode::InvalidArgument);

        // Duplicate foreach VariableSet.index must be rejected with InvalidArgument (NGC-015/096)
        let dup_idx = QueryRequest {
            operation: "inprocListDomains".to_owned(),
            foreach: vec![
                VariableSet {
                    index: 2,
                    values: None,
                },
                VariableSet {
                    index: 2,
                    values: None,
                },
            ],
            ..QueryRequest::default()
        };
        let dup_err = match conn.query(dup_idx, future_scope()).await {
            Ok(_) => return Err("expected InvalidArgument for duplicate foreach index".to_owned()),
            Err(e) => e,
        };
        assert_eq!(dup_err.code, NgcErrorCode::InvalidArgument);

        // Pre-cancelled scope
        let cancel_scope = future_scope();
        cancel_scope.cancel.cancel();
        let cancel_err = match conn
            .query(
                QueryRequest {
                    operation: "inprocListDomains".to_owned(),
                    ..QueryRequest::default()
                },
                cancel_scope,
            )
            .await
        {
            Ok(_) => return Err("expected Cancelled for pre-cancelled query".to_owned()),
            Err(e) => e,
        };
        assert_eq!(cancel_err.code, NgcErrorCode::Cancelled);

        // Expired deadline
        let expired_scope = CallScope::for_test(tokio::time::Instant::now());
        tokio::time::sleep(Duration::from_millis(2)).await;
        let deadline_err = match conn
            .query(
                QueryRequest {
                    operation: "inprocListDomains".to_owned(),
                    ..QueryRequest::default()
                },
                expired_scope,
            )
            .await
        {
            Ok(_) => return Err("expected DeadlineExceeded for expired query".to_owned()),
            Err(e) => e,
        };
        assert_eq!(deadline_err.code, NgcErrorCode::DeadlineExceeded);
        Ok(())
    }

    #[tokio::test]
    async fn sketch_arguments_value_kind_cancel_and_deadline() -> Result<(), String> {
        use std::time::Duration;

        let conn = InfiTransInprocConnector::new(
            "inproc",
            "in_process",
            BTreeMap::new(),
            DEFAULT_MODEL_NAME.to_owned(),
        )?;
        let future_scope = || CallScope::for_test(tokio::time::Instant::now() + Duration::from_secs(10));

        let str_resp = conn
            .sketch(
                SketchRequest {
                    operation: "inprocListDomains".to_owned(),
                    field_path: "code".to_owned(),
                    arguments: Some(prost_str_struct(&[("code", "it")])),
                    sample_size: 16,
                    salt: b"unit-salt".to_vec(),
                    bottom_k: 16,
                    ..SketchRequest::default()
                },
                future_scope(),
            )
            .await
            .map_err(|e| format!("{e:?}"))?;
        assert_eq!(str_resp.value_kind, "string");
        assert_eq!(str_resp.sample_count, 1);
        assert_eq!(str_resp.distinct_estimate, 1);
        assert!(str_resp.exact);
        assert!(!str_resp.bottom_k_hashes.is_empty());

        let int_resp = conn
            .sketch(
                SketchRequest {
                    operation: "inprocListDomains".to_owned(),
                    field_path: "builtInTermsCount".to_owned(),
                    arguments: Some(prost_str_struct(&[("code", "it")])),
                    sample_size: 16,
                    salt: b"unit-salt".to_vec(),
                    bottom_k: 16,
                    ..SketchRequest::default()
                },
                future_scope(),
            )
            .await
            .map_err(|e| format!("{e:?}"))?;
        assert_eq!(int_resp.value_kind, "integer");
        assert_eq!(int_resp.sample_count, 1);
        assert_eq!(int_resp.distinct_estimate, 1);
        assert!(int_resp.exact);

        let partial_resp = conn
            .sketch(
                SketchRequest {
                    operation: "inprocListLanguages".to_owned(),
                    field_path: "code".to_owned(),
                    sample_size: 5,
                    salt: b"unit-salt".to_vec(),
                    bottom_k: 16,
                    ..SketchRequest::default()
                },
                future_scope(),
            )
            .await
            .map_err(|e| format!("{e:?}"))?;
        assert_eq!(partial_resp.value_kind, "string");
        assert_eq!(partial_resp.sample_count, 5);
        assert_eq!(partial_resp.distinct_estimate, 5);
        assert!(!partial_resp.exact);

        for (label, bad_req) in [
            (
                "empty salt",
                SketchRequest {
                    operation: "inprocListDomains".to_owned(),
                    field_path: "code".to_owned(),
                    sample_size: 10,
                    salt: Vec::new(),
                    ..SketchRequest::default()
                },
            ),
            (
                "zero sample_size",
                SketchRequest {
                    operation: "inprocListDomains".to_owned(),
                    field_path: "code".to_owned(),
                    sample_size: 0,
                    salt: b"unit-salt".to_vec(),
                    ..SketchRequest::default()
                },
            ),
            (
                "oversized sample_size",
                SketchRequest {
                    operation: "inprocListDomains".to_owned(),
                    field_path: "code".to_owned(),
                    sample_size: 100_001,
                    salt: b"unit-salt".to_vec(),
                    ..SketchRequest::default()
                },
            ),
            (
                "empty field_path",
                SketchRequest {
                    operation: "inprocListDomains".to_owned(),
                    field_path: String::new(),
                    sample_size: 10,
                    salt: b"unit-salt".to_vec(),
                    ..SketchRequest::default()
                },
            ),
        ] {
            let bad_err = conn
                .sketch(bad_req, future_scope())
                .await
                .err()
                .ok_or_else(|| format!("expected InvalidArgument for {label}"))?;
            assert_eq!(bad_err.code, NgcErrorCode::InvalidArgument, "{label}");
        }

        let cancel_scope = future_scope();
        cancel_scope.cancel.cancel();
        let cancel_err = conn
            .sketch(
                SketchRequest {
                    operation: "inprocListDomains".to_owned(),
                    field_path: "code".to_owned(),
                    ..SketchRequest::default()
                },
                cancel_scope,
            )
            .await
            .err()
            .ok_or_else(|| "expected Cancelled for pre-cancelled sketch".to_owned())?;
        assert_eq!(cancel_err.code, NgcErrorCode::Cancelled);

        let expired_scope = CallScope::for_test(tokio::time::Instant::now());
        tokio::time::sleep(Duration::from_millis(2)).await;
        let deadline_err = conn
            .sketch(
                SketchRequest {
                    operation: "inprocListDomains".to_owned(),
                    field_path: "code".to_owned(),
                    ..SketchRequest::default()
                },
                expired_scope,
            )
            .await
            .err()
            .ok_or_else(|| "expected DeadlineExceeded for expired sketch".to_owned())?;
        assert_eq!(deadline_err.code, NgcErrorCode::DeadlineExceeded);
        Ok(())
    }
}
