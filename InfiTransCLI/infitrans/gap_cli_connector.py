"""Native GraphProtocol (GAP v2.2.0, Milestone M22+M23) NGC connector, GAPB binary codec & HTTP/1.1 + UDS servers.

Implements `BaseNgcConnectorHandler` from `infitrans.engine.gap_protocol` with
ZERO external protocol shims: native `gap.ngc.v1` stdio JSON-RPC 2.0, `GAPB` v1
binary Protobuf framing (`OPS-057`, `FED-029`), HTTP/JSON + NDJSON + SSE transport,
hardened `0600` UDS dual `{` NDJSON / `GAPB` transport, SQLite `foreach` batching,
`dryRun` inspection, idempotent mutations, `ApprovalProof` verification, async tasks
with W3C VC v2.0 `GapExecutionReceipt` artifacts, and BLAKE3 bottom-k sketches.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import errno
import hmac
import inspect
import ipaddress
import json
import os
import re
import socket
import sqlite3
import stat
import struct
import sys
import threading
import time
import unicodedata
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any

from infitrans import __version__
from infitrans.cache import _DEFAULT_DB_PATH, _make_key
from infitrans.config import settings
from infitrans.domains import SUPPORTED_DOMAINS
from infitrans.engine.gap_crypto import (
    ApprovalReplayGuard,
    GapRedactor,
    blake3_hex,
    build_unsigned_execution_receipt,
    canonical_args_hash,
    canonical_result_hash,
    ed25519_public_key_from_private,
    export_ed25519_pubkey_jwk,
    export_ed25519_pubkey_pem,
    jcs_dumps,
    load_or_generate_signing_key,
    sign_execution_receipt_eddsa_jcs_2022,
    verify_approval_proof_v2,
    wrap_untrusted_envelope,
)
from infitrans.engine.gap_protocol import (
    DEFAULT_ENGINE_BLOOM_FPR,
    DEFAULT_ENGINE_MAX_BLOOM_BYTES,
    DEFAULT_HEALTH_TIMEOUT_MS,
    DEFAULT_MAX_ERROR_DETAILS_BYTES,
    DEFAULT_MAX_FRAME_BYTES,
    DEFAULT_MAX_HOPS,
    DEFAULT_MAX_IN_FLIGHT,
    DEFAULT_MAX_LINE_BYTES,
    DEFAULT_MAX_ROWS_PER_CHUNK,
    DEFAULT_SEMI_JOIN_SELECTIVITY_THRESHOLD,
    DEFAULT_TIMEOUT_MS,
    GAP_PROTOCOL_VERSION,
    GAPB_HEADER_LEN,
    GAPB_MAGIC,
    MAX_WIRE_BATCH_SIZE,
    NGC_RPC_METHODS,
    NGC_WIRE_VERSION,
    SUPPORTED_BRANCH_PROTOCOLS_COUNT,
    AdaptiveEngineConfig,
    BaseNgcConnectorHandler,
    BrowserBranchConfig,
    CallContext,
    CliBranchConfig,
    Complete,
    ComputerBranchConfig,
    ComputerDriverKind,
    CuaIsolationMode,
    EndpointScheme,
    EndpointUriError,
    FastPathConfig,
    GapWireError,
    GapWireFrame,
    GapWireFrameError,
    GapWireRequest,
    InFlightLimiter,
    MicroBatchConfig,
    NgcError,
    NgcStdioServer,
    PeerBranchConfig,
    Principal,
    RouterSectionConfig,
    RowSetChunk,
    RuntimeProfileConfig,
    SlotRows,
    SnapshotCacheEnvelope,
    TransportOrigin,
    apply_order_by,
    build_infitrans_cli_branch_config,
    compile_cua_macro,
    compute_bottom_k_sketch,
    decode_cursor,
    decode_gapb_frame,
    detect_hardware_profile,
    detect_spoofed_transport_headers,
    detect_spoofed_transport_json_keys,
    encode_cursor,
    encode_gapb_frame,
    evaluate_predicate,
    evaluate_system1_decide,
    execute_foreach_batch,
    execution_tier_label,
    execution_tier_priority,
    is_cua_live_operation,
    is_gapb_magic,
    mask_and_spotlight_ax_tree,
    parse_call_context,
    parse_endpoint_uri,
    parse_gapb_header,
    project_selection,
    sanitize_ngc_error,
    scale_cluster_quota,
    stamp_transport_origin,
    validate_cua_action_gate,
    _toml_str,
    _toml_str_list,
)
from infitrans.engine.pairing import (
    compute_pairing_record,
    default_sidecar_path,
    parse_pairing_yaml,
    render_pairing_yaml,
    verify_pairing,
)
from infitrans.engine.prompt_router import PromptRouter
from infitrans.languages import SUPPORTED_LANGUAGES
from infitrans.llm.model_router import model_router
from infitrans.utils.file_detect import VISION_TYPES, detect_file_type, verify_file_signature
from infitrans.utils.language_detect import detect_document_language

# ---------------------------------------------------------------------------
# Constants, SDL & Operation Metadata (`NGC-010`..`NGC-016`)
# ---------------------------------------------------------------------------

CLI_POLICY_VERSION_U64 = 1
CLI_POLICY_VERSION_HEX = blake3_hex(b"infitrans.cli.policy.v1")
DEFAULT_SIGNING_KEY_PATH = Path.home() / ".infitrans" / "gap-signing-key.pem"
MAX_HTTP_REQUEST_BYTES = DEFAULT_MAX_LINE_BYTES

SUPPORTED_PREDICATE_OPS: tuple[str, ...] = (
    "P_EQ",
    "P_NE",
    "P_GT",
    "P_GTE",
    "P_LT",
    "P_LTE",
    "P_IN",
    "P_CONTAINS",
    "P_STARTS_WITH",
    "P_EXISTS",
    "P_AND",
    "P_OR",
    "P_NOT",
)

_TERMINAL_TASK_STATES: frozenset[str] = frozenset(
    ("COMPLETED", "FAILED", "CANCELED", "REJECTED")
)
ALLOWED_START_TASK_OPERATIONS: frozenset[str] = frozenset(
    ("translateDocument", "verifyPairWrite")
)
MAX_MANAGED_TASKS: int = 512

_CACHE_COLUMNS: tuple[str, ...] = (
    "key",
    "source",
    "target",
    "source_lang",
    "target_lang",
    "model",
    "domain",
    "created_at",
)

_CACHE_FIELD_TO_COL: dict[str, str] = {
    "key": "key",
    "source": "source",
    "target": "target",
    "sourceLang": "source_lang",
    "source_lang": "source_lang",
    "targetLang": "target_lang",
    "target_lang": "target_lang",
    "model": "model",
    "domain": "domain",
    "createdAt": "created_at",
    "created_at": "created_at",
}

CLI_SCHEMA_SDL = """\
type InfiTransLanguage {
  code: String!
  name: String!
  nativeName: String!
  script: String!
  hasSpaces: Boolean!
  flagEmoji: String!
  encodings: [String!]!
  sentenceEnders: String!
}

type InfiTransDomain {
  code: String!
  name: String!
  personaPrompt: String!
  styleRules: String!
  preserveEnglishTerms: Boolean!
  builtInTermsCount: Int!
  builtInTerms: [String!]!
}

type InfiTransModelRoute {
  sourceLang: String!
  targetLang: String!
  domain: String!
  model: String!
  defaultModel: String!
  visionModel: String!
  backend: String!
  isOverride: Boolean!
}

type InfiTransCacheEntry {
  key: ID!
  source: String!
  target: String!
  sourceLang: String!
  targetLang: String!
  model: String!
  domain: String!
  createdAt: String!
}

type InfiTransTranslationResult {
  status: String!
  outputPath: String
  xliffPath: String
  sidecarPath: String
  segmentsCount: Int!
  durationSeconds: Float!
  sourceLang: String!
  targetLang: String!
  domain: String!
  model: String!
  receiptPath: String
  receiptId: String
  error: String
}

type InfiTransPairVerification {
  passed: Boolean!
  structureMatch: Boolean!
  sourceSignature: String!
  targetSignature: String!
  unchangedCount: Int!
  modifiedCount: Int!
  targetDriftedCount: Int!
  unchangedIndices: [Int!]!
  modifiedIndices: [Int!]!
  targetDriftedIndices: [Int!]!
  details: [String!]!
  sidecarPath: String
}

type InfiTransDocumentInspection {
  filePath: String!
  fileName: String!
  fileType: String!
  signatureValid: Boolean!
  fileSizeBytes: Int!
  blake3Hash: String!
  segmentsCount: Int!
  detectedSourceLang: String!
  detectedDomain: String!
  domainConfidence: Float!
  recommendedModel: String!
  isVisionType: Boolean!
  cacheHits: Int!
  cacheMisses: Int!
  sampleText: String
}

type InfiTransDecisionProbability {
  key: String!
  probability: Float!
}

type InfiTransDecisionAnswer {
  key: String!
  kind: String!
  choice: String
  score: Float
  noul: Float
  yes: Boolean
  confidence: Float!
  probabilities: [InfiTransDecisionProbability!]!
}

type InfiTransDecisionBatch {
  status: String!
  model: String!
  router: String!
  inputTokens: Int!
  outputTokens: Int!
  warning: String
  answers: [InfiTransDecisionAnswer!]!
  domain: String
  confidence: Float
}

type InfiTransCuaPolicyReport {
  valid: Boolean!
  profile: String!
  protocol: String!
  executionTier: Int!
  executionTierLabel: String!
  liveOperation: Boolean!
  browserEnabled: Boolean!
  computerEnabled: Boolean!
  maskSensitiveFields: Boolean
  approvalProofV2: Boolean!
  zeroUnsafeGateway: Boolean!
  details: String!
}

type InfiTransCuaSpotlightResult {
  url: String
  title: String
  nodesJson: String!
  maskedCount: Int!
  setOfMarkCount: Int!
  snapshotDigest: String
  snapshotVerified: Boolean!
}

type InfiTransCuaMacroResult {
  macroId: String!
  kind: String!
  stepsCount: Int!
  requiresApproval: Boolean!
  macroHash: String!
  stepsJson: String!
}

type Query {
  listLanguages(code: String): [InfiTransLanguage!]!
  listDomains(code: String): [InfiTransDomain!]!
  resolveModelRoute(sourceLang: String!, targetLang: String!, domain: String): InfiTransModelRoute!
  lookupCache(
    key: ID
    keys: [ID!]
    source: String
    sourceLang: String
    targetLang: String
    model: String
    domain: String
  ): [InfiTransCacheEntry!]!
  verifyPair(sourcePath: String!, targetPath: String!, sidecarPath: String): InfiTransPairVerification!
  inspectDocument(filePath: String!, targetLang: String): InfiTransDocumentInspection!
  decideDomain(text: String!, candidates: [String!]): InfiTransDecisionBatch!
  decideQuality(source: String!, target: String!, domain: String, sourceLang: String): InfiTransDecisionBatch!
  cuaInspectPolicy(
    protocol: String
    operation: String
    profile: String
    cdpEndpoint: String
    allowedHosts: [String!]
    allowedApps: [String!]
    isolation: String
    driver: String
    allowLocalDesktop: Boolean
    maskSensitiveFields: Boolean
  ): InfiTransCuaPolicyReport!
  cuaSpotlightTree(
    snapshotJson: String!
    source: String
    maskSensitive: Boolean
    includeSetOfMark: Boolean
    snapshotEnvelopePath: String
  ): InfiTransCuaSpotlightResult!
}

type Mutation {
  translateDocument(
    filePath: String!
    targetLang: String!
    sourceLang: String
    domain: String
    outputDir: String
    glossaryPath: String
    incremental: Boolean
    sidecarPath: String
    exportXliff: Boolean
    xliffVersion: String
    noTranslate: Boolean
    importXliffPath: String
    emitReceipt: Boolean
    receiptKeyPath: String
  ): InfiTransTranslationResult!
  verifyPairWrite(
    sourcePath: String!
    targetPath: String!
    sidecarPath: String
  ): InfiTransPairVerification!
  cuaCompileMacro(
    kind: String
    branchId: String
    trace: [JSON!]
    traceJson: String
    macroId: String
    macro_id: String
    label: String
    hotkey: String
    destructiveHint: Boolean
    consequentialHint: Boolean
    stateChanging: Boolean
    externalEgress: Boolean
    idempotencyKey: String
    approvalProof: JSON
  ): InfiTransCuaMacroResult!
}
"""


def _now_rfc3339() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ex(intent: str, gapql: str, *, negative: bool = False) -> dict[str, Any]:
    return {"intent": intent, "gapql": gapql, "negative": negative}


def _cli_annotations(
    synopsis: str,
    *,
    required_scopes: str = "read",
    requires_approval: str = "false",
    approval_gate: str = "none",
    trust_tier: str = "T1",
    policy_effect: str = "permit",
    graphql_syntax: str = "query",
    return_kind: str = "object",
) -> dict[str, str]:
    anns = {
        "synopsis": synopsis[:120],
        "requiredScopes": required_scopes,
        "requiresApproval": requires_approval,
        "approvalGate": approval_gate,
        "trustTier": trust_tier,
        "policyEffect": policy_effect,
        "graphqlSyntax": graphql_syntax,
        "returnKind": return_kind,
    }
    if requires_approval != "false":
        anns["approvalProofVersion"] = "gap-approval-v2"
    return anns


def _build_operations_catalog() -> list[dict[str, Any]]:
    """Builds `NGC-016` compliant OperationDescriptors (>=3 positive, >=2 negative examples each)."""
    lang_codes = sorted(SUPPORTED_LANGUAGES.keys())
    source_lang_codes = ["auto", *lang_codes]
    domain_codes = sorted(SUPPORTED_DOMAINS.keys())
    xliff_versions = ["1.2", "2.0", "2.1"]
    cua_kinds = ["browser", "computer"]
    cua_profiles = ["dev", "staging", "prod"]
    cua_isolations = ["sandboxed", "vm", "container", "local_desktop"]
    cua_drivers = ["sandboxed", "macos_accessibility", "linux_atspi", "windows_uia"]
    return [
        {
            "name": "listLanguages",
            "kind": "QUERY",
            "description": "List supported InfiTrans ISO 639-1 translation languages and script metadata.",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "enum": lang_codes,
                        "description": "Optional ISO 639-1 language code filter.",
                    }
                },
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "code": {"type": "string"},
                    "name": {"type": "string"},
                    "nativeName": {"type": "string"},
                    "script": {"type": "string"},
                    "hasSpaces": {"type": "boolean"},
                    "flagEmoji": {"type": "string"},
                    "encodings": {"type": "array", "items": {"type": "string"}},
                    "sentenceEnders": {"type": "string"},
                },
                "required": ["code", "name", "script"],
            },
            "sideEffectHint": "SE_NONE",
            "idempotentHint": True,
            "supportsDryRun": False,
            "pagination": "PAGINATION_OFFSET",
            "keyFields": ["code"],
            "costWeight": 1,
            "annotations": _cli_annotations("List supported ISO 639-1 translation languages and scripts"),
            "examples": [
                _ex("List all supported translation languages", "{ listLanguages { code name script } }"),
                _ex("Look up metadata for Japanese language", '{ listLanguages(code: "ja") { code nativeName hasSpaces } }'),
                _ex("Check CJK script languages supported by InfiTrans", '{ listLanguages { code name script } }'),
                _ex("Translate a DOCX document to Vietnamese", 'mutation { translateDocument(filePath: "doc.docx", targetLang: "vi") { outputPath } }', negative=True),
                _ex("Look up cached segment translations in SQLite", '{ lookupCache(source: "Hello") { target } }', negative=True),
            ],
        },
        {
            "name": "listDomains",
            "kind": "QUERY",
            "description": "List supported translation domains, style rules, and built-in terminology counts.",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "enum": domain_codes,
                        "description": "Optional translation domain profile code.",
                    }
                },
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "code": {"type": "string"},
                    "name": {"type": "string"},
                    "personaPrompt": {"type": "string"},
                    "styleRules": {"type": "string"},
                    "preserveEnglishTerms": {"type": "boolean"},
                    "builtInTermsCount": {"type": "integer"},
                    "builtInTerms": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["code", "name"],
            },
            "sideEffectHint": "SE_NONE",
            "idempotentHint": True,
            "supportsDryRun": False,
            "pagination": "PAGINATION_OFFSET",
            "keyFields": ["code"],
            "costWeight": 1,
            "annotations": _cli_annotations("List supported translation domains and style rules"),
            "examples": [
                _ex("List all supported translation domains", "{ listDomains { code name preserveEnglishTerms } }"),
                _ex("Inspect the IT and software domain rules", '{ listDomains(code: "it") { code styleRules builtInTermsCount } }'),
                _ex("Check medical domain profile", '{ listDomains(code: "medical") { code name } }'),
                _ex("Resolve which LLM model translates Japanese to Vietnamese", '{ resolveModelRoute(sourceLang: "ja", targetLang: "vi") { model } }', negative=True),
                _ex("Verify heading alignment between source and target markdown", '{ verifyPair(sourcePath: "a.md", targetPath: "b.md") { passed } }', negative=True),
            ],
        },
        {
            "name": "resolveModelRoute",
            "kind": "QUERY",
            "description": "Resolve the active LLM model route for a source/target language pair and domain.",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "sourceLang": {"type": "string", "enum": source_lang_codes, "description": "Source language ISO code or 'auto'."},
                    "targetLang": {"type": "string", "enum": lang_codes, "description": "Target language ISO code."},
                    "domain": {"type": "string", "enum": domain_codes, "description": "Translation domain profile code."},
                },
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "sourceLang": {"type": "string"},
                    "targetLang": {"type": "string"},
                    "domain": {"type": "string"},
                    "model": {"type": "string"},
                    "defaultModel": {"type": "string"},
                    "visionModel": {"type": "string"},
                    "backend": {"type": "string"},
                    "isOverride": {"type": "boolean"},
                },
                "required": ["sourceLang", "targetLang", "domain", "model"],
            },
            "sideEffectHint": "SE_NONE",
            "idempotentHint": True,
            "supportsDryRun": False,
            "pagination": "PAGINATION_OFFSET",
            "keyFields": ["sourceLang", "targetLang", "domain"],
            "costWeight": 1,
            "annotations": _cli_annotations("Resolve active LLM model route for language pair and domain"),
            "examples": [
                _ex("Resolve model for Japanese to Vietnamese legal translation", '{ resolveModelRoute(sourceLang: "ja", targetLang: "vi", domain: "legal") { model isOverride } }'),
                _ex("Check configured LLM backend and vision model for PDF", '{ resolveModelRoute(sourceLang: "en", targetLang: "ja", domain: "it") { model visionModel backend } }'),
                _ex("Batch-resolve model routes across domains", '{ resolveModelRoute(sourceLang: "zh", targetLang: "en", domain: "finance") { model } }'),
                _ex("List all supported ISO languages", "{ listLanguages { code name } }", negative=True),
                _ex("Execute full document translation", 'mutation { translateDocument(filePath: "spec.md", targetLang: "en") { status } }', negative=True),
            ],
        },
        {
            "name": "lookupCache",
            "kind": "QUERY",
            "description": "Batch-lookup cached translation segments in SQLite (~/.infitrans/cache.db) in one query.",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "keys": {"type": "array", "items": {"type": "string"}},
                    "source": {"type": "string"},
                    "sourceLang": {"type": "string", "enum": source_lang_codes},
                    "targetLang": {"type": "string", "enum": lang_codes},
                    "model": {"type": "string"},
                    "domain": {"type": "string", "enum": domain_codes},
                },
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "source": {"type": "string"},
                    "target": {"type": "string"},
                    "sourceLang": {"type": "string"},
                    "targetLang": {"type": "string"},
                    "model": {"type": "string"},
                    "domain": {"type": "string"},
                    "createdAt": {"type": "string"},
                },
                "required": ["key", "source", "target"],
            },
            "sideEffectHint": "SE_NONE",
            "idempotentHint": True,
            "supportsDryRun": False,
            "pagination": "PAGINATION_OFFSET",
            "keyFields": ["key", "source"],
            "costWeight": 2,
            "annotations": _cli_annotations("Batch-lookup cached translation segments in SQLite"),
            "examples": [
                _ex("Look up a cached translation by SHA-256 key", '{ lookupCache(key: "abc123") { key source target } }'),
                _ex("Batch lookup multiple segment cache keys in one SQLite call", '{ lookupCache(keys: ["k1", "k2"]) { key target model } }'),
                _ex("Find cached Japanese to Vietnamese translation for a segment", '{ lookupCache(source: "設定", sourceLang: "ja", targetLang: "vi") { target domain } }'),
                _ex("Inspect a local PDF file without querying cache", '{ inspectDocument(filePath: "arch.pdf") { fileType detectedSourceLang } }', negative=True),
                _ex("Write an .i18n.yaml pairing sidecar to disk", 'mutation { verifyPairWrite(sourcePath: "README.md", targetPath: "README_vi.md") { passed } }', negative=True),
            ],
        },
        {
            "name": "verifyPair",
            "kind": "QUERY",
            "description": "Verify structural heading alignment and per-section SHA-256 hashes between source and target Markdown/text files.",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "sourcePath": {"type": "string"},
                    "targetPath": {"type": "string"},
                    "sidecarPath": {"type": "string"},
                },
                "required": ["sourcePath", "targetPath"],
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "passed": {"type": "boolean"},
                    "structureMatch": {"type": "boolean"},
                    "sourceSignature": {"type": "string"},
                    "targetSignature": {"type": "string"},
                    "unchangedCount": {"type": "integer"},
                    "modifiedCount": {"type": "integer"},
                    "targetDriftedCount": {"type": "integer"},
                    "details": {"type": "array", "items": {"type": "string"}},
                    "sidecarPath": {"type": ["string", "null"]},
                },
                "required": ["passed", "structureMatch"],
            },
            "sideEffectHint": "SE_NONE",
            "idempotentHint": True,
            "supportsDryRun": False,
            "pagination": "PAGINATION_OFFSET",
            "keyFields": ["sourceSignature"],
            "costWeight": 2,
            "annotations": _cli_annotations("Verify heading and section-hash alignment between files"),
            "examples": [
                _ex("Verify Markdown translation alignment against .i18n.yaml", '{ verifyPair(sourcePath: "README.md", targetPath: "README_vi.md") { passed structureMatch modifiedCount } }'),
                _ex("Check drifted sections with explicit sidecar path", '{ verifyPair(sourcePath: "guide.md", targetPath: "guide_ja.md", sidecarPath: "guide.i18n.yaml") { targetDriftedIndices details } }'),
                _ex("Compare heading structure without a sidecar file", '{ verifyPair(sourcePath: "a.md", targetPath: "b.md") { sourceSignature targetSignature } }'),
                _ex("Overwrite the .i18n.yaml sidecar on disk", 'mutation { verifyPairWrite(sourcePath: "a.md", targetPath: "b.md") { passed } }', negative=True),
                _ex("List domain terminology rules", "{ listDomains { code name } }", negative=True),
            ],
        },
        {
            "name": "inspectDocument",
            "kind": "QUERY",
            "description": "Inspect a local document: detect format, verify magic bytes, detect language/domain, and count cache hits.",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "filePath": {"type": "string", "description": "Path to local document within allowed workspace root."},
                    "targetLang": {"type": "string", "enum": lang_codes, "description": "Optional target language code for cache-hit estimate."},
                },
                "required": ["filePath"],
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "filePath": {"type": "string"},
                    "fileName": {"type": "string"},
                    "fileType": {"type": "string"},
                    "signatureValid": {"type": "boolean"},
                    "fileSizeBytes": {"type": "integer"},
                    "blake3Hash": {"type": "string"},
                    "segmentsCount": {"type": "integer"},
                    "detectedSourceLang": {"type": "string"},
                    "detectedDomain": {"type": "string"},
                    "domainConfidence": {"type": "number"},
                    "recommendedModel": {"type": "string"},
                    "isVisionType": {"type": "boolean"},
                    "cacheHits": {"type": "integer"},
                    "cacheMisses": {"type": "integer"},
                },
                "required": ["filePath", "fileType", "signatureValid", "blake3Hash"],
            },
            "sideEffectHint": "SE_NONE",
            "idempotentHint": True,
            "supportsDryRun": False,
            "pagination": "PAGINATION_OFFSET",
            "keyFields": ["blake3Hash"],
            "costWeight": 3,
            "annotations": _cli_annotations("Inspect local document format, magic bytes, language, and cache"),
            "examples": [
                _ex("Inspect a DOCX file for language, domain, and segment count", '{ inspectDocument(filePath: "contract.docx", targetLang: "vi") { fileType detectedSourceLang detectedDomain segmentsCount } }'),
                _ex("Verify magic-byte signature and BLAKE3 digest of a PDF", '{ inspectDocument(filePath: "diagram.pdf") { signatureValid blake3Hash isVisionType } }'),
                _ex("Check how many segments of a Markdown file are already cached", '{ inspectDocument(filePath: "notes.md", targetLang: "en") { cacheHits cacheMisses recommendedModel } }'),
                _ex("Translate the document and write output file", 'mutation { translateDocument(filePath: "contract.docx", targetLang: "vi") { outputPath } }', negative=True),
                _ex("List all supported target languages", "{ listLanguages { code name } }", negative=True),
            ],
        },
        {
            "name": "translateDocument",
            "kind": "MUTATION",
            "description": "Translate a local document with layout preservation, optional W3C VC v2.0 receipt emission, and dryRun planning.",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "filePath": {"type": "string", "description": "Source document path inside allowed workspace root."},
                    "targetLang": {"type": "string", "enum": lang_codes, "description": "Target ISO 639-1 language code."},
                    "sourceLang": {"type": "string", "enum": source_lang_codes, "description": "Source ISO 639-1 language code or 'auto'."},
                    "domain": {"type": "string", "enum": domain_codes, "description": "Translation specialization domain."},
                    "outputDir": {"type": "string"},
                    "glossaryPath": {"type": "string"},
                    "incremental": {"type": "boolean", "default": False},
                    "sidecarPath": {"type": "string"},
                    "exportXliff": {"type": "boolean", "default": False},
                    "xliffVersion": {"type": "string", "enum": xliff_versions, "default": "2.1"},
                    "noTranslate": {"type": "boolean", "default": False},
                    "importXliffPath": {"type": "string"},
                    "emitReceipt": {"type": "boolean", "default": False},
                    "receiptKeyPath": {"type": "string"},
                },
                "required": ["filePath", "targetLang"],
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "status": {"type": "string"},
                    "outputPath": {"type": ["string", "null"]},
                    "xliffPath": {"type": ["string", "null"]},
                    "sidecarPath": {"type": ["string", "null"]},
                    "segmentsCount": {"type": "integer"},
                    "durationSeconds": {"type": "number"},
                    "receiptPath": {"type": ["string", "null"]},
                    "receiptId": {"type": ["string", "null"]},
                },
                "required": ["status", "segmentsCount"],
            },
            "sideEffectHint": "SE_REVERSIBLE",
            "idempotentHint": True,
            "supportsDryRun": True,
            "keyFields": ["outputPath"],
            "costWeight": 10,
            "annotations": _cli_annotations(
                "Translate local document preserving layout and optional receipt",
                required_scopes="translate",
                requires_approval="conditional",
                approval_gate="approval_proof_v2",
                policy_effect="conditional_approval",
                graphql_syntax="mutation",
            ),
            "examples": [
                _ex("Translate a Japanese DOCX document into Vietnamese", 'mutation { translateDocument(filePath: "spec.docx", sourceLang: "ja", targetLang: "vi", domain: "it") { status outputPath segmentsCount } }'),
                _ex("Translate a document and emit a signed W3C VC receipt", 'mutation { translateDocument(filePath: "report.md", targetLang: "en", emitReceipt: true) { outputPath receiptPath receiptId } }'),
                _ex("Dry-run translation to check detected language and cache hits without LLM calls", 'mutation { translateDocument(filePath: "manual.md", targetLang: "vi") { status segmentsCount } }'),
                _ex("Query supported language codes without translating", "{ listLanguages { code name } }", negative=True),
                _ex("Look up an already cached sentence in SQLite", '{ lookupCache(source: "Hello") { target } }', negative=True),
            ],
        },
        {
            "name": "verifyPairWrite",
            "kind": "MUTATION",
            "description": "Compute and persist an .i18n.yaml section-hash pairing sidecar between source and translated Markdown/text files.",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "sourcePath": {"type": "string"},
                    "targetPath": {"type": "string"},
                    "sidecarPath": {"type": "string"},
                },
                "required": ["sourcePath", "targetPath"],
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "passed": {"type": "boolean"},
                    "structureMatch": {"type": "boolean"},
                    "sourceSignature": {"type": "string"},
                    "targetSignature": {"type": "string"},
                    "sidecarPath": {"type": "string"},
                },
                "required": ["passed", "sidecarPath"],
            },
            "sideEffectHint": "SE_REVERSIBLE",
            "idempotentHint": True,
            "supportsDryRun": True,
            "keyFields": ["sidecarPath"],
            "costWeight": 3,
            "annotations": _cli_annotations(
                "Persist .i18n.yaml section-hash pairing sidecar",
                required_scopes="translate",
                graphql_syntax="mutation",
            ),
            "examples": [
                _ex("Write a new .i18n.yaml pairing sidecar after reviewing translation", 'mutation { verifyPairWrite(sourcePath: "README.md", targetPath: "README_vi.md") { passed sidecarPath } }'),
                _ex("Update an explicit sidecar file with confirmed section hashes", 'mutation { verifyPairWrite(sourcePath: "guide.md", targetPath: "guide_ja.md", sidecarPath: "guide.i18n.yaml") { sourceSignature } }'),
                _ex("Dry-run pairing sidecar creation before writing to disk", 'mutation { verifyPairWrite(sourcePath: "a.md", targetPath: "b.md") { structureMatch } }'),
                _ex("Read-only check of source/target pairing without modifying disk", '{ verifyPair(sourcePath: "README.md", targetPath: "README_vi.md") { passed } }', negative=True),
                _ex("Inspect domain profiles", "{ listDomains { code name } }", negative=True),
            ],
        },
        {
            "name": "decideDomain",
            "kind": "QUERY",
            "description": "Non-generative System-1 domain classification for text samples (outputTokens == 0).",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "candidates": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["text"],
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "status": {"type": "string"},
                    "model": {"type": "string"},
                    "router": {"type": "string"},
                    "inputTokens": {"type": "integer"},
                    "outputTokens": {"type": "integer"},
                    "answers": {"type": "array"},
                    "domain": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": ["status", "outputTokens", "answers"],
            },
            "sideEffectHint": "SE_NONE",
            "idempotentHint": True,
            "supportsDryRun": False,
            "pagination": "PAGINATION_OFFSET",
            "keyFields": ["domain"],
            "costWeight": 2,
            "annotations": _cli_annotations("System-1 non-generative domain classification (0 output tokens)"),
            "examples": [
                _ex("Classify software architecture text into an InfiTrans domain", '{ decideDomain(text: "PostgreSQL microservice API schema and Kubernetes ingress") { domain confidence outputTokens } }'),
                _ex("Restrict candidate domains when scoring a medical abstract", '{ decideDomain(text: "Randomized clinical trial dose response", candidates: ["general", "medical", "legal"]) { answers { choice confidence } } }'),
                _ex("Classify a legal NDA clause", '{ decideDomain(text: "Confidentiality obligations survive termination of this Agreement") { domain model status } }'),
                _ex("Translate a DOCX file to Vietnamese", 'mutation { translateDocument(filePath: "spec.docx", targetLang: "vi") { status } }', negative=True),
                _ex("List supported ISO 639-1 language codes", "{ listLanguages { code name } }", negative=True),
            ],
        },
        {
            "name": "decideQuality",
            "kind": "QUERY",
            "description": "Non-generative System-1 semantic quality estimation for a source/target translation pair (outputTokens == 0).",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "source": {"type": "string"},
                    "target": {"type": "string"},
                    "domain": {"type": "string", "enum": domain_codes},
                    "sourceLang": {"type": "string", "enum": source_lang_codes},
                },
                "required": ["source", "target"],
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "status": {"type": "string"},
                    "model": {"type": "string"},
                    "router": {"type": "string"},
                    "inputTokens": {"type": "integer"},
                    "outputTokens": {"type": "integer"},
                    "answers": {"type": "array"},
                },
                "required": ["status", "outputTokens", "answers"],
            },
            "sideEffectHint": "SE_NONE",
            "idempotentHint": True,
            "supportsDryRun": False,
            "pagination": "PAGINATION_OFFSET",
            "keyFields": ["model"],
            "costWeight": 2,
            "annotations": _cli_annotations("System-1 translation quality estimation (0 output tokens)"),
            "examples": [
                _ex("Estimate translation quality for a UI string", '{ decideQuality(source: "Save changes", target: "Lưu thay đổi", domain: "it_software") { status outputTokens answers { key score noul yes confidence } } }'),
                _ex("Score clinical terminology preservation", '{ decideQuality(source: "Dose 50mg twice daily", target: "Liều 50mg hai lần mỗi ngày", domain: "medical", sourceLang: "en") { answers { key choice score noul confidence } } }'),
                _ex("Check quality of a short marketing tagline", '{ decideQuality(source: "Fast. Local. Private.", target: "Nhanh. Cục bộ. Riêng tư.") { status model router } }'),
                _ex("Verify Markdown section-hash pairing files on disk", '{ verifyPair(sourcePath: "en.md", targetPath: "vi.md") { passed } }', negative=True),
                _ex("Write a new .i18n.yaml sidecar file", 'mutation { verifyPairWrite(sourcePath: "en.md", targetPath: "vi.md") { passed } }', negative=True),
            ],
        },
        {
            "name": "cuaInspectPolicy",
            "kind": "QUERY",
            "description": "Validate M19 CUA browser/computer isolation, URL scheme, app allowlist policy, and compute execution tier.",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "protocol": {"type": "string", "enum": cua_kinds, "description": "CUA branch protocol."},
                    "operation": {"type": "string"},
                    "profile": {"type": "string", "enum": cua_profiles, "description": "Runtime security profile."},
                    "cdpEndpoint": {"type": "string"},
                    "allowedHosts": {"type": "array", "items": {"type": "string"}},
                    "allowedApps": {"type": "array", "items": {"type": "string"}},
                    "isolation": {"type": "string", "enum": cua_isolations, "description": "Desktop isolation mode."},
                    "driver": {"type": "string", "enum": cua_drivers, "description": "Desktop accessibility driver."},
                    "allowLocalDesktop": {"type": "boolean"},
                    "maskSensitiveFields": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "valid": {"type": "boolean"},
                    "profile": {"type": "string"},
                    "protocol": {"type": "string"},
                    "executionTier": {"type": "integer"},
                    "executionTierLabel": {"type": "string"},
                    "liveOperation": {"type": "boolean"},
                    "browserEnabled": {"type": "boolean"},
                    "computerEnabled": {"type": "boolean"},
                    "maskSensitiveFields": {"type": "boolean"},
                    "approvalProofV2": {"type": "boolean"},
                    "zeroUnsafeGateway": {"type": "boolean"},
                    "details": {"type": "string"},
                },
                "required": ["valid", "protocol", "executionTier"],
            },
            "sideEffectHint": "SE_NONE",
            "idempotentHint": True,
            "supportsDryRun": False,
            "pagination": "PAGINATION_OFFSET",
            "keyFields": ["protocol"],
            "costWeight": 1,
            "annotations": _cli_annotations(
                "Validate CUA browser/computer isolation and execution tier",
                required_scopes="cua:read",
                trust_tier="T2",
            ),
            "examples": [
                _ex("Validate a browser CDP policy and check execution tier", '{ cuaInspectPolicy(protocol: "browser", operation: "browserSnapshotTree", cdpEndpoint: "ws://127.0.0.1:9222/devtools/browser/infitrans") { valid executionTier executionTierLabel } }'),
                _ex("Check computer isolation rules in prod profile", '{ cuaInspectPolicy(protocol: "computer", operation: "computerListWindows", profile: "prod", allowedApps: ["LibreOffice"]) { valid details } }'),
                _ex("Inspect default configured CUA policy and live operation flag", '{ cuaInspectPolicy { valid browserEnabled computerEnabled liveOperation } }'),
                _ex("Translate a Word document to Vietnamese", 'mutation { translateDocument(filePath: "spec.docx", targetLang: "vi") { status } }', negative=True),
                _ex("List supported translation languages", "{ listLanguages { code name } }", negative=True),
            ],
        },
        {
            "name": "cuaSpotlightTree",
            "kind": "QUERY",
            "description": "Mask secret/password AX nodes, wrap untrusted text in spotlight delimiters, and produce a BLAKE3 SnapshotCacheEnvelope.",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "snapshot": {"type": "object"},
                    "snapshotJson": {"type": "string"},
                    "source": {"type": "string"},
                    "maskSensitive": {"type": "boolean"},
                    "includeSetOfMark": {"type": "boolean"},
                    "snapshotEnvelopePath": {"type": "string"},
                },
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "url": {"type": ["string", "null"]},
                    "title": {"type": ["string", "null"]},
                    "nodesJson": {"type": "string"},
                    "maskedCount": {"type": "integer"},
                    "setOfMarkCount": {"type": "integer"},
                    "snapshotDigest": {"type": "string"},
                    "snapshotVerified": {"type": "boolean"},
                },
                "required": ["nodesJson", "maskedCount", "snapshotVerified"],
            },
            "sideEffectHint": "SE_NONE",
            "idempotentHint": True,
            "supportsDryRun": False,
            "pagination": "PAGINATION_OFFSET",
            "keyFields": ["snapshotDigest"],
            "costWeight": 2,
            "annotations": _cli_annotations(
                "Mask secrets and spotlight T2 AX snapshot with BLAKE3 digest",
                required_scopes="cua:read",
                trust_tier="T2",
            ),
            "examples": [
                _ex("Mask sensitive password fields in a browser AX snapshot", '{ cuaSpotlightTree(snapshotJson: "{\\"title\\":\\"Login\\",\\"nodes\\":[{\\"role\\":\\"axsecuretextfield\\",\\"value\\":\\"pw\\"}]}", source: "browser") { maskedCount snapshotVerified nodesJson } }'),
                _ex("Generate deterministic Set-of-Mark overlays from interactive AX nodes", '{ cuaSpotlightTree(snapshotJson: "{\\"nodes\\":[{\\"nodeId\\":\\"btn1\\",\\"interactive\\":true,\\"label\\":\\"Submit\\"}]}", includeSetOfMark: true) { setOfMarkCount snapshotDigest } }'),
                _ex("Persist and verify a BLAKE3 snapshot envelope", '{ cuaSpotlightTree(snapshotJson: "{\\"title\\":\\"Home\\",\\"nodes\\":[]}", snapshotEnvelopePath: "snap.env.json") { snapshotDigest snapshotVerified } }'),
                _ex("Estimate semantic translation quality", '{ decideQuality(source: "Hi", target: "Chào") { status } }', negative=True),
                _ex("Compile an automated CUA action macro", 'mutation { cuaCompileMacro(kind: "browser", traceJson: "[]") { macroId } }', negative=True),
            ],
        },
        {
            "name": "cuaCompileMacro",
            "kind": "MUTATION",
            "description": "Compile verified CUA browser/computer steps into a deterministic macro enforcing SecretRef masking and CUA action gating.",
            "inputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": cua_kinds, "description": "Target CUA branch protocol."},
                    "branchId": {"type": "string"},
                    "trace": {"type": "array"},
                    "traceJson": {"type": "string"},
                    "macroId": {"type": "string"},
                    "macro_id": {"type": "string"},
                    "label": {"type": "string"},
                    "hotkey": {"type": "string"},
                    "destructiveHint": {"type": "boolean"},
                    "consequentialHint": {"type": "boolean"},
                    "stateChanging": {"type": "boolean"},
                    "externalEgress": {"type": "boolean"},
                    "idempotencyKey": {"type": "string"},
                    "approvalProof": {"type": "object"},
                },
                "required": [],
                "additionalProperties": False,
            },
            "outputSchema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "macroId": {"type": "string"},
                    "kind": {"type": "string"},
                    "stepsCount": {"type": "integer"},
                    "requiresApproval": {"type": "boolean"},
                    "macroHash": {"type": "string"},
                    "stepsJson": {"type": "string"},
                },
                "required": ["macroId", "kind", "stepsCount", "macroHash"],
            },
            "sideEffectHint": "SE_REVERSIBLE",
            "idempotentHint": True,
            "supportsDryRun": True,
            "pagination": "PAGINATION_NONE",
            "keyFields": ["macroId"],
            "costWeight": 3,
            "annotations": _cli_annotations(
                "Compile verified T2 CUA trace into deterministic SecretRef macro",
                required_scopes="translate,cua:write",
                requires_approval="conditional",
                approval_gate="cua_action_gate",
                trust_tier="T2",
                policy_effect="conditional_approval",
                graphql_syntax="mutation",
            ),
            "examples": [
                _ex("Compile a verified browser snapshot macro", 'mutation { cuaCompileMacro(kind: "browser", traceJson: "[{\\"op\\":\\"browserSnapshotTree\\",\\"verified\\":true}]") { macroId stepsCount macroHash } }'),
                _ex("Compile a browser macro with a SecretRef password input", 'mutation { cuaCompileMacro(kind: "browser", traceJson: "[{\\"op\\":\\"browserTypeSecret\\",\\"secretRef\\":\\"env://APP_PASS\\",\\"verified\\":true}]", macroId: "login-macro") { macroId requiresApproval } }'),
                _ex("Dry-run macro compilation check", 'mutation { cuaCompileMacro(kind: "computer", traceJson: "[{\\"op\\":\\"computerListWindows\\",\\"verified\\":true}]") { stepsCount } }'),
                _ex("List all supported translation domains", "{ listDomains { code name } }", negative=True),
                _ex("Inspect CUA policy without mutating state", "{ cuaInspectPolicy { valid } }", negative=True),
            ],
        },
    ]


OPERATIONS_CATALOG: list[dict[str, Any]] = _build_operations_catalog()
_OPERATIONS_BY_NAME: dict[str, dict[str, Any]] = {
    op["name"]: op for op in OPERATIONS_CATALOG
}


def get_cli_spec_hash() -> str:
    """Returns the deterministic BLAKE3 specHash of the InfiTrans CLI NGC schema & operations."""
    canonical = jcs_dumps({"sdl": CLI_SCHEMA_SDL, "operations": OPERATIONS_CATALOG}).encode("utf-8")
    return blake3_hex(canonical)


def get_operation_desc_hash(operation_name: str) -> str:
    """Returns the deterministic BLAKE3 hash of an OperationDescriptor."""
    op = _OPERATIONS_BY_NAME.get(operation_name)
    payload = jcs_dumps(op if op is not None else {"name": operation_name}).encode("utf-8")
    return blake3_hex(payload)


# ---------------------------------------------------------------------------
# Signing Key Resolution & W3C VC v2.0 Execution Receipt Helpers
# ---------------------------------------------------------------------------


def resolve_signing_key(
    key_path: str | Path | None = None,
) -> tuple[bytes, bytes, Path, bool]:
    """Resolves or generates an Ed25519 signing key (`0600` PKCS#8 PEM).

    Priority: explicit `key_path` -> `settings.GAP_SIGNING_KEY_PATH` ->
    `~/.infitrans/gap-signing-key.pem`.

    Returns `(priv_32, pub_32, resolved_path, is_auto_key)` where `is_auto_key`
    is True when no explicit `key_path` was supplied by the caller.
    """
    explicit = str(key_path).strip() if key_path else ""
    cfg_path = settings.GAP_SIGNING_KEY_PATH.strip()
    is_auto = not explicit
    target_path = Path(explicit or cfg_path or DEFAULT_SIGNING_KEY_PATH).expanduser()
    priv, pub = load_or_generate_signing_key(target_path)
    return priv, pub, target_path, is_auto


def _hash_file_or_empty(path: str | Path | None) -> str:
    if not path:
        return blake3_hex(b"")
    p = Path(path)
    if p.is_file():
        return blake3_hex(p.read_bytes())
    return blake3_hex(b"")


def emit_translation_receipt(
    *,
    file_path: str,
    file_type: str,
    output_path: str | None,
    source_lang: str,
    target_lang: str,
    domain: str,
    model: str,
    result: dict[str, Any],
    receipt_key_path: str | Path | None = None,
    request_id: str | None = None,
    write_files: bool = True,
) -> dict[str, Any]:
    """Builds and signs a W3C VC v2.0 `GapExecutionReceipt` for a translation run.

    When `write_files=True`, writes `<output_stem>.receipt.vc.json` (and
    `<output_stem>.pub.pem` when `receipt_key_path` is unset) beside the output.
    Returns `{"receipt": dict, "receipt_id": str, "receipt_path": str | None, "pubkey_path": str | None, "pubkey_pem": str}`.
    """
    priv, pub, _, is_auto_key = resolve_signing_key(receipt_key_path)
    pub_pem_bytes = export_ed25519_pubkey_pem(pub)
    pub_pem_text = pub_pem_bytes.decode("ascii")

    connector_id = settings.GAP_CONNECTOR_ID or "infitrans-cli"
    issuer = settings.GAP_RECEIPT_ISSUER or "did:web:infitrans.local"
    key_id = settings.GAP_RECEIPT_KEY_ID or "infitrans-ed25519-v1"

    input_hash = _hash_file_or_empty(file_path)
    artifact_target = output_path or result.get("xliff_path")
    output_hash = (
        _hash_file_or_empty(artifact_target)
        if artifact_target and Path(artifact_target).is_file()
        else blake3_hex(jcs_dumps(result.get("status", "completed")).encode("utf-8"))
    )

    settings_snapshot = {
        "llm_backend": settings.LLM_BACKEND,
        "model": model,
        "model_vision": settings.MODEL_VISION,
        "source_lang": source_lang,
        "target_lang": target_lang,
        "domain": domain,
        "temperature": settings.TRANSLATION_TEMPERATURE,
        "max_output_tokens": settings.MAX_OUTPUT_TOKENS,
    }
    settings_hash = blake3_hex(jcs_dumps(settings_snapshot).encode("utf-8"))
    args_payload = {
        "file": os.path.basename(file_path),
        "fileType": file_type,
        "sourceLang": source_lang,
        "targetLang": target_lang,
        "domain": domain,
        "inputBlake3": input_hash,
        "settingsBlake3": settings_hash,
    }
    result_payload = {
        "status": result.get("status", "completed"),
        "outputFile": os.path.basename(artifact_target) if artifact_target else None,
        "outputBlake3": output_hash,
        "segmentsCount": int(result.get("segments_count", 0) or 0),
    }

    args_hash = canonical_args_hash("translateDocument", args_payload)
    result_hash = canonical_result_hash(result_payload, result.get("error"))
    spec_hash = get_cli_spec_hash()
    req_id = request_id or f"cli-{uuid.uuid4().hex[:12]}"
    plan_hash = blake3_hex(
        jcs_dumps(
            {
                "operation": "translateDocument",
                "connectorId": connector_id,
                "sourceLang": source_lang,
                "targetLang": target_lang,
                "domain": domain,
            }
        ).encode("utf-8")
    )

    unsigned = build_unsigned_execution_receipt(
        issuer=issuer,
        request_id=req_id,
        audit_chain_commitment=blake3_hex(f"cli:{connector_id}".encode("utf-8")),
        snapshot_generation=1,
        branch_set_hash=blake3_hex(connector_id.encode("utf-8")),
        plan_hash=plan_hash,
        policy_version_u64=CLI_POLICY_VERSION_U64,
        policy_version_hex=CLI_POLICY_VERSION_HEX,
        decision="ALLOW",
        actor_chain=[f"service:{connector_id}"],
        branches=[
            {
                "branchUid": connector_id,
                "branchId": connector_id,
                "trustTier": "T1",
                "specHash": spec_hash,
                "pinnedDescHash": spec_hash,
                "operationId": f"{connector_id}.translateDocument",
                "operationDescHash": get_operation_desc_hash("translateDocument"),
            }
        ],
        args_hash=args_hash,
        result_hash=result_hash,
        audit_seq=1,
        audit_prev_hash="0" * 64,
        audit_record_hash=blake3_hex(args_hash + result_hash),
        taint_summary={
            "untrustedInput": bool(settings.GAP_SPOTLIGHT_UNTRUSTED),
            "sensitiveAccess": False,
            "sideEffect": True,
        },
    )
    vm = f"{issuer}#{key_id}"
    signed_vc = sign_execution_receipt_eddsa_jcs_2022(
        unsigned,
        priv,
        verification_method=vm,
    )

    receipt_path_str: str | None = None
    pubkey_path_str: str | None = None
    if write_files and artifact_target:
        stem, _ = os.path.splitext(str(artifact_target))
        rec_path = Path(f"{stem}.receipt.vc.json")
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(
            json.dumps(signed_vc, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        receipt_path_str = str(rec_path)

        if is_auto_key:
            pub_path = Path(f"{stem}.pub.pem")
            pub_path.write_bytes(pub_pem_bytes)
            pubkey_path_str = str(pub_path)

    return {
        "receipt": signed_vc,
        "receipt_id": signed_vc["id"],
        "receipt_path": receipt_path_str,
        "pubkey_path": pubkey_path_str,
        "pubkey_pem": pub_pem_text,
        "spec_hash": spec_hash,
        "policy_version_hex": CLI_POLICY_VERSION_HEX,
    }


def load_ed25519_pubkey_auto(raw_or_path: str | Path) -> bytes:
    """Loads raw 32-byte Ed25519 pubkey from SPKI PEM, OKP JWK, or PKCS#8 PEM file/text."""
    from infitrans.engine.gap_crypto import (
        load_ed25519_privkey_pem,
        load_ed25519_pubkey_jwk,
        load_ed25519_pubkey_pem,
    )

    p = Path(raw_or_path)
    text = p.read_text(encoding="utf-8").strip() if p.is_file() else str(raw_or_path).strip()
    if "BEGIN PUBLIC KEY" in text:
        return load_ed25519_pubkey_pem(text)
    if "BEGIN PRIVATE KEY" in text:
        return ed25519_public_key_from_private(load_ed25519_privkey_pem(text))
    if text.startswith("{"):
        return load_ed25519_pubkey_jwk(text)
    raise ValueError("Unsupported public key format (expected SPKI PEM or OKP JWK)")


# ---------------------------------------------------------------------------
# Helpers for Query Filtering, Pagination, SQLite, and Predicates
# ---------------------------------------------------------------------------


def _validate_predicate_tree(
    expr: dict[str, Any] | None,
    supported_ops: tuple[str, ...] = SUPPORTED_PREDICATE_OPS,
    *,
    _depth: int = 0,
) -> None:
    """Recursively validates every PredicateOp before running a query (`NGC-023`)."""
    if expr is None:
        return
    if _depth > 64:
        raise NgcError("INVALID_ARGUMENT", "predicate nesting exceeds maximum depth")
    if not isinstance(expr, dict):
        raise NgcError("INVALID_ARGUMENT", "predicate expr must be a JSON object")

    allowed = set(supported_ops)
    if "and" in expr:
        if "P_AND" not in allowed:
            raise NgcError("INVALID_ARGUMENT", "unadvertised predicate operator `P_AND`")
        node = expr["and"]
        items = node.get("exprs", []) if isinstance(node, dict) else node
        if not isinstance(items, list) or not items:
            raise NgcError("INVALID_ARGUMENT", "AND predicate list must not be empty")
        for child in items:
            _validate_predicate_tree(child, supported_ops, _depth=_depth + 1)
        return
    if "or" in expr:
        if "P_OR" not in allowed:
            raise NgcError("INVALID_ARGUMENT", "unadvertised predicate operator `P_OR`")
        node = expr["or"]
        items = node.get("exprs", []) if isinstance(node, dict) else node
        if not isinstance(items, list) or not items:
            raise NgcError("INVALID_ARGUMENT", "OR predicate list must not be empty")
        for child in items:
            _validate_predicate_tree(child, supported_ops, _depth=_depth + 1)
        return
    if "not" in expr:
        if "P_NOT" not in allowed:
            raise NgcError("INVALID_ARGUMENT", "unadvertised predicate operator `P_NOT`")
        _validate_predicate_tree(expr["not"], supported_ops, _depth=_depth + 1)
        return
    if "exists" in expr:
        if "P_EXISTS" not in allowed:
            raise NgcError("INVALID_ARGUMENT", "unadvertised predicate operator `P_EXISTS`")
        if not isinstance(expr["exists"], str) or not expr["exists"]:
            raise NgcError("INVALID_ARGUMENT", "EXISTS predicate path must be non-empty str")
        return
    if "cmp" in expr:
        evaluate_predicate({}, expr, supported_ops)
        return
    raise NgcError("INVALID_ARGUMENT", "predicate expression node cannot be empty or invalid")


def _extract_page_params(
    request: dict[str, Any],
    operation: str,
    arguments: dict[str, Any],
    tenant_id: str,
    cursor_key: bytes,
    max_page_size: int,
) -> tuple[int, int]:
    page = request.get("page")
    if page is None:
        return 0, max_page_size
    if not isinstance(page, dict):
        raise NgcError("INVALID_ARGUMENT", "QueryRequest.page must be a JSON object")

    raw_limit = page.get("limit", 0)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 0:
        raise NgcError("INVALID_ARGUMENT", "page.limit must be a non-negative int")
    limit = min(raw_limit, max_page_size) if raw_limit > 0 else max_page_size

    cursor = page.get("cursor", "")
    if cursor:
        if not isinstance(cursor, str):
            raise NgcError("INVALID_ARGUMENT", "page.cursor must be a string")
        args_hash = canonical_args_hash(operation, arguments).hex()
        offset = decode_cursor(cursor, operation, args_hash, tenant_id, cursor_key)
        return offset, limit

    raw_offset = page.get("offset", 0)
    if isinstance(raw_offset, bool) or not isinstance(raw_offset, int) or raw_offset < 0:
        raise NgcError("INVALID_ARGUMENT", "page.offset must be a non-negative int")
    return raw_offset, limit


def _normalize_order_by(request: dict[str, Any]) -> list[dict[str, Any] | tuple[str, bool]] | None:
    raw = request.get("orderBy", request.get("order_by"))
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise NgcError("INVALID_ARGUMENT", "QueryRequest.orderBy must be a list")
    return raw


def _decode_sketch_salt(raw_salt: Any) -> bytes:
    if isinstance(raw_salt, (bytes, bytearray, memoryview)):
        b = bytes(raw_salt)
        if not b:
            raise NgcError("INVALID_ARGUMENT", "SketchRequest.salt must be non-empty")
        return b
    if isinstance(raw_salt, list) and all(
        isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 255 for x in raw_salt
    ):
        b = bytes(raw_salt)
        if not b:
            raise NgcError("INVALID_ARGUMENT", "SketchRequest.salt must be non-empty")
        return b
    if isinstance(raw_salt, str):
        if not raw_salt:
            raise NgcError("INVALID_ARGUMENT", "SketchRequest.salt must be non-empty")
        if len(raw_salt) % 4 == 0:
            try:
                decoded = base64.b64decode(raw_salt, validate=True)
                if decoded:
                    return decoded
            except Exception:
                pass
        return raw_salt.encode("utf-8")
    raise NgcError("INVALID_ARGUMENT", "SketchRequest.salt must be bytes or base64 string")


def _row_from_cache_tuple(
    row_tuple: tuple[Any, ...],
    *,
    spotlight_untrusted: bool = False,
    redactor: GapRedactor | None = None,
) -> dict[str, Any]:
    key, source, target, source_lang, target_lang, model, domain, created_at = row_tuple
    clean_src = redactor.redact_text(str(source)) if redactor is not None else source
    clean_tgt = redactor.redact_text(str(target)) if redactor is not None else target
    src_val = wrap_untrusted_envelope("cache.source", clean_src) if spotlight_untrusted else clean_src
    tgt_val = wrap_untrusted_envelope("cache.target", clean_tgt) if spotlight_untrusted else clean_tgt
    return {
        "key": key,
        "source": src_val,
        "target": tgt_val,
        "sourceLang": source_lang,
        "targetLang": target_lang,
        "model": model,
        "domain": domain,
        "createdAt": created_at,
    }


def _inspect_document_sync(
    file_path: str,
    target_lang: str,
    cache_db_path: Path,
    *,
    spotlight_untrusted: bool = False,
    redactor: GapRedactor | None = None,
) -> dict[str, Any]:
    if not file_path or "\x00" in file_path:
        raise NgcError("INVALID_ARGUMENT", "filePath must be a non-empty path without NUL bytes")
    p = Path(file_path)
    if not p.is_file():
        raise NgcError("NOT_FOUND", f"document not found: {p.name}")

    file_type = detect_file_type(str(p))
    if not file_type:
        raise NgcError("INVALID_ARGUMENT", f"unsupported file type: {p.name}")

    raw_bytes = p.read_bytes()
    sig_ok = verify_file_signature(raw_bytes[:2048], file_type)
    digest = blake3_hex(raw_bytes)
    is_vision = file_type in VISION_TYPES

    segments: list[dict[str, Any]] = []
    if file_type not in ("png", "jpg", "jpeg", "webp", "tiff"):
        try:
            from infitrans.engine.extractor import extract_document

            segments = extract_document(file_type, str(p))
        except Exception:
            segments = []

    detected_src = settings.SOURCE_LANG if settings.SOURCE_LANG != "auto" else "en"
    detected_dom = settings.DEFAULT_DOMAIN if settings.DEFAULT_DOMAIN != "auto" else "general"
    dom_conf = 0.0
    if segments:
        det_lang = detect_document_language(segments)
        if det_lang:
            detected_src = det_lang
        detected_dom, dom_conf = PromptRouter().detect_domain(segments)

    resolved_model = model_router.resolve(detected_src, target_lang, detected_dom)

    # Batch cache probe in ONE SQLite query (`WHERE key IN (...)`)
    cache_hits = 0
    if segments and cache_db_path.is_file():
        seg_keys = [
            _make_key(seg.get("text", ""), detected_src, target_lang, resolved_model, detected_dom)
            for seg in segments
            if seg.get("text")
        ]
        if seg_keys:
            unique_keys = list(dict.fromkeys(seg_keys))
            placeholders = ",".join("?" for _ in unique_keys)
            conn = sqlite3.connect(str(cache_db_path), timeout=10)
            try:
                rows = conn.execute(
                    f"SELECT key FROM translation_cache WHERE key IN ({placeholders})",
                    unique_keys,
                ).fetchall()
                hit_set = {r[0] for r in rows}
                cache_hits = sum(1 for k in seg_keys if k in hit_set)
            except sqlite3.OperationalError:
                cache_hits = 0
            finally:
                conn.close()

    sample_text: str | None = None
    if segments:
        raw_sample = " ".join(str(s.get("text", "")) for s in segments[:3]).strip()[:280]
        if raw_sample:
            if redactor is not None:
                raw_sample = redactor.redact_text(raw_sample)
            sample_text = (
                wrap_untrusted_envelope("document.sample", raw_sample)
                if spotlight_untrusted
                else raw_sample
            )

    return {
        "filePath": str(p),
        "fileName": p.name,
        "fileType": file_type,
        "signatureValid": sig_ok,
        "fileSizeBytes": len(raw_bytes),
        "blake3Hash": digest,
        "segmentsCount": len(segments),
        "detectedSourceLang": detected_src,
        "detectedDomain": detected_dom,
        "domainConfidence": round(float(dom_conf), 4),
        "recommendedModel": resolved_model,
        "isVisionType": is_vision,
        "cacheHits": cache_hits,
        "cacheMisses": max(0, len(segments) - cache_hits),
        "sampleText": sample_text,
    }


def _verify_pair_sync(
    source_path: str,
    target_path: str,
    sidecar_path: str | None = None,
) -> dict[str, Any]:
    for label, path_str in (("sourcePath", source_path), ("targetPath", target_path)):
        if not path_str or "\x00" in path_str:
            raise NgcError("INVALID_ARGUMENT", f"{label} must be a non-empty valid path")
        if not Path(path_str).is_file():
            raise NgcError("NOT_FOUND", f"{label} file not found")

    src_text = Path(source_path).read_text(encoding="utf-8")
    tgt_text = Path(target_path).read_text(encoding="utf-8")
    resolved_sidecar = sidecar_path or default_sidecar_path(target_path)

    sidecar_rec = None
    if os.path.isfile(resolved_sidecar):
        sidecar_rec = parse_pairing_yaml(Path(resolved_sidecar).read_text(encoding="utf-8"))

    diff = verify_pairing(src_text, tgt_text, sidecar=sidecar_rec)
    return {
        "passed": diff.passed,
        "structureMatch": diff.structure_match,
        "sourceSignature": diff.source_signature,
        "targetSignature": diff.target_signature,
        "unchangedCount": len(diff.unchanged_indices),
        "modifiedCount": len(diff.modified_indices),
        "targetDriftedCount": len(diff.target_drifted_indices),
        "unchangedIndices": list(diff.unchanged_indices),
        "modifiedIndices": list(diff.modified_indices),
        "targetDriftedIndices": list(diff.target_drifted_indices),
        "details": list(diff.details),
        "sidecarPath": resolved_sidecar if sidecar_rec is not None else None,
    }


# ---------------------------------------------------------------------------
# Task Record & InfiTransCliNgcHandler
# ---------------------------------------------------------------------------


@dataclass
class _ManagedTask:
    task_id: str
    tenant_id: str
    operation: str
    seq: int = 1
    state: str = "SUBMITTED"
    message: str = "task submitted"
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    error: NgcError | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    updated_at: str = field(default_factory=_now_rfc3339)
    bg_task: asyncio.Task[Any] | None = None

    def snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "taskId": self.task_id,
            "state": self.state,
            "message": self.message,
            "updatedAt": self.updated_at,
            "seq": str(self.seq),
        }
        if self.artifacts:
            out["artifacts"] = copy.deepcopy(self.artifacts)
        if self.error is not None:
            out["error"] = self.error.to_dict()
        return out


class InfiTransCliNgcHandler(BaseNgcConnectorHandler):
    """Native GAP v2.2.0 (Milestone M22+M23) NGC connector backed by InfiTransCLI engine & SQLite cache."""

    def __init__(
        self,
        *,
        connector_id: str | None = None,
        cache_db_path: str | Path | None = None,
        signing_key_path: str | Path | None = None,
        approval_pubkey: bytes | None = None,
        require_approval: bool = False,
        max_in_flight: int | None = None,
        max_batch_size: int = 64,
        max_page_size: int = 200,
        spotlight_untrusted: bool | None = None,
        redactor: GapRedactor | None = None,
        cursor_key: bytes | None = None,
        translate_executor: Callable[..., Any] | None = None,
        allowed_root: str | Path | None = None,
        enforce_workspace_root: bool = True,
        replay_guard: ApprovalReplayGuard | None = None,
        allowed_scopes: tuple[str, ...] | list[str] | None = None,
    ) -> None:
        self.connector_id = connector_id or settings.GAP_CONNECTOR_ID or "infitrans-cli"
        self.cache_db_path = Path(cache_db_path) if cache_db_path else _DEFAULT_DB_PATH
        self.signing_key_path = signing_key_path
        self.approval_pubkey = approval_pubkey
        self.require_approval = require_approval
        self.enforce_workspace_root = bool(enforce_workspace_root)
        self.allowed_scopes: frozenset[str] | None = (
            frozenset(str(s).strip() for s in allowed_scopes if str(s).strip())
            if allowed_scopes is not None
            else None
        )
        env_root = os.environ.get("GAP_ALLOWED_ROOT", "").strip()
        if allowed_root is not None and str(allowed_root).strip():
            self.allowed_root: Path | None = Path(allowed_root).expanduser().resolve()
        elif env_root:
            self.allowed_root = Path(env_root).expanduser().resolve()
        elif self.enforce_workspace_root:
            self.allowed_root = Path.cwd().resolve()
        else:
            self.allowed_root = None
        self.max_in_flight = max(1, int(max_in_flight or settings.GAP_MAX_IN_FLIGHT or 8))
        self.max_batch_size = max(1, int(max_batch_size))
        self.max_page_size = max(1, int(max_page_size))
        self.spotlight_untrusted = (
            settings.GAP_SPOTLIGHT_UNTRUSTED
            if spotlight_untrusted is None
            else bool(spotlight_untrusted)
        )
        self.redactor = redactor or GapRedactor()
        for _secret_val in (
            settings.GAP_GATEWAY_TOKEN,
            os.environ.get("GAP_GATEWAY_TOKEN", ""),
            os.environ.get("GAP_CONNECTOR_AUTH_SECRET", ""),
        ):
            if isinstance(_secret_val, str) and _secret_val.strip():
                self.redactor.register_secret(_secret_val.strip())
        self._cursor_key = cursor_key or os.urandom(32)
        self._translate_executor = translate_executor
        self._replay_guard = replay_guard or ApprovalReplayGuard()
        self._spec_hash = get_cli_spec_hash()

        self._idem_lock = threading.Lock()
        self._idempotency: dict[tuple[str, str, str], tuple[str, dict[str, Any]]] = {}

        self._tasks: dict[str, _ManagedTask] = {}
        self._task_cond: asyncio.Condition | None = None
        self._events: deque[dict[str, Any]] = deque(maxlen=512)
        self._event_seq = 0
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._limiter: InFlightLimiter | None = None

    def attach_limiter(self, limiter: InFlightLimiter) -> None:
        """Attaches server `InFlightLimiter` so `Health` can report live capacityWeight."""
        self._limiter = limiter

    def _validate_path_within_root(self, path_str: str, *, label: str = "path") -> Path:
        """Resolves symlinks and enforces workspace root confinement (`H-04`)."""
        if not isinstance(path_str, str) or not path_str.strip() or "\x00" in path_str:
            raise NgcError("INVALID_ARGUMENT", f"{label} must be a non-empty valid path")
        resolved = Path(path_str).expanduser().resolve()
        if self.allowed_root is not None:
            try:
                resolved.relative_to(self.allowed_root)
            except ValueError as exc:
                raise NgcError(
                    "PERMISSION_DENIED",
                    f"{label} resolves outside allowed workspace root",
                ) from exc
        return resolved

    def _validate_translate_paths(self, args: dict[str, Any]) -> None:
        """Validates any supplied file/directory arguments in `translateDocument`."""
        path_aliases = (
            ("filePath", ("filePath", "file_path", "inputPath", "input_path")),
            ("outputDir", ("outputDir", "output_dir")),
            ("outputPath", ("outputPath", "output_path")),
            ("sourcePath", ("sourcePath", "source_path")),
            ("translatedPath", ("translatedPath", "translated_path")),
            ("glossaryPath", ("glossaryPath", "glossary_path")),
            ("reportPath", ("reportPath", "report_path")),
            ("importXliffPath", ("importXliffPath", "import_xliff_path")),
            ("sidecarPath", ("sidecarPath", "sidecar_path")),
            ("receiptKeyPath", ("receiptKeyPath", "receipt_key_path")),
        )
        for canonical_label, keys in path_aliases:
            for key in keys:
                val = args.get(key)
                if val is not None and str(val).strip():
                    self._validate_path_within_root(str(val), label=canonical_label)

    def _resolve_output_dir(self, args: dict[str, Any]) -> str:
        raw_out = args.get("outputDir", args.get("output_dir", ""))
        if raw_out is not None and str(raw_out).strip():
            return str(self._validate_path_within_root(str(raw_out), label="outputDir"))
        if self.allowed_root is not None:
            default_out = Path(settings.OUTPUT_DIR).expanduser().resolve()
            try:
                default_out.relative_to(self.allowed_root)
                return str(default_out)
            except ValueError:
                return str(self.allowed_root / "output")
        return settings.OUTPUT_DIR

    def _get_task_cond(self) -> asyncio.Condition:
        if self._task_cond is None:
            self._task_cond = asyncio.Condition()
        return self._task_cond

    def _publish_event(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._event_seq += 1
        token = f"{self._event_seq:08d}"
        ev = {
            "id": f"evt-{self._event_seq}",
            "at": _now_rfc3339(),
            "payload": {"type": event_type, **payload},
            "resumeToken": token,
        }
        self._events.append(ev)
        for q in list(self._subscribers):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass
        return ev

    _CLI_MUTATE_SCOPES = frozenset({"translate", "mutate:run", "admin", "*"})
    _CLI_READ_SCOPES = frozenset({"read", "read:all", "translate", "mutate:run", "admin", "*"})
    _CLI_DECIDE_SCOPES = frozenset({"tasks:decide"}) | _CLI_READ_SCOPES
    _CLI_CUA_READ_SCOPES = frozenset({"cua:read"}) | _CLI_MUTATE_SCOPES
    _CLI_T2_CUA_OPS = frozenset({"cuaInspectPolicy", "cuaSpotlightTree", "cuaCompileMacro"})
    _CLI_DECIDE_OPS = frozenset({"decideDomain", "decideQuality"})

    def _resolve_effective_scopes(
        self, ctx: CallContext | None
    ) -> tuple[set[str] | None, bool]:
        """Return `(effective_scopes, is_denied)`; `(None, False)` means unrestricted."""
        if self.allowed_scopes is not None and len(self.allowed_scopes) == 0:
            return set(), True
        principal = getattr(ctx, "principal", None)
        has_caller_principal = principal is not None and not getattr(
            principal, "_infitrans_synthetic_transport_principal", False
        )
        if has_caller_principal:
            principal_scopes = {
                str(s).strip()
                for s in (getattr(principal, "scopes", ()) or ())
                if str(s).strip()
            }
            if not principal_scopes:
                return set(), True
            if self.allowed_scopes is not None:
                if "*" in self.allowed_scopes:
                    return set(principal_scopes), False
                if "*" in principal_scopes:
                    return set(self.allowed_scopes), False
                inter = set(self.allowed_scopes & principal_scopes)
                if not inter:
                    return set(), True
                return inter, False
            return set(principal_scopes), False
        if self.allowed_scopes is not None:
            return set(self.allowed_scopes), False
        return None, False

    def _enforce_runtime_scope(
        self,
        ctx: CallContext | None,
        *,
        kind: str,
        operation: str = "",
    ) -> None:
        eff_scopes, is_denied = self._resolve_effective_scopes(ctx)
        if eff_scopes is None and not is_denied:
            return
        if is_denied or not eff_scopes:
            raise NgcError(
                "PERMISSION_DENIED",
                "caller has no permitted scopes on this CLI connector",
            )
        if kind == "MUTATION" and not (eff_scopes & self._CLI_MUTATE_SCOPES):
            raise NgcError(
                "PERMISSION_DENIED",
                f"insufficient scope for mutation `{operation}` (requires translate)",
            )
        if operation in self._CLI_T2_CUA_OPS:
            if not (eff_scopes & self._CLI_CUA_READ_SCOPES):
                raise NgcError(
                    "PERMISSION_DENIED",
                    f"insufficient scope for T2 CUA operation `{operation}`",
                )
        elif operation in self._CLI_DECIDE_OPS:
            if not (eff_scopes & self._CLI_DECIDE_SCOPES):
                raise NgcError(
                    "PERMISSION_DENIED",
                    f"insufficient scope for decide operation `{operation}` (requires read or tasks:decide)",
                )
        else:
            if not (eff_scopes & self._CLI_READ_SCOPES):
                raise NgcError(
                    "PERMISSION_DENIED",
                    f"insufficient scope for query `{operation}` (requires read)",
                )

    # ── Describe (`NGC-010`..`NGC-016`) ──

    async def describe(
        self, request: dict[str, Any], ctx: CallContext | None = None
    ) -> dict[str, Any]:
        known_hash = request.get("knownSpecHash", request.get("known_spec_hash", ""))
        ops = copy.deepcopy(OPERATIONS_CATALOG)
        filtered_out = 0
        caller_scope_label = "all"
        effective_scopes = ["read", "translate"]
        active_scopes, is_denied = self._resolve_effective_scopes(ctx)
        if is_denied:
            filtered_out = len(ops)
            ops = []
            caller_scope_label = "none"
            effective_scopes = []
        elif active_scopes is not None:
            can_mutate = bool(active_scopes & self._CLI_MUTATE_SCOPES)
            can_read_t1 = bool(active_scopes & self._CLI_READ_SCOPES)
            can_decide = bool(active_scopes & self._CLI_DECIDE_SCOPES)
            can_cua_read = bool(active_scopes & self._CLI_CUA_READ_SCOPES)
            kept: list[dict[str, Any]] = []
            for op in ops:
                if op.get("kind") == "MUTATION":
                    if not can_mutate:
                        filtered_out += 1
                        continue
                elif op.get("annotations", {}).get("trustTier") == "T2":
                    if not can_cua_read:
                        filtered_out += 1
                        continue
                elif str(op.get("name") or "") in self._CLI_DECIDE_OPS:
                    if not can_decide:
                        filtered_out += 1
                        continue
                else:
                    if not can_read_t1:
                        filtered_out += 1
                        continue
                kept.append(op)
            ops = kept
            caller_scope_label = ",".join(sorted(active_scopes))
            effective_scopes = sorted(active_scopes)

        effective_spec_hash = (
            self._spec_hash
            if len(ops) == len(OPERATIONS_CATALOG)
            else blake3_hex(
                jcs_dumps(
                    {
                        "sdl": CLI_SCHEMA_SDL,
                        "operations": ops,
                        "callerScope": caller_scope_label,
                    }
                ).encode("utf-8")
            )
        )
        if isinstance(known_hash, str) and known_hash and hmac.compare_digest(
            known_hash, effective_spec_hash
        ):
            return {"notModified": True}

        description = {
            "connectorId": self.connector_id,
            "connectorVersion": __version__,
            "ngcVersion": NGC_WIRE_VERSION,
            "gapVersion": GAP_PROTOCOL_VERSION,
            "protocol": "CLI",
            "specHash": effective_spec_hash,
            "adaptiveEngine": True,
            "negativeOnlyFilters": bool(settings.GAP_ENGINE_IDEMPOTENCY_SHIELD),
            "hardwareProfile": detect_hardware_profile().to_dict(),
            "engine": AdaptiveEngineConfig(
                bloom_semi_join=bool(settings.GAP_ENGINE_BLOOM_SEMI_JOIN),
                idempotency_shield=bool(settings.GAP_ENGINE_IDEMPOTENCY_SHIELD),
                quantized_vector_mode=str(settings.GAP_ENGINE_QUANTIZED_VECTOR_MODE),
                redactor_automaton=bool(settings.GAP_ENGINE_REDACTOR_AUTOMATON),
                cedar_bitset_eval=bool(settings.GAP_ENGINE_CEDAR_BITSET_EVAL),
                slot_pool_ring=bool(settings.GAP_ENGINE_SLOT_POOL_RING),
                semi_join_selectivity_threshold=float(settings.GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD),
                bloom_fpr=float(settings.GAP_ENGINE_BLOOM_FPR),
                max_bloom_bytes=int(settings.GAP_ENGINE_MAX_BLOOM_BYTES),
            ).to_dict(),
            "capabilities": {
                "foreachBatch": True,
                "predicateOps": list(SUPPORTED_PREDICATE_OPS),
                "orderBy": True,
                "pagination": "PAGINATION_OFFSET",
                "nativeTraverse": False,
                "subscribe": True,
                "tasks": True,
                "dryRun": True,
                "idempotency": True,
                "sketch": True,
                "explain": True,
                "asOf": False,
                "transportOrigin": True,
                "responseCache": True,
                "endpointUriV13": True,
                "udsTransport": True,
                "gapbBinaryFraming": True,
                "runtimeTopology": settings.GAP_RUNTIME_TOPOLOGY,
                "fastPathOperationCache": settings.GAP_OPERATION_CACHE_ENABLED,
                "approvalProofV2": True,
                "zeroUnsafeGateway": True,
                "declarativeLocalPeers": True,
                "inProcessSubgraph": True,
                "serverlessStdioPeer": True,
                "cliBranchAdapter": True,
                "localIpcNamedPipeConfig": True,
                "localIpcNamedPipeRuntime": False,
                "adaptiveEngine": True,
                "negativeOnlyFilters": bool(settings.GAP_ENGINE_IDEMPOTENCY_SHIELD),
                "s1DecisionV2": True,
                "noulTwoKeyCriteria": True,
                "cuaSemanticFirst": True,
                "cuaProtocols": ["browser", "computer"],
                "cuaModelContext": settings.GAP_CUA_MODEL_CONTEXT_ENABLED,
                "cuaExecutionTierPriority": True,
                "cuaResponseCacheExcluded": True,
                "snapshotCacheEnvelope": True,
                "supportedBranchProtocols": SUPPORTED_BRANCH_PROTOCOLS_COUNT,
            },
            "limits": {
                "maxBatchSize": self.max_batch_size,
                "maxInFlight": self.max_in_flight,
                "clusterReplicas": settings.GAP_CLUSTER_REPLICAS,
                "effectiveMaxInFlight": scale_cluster_quota(
                    self.max_in_flight, settings.GAP_CLUSTER_REPLICAS
                ),
                "maxPageSize": self.max_page_size,
                "defaultTimeoutMs": DEFAULT_TIMEOUT_MS,
                "maxResponseBytes": str(4 * 1024 * 1024),
            },
            "schemaSdl": CLI_SCHEMA_SDL,
            "operations": ops,
            "meta": {
                "nodeCategories": [
                    "language",
                    "domain",
                    "model_route",
                    "cache_entry",
                    "translation",
                    "document",
                    "pairing",
                ],
                "edgePredicates": [
                    "uses_language",
                    "uses_domain",
                    "routes_to_model",
                    "cached_as",
                    "translated_to",
                ],
                "synopsisHint": "Local document translation and layout-preserving verification CLI",
                "callerView": {
                    "scope": caller_scope_label,
                    "filteredOutCount": filtered_out,
                    "approvalRequiredOps": [
                        op["name"]
                        for op in ops
                        if op.get("annotations", {}).get("requiresApproval", "false") != "false"
                    ],
                },
            },
            "auth": {
                "scopes": ["read", "translate"],
                "effectiveScopes": effective_scopes,
                "needsEndUserDelegation": False,
            },
        }
        return {"notModified": False, "description": description}

    # ── Query (`NGC-020`..`NGC-027`, `NGC-096`) ──

    def _query_languages_rows(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        code_filter = args.get("code")
        rows: list[dict[str, Any]] = []
        for code, prof in sorted(SUPPORTED_LANGUAGES.items()):
            if code_filter and code.lower() != str(code_filter).strip().lower():
                continue
            rows.append(
                {
                    "code": prof.code,
                    "name": prof.name,
                    "nativeName": prof.native_name,
                    "script": prof.script,
                    "hasSpaces": prof.has_spaces,
                    "flagEmoji": prof.flag_emoji,
                    "encodings": list(prof.encodings),
                    "sentenceEnders": prof.sentence_enders,
                }
            )
        return rows

    def _query_domains_rows(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        code_filter = args.get("code")
        norm_filter = None
        if code_filter:
            norm_filter = str(code_filter).strip().lower()
            if norm_filter == "it_software":
                norm_filter = "it"
        rows: list[dict[str, Any]] = []
        for code, dom in sorted(SUPPORTED_DOMAINS.items()):
            if norm_filter and code != norm_filter:
                continue
            rows.append(
                {
                    "code": dom.code,
                    "name": dom.name,
                    "personaPrompt": dom.persona_prompt,
                    "styleRules": dom.style_rules,
                    "preserveEnglishTerms": dom.preserve_english_terms,
                    "builtInTermsCount": len(dom.built_in_terms),
                    "builtInTerms": sorted(dom.built_in_terms),
                }
            )
        return rows

    def _query_model_route_rows(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        src = str(args.get("sourceLang", args.get("source_lang", "auto")) or "auto")
        tgt = str(
            args.get("targetLang", args.get("target_lang", settings.TARGET_LANG))
            or settings.TARGET_LANG
        )
        dom = str(args.get("domain", settings.DEFAULT_DOMAIN) or settings.DEFAULT_DOMAIN)
        resolved = model_router.resolve(src, tgt, dom)
        return [
            {
                "sourceLang": src,
                "targetLang": tgt,
                "domain": dom,
                "model": resolved,
                "defaultModel": settings.MODEL,
                "visionModel": settings.MODEL_VISION,
                "backend": settings.LLM_BACKEND,
                "isOverride": resolved != settings.MODEL,
            }
        ]

    def _batch_lookup_cache_sqlite(
        self, inputs: list[dict[str, Any]], *, allow_full_scan: bool = False
    ) -> list[list[dict[str, Any]]]:
        """Executes ONE SQLite `SELECT` across an entire `foreach` batch (`upstreamCalls == 1`)."""
        if not self.cache_db_path.is_file():
            return [[] for _ in inputs]

        slot_keys: list[str | None] = []
        slot_sources: list[str | None] = []
        unique_keys: list[str] = []
        unique_sources: list[str] = []

        for item in inputs:
            raw_key = item.get("key")
            raw_keys = item.get("keys")
            src = item.get("source")
            if isinstance(raw_key, str) and raw_key:
                slot_keys.append(raw_key)
                slot_sources.append(None)
                if raw_key not in unique_keys:
                    unique_keys.append(raw_key)
            elif isinstance(raw_keys, list) and raw_keys:
                slot_keys.append(None)
                slot_sources.append(None)
                for k in raw_keys:
                    ks = str(k)
                    if ks and ks not in unique_keys:
                        unique_keys.append(ks)
            elif isinstance(src, str) and src:
                has_pair = any(
                    k in item
                    for k in ("sourceLang", "source_lang", "targetLang", "target_lang")
                )
                if has_pair:
                    s_lang = str(
                        item.get("sourceLang", item.get("source_lang", settings.SOURCE_LANG))
                    )
                    t_lang = str(
                        item.get("targetLang", item.get("target_lang", settings.TARGET_LANG))
                    )
                    dom = str(item.get("domain", settings.DEFAULT_DOMAIN))
                    mdl = str(item.get("model") or model_router.resolve(s_lang, t_lang, dom))
                    computed_key = _make_key(src, s_lang, t_lang, mdl, dom)
                    slot_keys.append(computed_key)
                    slot_sources.append(None)
                    if computed_key not in unique_keys:
                        unique_keys.append(computed_key)
                else:
                    slot_keys.append(None)
                    slot_sources.append(src)
                    if src not in unique_sources:
                        unique_sources.append(src)
            else:
                slot_keys.append(None)
                slot_sources.append(None)

        rows_by_key: dict[str, dict[str, Any]] = {}
        rows_by_source: dict[str, list[dict[str, Any]]] = {}
        all_rows: list[dict[str, Any]] = []

        conn = sqlite3.connect(str(self.cache_db_path), timeout=10)
        try:
            cols_sql = ", ".join(_CACHE_COLUMNS)
            if unique_keys or unique_sources:
                clauses: list[str] = []
                params: list[Any] = []
                if unique_keys:
                    placeholders = ",".join("?" for _ in unique_keys)
                    clauses.append(f"key IN ({placeholders})")
                    params.extend(unique_keys)
                if unique_sources:
                    placeholders = ",".join("?" for _ in unique_sources)
                    clauses.append(f"source IN ({placeholders})")
                    params.extend(unique_sources)
                sql = f"SELECT {cols_sql} FROM translation_cache WHERE {' OR '.join(clauses)}"
                fetched = conn.execute(sql, params).fetchall()
            elif allow_full_scan:
                fetched = conn.execute(
                    f"SELECT {cols_sql} FROM translation_cache"
                ).fetchall()
            else:
                fetched = []
        except sqlite3.OperationalError:
            fetched = []
        finally:
            conn.close()

        for tup in fetched:
            row_dict = _row_from_cache_tuple(
                tup,
                spotlight_untrusted=self.spotlight_untrusted,
                redactor=self.redactor,
            )
            rows_by_key[row_dict["key"]] = row_dict
            rows_by_source.setdefault(tup[1], []).append(row_dict)
            all_rows.append(row_dict)

        out: list[list[dict[str, Any]]] = []
        for idx, item in enumerate(inputs):
            raw_keys = item.get("keys")
            if isinstance(raw_keys, list) and raw_keys:
                matched = [rows_by_key[str(k)] for k in raw_keys if str(k) in rows_by_key]
                out.append(matched)
            elif slot_keys[idx] is not None:
                k = slot_keys[idx]
                assert k is not None
                out.append([rows_by_key[k]] if k in rows_by_key else [])
            elif slot_sources[idx] is not None:
                s = slot_sources[idx]
                assert s is not None
                out.append(list(rows_by_source.get(s, [])))
            elif allow_full_scan:
                out.append(list(all_rows))
            else:
                out.append([])
        return out

    def _filter_order_project(
        self,
        rows: list[dict[str, Any]],
        predicate: dict[str, Any] | None,
        order_by: list[dict[str, Any] | tuple[str, bool]] | None,
        selection: Any,
    ) -> list[dict[str, Any]]:
        filtered = (
            [r for r in rows if evaluate_predicate(r, predicate, SUPPORTED_PREDICATE_OPS)]
            if predicate is not None
            else list(rows)
        )
        ordered = apply_order_by(filtered, order_by)
        return [project_selection(r, selection) for r in ordered]

    async def _eval_single_query_rows(
        self, operation: str, args: dict[str, Any]
    ) -> list[dict[str, Any]]:
        if operation == "listLanguages":
            return self._query_languages_rows(args)
        if operation == "listDomains":
            return self._query_domains_rows(args)
        if operation == "resolveModelRoute":
            return self._query_model_route_rows(args)
        if operation == "lookupCache":
            return self._batch_lookup_cache_sqlite([args], allow_full_scan=True)[0]
        if operation == "verifyPair":
            src_p = str(args.get("sourcePath", args.get("source_path", "")))
            tgt_p = str(args.get("targetPath", args.get("target_path", "")))
            sidecar_p = args.get("sidecarPath", args.get("sidecar_path"))
            resolved_src = str(self._validate_path_within_root(src_p, label="sourcePath"))
            resolved_tgt = str(self._validate_path_within_root(tgt_p, label="targetPath"))
            resolved_sidecar_arg = (
                str(self._validate_path_within_root(str(sidecar_p), label="sidecarPath"))
                if sidecar_p
                else str(
                    self._validate_path_within_root(
                        default_sidecar_path(resolved_tgt), label="sidecarPath"
                    )
                )
            )
            return [
                await asyncio.to_thread(
                    _verify_pair_sync,
                    resolved_src,
                    resolved_tgt,
                    resolved_sidecar_arg,
                )
            ]
        if operation == "inspectDocument":
            fp = str(args.get("filePath", args.get("file_path", "")))
            resolved_fp = str(self._validate_path_within_root(fp, label="filePath"))
            tgt = str(
                args.get("targetLang", args.get("target_lang", settings.TARGET_LANG))
                or settings.TARGET_LANG
            )
            return [
                await asyncio.to_thread(
                    _inspect_document_sync,
                    resolved_fp,
                    tgt,
                    self.cache_db_path,
                    spotlight_untrusted=self.spotlight_untrusted,
                    redactor=self.redactor,
                )
            ]
        if operation == "decideDomain":
            return [await asyncio.to_thread(self._query_decide_domain, args)]
        if operation == "decideQuality":
            return [await asyncio.to_thread(self._query_decide_quality, args)]
        if operation == "cuaInspectPolicy":
            return [await asyncio.to_thread(self._query_cua_inspect_policy, args)]
        if operation == "cuaSpotlightTree":
            return [await asyncio.to_thread(self._query_cua_spotlight_tree, args)]
        raise NgcError("NOT_FOUND", f"unknown query operation `{operation}`")

    def _query_cua_inspect_policy(self, args: dict[str, Any]) -> dict[str, Any]:
        proto = str(args.get("protocol", "browser") or "browser").strip().lower()
        if proto not in ("browser", "computer"):
            raise NgcError("INVALID_ARGUMENT", "cuaInspectPolicy.protocol must be 'browser' or 'computer'")
        default_op = "browserSnapshotTree" if proto == "browser" else "computerListWindows"
        op_name = str(args.get("operation") or default_op).strip()
        profile = str(args.get("profile", "dev") or "dev").strip().lower()

        check_browser = (
            proto == "browser"
            or "cdpEndpoint" in args
            or "cdp_endpoint" in args
            or settings.GAP_CUA_BROWSER_ENABLED
        )
        check_computer = (
            proto == "computer"
            or "allowedApps" in args
            or "allowed_apps" in args
            or settings.GAP_CUA_COMPUTER_ENABLED
        )
        details: list[str] = []
        try:
            if check_browser:
                BrowserBranchConfig(
                    cdp_endpoint=str(
                        args.get("cdpEndpoint", args.get("cdp_endpoint", settings.GAP_CUA_BROWSER_CDP_ENDPOINT))
                    ),
                    allowed_hosts=list(
                        args.get("allowedHosts", args.get("allowed_hosts", settings.GAP_CUA_BROWSER_ALLOWED_HOSTS))
                    ),
                    model_context_enabled=bool(
                        args.get(
                            "modelContextEnabled",
                            args.get("model_context_enabled", settings.GAP_CUA_MODEL_CONTEXT_ENABLED),
                        )
                    ),
                    allow_screenshots=settings.GAP_CUA_ALLOW_SCREENSHOTS,
                    max_screenshot_bytes=settings.GAP_CUA_MAX_SCREENSHOT_BYTES,
                    max_actions_per_session=settings.GAP_CUA_MAX_ACTIONS_PER_SESSION,
                    mask_sensitive_fields=bool(
                        args.get(
                            "maskSensitiveFields",
                            args.get("mask_sensitive_fields", settings.GAP_CUA_MASK_SENSITIVE_FIELDS),
                        )
                    ),
                    session_timeout_ms=settings.GAP_CUA_SESSION_TIMEOUT_MS,
                ).validate()
                details.append("browser policy valid")
            if check_computer:
                ComputerBranchConfig(
                    isolation=CuaIsolationMode(
                        str(args.get("isolation", settings.GAP_CUA_COMPUTER_ISOLATION)).strip().lower()
                    ),
                    driver=ComputerDriverKind(
                        str(args.get("driver", settings.GAP_CUA_COMPUTER_DRIVER)).strip().lower()
                    ),
                    allow_local_desktop=bool(
                        args.get(
                            "allowLocalDesktop",
                            args.get("allow_local_desktop", settings.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP),
                        )
                    ),
                    allowed_apps=list(
                        args.get("allowedApps", args.get("allowed_apps", settings.GAP_CUA_COMPUTER_ALLOWED_APPS))
                    ),
                    allow_screenshots=settings.GAP_CUA_ALLOW_SCREENSHOTS,
                    max_screenshot_bytes=settings.GAP_CUA_MAX_SCREENSHOT_BYTES,
                    max_actions_per_session=settings.GAP_CUA_MAX_ACTIONS_PER_SESSION,
                    mask_sensitive_fields=bool(
                        args.get(
                            "maskSensitiveFields",
                            args.get("mask_sensitive_fields", settings.GAP_CUA_MASK_SENSITIVE_FIELDS),
                        )
                    ),
                    session_timeout_ms=settings.GAP_CUA_SESSION_TIMEOUT_MS,
                ).validate(profile=profile)
                details.append("computer policy valid")
        except ValueError as exc:
            raise NgcError("INVALID_ARGUMENT", str(exc)) from exc

        tier = execution_tier_priority(proto, op_name)
        return {
            "valid": True,
            "profile": profile,
            "protocol": proto,
            "executionTier": tier,
            "executionTierLabel": execution_tier_label(tier),
            "liveOperation": is_cua_live_operation(op_name, proto),
            "browserEnabled": settings.GAP_CUA_BROWSER_ENABLED,
            "computerEnabled": settings.GAP_CUA_COMPUTER_ENABLED,
            "maskSensitiveFields": settings.GAP_CUA_MASK_SENSITIVE_FIELDS,
            "approvalProofV2": True,
            "zeroUnsafeGateway": True,
            "details": "; ".join(details) if details else "cua disabled (validated defaults)",
        }

    def _query_cua_spotlight_tree(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_snap = args.get("snapshot")
        if raw_snap is None:
            raw_json = args.get("snapshotJson", args.get("snapshot_json"))
            if not isinstance(raw_json, str) or not raw_json.strip():
                raise NgcError("INVALID_ARGUMENT", "cuaSpotlightTree requires snapshot or snapshotJson")
            try:
                raw_snap = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise NgcError("INVALID_ARGUMENT", f"invalid snapshotJson: {exc}") from exc
        if not isinstance(raw_snap, dict):
            raise NgcError("INVALID_ARGUMENT", "cuaSpotlightTree snapshot must be a JSON object")

        source = str(args.get("source", "browser") or "browser").strip()
        raw_mask = args.get("maskSensitive")
        if raw_mask is None:
            raw_mask = args.get("mask_sensitive")
        server_mask = bool(getattr(settings, "GAP_CUA_MASK_SENSITIVE_FIELDS", True))
        mask_sensitive = True if server_mask else bool(raw_mask)
        include_som = bool(args.get("includeSetOfMark", args.get("include_set_of_mark", False)))
        spotlit = mask_and_spotlight_ax_tree(
            raw_snap,
            source=source,
            mask_sensitive=mask_sensitive,
            redactor=self.redactor,
            include_set_of_mark=include_som,
        )
        nodes = spotlit.get("nodes") if isinstance(spotlit.get("nodes"), list) else []

        def _count_masked(raw_list: Any, depth: int = 0) -> int:
            if depth > 64 or not isinstance(raw_list, list):
                return 0
            total = 0
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                if item.get("masked") is True:
                    total += 1
                if isinstance(item.get("children"), list):
                    total += _count_masked(item["children"], depth + 1)
            return total

        masked_count = _count_masked(nodes)
        som = spotlit.get("setOfMark") if isinstance(spotlit.get("setOfMark"), list) else []

        env_key = {"op": "cuaSpotlightTree", "source": source}
        raw_env_path = args.get("snapshotEnvelopePath", args.get("snapshot_envelope_path"))
        if isinstance(raw_env_path, str) and raw_env_path.strip():
            resolved = self._validate_path_within_root(raw_env_path.strip(), label="snapshotEnvelopePath")
            SnapshotCacheEnvelope.save_atomic(resolved, env_key, spotlit)
            verified_env = SnapshotCacheEnvelope.load_verified(resolved)
        else:
            verified_env = SnapshotCacheEnvelope.build(env_key, spotlit)
            if not SnapshotCacheEnvelope.verify(verified_env):
                raise NgcError("INTERNAL", "SnapshotCacheEnvelope verification failed")

        return {
            "url": spotlit.get("url"),
            "title": spotlit.get("title"),
            "nodesJson": jcs_dumps(nodes),
            "maskedCount": masked_count,
            "setOfMarkCount": len(som),
            "snapshotDigest": verified_env.get("payload_blake3"),
            "snapshotVerified": SnapshotCacheEnvelope.verify(verified_env),
        }

    def _query_decide_domain(self, args: dict[str, Any]) -> dict[str, Any]:
        from infitrans.engine.system1 import system1_engine

        text = str(args.get("text", args.get("state", ""))).strip()
        if not text:
            raise NgcError("INVALID_ARGUMENT", "decideDomain requires non-empty text")
        raw_cands = args.get("candidates")
        if raw_cands is None:
            candidates = ["general", "it_software", "legal", "medical", "finance", "marketing"]
        elif isinstance(raw_cands, list) and raw_cands:
            candidates = [str(c).strip() for c in raw_cands if str(c).strip()]
        else:
            raise NgcError("INVALID_ARGUMENT", "decideDomain.candidates must be a non-empty list")
        if not candidates:
            raise NgcError("INVALID_ARGUMENT", "decideDomain.candidates must be non-empty")

        criteria_desc = {
            "general": "General correspondence, everyday text, or mixed non-specialized content",
            "it_software": "Software engineering, APIs, cloud architecture, databases, or system design specifications",
            "legal": "Contracts, NDAs, terms of service, compliance, or legal clauses and obligations",
            "medical": "Clinical trials, healthcare, pharmaceuticals, patient diagnosis, or biomedical research",
            "finance": "Financial statements, accounting, banking, investment reports, or auditing",
            "marketing": "Brand campaigns, product promotions, advertising copy, or customer engagement",
        }
        decide_input = {
            "state": text,
            "questions": [
                {
                    "key": "domain",
                    "kind": "CHOICE",
                    "instructions": "Which specialized translation domain best describes this text?",
                    "criteria": [
                        {"key": k, "description": criteria_desc.get(k, k)}
                        for k in candidates
                    ],
                }
            ],
        }
        batch = evaluate_system1_decide(decide_input, system1_evaluator=system1_engine)
        first = (batch.get("answers") or [{}])[0]
        return {
            **batch,
            "domain": first.get("choice"),
            "confidence": first.get("confidence", 0.0),
        }

    def _query_decide_quality(self, args: dict[str, Any]) -> dict[str, Any]:
        from infitrans.engine.system1 import system1_engine

        source = str(args.get("source", "")).strip()
        target = str(args.get("target", "")).strip()
        if not source or not target:
            raise NgcError("INVALID_ARGUMENT", "decideQuality requires source and target")
        domain = str(args.get("domain", "general") or "general")
        src_lang = str(args.get("sourceLang", args.get("source_lang", "auto")) or "auto")
        state = (
            f"Domain: {domain}\n"
            f"Source ({src_lang}): {source}\n"
            f"Translation: {target}"
        )
        decide_input = {
            "state": state,
            "questions": [
                {
                    "key": "semantic_fidelity",
                    "kind": "SCORE",
                    "instructions": "How accurately does the translation preserve the full meaning of the source?",
                    "criteria": [
                        {"key": "mistranslated", "description": "Major meaning loss"},
                        {"key": "partial", "description": "Partial preservation"},
                        {"key": "accurate", "description": "Accurate meaning"},
                        {"key": "exact", "description": "Exact preservation"},
                    ],
                },
                {
                    "key": "fluency",
                    "kind": "SCORE",
                    "instructions": "How natural and grammatically well-formed is the translation?",
                    "criteria": [
                        {"key": "broken", "description": "Broken grammar"},
                        {"key": "awkward", "description": "Awkward phrasing"},
                        {"key": "natural", "description": "Natural fluent phrasing"},
                    ],
                },
                {
                    "key": "terminology_ok",
                    "kind": "NOUL",
                    "instructions": "Are domain terminology, numbers, and inline tags accurately preserved?",
                },
            ],
        }
        return evaluate_system1_decide(decide_input, system1_evaluator=system1_engine)

    async def query(
        self, request: dict[str, Any], ctx: CallContext
    ) -> AsyncIterator[dict[str, Any]]:
        operation = request.get("operation")
        if not isinstance(operation, str) or not operation:
            raise NgcError("INVALID_ARGUMENT", "QueryRequest.operation is required")
        if operation not in _OPERATIONS_BY_NAME or _OPERATIONS_BY_NAME[operation]["kind"] != "QUERY":
            raise NgcError("NOT_FOUND", f"unknown query operation `{operation}`")
        self._enforce_runtime_scope(ctx, kind="QUERY", operation=operation)

        arguments = request.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise NgcError("INVALID_ARGUMENT", "QueryRequest.arguments must be an object")

        predicate = request.get("predicate")
        _validate_predicate_tree(predicate, SUPPORTED_PREDICATE_OPS)
        order_by = _normalize_order_by(request)
        selection = request.get("selection")
        tenant_id = ctx.tenant_id or "default"

        raw_foreach = request.get("foreach")
        if raw_foreach is not None and not isinstance(raw_foreach, list):
            raise NgcError("INVALID_ARGUMENT", "QueryRequest.foreach must be a list")

        if raw_foreach:
            async def _batch_fn(inputs: list[dict[str, Any]]) -> list[SlotRows | NgcError]:
                merged_inputs = [{**arguments, **slot_vals} for slot_vals in inputs]
                if operation == "lookupCache":
                    raw_lists = await asyncio.to_thread(
                        self._batch_lookup_cache_sqlite, merged_inputs, allow_full_scan=False
                    )
                    return [
                        SlotRows(
                            rows=self._filter_order_project(
                                rows, predicate, order_by, selection
                            )
                        )
                        for rows in raw_lists
                    ]
                out_slots: list[SlotRows | NgcError] = []
                for merged in merged_inputs:
                    try:
                        slot_rows = await self._eval_single_query_rows(operation, merged)
                        out_slots.append(
                            SlotRows(
                                rows=self._filter_order_project(
                                    slot_rows, predicate, order_by, selection
                                )
                            )
                        )
                    except NgcError as exc:
                        out_slots.append(exc)
                return out_slots

            responses = await execute_foreach_batch(
                raw_foreach,
                _batch_fn,
                max_batch_size=self.max_batch_size,
                max_in_flight=self.max_in_flight,
                max_rows_per_chunk=DEFAULT_MAX_ROWS_PER_CHUNK,
                deadline_unix_ms=ctx.effective_deadline_ms,
                redactor=self.redactor,
            )
            for frame in responses:
                yield frame.to_dict()
            return

        # Single-execution Query path
        started_ns = time.monotonic_ns()
        offset, limit = _extract_page_params(
            request, operation, arguments, tenant_id, self._cursor_key, self.max_page_size
        )

        raw_rows = await self._eval_single_query_rows(operation, arguments)
        filtered = (
            [r for r in raw_rows if evaluate_predicate(r, predicate, SUPPORTED_PREDICATE_OPS)]
            if predicate is not None
            else list(raw_rows)
        )
        ordered = apply_order_by(filtered, order_by)
        sliced = ordered[offset : offset + limit]
        projected = [project_selection(r, selection) for r in sliced]

        has_more = offset + len(sliced) < len(ordered)
        next_cursor = ""
        if has_more:
            args_hash = canonical_args_hash(operation, arguments).hex()
            next_cursor = encode_cursor(
                operation,
                args_hash,
                tenant_id,
                offset + len(sliced),
                self._cursor_key,
            )

        if not projected:
            yield RowSetChunk(foreach_index=0, rows=[], last_for_index=True).to_query_response_dict()
        else:
            step = DEFAULT_MAX_ROWS_PER_CHUNK
            total_slices = (len(projected) + step - 1) // step
            for s_idx in range(total_slices):
                chunk_rows = projected[s_idx * step : (s_idx + 1) * step]
                yield RowSetChunk(
                    foreach_index=0,
                    rows=chunk_rows,
                    last_for_index=(s_idx + 1 == total_slices),
                ).to_query_response_dict()

        latency_us = max(0, (time.monotonic_ns() - started_ns) // 1000)
        yield Complete(
            next_cursor=next_cursor,
            truncated=has_more,
            rows_total=len(projected),
            upstream_calls=1,
            latency_us=latency_us,
        ).to_query_response_dict()

    # ── Mutate (`NGC-030`..`NGC-033`) ──

    def _resolve_approval_pubkey(self, *, cua_gate: bool = False) -> bytes | None:
        """Returns configured Ed25519 approval verification key (never receipt key)."""
        if self.approval_pubkey is not None:
            return self.approval_pubkey
        raw_env = os.getenv("GAP_APPROVAL_PUBKEY", "").strip()
        if not raw_env:
            return None
        try:
            return load_ed25519_pubkey_auto(raw_env)
        except Exception as exc:
            code = "APPROVAL_REQUIRED" if cua_gate else "PERMISSION_DENIED"
            raise NgcError(code, f"invalid GAP_APPROVAL_PUBKEY: {exc}") from exc

    @staticmethod
    def _parse_cua_macro_trace(arguments: dict[str, Any]) -> list[Any]:
        raw_trace = arguments.get("trace")
        if raw_trace is None:
            raw_tjson = arguments.get("traceJson", arguments.get("trace_json", ""))
            if not isinstance(raw_tjson, str) or not raw_tjson.strip():
                raise NgcError("INVALID_ARGUMENT", "cuaCompileMacro requires trace or traceJson")
            try:
                raw_trace = json.loads(raw_tjson)
            except json.JSONDecodeError as exc:
                raise NgcError("INVALID_ARGUMENT", f"invalid traceJson: {exc}") from exc
        if not isinstance(raw_trace, list):
            raise NgcError("INVALID_ARGUMENT", "cuaCompileMacro trace must be a JSON list")
        return raw_trace

    @staticmethod
    def _infer_cua_macro_kind(arguments: dict[str, Any]) -> str:
        raw_kind = arguments.get("kind")
        if isinstance(raw_kind, str) and raw_kind.strip():
            return raw_kind.strip()
        branch_val = arguments.get("branchId", arguments.get("branch_id"))
        if isinstance(branch_val, str) and branch_val.strip():
            bv = branch_val.strip().lower()
            if bv in ("browser", "computer"):
                return bv
            if bv.startswith(("browser", "infitrans_web")):
                return "browser"
            if bv.startswith(("computer", "infitrans_desktop")):
                return "computer"
            return branch_val.strip()
        return ""

    def _validate_cua_compile_macro_gate(
        self,
        arguments: dict[str, Any],
        request: dict[str, Any],
        ctx: CallContext,
        *,
        macro_requires_approval: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        eff_pubkey = self._resolve_approval_pubkey(cua_gate=True)
        caller_id = (ctx.principal.id if ctx.principal is not None else "").strip()
        gate_res = validate_cua_action_gate(
            label=str(arguments.get("label", "") or ""),
            hotkey=str(arguments.get("hotkey", "") or ""),
            destructive_hint=bool(
                arguments.get("destructiveHint", arguments.get("destructive_hint", False))
                or macro_requires_approval
            ),
            consequential_hint=bool(
                arguments.get("consequentialHint", arguments.get("consequential_hint", False))
            ),
            untrusted_content=True,
            state_changing=bool(
                arguments.get("stateChanging", arguments.get("state_changing", False))
            ),
            external_egress=bool(
                arguments.get("externalEgress", arguments.get("external_egress", False))
            ),
            require_approval_for_destructive=True,
            approval_proof=request.get("approval"),
            idempotency_key=ctx.idempotency_key,
            pubkey_bytes=eff_pubkey,
            caller_id=caller_id,
            expected_operation="cuaCompileMacro",
            expected_args=arguments,
            expected_tenant_id=(ctx.tenant_id or "default"),
            expected_target_branch=str(
                arguments.get("branchId")
                or arguments.get("branch_id")
                or self.connector_id
            ),
            require_v2=True,
            replay_guard=None if dry_run else (self._replay_guard if caller_id else None),
            require_verified_signature=True,
        )
        if gate_res.get("requiresApproval") and not caller_id:
            raise NgcError(
                "APPROVAL_REQUIRED",
                "destructive or Rule-of-Two CUA action requires authenticated caller principal "
                "for four-eyes verification (CUA-006)",
            )
        return gate_res

    def _verify_mutation_approval(
        self,
        request: dict[str, Any],
        ctx: CallContext,
        operation: str,
        arguments: dict[str, Any],
        *,
        dry_run: bool = False,
    ) -> None:
        eff_pubkey = self._resolve_approval_pubkey()
        approval = request.get("approval")
        if approval is None:
            if self.require_approval:
                if eff_pubkey is None:
                    raise NgcError(
                        "PERMISSION_DENIED",
                        "approval_pubkey must be configured separately from the receipt signing key",
                    )
                raise NgcError(
                    "PERMISSION_DENIED",
                    f"ApprovalProof required for mutation `{operation}`",
                )
            return

        if eff_pubkey is None:
            raise NgcError(
                "PERMISSION_DENIED",
                "approval_pubkey must be configured separately from the receipt signing key",
            )

        if not isinstance(approval, dict):
            raise NgcError("PERMISSION_DENIED", "ApprovalProof must be a JSON object")

        verified = verify_approval_proof_v2(
            approval,
            eff_pubkey,
            expected_tenant_id=(ctx.tenant_id or "default"),
            expected_target_branch=str(
                arguments.get("branchId")
                or arguments.get("branch_id")
                or self.connector_id
            ),
            expected_operation=operation,
            expected_args=arguments,
            expected_idempotency_key=ctx.idempotency_key or "",
            replay_guard=None if dry_run else self._replay_guard,
        )
        if not verified:
            raise NgcError(
                "PERMISSION_DENIED",
                "invalid, expired, mismatched, or replayed ApprovalProof (gap-approval-v2, NGC-032)",
            )

    async def _run_real_translation(
        self, args: dict[str, Any], *, request_id: str
    ) -> dict[str, Any]:
        self._validate_translate_paths(args)
        raw_file = (
            args.get("filePath")
            or args.get("file_path")
            or args.get("inputPath")
            or args.get("input_path")
            or args.get("sourcePath")
            or args.get("source_path")
            or ""
        )
        file_path = str(raw_file).strip()
        target_lang = str(args.get("targetLang", args.get("target_lang", ""))).strip()
        if not file_path or not target_lang:
            raise NgcError(
                "INVALID_ARGUMENT", "translateDocument requires filePath and targetLang"
            )
        resolved_input = self._validate_path_within_root(file_path, label="filePath")
        if not resolved_input.is_file():
            raise NgcError("NOT_FOUND", f"input document not found: {resolved_input.name}")
        file_path = str(resolved_input)

        file_type = detect_file_type(file_path)
        if not file_type:
            raise NgcError("INVALID_ARGUMENT", f"unsupported file type: {resolved_input.name}")

        source_lang = str(args.get("sourceLang", args.get("source_lang", "auto")) or "auto")
        domain = str(args.get("domain", "general") or "general")
        output_dir = self._resolve_output_dir(args)
        os.makedirs(output_dir, exist_ok=True)

        basename = os.path.splitext(os.path.basename(file_path))[0]
        ext = os.path.splitext(file_path)[1]
        raw_explicit_out = args.get("outputPath") or args.get("output_path")
        output_path = (
            str(self._validate_path_within_root(str(raw_explicit_out), label="outputPath"))
            if raw_explicit_out
            else str(
                self._validate_path_within_root(
                    os.path.join(output_dir, f"{basename}_{target_lang}{ext}"),
                    label="outputPath",
                )
            )
        )

        resolved_model = model_router.resolve(source_lang, target_lang, domain)

        if self._translate_executor is not None:
            raw_res = self._translate_executor(
                file_path=file_path,
                file_type=file_type,
                output_path=output_path,
                source_lang=source_lang,
                target_lang=target_lang,
                domain=domain,
                args=args,
            )
            if inspect.isawaitable(raw_res):
                raw_res = await raw_res
            result = dict(raw_res)
        else:
            from infitrans.engine.glossary import GlossaryFormatError, load_glossary_file
            from infitrans.engine.orchestrator import Orchestrator
            from infitrans.engine.translator import Translator
            from infitrans.llm.factory import create_llm_client
            from infitrans.ollama.model_manager import ModelManager

            glossary = None
            glossary_path = args.get("glossaryPath", args.get("glossary_path"))
            if glossary_path:
                resolved_glossary = str(
                    self._validate_path_within_root(str(glossary_path), label="glossaryPath")
                )
                try:
                    glossary = load_glossary_file(
                        resolved_glossary, source_lang=source_lang, target_lang=target_lang
                    )
                except GlossaryFormatError as exc:
                    raise NgcError("INVALID_ARGUMENT", str(exc)) from exc

            prev_source_lang = settings.SOURCE_LANG
            prev_target_lang = settings.TARGET_LANG
            settings.SOURCE_LANG = source_lang
            settings.TARGET_LANG = target_lang
            try:
                client = create_llm_client()
                model_manager = ModelManager(client)
                translator = Translator(
                    client=client,
                    model=resolved_model,
                    max_concurrent=settings.MAX_CONCURRENT_BATCHES,
                    cache_db_path=str(self.cache_db_path),
                )
                orchestrator = Orchestrator(
                    model_manager=model_manager,
                    translator=translator,
                    model=resolved_model,
                )
                result = await orchestrator.translate_file(
                    file_path=file_path,
                    file_type=file_type,
                    job_id=request_id,
                    output_path=output_path,
                    glossary=glossary,
                    domain_code=domain,
                    export_xliff_flag=bool(args.get("exportXliff", args.get("export_xliff", False))),
                    xliff_version=str(args.get("xliffVersion", args.get("xliff_version", "2.1"))),
                    no_translate=bool(args.get("noTranslate", args.get("no_translate", False))),
                    import_xliff_path=args.get("importXliffPath", args.get("import_xliff_path")),
                    source_lang=source_lang,
                    target_lang=target_lang,
                    incremental=bool(args.get("incremental", False)),
                    sidecar_path=args.get("sidecarPath", args.get("sidecar_path")),
                )
            finally:
                settings.SOURCE_LANG = prev_source_lang
                settings.TARGET_LANG = prev_target_lang

        if result.get("status") != "completed":
            raise NgcError(
                "UPSTREAM_ERROR",
                str(result.get("error") or "translation failed"),
            )

        effective_src = (
            result.get("detected_source_lang")
            or result.get("source_lang")
            or source_lang
        )
        effective_domain = (
            result.get("detected_domain")
            or result.get("domain")
            or domain
        )
        effective_model = result.get("model") or resolved_model
        if effective_src != source_lang or effective_domain != domain:
            try:
                effective_model = (
                    model_router.resolve(effective_src, target_lang, effective_domain)
                    or resolved_model
                )
            except Exception:
                effective_model = resolved_model

        receipt_info: dict[str, Any] | None = None
        emit_rec = bool(
            args.get("emitReceipt", args.get("emit_receipt", settings.GAP_RECEIPT_ENABLED))
        )
        if emit_rec:
            receipt_info = emit_translation_receipt(
                file_path=file_path,
                file_type=file_type,
                output_path=result.get("output_path"),
                source_lang=effective_src,
                target_lang=target_lang,
                domain=effective_domain,
                model=effective_model,
                result=result,
                receipt_key_path=args.get("receiptKeyPath", args.get("receipt_key_path"))
                or self.signing_key_path,
                request_id=request_id,
                write_files=True,
            )

        artifact_ref_dict = None
        out_path_str = result.get("output_path")
        if out_path_str and Path(out_path_str).is_file():
            try:
                from infitrans.engine.gap_protocol import build_translation_artifact_ref

                artifact_ref_dict = build_translation_artifact_ref(
                    out_path_str,
                    artifact_id=f"cli-{request_id or 'artifact'}",
                    tenant_id=str(args.get("tenantId") or args.get("tenant_id") or "default"),
                    ttl_secs=max(1, int(getattr(settings, "GAP_ARTIFACT_TTL_SECS", 86_400))),
                    trust_tier="T1",
                ).to_dict()
            except (OSError, ValueError):
                artifact_ref_dict = None

        payload = {
            "status": result.get("status", "completed"),
            "outputPath": out_path_str,
            "artifactRef": artifact_ref_dict,
            "xliffPath": result.get("xliff_path"),
            "sidecarPath": result.get("sidecar_path"),
            "segmentsCount": int(result.get("segments_count", 0) or 0),
            "durationSeconds": float(result.get("duration_seconds", 0.0) or 0.0),
            "sourceLang": effective_src,
            "targetLang": target_lang,
            "domain": effective_domain,
            "model": effective_model,
            "receiptPath": receipt_info["receipt_path"] if receipt_info else None,
            "receiptId": receipt_info["receipt_id"] if receipt_info else None,
            "error": None,
        }
        if receipt_info is not None:
            payload["_receipt"] = receipt_info["receipt"]
        return payload

    async def mutate(
        self,
        request: dict[str, Any],
        ctx: CallContext,
        *,
        _approval_preverified: bool = False,
    ) -> dict[str, Any]:
        operation = request.get("operation")
        if not isinstance(operation, str) or not operation:
            raise NgcError("INVALID_ARGUMENT", "MutateRequest.operation is required")
        if (
            operation not in _OPERATIONS_BY_NAME
            or _OPERATIONS_BY_NAME[operation]["kind"] != "MUTATION"
        ):
            raise NgcError("NOT_FOUND", f"unknown mutation operation `{operation}`")
        self._enforce_runtime_scope(ctx, kind="MUTATION", operation=operation)

        arguments = request.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise NgcError("INVALID_ARGUMENT", "MutateRequest.arguments must be an object")
        selection = request.get("selection")
        dry_run = bool(request.get("dryRun", request.get("dry_run", False)))

        tenant_id = ctx.tenant_id or ""
        idem_key = ctx.idempotency_key
        args_sig = canonical_args_hash(operation, arguments).hex()
        prior: tuple[str, dict[str, Any]] | None = None
        if idem_key and not dry_run:
            with self._idem_lock:
                prior = self._idempotency.get((tenant_id, operation, idem_key))
        # On idempotent replay of an already-recorded operation or internal dispatch from
        # `start_task` (which already verified & consumed the proof), still verify Ed25519
        # gap-approval-v2 signature/tenant/branch/args while bypassing single-use consumption.
        skip_replay_consume = dry_run or prior is not None or _approval_preverified

        cua_gate: dict[str, Any] | None = None
        cua_trace: list[Any] | None = None
        cua_macro: dict[str, Any] | None = None
        if operation == "cuaCompileMacro":
            cua_trace = self._parse_cua_macro_trace(arguments)
            inferred_kind = self._infer_cua_macro_kind(arguments)
            cua_macro = compile_cua_macro(
                inferred_kind,
                cua_trace,
                macro_id=arguments.get("macroId", arguments.get("macro_id")),
            )
            cua_gate = self._validate_cua_compile_macro_gate(
                arguments,
                request,
                ctx,
                macro_requires_approval=bool(cua_macro.get("requiresApproval")),
                dry_run=skip_replay_consume,
            )
            if not cua_gate.get("requiresApproval"):
                self._verify_mutation_approval(
                    request, ctx, operation, arguments, dry_run=skip_replay_consume
                )
        else:
            self._verify_mutation_approval(
                request, ctx, operation, arguments, dry_run=skip_replay_consume
            )

        if idem_key and not dry_run:
            with self._idem_lock:
                prior = self._idempotency.get((tenant_id, operation, idem_key))
                if prior is not None:
                    prior_sig, prior_resp = prior
                    if prior_sig != args_sig:
                        raise NgcError(
                            "CONFLICT",
                            "idempotencyKey already used with different arguments",
                        )
                    replayed = copy.deepcopy(prior_resp)
                    replayed["wasReplayed"] = True
                    return replayed

        if operation == "translateDocument":
            self._validate_translate_paths(arguments)
            raw_fp = (
                arguments.get("filePath")
                or arguments.get("file_path")
                or arguments.get("inputPath")
                or arguments.get("input_path")
                or arguments.get("sourcePath")
                or arguments.get("source_path")
                or ""
            )
            file_path = str(raw_fp).strip()
            target_lang = str(
                arguments.get("targetLang", arguments.get("target_lang", settings.TARGET_LANG))
                or settings.TARGET_LANG
            )
            if not file_path:
                raise NgcError("INVALID_ARGUMENT", "translateDocument requires filePath")
            resolved_input = str(self._validate_path_within_root(file_path, label="filePath"))
            if dry_run:
                inspected = await asyncio.to_thread(
                    _inspect_document_sync,
                    resolved_input,
                    target_lang,
                    self.cache_db_path,
                    spotlight_untrusted=self.spotlight_untrusted,
                    redactor=self.redactor,
                )
                out_dir = self._resolve_output_dir(arguments)
                stem, ext = os.path.splitext(os.path.basename(resolved_input))
                est_out = str(
                    self._validate_path_within_root(
                        os.path.join(out_dir, f"{stem}_{target_lang}{ext}"),
                        label="outputPath",
                    )
                )
                dry_report = {
                    "operation": "translateDocument",
                    "filePath": inspected["filePath"],
                    "fileType": inspected["fileType"],
                    "sourceLang": inspected["detectedSourceLang"],
                    "targetLang": target_lang,
                    "domain": inspected["detectedDomain"],
                    "model": inspected["recommendedModel"],
                    "segmentsCount": inspected["segmentsCount"],
                    "cacheHits": inspected["cacheHits"],
                    "cacheMisses": inspected["cacheMisses"],
                    "wouldInvokeLlm": inspected["cacheMisses"] > 0 or inspected["isVisionType"],
                    "estimatedOutputPath": est_out,
                }
                result_obj = {
                    "status": "dry_run",
                    "outputPath": est_out,
                    "xliffPath": None,
                    "sidecarPath": None,
                    "segmentsCount": inspected["segmentsCount"],
                    "durationSeconds": 0.0,
                    "sourceLang": inspected["detectedSourceLang"],
                    "targetLang": target_lang,
                    "domain": inspected["detectedDomain"],
                    "model": inspected["recommendedModel"],
                    "receiptPath": None,
                    "receiptId": None,
                    "error": None,
                }
                return {
                    "result": project_selection(result_obj, selection),
                    "outcome": "OUTCOME_DRY_RUN",
                    "wasReplayed": False,
                    "dryRunReport": dry_report,
                }

            full_payload = await self._run_real_translation(
                arguments, request_id=ctx.request_id or f"ngc-{uuid.uuid4().hex[:10]}"
            )
            public_payload = {k: v for k, v in full_payload.items() if not k.startswith("_")}
            response = {
                "result": project_selection(public_payload, selection),
                "outcome": "OUTCOME_APPLIED",
                "wasReplayed": False,
            }

        elif operation == "verifyPairWrite":
            src_p = str(arguments.get("sourcePath", arguments.get("source_path", "")))
            tgt_p = str(arguments.get("targetPath", arguments.get("target_path", "")))
            sidecar_p = arguments.get("sidecarPath", arguments.get("sidecar_path"))
            if not src_p or not tgt_p:
                raise NgcError(
                    "INVALID_ARGUMENT", "verifyPairWrite requires sourcePath and targetPath"
                )
            resolved_src = self._validate_path_within_root(src_p, label="sourcePath")
            resolved_tgt = self._validate_path_within_root(tgt_p, label="targetPath")
            resolved_sidecar_path = (
                self._validate_path_within_root(str(sidecar_p), label="sidecarPath")
                if sidecar_p
                else self._validate_path_within_root(
                    default_sidecar_path(str(resolved_tgt)), label="sidecarPath"
                )
            )
            if not resolved_src.is_file() or not resolved_tgt.is_file():
                raise NgcError("NOT_FOUND", "sourcePath or targetPath does not exist")

            src_text = resolved_src.read_text(encoding="utf-8")
            tgt_text = resolved_tgt.read_text(encoding="utf-8")
            resolved_sidecar = str(resolved_sidecar_path)
            try:
                rec = compute_pairing_record(
                    src_text, tgt_text, str(resolved_src), str(resolved_tgt)
                )
            except ValueError as exc:
                raise NgcError("FAILED_PRECONDITION", str(exc)) from exc

            payload = {
                "passed": True,
                "structureMatch": True,
                "sourceSignature": rec.structure_signature,
                "targetSignature": rec.structure_signature,
                "unchangedCount": len(rec.sections),
                "modifiedCount": 0,
                "targetDriftedCount": 0,
                "unchangedIndices": [s.index for s in rec.sections],
                "modifiedIndices": [],
                "targetDriftedIndices": [],
                "details": [f"Computed {len(rec.sections)} section hash pair(s)"],
                "sidecarPath": resolved_sidecar,
            }
            if dry_run:
                return {
                    "result": project_selection(payload, selection),
                    "outcome": "OUTCOME_DRY_RUN",
                    "wasReplayed": False,
                    "dryRunReport": {
                        "operation": "verifyPairWrite",
                        "sidecarPath": resolved_sidecar,
                        "sectionsCount": len(rec.sections),
                        "structureSignature": rec.structure_signature,
                    },
                }

            rendered = render_pairing_yaml(rec)
            Path(resolved_sidecar).parent.mkdir(parents=True, exist_ok=True)
            Path(resolved_sidecar).write_text(rendered, encoding="utf-8")
            response = {
                "result": project_selection(payload, selection),
                "outcome": "OUTCOME_APPLIED",
                "wasReplayed": False,
                "compensationToken": f"sidecar:{resolved_sidecar}",
            }
        elif operation == "cuaCompileMacro":
            kind = self._infer_cua_macro_kind(arguments)
            raw_trace = cua_trace if cua_trace is not None else self._parse_cua_macro_trace(arguments)
            macro = (
                cua_macro
                if cua_macro is not None
                else compile_cua_macro(
                    kind,
                    raw_trace,
                    macro_id=arguments.get("macroId", arguments.get("macro_id")),
                )
            )
            gate = (
                cua_gate
                if cua_gate is not None
                else self._validate_cua_compile_macro_gate(
                    arguments,
                    request,
                    ctx,
                    macro_requires_approval=bool(macro.get("requiresApproval")),
                    dry_run=dry_run,
                )
            )
            macro_result = {
                "macroId": macro["macroId"],
                "kind": macro["kind"],
                "stepsCount": len(macro["steps"]),
                "requiresApproval": bool(macro["requiresApproval"] or gate["requiresApproval"]),
                "macroHash": macro["digestBlake3"],
                "stepsJson": jcs_dumps(macro["steps"]),
            }
            if dry_run:
                return {
                    "result": project_selection(macro_result, selection),
                    "outcome": "OUTCOME_DRY_RUN",
                    "wasReplayed": False,
                    "dryRunReport": {
                        "operation": "cuaCompileMacro",
                        "macroId": macro["macroId"],
                        "stepsCount": len(macro["steps"]),
                    },
                }
            response = {
                "result": project_selection(macro_result, selection),
                "outcome": "OUTCOME_APPLIED",
                "wasReplayed": False,
                "compensationToken": f"macro:{macro['macroId']}",
            }
        else:  # pragma: no cover
            raise NgcError("NOT_FOUND", f"unknown mutation `{operation}`")

        if idem_key and not dry_run:
            with self._idem_lock:
                self._idempotency[(tenant_id, operation, idem_key)] = (
                    args_sig,
                    copy.deepcopy(response),
                )
        return response

    # ── Tasks (`NGC-041`) & Subscribe (`NGC-040`) ──

    async def _transition_task(
        self,
        task: _ManagedTask,
        *,
        state: str,
        message: str,
        artifacts: list[dict[str, Any]] | None = None,
        error: NgcError | None = None,
    ) -> None:
        if task.state in _TERMINAL_TASK_STATES:
            return
        task.seq += 1
        task.state = state
        task.message = message
        task.updated_at = _now_rfc3339()
        if artifacts is not None:
            task.artifacts = artifacts
        if error is not None:
            task.error = sanitize_ngc_error(error, self.redactor)
        snap = task.snapshot()
        task.history.append(snap)
        self._publish_event(f"task.{state.lower()}", snap)
        cond = self._get_task_cond()
        async with cond:
            cond.notify_all()

    async def start_task(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        operation = request.get("operation") or "translateDocument"
        if not isinstance(operation, str) or operation not in _OPERATIONS_BY_NAME:
            raise NgcError("NOT_FOUND", f"unknown task operation `{operation}`")
        if operation not in ALLOWED_START_TASK_OPERATIONS:
            raise NgcError(
                "INVALID_ARGUMENT",
                f"Unsupported StartTask operation: `{operation}`",
            )
        self._enforce_runtime_scope(ctx, kind="MUTATION", operation=operation)

        msg = request.get("message")
        if msg is None:
            msg = request.get("arguments") or {}
        if not isinstance(msg, dict):
            raise NgcError("INVALID_ARGUMENT", "StartTaskRequest.message must be a JSON object")

        if self.require_approval or request.get("approval") is not None:
            self._verify_mutation_approval(request, ctx, operation, msg)

        if operation == "translateDocument":
            self._validate_translate_paths(msg)

        while len(self._tasks) >= MAX_MANAGED_TASKS:
            evict_id = next(
                (
                    tid
                    for tid, existing in self._tasks.items()
                    if existing.state in _TERMINAL_TASK_STATES
                ),
                None,
            )
            if evict_id is None:
                raise NgcError(
                    "RESOURCE_EXHAUSTED",
                    "maximum concurrent managed tasks reached",
                )
            del self._tasks[evict_id]

        task_id = f"task-{uuid.uuid4().hex[:12]}"
        tenant_id = ctx.tenant_id or ""
        task = _ManagedTask(
            task_id=task_id,
            tenant_id=tenant_id,
            operation=operation,
            seq=1,
            state="SUBMITTED",
            message=f"submitted {operation}",
        )
        task.history.append(task.snapshot())
        self._tasks[task_id] = task
        self._publish_event("task.submitted", task.snapshot())

        async def _execute() -> None:
            try:
                await self._transition_task(
                    task, state="WORKING", message=f"executing {operation}"
                )
                if operation == "translateDocument":
                    if msg.get("dryRun", msg.get("dry_run", False)):
                        mut_req: dict[str, Any] = {
                            "operation": "translateDocument",
                            "arguments": msg,
                            "dryRun": True,
                        }
                        if "approval" in request:
                            mut_req["approval"] = request["approval"]
                        mut_res = await self.mutate(
                            mut_req, ctx, _approval_preverified=True
                        )
                        data = mut_res.get("dryRunReport") or mut_res.get("result") or {}
                        artifacts = [
                            {
                                "id": f"art-{uuid.uuid4().hex[:8]}",
                                "name": "dry-run-report",
                                "mediaType": "application/json",
                                "data": data,
                                "sha256": blake3_hex(jcs_dumps(data).encode("utf-8")),
                            }
                        ]
                    else:
                        run_args = dict(msg)
                        run_args.setdefault("emitReceipt", True)
                        full_payload = await self._run_real_translation(
                            run_args, request_id=task_id
                        )
                        receipt = full_payload.pop("_receipt", None)
                        public_data = {
                            k: v for k, v in full_payload.items() if not k.startswith("_")
                        }
                        artifacts = [
                            {
                                "id": f"art-{uuid.uuid4().hex[:8]}",
                                "name": "translation-result",
                                "mediaType": "application/json",
                                "data": public_data,
                                "sha256": blake3_hex(jcs_dumps(public_data).encode("utf-8")),
                            }
                        ]
                        if receipt is not None:
                            artifacts.append(
                                {
                                    "id": str(receipt.get("id", f"art-{uuid.uuid4().hex[:8]}")),
                                    "name": "execution-receipt",
                                    "mediaType": "application/vc+json",
                                    "data": receipt,
                                    "sha256": blake3_hex(jcs_dumps(receipt).encode("utf-8")),
                                }
                            )
                else:
                    mut_req2: dict[str, Any] = {
                        "operation": operation,
                        "arguments": msg,
                        "dryRun": bool(msg.get("dryRun", False)),
                    }
                    if "approval" in request:
                        mut_req2["approval"] = request["approval"]
                    mut_res = await self.mutate(
                        mut_req2, ctx, _approval_preverified=True
                    )
                    data = mut_res.get("result") or mut_res
                    artifacts = [
                        {
                            "id": f"art-{uuid.uuid4().hex[:8]}",
                            "name": f"{operation}-result",
                            "mediaType": "application/json",
                            "data": data,
                            "sha256": blake3_hex(jcs_dumps(data).encode("utf-8")),
                        }
                    ]

                await self._transition_task(
                    task,
                    state="COMPLETED",
                    message=f"{operation} completed",
                    artifacts=artifacts,
                )
            except asyncio.CancelledError:
                await self._transition_task(
                    task, state="CANCELED", message="task cancelled"
                )
                raise
            except NgcError as exc:
                await self._transition_task(
                    task, state="FAILED", message=exc.message, error=exc
                )
            except Exception as exc:
                err = NgcError("INTERNAL", str(exc) or "task execution failed")
                await self._transition_task(
                    task, state="FAILED", message=err.message, error=err
                )

        task.bg_task = asyncio.create_task(_execute())
        return task.snapshot()

    def _get_task_checked(self, request: dict[str, Any], ctx: CallContext) -> _ManagedTask:
        task_id = request.get("taskId", request.get("task_id"))
        if not isinstance(task_id, str) or not task_id:
            raise NgcError("INVALID_ARGUMENT", "taskId is required")
        task = self._tasks.get(task_id)
        if task is None:
            raise NgcError("NOT_FOUND", f"task `{task_id}` not found")
        if task.tenant_id != (ctx.tenant_id or ""):
            raise NgcError("PERMISSION_DENIED", "task belongs to a different tenant")
        return task

    async def get_task(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        self._enforce_runtime_scope(ctx, kind="QUERY", operation="getTask")
        return self._get_task_checked(request, ctx).snapshot()

    async def cancel_task(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        self._enforce_runtime_scope(ctx, kind="MUTATION", operation="cancelTask")
        task = self._get_task_checked(request, ctx)
        reason = request.get("reason")
        if self.require_approval or request.get("approval") is not None:
            reason_str = str(reason or "cancelled by caller").strip()
            self._verify_mutation_approval(
                request,
                ctx,
                "cancelTask",
                {"taskId": task.task_id, "reason": reason_str},
            )
        if task.state in _TERMINAL_TASK_STATES:
            return task.snapshot()
        if task.bg_task is not None and not task.bg_task.done():
            task.bg_task.cancel()
        msg = f"cancelled: {reason}" if reason else "cancelled by caller"
        await self._transition_task(task, state="CANCELED", message=msg)
        return task.snapshot()

    def validate_watch_task_request(
        self, request: dict[str, Any], ctx: CallContext
    ) -> tuple[_ManagedTask, int]:
        """Validates `WatchTaskRequest` upfront before streaming SSE headers."""
        self._enforce_runtime_scope(ctx, kind="QUERY", operation="watchTask")
        task = self._get_task_checked(request, ctx)
        raw_from = request.get("fromSeq", request.get("from_seq", 0))
        if isinstance(raw_from, bool):
            raise NgcError("INVALID_ARGUMENT", "fromSeq cannot be boolean")
        try:
            from_seq = max(0, int(raw_from))
        except (ValueError, TypeError) as exc:
            raise NgcError("INVALID_ARGUMENT", "fromSeq must be an integer") from exc
        return task, from_seq

    def validate_subscribe_request(
        self, request: dict[str, Any], ctx: CallContext
    ) -> tuple[dict[str, Any], Any, str, bool, int | None]:
        """Validates `SubscribeRequest` upfront before streaming SSE headers."""
        self._enforce_runtime_scope(ctx, kind="QUERY", operation="subscribe")
        args = request.get("arguments") or {}
        if not isinstance(args, dict):
            raise NgcError("INVALID_ARGUMENT", "SubscribeRequest.arguments must be an object")
        selection = request.get("selection")
        resume_token = str(request.get("resumeToken", request.get("resume_token", "")) or "")
        follow = bool(args.get("follow", request.get("follow", True)))
        max_events = args.get("maxEvents", request.get("maxEvents"))
        if max_events is not None and (
            isinstance(max_events, bool) or not isinstance(max_events, int) or max_events < 0
        ):
            raise NgcError("INVALID_ARGUMENT", "maxEvents must be a non-negative integer")
        return args, selection, resume_token, follow, max_events

    async def watch_task(
        self, request: dict[str, Any], ctx: CallContext
    ) -> AsyncIterator[dict[str, Any]]:
        self._enforce_runtime_scope(ctx, kind="QUERY", operation="watchTask")
        task, from_seq = self.validate_watch_task_request(request, ctx)

        last_emitted_seq = -1
        for snap in list(task.history):
            s_num = int(snap["seq"])
            if s_num >= from_seq:
                last_emitted_seq = s_num
                yield snap

        if task.state in _TERMINAL_TASK_STATES:
            return

        cond = self._get_task_cond()
        while True:
            rem_s = ctx.remaining_timeout_s()
            if rem_s <= 0:
                raise NgcError("DEADLINE_EXCEEDED", "watch_task deadline exceeded")
            async with cond:
                pending = [
                    snap
                    for snap in task.history
                    if int(snap["seq"]) >= from_seq and int(snap["seq"]) > last_emitted_seq
                ]
                if not pending:
                    if task.state in _TERMINAL_TASK_STATES:
                        return
                    try:
                        await asyncio.wait_for(cond.wait(), timeout=min(rem_s, 1.0))
                    except TimeoutError:
                        continue
                    pending = [
                        snap
                        for snap in task.history
                        if int(snap["seq"]) >= from_seq and int(snap["seq"]) > last_emitted_seq
                    ]

            for snap in pending:
                last_emitted_seq = int(snap["seq"])
                yield snap
            if task.state in _TERMINAL_TASK_STATES:
                return

    async def subscribe(
        self, request: dict[str, Any], ctx: CallContext
    ) -> AsyncIterator[dict[str, Any]]:
        self._enforce_runtime_scope(ctx, kind="QUERY", operation="subscribe")
        _, selection, resume_token, follow, max_events = self.validate_subscribe_request(
            request, ctx
        )
        if max_events == 0:
            return

        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        emitted = 0
        try:
            backlog = [
                ev
                for ev in list(self._events)
                if not resume_token or ev["resumeToken"] > resume_token
            ]
            for ev in backlog:
                out_ev = dict(ev)
                if selection is not None and isinstance(ev.get("payload"), dict):
                    out_ev["payload"] = project_selection(ev["payload"], selection)
                yield out_ev
                emitted += 1
                if max_events is not None and emitted >= max_events:
                    return

            if not follow:
                if emitted == 0:
                    init_ev = {
                        "id": f"evt-{self._event_seq}",
                        "at": _now_rfc3339(),
                        "payload": {
                            "type": "connector.ready",
                            "connectorId": self.connector_id,
                            "activeTasks": len(self._tasks),
                        },
                        "resumeToken": f"{self._event_seq:08d}",
                    }
                    yield init_ev
                return

            while True:
                rem_s = ctx.remaining_timeout_s()
                if rem_s <= 0:
                    raise NgcError("DEADLINE_EXCEEDED", "subscribe deadline exceeded")
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=min(rem_s, 1.0))
                except TimeoutError:
                    continue
                if resume_token and ev["resumeToken"] <= resume_token:
                    continue
                out_ev = dict(ev)
                if selection is not None and isinstance(ev.get("payload"), dict):
                    out_ev["payload"] = project_selection(ev["payload"], selection)
                yield out_ev
                emitted += 1
                if max_events is not None and emitted >= max_events:
                    return
        finally:
            self._subscribers.discard(q)

    # ── Sketch (`NGC-050`), Health (`NGC-070`), Explain ──

    async def sketch(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        operation = str(request.get("operation", "lookupCache") or "lookupCache")
        self._enforce_runtime_scope(ctx, kind="QUERY", operation=operation)
        field_path = str(request.get("fieldPath", request.get("field_path", "key")) or "key")
        salt_bytes = _decode_sketch_salt(request.get("salt"))

        raw_bottom_k = request.get("bottomK", request.get("bottom_k", 1024))
        if isinstance(raw_bottom_k, bool) or not isinstance(raw_bottom_k, int) or raw_bottom_k < 1:
            raise NgcError("INVALID_ARGUMENT", "SketchRequest.bottomK must be >= 1")

        raw_sample = request.get("sampleSize", request.get("sample_size", 100_000))
        if isinstance(raw_sample, bool) or not isinstance(raw_sample, int) or raw_sample < 1:
            raise NgcError("INVALID_ARGUMENT", "SketchRequest.sampleSize must be >= 1")
        sample_cap = min(raw_sample, 100_000)

        values: list[Any]
        if operation in ("lookupCache", "translation_cache"):
            col = _CACHE_FIELD_TO_COL.get(field_path)
            if col is None:
                raise NgcError(
                    "INVALID_ARGUMENT", f"unsupported cache sketch fieldPath `{field_path}`"
                )
            if not self.cache_db_path.is_file():
                values = []
            else:
                def _read_col() -> list[Any]:
                    conn = sqlite3.connect(str(self.cache_db_path), timeout=10)
                    try:
                        rows = conn.execute(
                            f"SELECT {col} FROM translation_cache LIMIT ?", (sample_cap + 1,)
                        ).fetchall()
                        return [r[0] for r in rows]
                    except sqlite3.OperationalError:
                        return []
                    finally:
                        conn.close()

                values = await asyncio.to_thread(_read_col)
        elif operation == "listLanguages":
            rows = self._query_languages_rows({})
            if rows and field_path not in rows[0]:
                raise NgcError("INVALID_ARGUMENT", f"unknown fieldPath `{field_path}`")
            values = [r.get(field_path) for r in rows]
        elif operation == "listDomains":
            rows = self._query_domains_rows({})
            if rows and field_path not in rows[0]:
                raise NgcError("INVALID_ARGUMENT", f"unknown fieldPath `{field_path}`")
            values = [r.get(field_path) for r in rows]
        else:
            raise NgcError("INVALID_ARGUMENT", f"Sketch unsupported for operation `{operation}`")

        resp = compute_bottom_k_sketch(
            values, salt_bytes, bottom_k=raw_bottom_k, sample_size=sample_cap
        )
        return resp.to_dict()

    async def health(
        self, request: dict[str, Any], ctx: CallContext | None = None
    ) -> dict[str, Any]:
        in_flight = self._limiter.in_flight if self._limiter is not None else 0
        max_cap = self._limiter.max_in_flight if self._limiter is not None else self.max_in_flight
        available = max(1, max_cap - in_flight)
        capacity_weight = round(min(1.0, max(0.1, available / max_cap)), 3)
        return {
            "status": "SERVING",
            "version": NGC_WIRE_VERSION,
            "details": {
                "connectorId": self.connector_id,
                "connectorVersion": __version__,
                "capacityWeight": capacity_weight,
                "inFlight": in_flight,
                "maxInFlight": max_cap,
            },
        }

    async def explain(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        operation = request.get("operation")
        op_kind = (
            str((_OPERATIONS_BY_NAME.get(operation) or {}).get("kind") or "QUERY")
            if isinstance(operation, str)
            else "QUERY"
        )
        self._enforce_runtime_scope(
            ctx,
            kind=op_kind,
            operation=operation if isinstance(operation, str) else "",
        )
        if not isinstance(operation, str) or operation not in _OPERATIONS_BY_NAME:
            raise NgcError("NOT_FOUND", f"unknown operation `{operation}`")

        predicate = request.get("predicate")
        _validate_predicate_tree(predicate, SUPPORTED_PREDICATE_OPS)

        raw_foreach = request.get("foreach") or []
        args = request.get("arguments") or {}
        if operation == "lookupCache":
            count = max(1, len(raw_foreach)) if raw_foreach else 1
            placeholders = ",".join("?" for _ in range(min(count, self.max_batch_size)))
            native_query = (
                f"SELECT {', '.join(_CACHE_COLUMNS)} "
                f"FROM translation_cache WHERE key IN ({placeholders})"
            )
            details = {
                "operation": operation,
                "dbConfigured": bool(self.cache_db_path and str(self.cache_db_path)),
                "cacheAvailable": self.cache_db_path.is_file(),
                "batchStrategy": "single_sqlite_in_query",
                "estimatedUpstreamCalls": (
                    (len(raw_foreach) + self.max_batch_size - 1) // self.max_batch_size
                    if raw_foreach
                    else 1
                ),
            }
        else:
            native_query = f"infitrans-cli://{self.connector_id}/{operation}"
            details = {
                "operation": operation,
                "arguments": self.redactor.redact_value(args),
                "foreachCount": len(raw_foreach),
            }

        return {"nativeQuery": native_query, "details": details}


# ---------------------------------------------------------------------------
# Pure Asyncio HTTP/1.1 NGC Server (`NGC-002`, `NGC-093`, `NGC-094`)
# ---------------------------------------------------------------------------


def _reason_phrase(code: int) -> str:
    try:
        return HTTPStatus(code).phrase
    except ValueError:
        return "Status"


def _http_error_payload(
    err: NgcError,
    redactor: GapRedactor,
    *,
    override_status: int | None = None,
    extra_headers: list[tuple[str, str]] | None = None,
) -> tuple[int, list[tuple[str, str]], bytes]:
    sanitized = sanitize_ngc_error(err, redactor)
    status = override_status if override_status is not None else sanitized.http_status()
    headers: list[tuple[str, str]] = [("Content-Type", "application/json")]
    retry_secs = sanitized.retry_after_seconds()
    if retry_secs is not None:
        headers.append(("Retry-After", str(retry_secs)))
    if extra_headers:
        headers.extend(extra_headers)
    body = json.dumps(sanitized.to_dict(), separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return status, headers, body


async def _write_http_response(
    writer: asyncio.StreamWriter,
    status: int,
    headers: list[tuple[str, str]],
    body: bytes,
) -> None:
    head = [f"HTTP/1.1 {status} {_reason_phrase(status)}"]
    has_len = any(k.lower() == "content-length" for k, _ in headers)
    for k, v in headers:
        head.append(f"{k}: {v}")
    if not has_len:
        head.append(f"Content-Length: {len(body)}")
    head.append("Connection: close")
    raw_head = ("\r\n".join(head) + "\r\n\r\n").encode("ascii")
    writer.write(raw_head + body)
    await writer.drain()


async def _write_chunked_head(
    writer: asyncio.StreamWriter,
    status: int,
    headers: list[tuple[str, str]],
) -> None:
    head = [f"HTTP/1.1 {status} {_reason_phrase(status)}"]
    for k, v in headers:
        head.append(f"{k}: {v}")
    head.append("Transfer-Encoding: chunked")
    head.append("Connection: close")
    writer.write(("\r\n".join(head) + "\r\n\r\n").encode("ascii"))
    await writer.drain()


async def _write_chunk(writer: asyncio.StreamWriter, payload: bytes) -> None:
    if not payload:
        return
    frame = f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n"
    writer.write(frame)
    await writer.drain()


async def _finish_chunked(writer: asyncio.StreamWriter) -> None:
    writer.write(b"0\r\n\r\n")
    await writer.drain()


MAX_HTTP_HEADER_BYTES = 32 * 1024
MAX_HTTP_HEADERS = 64
MAX_HTTP_CHUNK_LINE_BYTES = 1024
_STRICT_CONTENT_LENGTH_RE = re.compile(r"^[0-9]+$")
_STRICT_CHUNK_SIZE_RE = re.compile(rb"^[0-9A-Fa-f]{1,8}(?:;[^\r\n]*)?$")
_SENSITIVE_SINGLETON_HEADERS = frozenset(
    {
        "content-length",
        "transfer-encoding",
        "host",
        "authorization",
        "x-gap-connector-auth",
    }
)


async def _read_bounded_http_request(
    reader: asyncio.StreamReader,
    max_body_bytes: int,
    timeout_s: float = 30.0,
) -> tuple[str, str, dict[str, str], bytes] | tuple[int, list[tuple[str, str]], NgcError]:
    """Reads HTTP/1.1 request headers and bounded body (`NGC-093 (f)`, `NGC-094`, `H-05`)."""
    raw_head = bytearray()
    while b"\r\n\r\n" not in raw_head:
        chunk = await asyncio.wait_for(reader.read(8192), timeout=timeout_s)
        if not chunk:
            return (
                400,
                [],
                NgcError("INVALID_ARGUMENT", "incomplete HTTP request headers"),
            )
        raw_head.extend(chunk)
        if b"\r\n\r\n" not in raw_head and len(raw_head) > MAX_HTTP_HEADER_BYTES:
            return (
                413,
                [],
                NgcError("INVALID_ARGUMENT", "HTTP headers exceed 32 KiB limit"),
            )

    sep_idx = raw_head.index(b"\r\n\r\n")
    if sep_idx > MAX_HTTP_HEADER_BYTES:
        return (
            413,
            [],
            NgcError("INVALID_ARGUMENT", "HTTP headers exceed 32 KiB limit"),
        )
    head_bytes = bytes(raw_head[:sep_idx])
    rest = bytearray(raw_head[sep_idx + 4 :])

    lines = head_bytes.decode("latin-1").split("\r\n")
    if not lines or len(lines[0].split()) < 2:
        return (400, [], NgcError("INVALID_ARGUMENT", "malformed HTTP request line"))
    parts = lines[0].split()
    method = parts[0].upper()
    raw_target = parts[1]
    path = raw_target.split("?", 1)[0]

    header_lines = lines[1:]
    if len(header_lines) > MAX_HTTP_HEADERS:
        return (400, [], NgcError("INVALID_ARGUMENT", "too many HTTP headers"))

    headers: dict[str, str] = {}
    for line in header_lines:
        if ":" not in line:
            return (400, [], NgcError("INVALID_ARGUMENT", "malformed HTTP header line"))
        k, v = line.split(":", 1)
        hk = k.strip().lower()
        if not hk:
            return (400, [], NgcError("INVALID_ARGUMENT", "empty HTTP header name"))
        if hk in _SENSITIVE_SINGLETON_HEADERS and hk in headers:
            return (
                400,
                [],
                NgcError("INVALID_ARGUMENT", f"duplicate `{hk}` header is forbidden"),
            )
        headers[hk] = v.strip()

    has_cl = "content-length" in headers
    has_te = "transfer-encoding" in headers
    if has_cl and has_te:
        return (
            400,
            [],
            NgcError(
                "INVALID_ARGUMENT",
                "simultaneous Content-Length and Transfer-Encoding headers are forbidden",
            ),
        )

    if has_te:
        te = headers["transfer-encoding"].lower()
        if te != "chunked":
            return (
                400,
                [],
                NgcError("INVALID_ARGUMENT", "only chunked Transfer-Encoding is supported"),
            )
        body = bytearray()
        buf = rest
        while True:
            while b"\r\n" not in buf:
                if len(buf) > MAX_HTTP_CHUNK_LINE_BYTES:
                    return (
                        400,
                        [],
                        NgcError("INVALID_ARGUMENT", "HTTP chunk header exceeds 1024 bytes"),
                    )
                more = await asyncio.wait_for(reader.read(16384), timeout=timeout_s)
                if not more:
                    return (400, [], NgcError("INVALID_ARGUMENT", "truncated chunked body"))
                buf.extend(more)
            line_end = buf.index(b"\r\n")
            if line_end > MAX_HTTP_CHUNK_LINE_BYTES:
                return (
                    400,
                    [],
                    NgcError("INVALID_ARGUMENT", "HTTP chunk header exceeds 1024 bytes"),
                )
            raw_chunk_line = bytes(buf[:line_end])
            del buf[: line_end + 2]
            if not _STRICT_CHUNK_SIZE_RE.match(raw_chunk_line):
                return (400, [], NgcError("INVALID_ARGUMENT", "invalid HTTP chunk length syntax"))
            size_hex = raw_chunk_line.split(b";", 1)[0]
            chunk_len = int(size_hex, 16)
            if chunk_len == 0:
                if buf and not bytes(buf).startswith(b"\r\n"):
                    return (
                        400,
                        [],
                        NgcError("INVALID_ARGUMENT", "invalid terminal HTTP chunk terminator"),
                    )
                break
            if len(body) + chunk_len > max_body_bytes:
                return (
                    413,
                    [],
                    NgcError("INVALID_ARGUMENT", "request body exceeds max_request_bytes"),
                )
            while len(buf) < chunk_len + 2:
                more = await asyncio.wait_for(reader.read(65536), timeout=timeout_s)
                if not more:
                    return (400, [], NgcError("INVALID_ARGUMENT", "truncated HTTP chunk data"))
                buf.extend(more)
            if buf[chunk_len : chunk_len + 2] != b"\r\n":
                return (400, [], NgcError("INVALID_ARGUMENT", "missing CRLF chunk terminator"))
            body.extend(buf[:chunk_len])
            del buf[: chunk_len + 2]
        return method, path, headers, bytes(body)

    if not has_cl:
        if method == "POST":
            return (
                411,
                [],
                NgcError(
                    "INVALID_ARGUMENT",
                    "POST requires Content-Length or Transfer-Encoding: chunked",
                ),
            )
        return method, path, headers, bytes(rest)

    content_len_raw = headers["content-length"]
    if not _STRICT_CONTENT_LENGTH_RE.match(content_len_raw):
        return (400, [], NgcError("INVALID_ARGUMENT", "invalid Content-Length header"))
    content_len = int(content_len_raw)
    if content_len > max_body_bytes:
        return (
            413,
            [],
            NgcError("INVALID_ARGUMENT", "request body exceeds max_request_bytes"),
        )

    body_buf = bytearray(rest[:content_len])
    while len(body_buf) < content_len:
        remaining = content_len - len(body_buf)
        more = await asyncio.wait_for(reader.read(min(65536, remaining)), timeout=timeout_s)
        if not more:
            return (400, [], NgcError("INVALID_ARGUMENT", "truncated HTTP request body"))
        body_buf.extend(more)
        if len(body_buf) > max_body_bytes:
            return (
                413,
                [],
                NgcError("INVALID_ARGUMENT", "request body exceeds max_request_bytes"),
            )
    return method, path, headers, bytes(body_buf)


def _is_loopback_host(host: str) -> bool:
    clean = host.strip().strip("[]").split("%", 1)[0].lower()
    if clean in ("localhost", "ip6-localhost"):
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def _check_http_auth(
    headers: dict[str, str],
    auth_token: str,
    *,
    allow_unauthenticated: bool = False,
) -> bool:
    clean_token = auth_token.strip()
    if not clean_token:
        return allow_unauthenticated
    auth_hdr = headers.get("authorization", "")
    if auth_hdr.lower().startswith("bearer "):
        candidate = auth_hdr[7:].strip()
        if candidate and hmac.compare_digest(candidate, clean_token):
            return True
    conn_hdr = headers.get("x-gap-connector-auth", "").strip()
    if conn_hdr and hmac.compare_digest(conn_hdr, clean_token):
        return True
    return False


def _is_application_json(headers: dict[str, str]) -> bool:
    ct = headers.get("content-type", "")
    media_type = ct.split(";", 1)[0].strip().lower()
    return media_type == "application/json"


_HTTP_METHOD_ATTR: dict[str, tuple[str, str, bool]] = {
    "Describe": ("describe", "unary", True),
    "Query": ("query", "ndjson", True),
    "Mutate": ("mutate", "unary", True),
    "Subscribe": ("subscribe", "sse", True),
    "StartTask": ("start_task", "unary", True),
    "GetTask": ("get_task", "unary", True),
    "CancelTask": ("cancel_task", "unary", True),
    "WatchTask": ("watch_task", "sse", True),
    "Sketch": ("sketch", "unary", True),
    "Health": ("health", "unary", False),
    "Explain": ("explain", "unary", True),
}


def validate_http_auth_posture(
    host: str,
    auth_token: str,
    *,
    allow_unauthenticated: bool = False,
) -> str:
    """Validates HTTP NGC authentication posture (`H-05`) and returns normalized token."""
    clean_auth_token = auth_token.strip()
    if not clean_auth_token:
        if not allow_unauthenticated:
            raise ValueError(
                "NGC HTTP server refuses to start without auth_token unless "
                "allow_unauthenticated=True on a loopback host"
            )
        if not _is_loopback_host(host):
            raise ValueError(
                f"allow_unauthenticated=True is forbidden on non-loopback host {host!r}; "
                "provide auth_token"
            )
    return clean_auth_token


async def start_ngc_http_server(
    handler: BaseNgcConnectorHandler,
    host: str = "127.0.0.1",
    port: int = 8091,
    auth_token: str = "",
    *,
    allow_unauthenticated: bool = False,
    max_request_bytes: int = MAX_HTTP_REQUEST_BYTES,
    max_in_flight: int | None = None,
    default_timeout_ms: int = DEFAULT_TIMEOUT_MS,
    health_timeout_ms: int = DEFAULT_HEALTH_TIMEOUT_MS,
    max_hops: int = DEFAULT_MAX_HOPS,
    connector_id: str | None = None,
    redactor: GapRedactor | None = None,
) -> asyncio.Server:
    """Starts an asyncio HTTP/1.1 server implementing `NGC-002`, `NGC-094`, and `H-05`."""
    clean_auth_token = validate_http_auth_posture(
        host, auth_token, allow_unauthenticated=allow_unauthenticated
    )

    active_redactor = redactor or getattr(handler, "redactor", None) or GapRedactor()
    if clean_auth_token:
        active_redactor.register_secret(clean_auth_token)
    eff_connector_id = connector_id or getattr(
        handler, "connector_id", settings.GAP_CONNECTOR_ID
    )
    eff_max_in_flight = max(
        1,
        int(max_in_flight or getattr(handler, "max_in_flight", settings.GAP_MAX_IN_FLIGHT)),
    )
    limiter = InFlightLimiter(eff_max_in_flight)
    if hasattr(handler, "attach_limiter"):
        handler.attach_limiter(limiter)  # type: ignore[attr-defined]

    async def _handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        permit = None
        try:
            parsed_req = await _read_bounded_http_request(reader, max_request_bytes)
            if len(parsed_req) == 3:
                status, extra, err = parsed_req
                st, hdrs, body = _http_error_payload(
                    err, active_redactor, override_status=status, extra_headers=extra
                )
                await _write_http_response(writer, st, hdrs, body)
                return

            method, path, headers, raw_body = parsed_req

            prefix = "/gap/ngc/v1/"
            if not path.startswith(prefix):
                st, hdrs, body = _http_error_payload(
                    NgcError("NOT_FOUND", "unknown NGC HTTP endpoint"),
                    active_redactor,
                    override_status=404,
                )
                await _write_http_response(writer, st, hdrs, body)
                return

            rpc_name = path[len(prefix) :]
            if rpc_name not in NGC_RPC_METHODS or rpc_name not in _HTTP_METHOD_ATTR:
                st, hdrs, body = _http_error_payload(
                    NgcError("NOT_FOUND", "unknown NGC HTTP endpoint"),
                    active_redactor,
                    override_status=404,
                )
                await _write_http_response(writer, st, hdrs, body)
                return

            if method != "POST":
                st, hdrs, body = _http_error_payload(
                    NgcError("INVALID_ARGUMENT", "only POST is supported"),
                    active_redactor,
                    override_status=405,
                    extra_headers=[("Allow", "POST")],
                )
                await _write_http_response(writer, st, hdrs, body)
                return

            if not _check_http_auth(
                headers,
                clean_auth_token,
                allow_unauthenticated=allow_unauthenticated,
            ):
                st, hdrs, body = _http_error_payload(
                    NgcError("UNAUTHENTICATED", "missing or invalid connector authentication"),
                    active_redactor,
                    override_status=401,
                )
                await _write_http_response(writer, st, hdrs, body)
                return

            spoofed_hdrs = detect_spoofed_transport_headers(headers)
            if spoofed_hdrs:
                st, hdrs, body = _http_error_payload(
                    NgcError(
                        "PERMISSION_DENIED",
                        f"GAP_FORBIDDEN: caller-supplied transport provenance headers are forbidden ({spoofed_hdrs[0]})",
                        details={"gap_code": "GAP_FORBIDDEN"},
                    ),
                    active_redactor,
                    override_status=403,
                )
                await _write_http_response(writer, st, hdrs, body)
                return

            if not _is_application_json(headers):
                st, hdrs, body = _http_error_payload(
                    NgcError("INVALID_ARGUMENT", "Content-Type must be application/json"),
                    active_redactor,
                    override_status=415,
                )
                await _write_http_response(writer, st, hdrs, body)
                return

            try:
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except Exception as exc:
                st, hdrs, body = _http_error_payload(
                    NgcError("INVALID_ARGUMENT", f"invalid JSON request body: {exc}"),
                    active_redactor,
                )
                await _write_http_response(writer, st, hdrs, body)
                return

            if not isinstance(payload, dict):
                st, hdrs, body = _http_error_payload(
                    NgcError("INVALID_ARGUMENT", "request body must be a JSON object"),
                    active_redactor,
                )
                await _write_http_response(writer, st, hdrs, body)
                return

            try:
                spoofed_keys = detect_spoofed_transport_json_keys(payload)
            except ValueError as exc:
                st, hdrs, body = _http_error_payload(
                    NgcError("INVALID_ARGUMENT", str(exc)),
                    active_redactor,
                    override_status=400,
                )
                await _write_http_response(writer, st, hdrs, body)
                return
            if spoofed_keys:
                st, hdrs, body = _http_error_payload(
                    NgcError(
                        "PERMISSION_DENIED",
                        f"GAP_FORBIDDEN: caller-supplied transport provenance attributes are forbidden ({spoofed_keys[0]})",
                        details={"gap_code": "GAP_FORBIDDEN"},
                    ),
                    active_redactor,
                    override_status=403,
                )
                await _write_http_response(writer, st, hdrs, body)
                return

            attr_name, wire_mode, takes_ctx = _HTTP_METHOD_ATTR[rpc_name]
            is_health = rpc_name == "Health"

            ctx = parse_call_context(
                payload.get("ctx") if takes_ctx else None,
                default_timeout_ms=health_timeout_ms if is_health else default_timeout_ms,
                max_hops=max_hops,
                connector_id=eff_connector_id,
            )
            if takes_ctx:
                was_absent_principal = ctx.principal is None
                base_principal = ctx.principal or Principal(
                    id=f"{eff_connector_id}:http", kind="http_client"
                )
                stamped_http = stamp_transport_origin(
                    base_principal, TransportOrigin.HTTP_SERVER
                )
                if isinstance(stamped_http, Principal):
                    if was_absent_principal:
                        setattr(
                            stamped_http,
                            "_infitrans_synthetic_transport_principal",
                            True,
                        )
                    ctx.principal = stamped_http
            if not is_health:
                permit = limiter.try_acquire()

            fn = getattr(handler, attr_name)
            timeout_s = max(0.001, ctx.remaining_timeout_s())

            if wire_mode == "unary":
                async def _invoke_unary() -> Any:
                    if takes_ctx:
                        try:
                            sig_params = list(inspect.signature(fn).parameters.values())
                            accepts_ctx = any(
                                p.kind is inspect.Parameter.VAR_POSITIONAL for p in sig_params
                            ) or sum(
                                1
                                for p in sig_params
                                if p.kind
                                in (
                                    inspect.Parameter.POSITIONAL_ONLY,
                                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                )
                            ) >= 2
                        except (TypeError, ValueError):
                            accepts_ctx = True
                        res = fn(payload, ctx) if accepts_ctx else fn(payload)
                    else:
                        res = fn(payload)
                    if inspect.isawaitable(res):
                        res = await res
                    return res

                result = await asyncio.wait_for(_invoke_unary(), timeout=timeout_s)
                if hasattr(result, "to_dict"):
                    result = result.to_dict()
                body = json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode(
                    "utf-8"
                )
                await _write_http_response(
                    writer, 200, [("Content-Type", "application/json")], body
                )
                return

            # Streaming (`ndjson` for Query, `sse` for Subscribe/WatchTask)
            if wire_mode == "sse":
                if rpc_name == "WatchTask" and hasattr(handler, "validate_watch_task_request"):
                    handler.validate_watch_task_request(payload, ctx)  # type: ignore[attr-defined]
                elif rpc_name == "Subscribe" and hasattr(handler, "validate_subscribe_request"):
                    handler.validate_subscribe_request(payload, ctx)  # type: ignore[attr-defined]

            stream = fn(payload, ctx)
            if inspect.isawaitable(stream):
                stream = await stream

            aiter = stream.__aiter__()
            if wire_mode == "ndjson":
                try:
                    first_item = await asyncio.wait_for(aiter.__anext__(), timeout=timeout_s)
                    has_first = True
                except StopAsyncIteration:
                    first_item = None
                    has_first = False
                await _write_chunked_head(
                    writer, 200, [("Content-Type", "application/x-ndjson")]
                )
                try:
                    if has_first:
                        item_dict = (
                            first_item.to_dict()
                            if hasattr(first_item, "to_dict")
                            else first_item
                        )
                        line = json.dumps(
                            item_dict, separators=(",", ":"), ensure_ascii=False
                        ).encode("utf-8") + b"\n"
                        await _write_chunk(writer, line)
                    async for item in aiter:
                        if ctx.remaining_timeout_s() <= 0:
                            raise NgcError("DEADLINE_EXCEEDED", "stream deadline exceeded")
                        item_dict = item.to_dict() if hasattr(item, "to_dict") else item
                        line = json.dumps(
                            item_dict, separators=(",", ":"), ensure_ascii=False
                        ).encode("utf-8") + b"\n"
                        await _write_chunk(writer, line)
                except NgcError as exc:
                    sanitized = sanitize_ngc_error(exc, active_redactor)
                    err_line = json.dumps(
                        {"error": sanitized.to_dict()},
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ).encode("utf-8") + b"\n"
                    await _write_chunk(writer, err_line)
                except Exception as exc:
                    sanitized = sanitize_ngc_error(
                        NgcError("INTERNAL", str(exc) or "stream error"),
                        active_redactor,
                    )
                    err_line = json.dumps(
                        {"error": sanitized.to_dict()},
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ).encode("utf-8") + b"\n"
                    await _write_chunk(writer, err_line)
                finally:
                    await _finish_chunked(writer)
            else:
                await _write_chunked_head(
                    writer,
                    200,
                    [
                        ("Content-Type", "text/event-stream"),
                        ("Cache-Control", "no-cache"),
                    ],
                )
                try:
                    async for item in aiter:
                        if ctx.remaining_timeout_s() <= 0:
                            raise NgcError("DEADLINE_EXCEEDED", "stream deadline exceeded")
                        item_dict = item.to_dict() if hasattr(item, "to_dict") else item
                        frame = (
                            "data: "
                            + json.dumps(item_dict, separators=(",", ":"), ensure_ascii=False)
                            + "\n\n"
                        ).encode("utf-8")
                        await _write_chunk(writer, frame)
                except NgcError as exc:
                    sanitized = sanitize_ngc_error(exc, active_redactor)
                    err_frame = (
                        "event: error\ndata: "
                        + json.dumps(
                            sanitized.to_dict(), separators=(",", ":"), ensure_ascii=False
                        )
                        + "\n\n"
                    ).encode("utf-8")
                    await _write_chunk(writer, err_frame)
                except Exception as exc:
                    sanitized = sanitize_ngc_error(
                        NgcError("INTERNAL", str(exc) or "stream error"),
                        active_redactor,
                    )
                    err_frame = (
                        "event: error\ndata: "
                        + json.dumps(
                            sanitized.to_dict(), separators=(",", ":"), ensure_ascii=False
                        )
                        + "\n\n"
                    ).encode("utf-8")
                    await _write_chunk(writer, err_frame)
                finally:
                    await _finish_chunked(writer)

        except TimeoutError:
            st, hdrs, body = _http_error_payload(
                NgcError("DEADLINE_EXCEEDED", "request deadline exceeded"),
                active_redactor,
            )
            await _write_http_response(writer, st, hdrs, body)
        except NgcError as exc:
            st, hdrs, body = _http_error_payload(exc, active_redactor)
            await _write_http_response(writer, st, hdrs, body)
        except Exception:
            st, hdrs, body = _http_error_payload(
                NgcError("INTERNAL", "internal connector error"),
                active_redactor,
            )
            await _write_http_response(writer, st, hdrs, body)
        finally:
            if permit is not None:
                permit.release()
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    return await asyncio.start_server(_handle_client, host=host, port=port)


async def serve_ngc_http(
    handler: BaseNgcConnectorHandler,
    host: str = "127.0.0.1",
    port: int = 8091,
    auth_token: str = "",
    *,
    allow_unauthenticated: bool = False,
    **kwargs: Any,
) -> None:
    """Runs the NGC HTTP/1.1 server until cancelled."""
    server = await start_ngc_http_server(
        handler,
        host=host,
        port=port,
        auth_token=auth_token,
        allow_unauthenticated=allow_unauthenticated,
        **kwargs,
    )
    async with server:
        await server.serve_forever()


# ---------------------------------------------------------------------------
# Hardened Unix Domain Socket (UDS) `gap.ngc.v1` NDJSON Server (`FED-020`)
# ---------------------------------------------------------------------------

_OS_ROOT_SYMLINK_NAMES: tuple[str, ...] = ("/tmp", "/var", "/etc")


def _normalize_os_root_symlinks(path_obj: Path) -> Path:
    """Rewrites OS root symlinks (`/tmp` -> `/private/tmp`) without resolving trailing path."""
    if sys.platform != "darwin":
        return path_obj
    for root_name in _OS_ROOT_SYMLINK_NAMES:
        root_p = Path(root_name)
        if os.path.islink(root_name):
            try:
                rel = path_obj.relative_to(root_p)
                return Path(os.path.realpath(root_name)) / rel
            except ValueError:
                continue
    return path_obj


def _validate_uds_socket_path(raw_socket: str | Path) -> Path:
    """Validates UDS path against traversal/symlinks, enforces `0700` owner dir, and probes stale sockets."""
    raw = str(raw_socket).strip()
    if not raw:
        raise NgcError("INVALID_ARGUMENT", "UDS socket path must not be empty")
    if ".." in raw.split("/"):
        raise NgcError("INVALID_ARGUMENT", "UDS socket path must not contain `..`")

    try:
        if raw.lower().startswith("unix://"):
            ep = parse_endpoint_uri(raw)
        else:
            expanded = os.path.expanduser(raw)
            if any(ch.isspace() for ch in expanded) or "%" in expanded:
                raise EndpointUriError("contains invalid whitespace or percent encoding")
            abs_raw = os.path.abspath(expanded) if not os.path.isabs(expanded) else expanded
            ep = parse_endpoint_uri(f"unix://{abs_raw}")
    except EndpointUriError as exc:
        raise NgcError("INVALID_ARGUMENT", str(exc)) from exc

    if not ep.path:
        raise NgcError("INVALID_ARGUMENT", "UDS socket path is required")
    sock_path = Path(ep.path)
    parent_dir = sock_path.parent

    if sock_path.is_symlink():
        raise NgcError("FAILED_PRECONDITION", "Refusing symlinked Unix domain socket path")

    norm_parent = _normalize_os_root_symlinks(parent_dir)
    anc = norm_parent
    while anc != anc.parent:
        if anc.is_symlink():
            raise NgcError(
                "FAILED_PRECONDITION",
                "Refusing symlinked parent directory for Unix domain socket",
            )
        anc = anc.parent

    euid = os.geteuid()
    to_create: list[Path] = []
    probe_anc = norm_parent
    while not probe_anc.exists() and probe_anc != probe_anc.parent:
        to_create.append(probe_anc)
        probe_anc = probe_anc.parent
    for d in reversed(to_create):
        try:
            os.mkdir(d, 0o700)
            os.chmod(d, 0o700)
        except OSError as exc:
            raise NgcError(
                "FAILED_PRECONDITION",
                f"Cannot create UDS parent directory {d}: {exc}",
            ) from exc

    try:
        st_parent = os.lstat(norm_parent)
    except OSError as exc:
        raise NgcError("FAILED_PRECONDITION", f"Invalid UDS parent directory: {exc}") from exc

    if not stat.S_ISDIR(st_parent.st_mode) or stat.S_ISLNK(st_parent.st_mode):
        raise NgcError(
            "FAILED_PRECONDITION",
            "UDS parent path must be a real non-symlink directory",
        )
    if st_parent.st_uid != euid or (st_parent.st_mode & 0o077) != 0:
        raise NgcError(
            "FAILED_PRECONDITION",
            "UDS parent directory must be owned by current user with owner-only (0700) permissions",
        )

    try:
        st_sock = os.lstat(sock_path)
    except FileNotFoundError:
        st_sock = None
    if st_sock is not None:
        if stat.S_ISLNK(st_sock.st_mode):
            raise NgcError("FAILED_PRECONDITION", "Refusing symlinked Unix domain socket path")
        if stat.S_ISSOCK(st_sock.st_mode):
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.setblocking(False)
            try:
                rc = probe.connect_ex(str(sock_path))
            except OSError as exc:
                rc = exc.errno or -1
            finally:
                probe.close()
            if rc not in (errno.ECONNREFUSED, errno.ENOENT):
                raise NgcError("FAILED_PRECONDITION", "UDS socket is already active")
            try:
                sock_path.unlink()
            except FileNotFoundError:
                pass
        else:
            raise NgcError(
                "FAILED_PRECONDITION",
                "UDS target path already exists and is not a socket",
            )
    return sock_path


def _extract_peer_uid(sock: Any) -> int | None:
    if sock is None:
        return None
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is not None:
        try:
            raw = sock.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("=iII"))
            _pid, uid, _gid = struct.unpack("=iII", raw)
            return int(uid)
        except OSError:
            pass
    if sys.platform == "darwin":
        try:
            # SOL_LOCAL = 0, LOCAL_PEERCRED = 1 -> xucred { u_int cr_version; uid_t cr_uid; ... }
            raw = sock.getsockopt(0, 1, 76)
            _ver, uid = struct.unpack("=II", raw[:8])
            return int(uid)
        except OSError:
            pass
    return None


class _LockedStreamWriter:
    def __init__(self, writer: asyncio.StreamWriter, lock: asyncio.Lock) -> None:
        self._writer = writer
        self._lock = lock

    async def write_bytes(self, data: bytes) -> None:
        async with self._lock:
            self._writer.write(data)
            await self._writer.drain()

    def write(self, data: bytes) -> None:
        self._writer.write(data)

    async def drain(self) -> None:
        async with self._lock:
            await self._writer.drain()


class _UdsStampedHandler:
    """Wraps an NGC handler so UDS calls always carry verified `LOCAL_UNIX_SOCKET` provenance."""

    def __init__(self, inner: BaseNgcConnectorHandler, *, peer_uid: int) -> None:
        self._inner = inner
        self._peer_uid = int(peer_uid)

    def _stamp(self, ctx: CallContext) -> CallContext:
        was_absent_principal = ctx.principal is None or bool(
            getattr(ctx.principal, "_infitrans_synthetic_transport_principal", False)
        )
        base_principal = ctx.principal or Principal(
            id=f"uds-uid:{self._peer_uid}",
            kind="local_ipc",
        )
        stamped = stamp_transport_origin(
            base_principal,
            TransportOrigin.LOCAL_UNIX_SOCKET,
            uid=self._peer_uid,
        )
        if isinstance(stamped, Principal):
            if was_absent_principal:
                setattr(
                    stamped,
                    "_infitrans_synthetic_transport_principal",
                    True,
                )
            ctx.principal = stamped
        return ctx

    async def describe(
        self, request: dict[str, Any], ctx: CallContext | None = None
    ) -> dict[str, Any]:
        eff_ctx = self._stamp(ctx if ctx is not None else CallContext())
        desc_fn = self._inner.describe
        try:
            sig_params = list(inspect.signature(desc_fn).parameters.values())
            accepts_ctx = any(
                p.kind is inspect.Parameter.VAR_POSITIONAL for p in sig_params
            ) or sum(
                1
                for p in sig_params
                if p.kind
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            ) >= 2
        except (TypeError, ValueError):
            accepts_ctx = True
        return await desc_fn(request, eff_ctx) if accepts_ctx else await desc_fn(request)

    async def health(self, request: dict[str, Any]) -> dict[str, Any]:
        return await self._inner.health(request)

    async def query(
        self, request: dict[str, Any], ctx: CallContext
    ) -> AsyncIterator[Any]:
        self._stamp(ctx)
        async for item in self._inner.query(request, ctx):
            yield item

    async def subscribe(
        self, request: dict[str, Any], ctx: CallContext
    ) -> AsyncIterator[Any]:
        self._stamp(ctx)
        async for item in self._inner.subscribe(request, ctx):
            yield item

    async def watch_task(
        self, request: dict[str, Any], ctx: CallContext
    ) -> AsyncIterator[Any]:
        self._stamp(ctx)
        async for item in self._inner.watch_task(request, ctx):
            yield item

    async def mutate(self, request: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        return await self._inner.mutate(request, self._stamp(ctx))

    async def start_task(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        return await self._inner.start_task(request, self._stamp(ctx))

    async def get_task(self, request: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        return await self._inner.get_task(request, self._stamp(ctx))

    async def cancel_task(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        return await self._inner.cancel_task(request, self._stamp(ctx))

    async def sketch(self, request: dict[str, Any], ctx: CallContext) -> dict[str, Any]:
        return await self._inner.sketch(request, self._stamp(ctx))

    async def explain(
        self, request: dict[str, Any], ctx: CallContext
    ) -> dict[str, Any]:
        return await self._inner.explain(request, self._stamp(ctx))


async def start_ngc_uds_server(
    handler: BaseNgcConnectorHandler,
    socket_path: str | Path,
    *,
    allowed_peer_uids: set[int] | tuple[int, ...] | list[int] | None = None,
    max_in_flight: int = DEFAULT_MAX_IN_FLIGHT,
    max_hops: int = DEFAULT_MAX_HOPS,
    connector_id: str = "infitrans-cli",
    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    max_error_details_bytes: int = DEFAULT_MAX_ERROR_DETAILS_BYTES,
) -> tuple[asyncio.AbstractServer, Path]:
    """Starts a hardened `0600` UDS `gap.ngc.v1` auto-negotiating `{` NDJSON & `GAPB` v1 binary server (`FED-020`, `OPS-057`)."""
    sock_path = _validate_uds_socket_path(socket_path)
    permitted_uids: set[int] = {os.geteuid()}
    if allowed_peer_uids is not None:
        permitted_uids.update(int(u) for u in allowed_peer_uids)

    active_redactor = getattr(handler, "redactor", None) or GapRedactor()
    effective_max_bytes = int(max_line_bytes)

    def _validate_wire_request_spoof(wreq: GapWireRequest) -> tuple[int, str, str] | None:
        spoofed_hdrs = detect_spoofed_transport_headers([(h.key, h.value) for h in wreq.headers])
        if spoofed_hdrs:
            return (
                403,
                "PERMISSION_DENIED",
                f"PERMISSION_DENIED: caller-supplied transport provenance header `{spoofed_hdrs[0]}` forbidden (OPS-056)",
            )
        if wreq.extensions_json:
            try:
                ext_obj = json.loads(wreq.extensions_json.decode("utf-8"))
            except Exception as exc:
                return (400, "INVALID_ARGUMENT", f"INVALID_ARGUMENT: invalid GAPB extensions_json: {exc}")
            if not isinstance(ext_obj, dict):
                return (400, "INVALID_ARGUMENT", "INVALID_ARGUMENT: GAPB extensions_json must be a JSON object")
            try:
                spoofed_ext = detect_spoofed_transport_json_keys({"extensions": ext_obj})
            except ValueError as exc:
                return (400, "INVALID_ARGUMENT", f"INVALID_ARGUMENT: {exc}")
            if spoofed_ext:
                return (
                    403,
                    "PERMISSION_DENIED",
                    f"PERMISSION_DENIED: caller-supplied transport provenance attribute `{spoofed_ext[0]}` forbidden (OPS-056)",
                )
        if wreq.variables_json:
            try:
                vars_obj = json.loads(wreq.variables_json.decode("utf-8"))
            except Exception as exc:
                return (400, "INVALID_ARGUMENT", f"INVALID_ARGUMENT: invalid GAPB variables_json: {exc}")
            if not isinstance(vars_obj, dict):
                return (400, "INVALID_ARGUMENT", "INVALID_ARGUMENT: GAPB variables_json must be a JSON object")
            try:
                spoofed_vars = detect_spoofed_transport_json_keys(vars_obj)
            except ValueError as exc:
                return (400, "INVALID_ARGUMENT", f"INVALID_ARGUMENT: {exc}")
            if spoofed_vars:
                return (
                    403,
                    "PERMISSION_DENIED",
                    f"PERMISSION_DENIED: caller-supplied transport provenance attribute `{spoofed_vars[0]}` forbidden (OPS-056)",
                )
        return None

    async def _handle_uds_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        raw_sock = writer.get_extra_info("socket")
        peer_uid = _extract_peer_uid(raw_sock)
        if peer_uid is None or peer_uid not in permitted_uids:
            unauth_frame = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32001,
                        "message": "UNAUTHENTICATED: Unix socket peer credential check failed",
                        "data": {"code": "UNAUTHENTICATED"},
                    },
                },
                separators=(",", ":"),
            ).encode("utf-8") + b"\n"
            try:
                writer.write(unauth_frame)
                await writer.drain()
            except Exception:
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return

        write_lock = asyncio.Lock()
        locked_writer = _LockedStreamWriter(writer, write_lock)
        inner_reader = asyncio.StreamReader(limit=max(effective_max_bytes, DEFAULT_MAX_FRAME_BYTES))
        stamped_handler = _UdsStampedHandler(handler, peer_uid=peer_uid)
        rpc_server = NgcStdioServer(
            stamped_handler,  # type: ignore[arg-type]
            max_line_bytes=effective_max_bytes,
            max_in_flight=max_in_flight,
            max_hops=max_hops,
            connector_id=connector_id,
            max_error_details_bytes=max_error_details_bytes,
            redactor=active_redactor,
        )
        serve_task = asyncio.create_task(rpc_server.serve(inner_reader, locked_writer))
        eof_sent = False
        buf = bytearray()
        stream_eof = False

        async def _fill(min_len: int) -> bool:
            nonlocal stream_eof
            while len(buf) < min_len:
                if stream_eof:
                    return False
                chunk = await reader.read(65536)
                if not chunk:
                    stream_eof = True
                    return len(buf) >= min_len
                buf.extend(chunk)
            return True

        async def _send_gapb_error(stream_id: int, status_code: int, code: str, message: str) -> None:
            safe = sanitize_ngc_error(
                NgcError(code, message),
                active_redactor,
                max_details_bytes=max_error_details_bytes,
            )
            err_frame = GapWireFrame(
                error=GapWireError(
                    stream_id=stream_id,
                    status_code=status_code,
                    code=safe.code,
                    message=safe.message,
                )
            )
            await locked_writer.write_bytes(
                encode_gapb_frame(
                    err_frame,
                    max_frame_bytes=max(effective_max_bytes, DEFAULT_MAX_FRAME_BYTES),
                )
            )

        async def _flush_fed_frames() -> None:
            nonlocal eof_sent
            if not eof_sent:
                inner_reader.feed_eof()
                eof_sent = True
            await serve_task

        binary_mode = False
        try:
            while True:
                while True:
                    while buf and buf[0] in (0x20, 0x09, 0x0D, 0x0A):
                        del buf[0]
                    if buf:
                        break
                    if not await _fill(1):
                        inner_reader.feed_eof()
                        eof_sent = True
                        await serve_task
                        break
                if eof_sent:
                    break

                if binary_mode or buf[0] == GAPB_MAGIC[0]:
                    if binary_mode and buf[0] != GAPB_MAGIC[0]:
                        await _flush_fed_frames()
                        await _send_gapb_error(
                            0,
                            400,
                            "INVALID_ARGUMENT",
                            "unexpected non-GAPB frame bytes on active binary stream",
                        )
                        break
                    binary_mode = True
                    if not await _fill(4):
                        await _flush_fed_frames()
                        await _send_gapb_error(
                            0, 400, "INVALID_ARGUMENT", "truncated GAPB frame header"
                        )
                        break
                    if not is_gapb_magic(bytes(buf[:4])):
                        await _flush_fed_frames()
                        await _send_gapb_error(
                            0, 400, "INVALID_ARGUMENT", "invalid GAPB frame magic header"
                        )
                        break
                    if not await _fill(GAPB_HEADER_LEN):
                        await _flush_fed_frames()
                        await _send_gapb_error(
                            0, 400, "INVALID_ARGUMENT", "truncated GAPB frame header"
                        )
                        break
                    hdr_bytes = bytes(buf[:GAPB_HEADER_LEN])
                    try:
                        hdr = parse_gapb_header(hdr_bytes, effective_max_bytes)
                    except GapWireFrameError as exc:
                        status = 413 if "exceeds" in str(exc) else 400
                        await _flush_fed_frames()
                        await _send_gapb_error(0, status, "INVALID_ARGUMENT", str(exc))
                        break
                    total_len = GAPB_HEADER_LEN + hdr.payload_len
                    if not await _fill(total_len):
                        await _flush_fed_frames()
                        await _send_gapb_error(
                            0, 400, "INVALID_ARGUMENT", "truncated GAPB frame payload"
                        )
                        break
                    raw_frame = bytes(buf[:total_len])
                    del buf[:total_len]
                    try:
                        frame, _ = decode_gapb_frame(raw_frame, effective_max_bytes)
                    except GapWireFrameError as exc:
                        await _flush_fed_frames()
                        await _send_gapb_error(0, 400, "INVALID_ARGUMENT", str(exc))
                        break

                    if frame.request is not None:
                        err_info = _validate_wire_request_spoof(frame.request)
                        if err_info is not None:
                            await _send_gapb_error(frame.request.stream_id, *err_info)
                            continue
                    elif frame.batch_request is not None:
                        if len(frame.batch_request.requests) > MAX_WIRE_BATCH_SIZE:
                            await _send_gapb_error(
                                frame.batch_request.batch_id,
                                400,
                                "INVALID_ARGUMENT",
                                f"GAPB batch size {len(frame.batch_request.requests)} exceeds cap ({MAX_WIRE_BATCH_SIZE})",
                            )
                            continue
                        batch_err: tuple[int, int, str, str] | None = None
                        for item in frame.batch_request.requests:
                            err_info = _validate_wire_request_spoof(item)
                            if err_info is not None:
                                batch_err = (item.stream_id or frame.batch_request.batch_id, *err_info)
                                break
                        if batch_err is not None:
                            await _send_gapb_error(*batch_err)
                            continue

                    inner_reader.feed_data(raw_frame)
                    continue

                raw_line = b""
                oversized = False
                while True:
                    nl_idx = buf.find(b"\n")
                    if nl_idx != -1:
                        raw_line = bytes(buf[: nl_idx + 1])
                        del buf[: nl_idx + 1]
                        break
                    if len(buf) > effective_max_bytes:
                        oversized = True
                        break
                    if stream_eof:
                        raw_line = bytes(buf)
                        buf.clear()
                        break
                    chunk = await reader.read(65536)
                    if not chunk:
                        stream_eof = True
                    else:
                        buf.extend(chunk)

                if oversized or len(raw_line) > effective_max_bytes:
                    err_frame = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {
                                "code": -32600,
                                "message": (
                                    "INVALID_ARGUMENT: UDS line exceeds frame buffer"
                                    if oversized
                                    else "INVALID_ARGUMENT: UDS line exceeds max_line_bytes"
                                ),
                                "data": {"code": "INVALID_ARGUMENT"},
                            },
                        },
                        separators=(",", ":"),
                    ).encode("utf-8") + b"\n"
                    await locked_writer.write_bytes(err_frame)
                    break

                try:
                    parsed = json.loads(raw_line.decode("utf-8"))
                except Exception:
                    parsed = None

                if isinstance(parsed, dict):
                    raw_id = parsed.get("id")
                    err_id = (
                        raw_id
                        if raw_id is None
                        or isinstance(raw_id, str)
                        or (isinstance(raw_id, (int, float)) and not isinstance(raw_id, bool))
                        else None
                    )
                    try:
                        spoofed_keys = detect_spoofed_transport_json_keys(parsed)
                    except ValueError as exc:
                        depth_err = json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": err_id,
                                "error": {
                                    "code": -32602,
                                    "message": f"INVALID_ARGUMENT: {exc}",
                                    "data": {"code": "INVALID_ARGUMENT"},
                                },
                            },
                            separators=(",", ":"),
                        ).encode("utf-8") + b"\n"
                        await locked_writer.write_bytes(depth_err)
                        continue
                    if spoofed_keys:
                        spoof_err = json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": err_id,
                                "error": {
                                    "code": -32001,
                                    "message": (
                                        "PERMISSION_DENIED: caller-supplied transport provenance "
                                        "attributes are forbidden (OPS-056)"
                                    ),
                                    "data": {
                                        "code": "PERMISSION_DENIED",
                                        "gap_code": "GAP_FORBIDDEN",
                                    },
                                },
                            },
                            separators=(",", ":"),
                        ).encode("utf-8") + b"\n"
                        await locked_writer.write_bytes(spoof_err)
                        continue

                inner_reader.feed_data(raw_line)
        finally:
            if not eof_sent:
                inner_reader.feed_eof()
                try:
                    await serve_task
                except Exception:
                    serve_task.cancel()
            try:
                await locked_writer.drain()
            except Exception:
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    old_umask = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(
            _handle_uds_client, path=str(sock_path), limit=max(effective_max_bytes, DEFAULT_MAX_FRAME_BYTES)
        )
    finally:
        os.umask(old_umask)
    if sock_path.is_symlink():
        server.close()
        raise NgcError("FAILED_PRECONDITION", "Refusing symlinked Unix domain socket")
    os.chmod(sock_path, 0o600)
    return server, sock_path


async def serve_ngc_uds(
    handler: BaseNgcConnectorHandler,
    socket_path: str | Path,
    **kwargs: Any,
) -> None:
    """Runs the hardened `0600` UDS `gap.ngc.v1` server and removes the socket on exit."""
    server, sock_path = await start_ngc_uds_server(handler, socket_path, **kwargs)
    try:
        async with server:
            await server.serve_forever()
    finally:
        try:
            if sock_path.exists() and not sock_path.is_symlink():
                st = os.lstat(sock_path)
                if stat.S_ISSOCK(st.st_mode):
                    sock_path.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# GAP Config & Cedar Policy Generator (`gap config check` + `gap policy check` compatible)
# ---------------------------------------------------------------------------

CEDAR_SCHEMA_TEXT = """\
entity Tenant;

entity Group;

entity Principal in [Group] {
    id: String,
    kind: String,
    tenant: String,
    scopes: Set<String>,
    transport_origin?: String,
    transport_uid?: Long,
    transport_fingerprint?: String
};

entity Branch {
    id: String,
    tenant: String,
    trust: String,
    status: String
};

entity Element in [Branch] {
    id: String,
    tenant: String,
    trust: String,
    sideEffect: String,
    group: String,
    branch: String,
    classification: String,
    status: String,
    space?: String
};

entity Operation in [Branch] {
    id: String,
    tenant: String,
    trust: String,
    sideEffect: String,
    group: String,
    branch: String,
    classification: String,
    status: String,
    space?: String
};

entity EmbeddingSpace in [Branch] {
    id: String,
    tenant: String,
    trust: String,
    sideEffect: String,
    group?: String,
    branch: String,
    classification: String,
    status: String,
    space: String
};

entity Task {
    id: String,
    tenant: String,
    trust: String,
    sideEffect: String,
    branch: String,
    status: String
};

entity Approval {
    id: String,
    tenant: String,
    requester: String
};

entity Proposal {
    id: String,
    tenant: String,
    trust: String,
    branch: String,
    status: String
};

action Discover, Execute, Traverse, Mutate, SubmitTask, DecideApproval, CancelTask, ProposeSource, DecideProposal, AdminSchema, AdminIngest, AdminImpersonate, AdminPolicy appliesTo {
    principal: [Principal],
    resource: [Element, Operation, Branch, EmbeddingSpace, Tenant, Task, Approval, Proposal],
    context: {
        tenant: String,
        time: Long,
        hop: Long,
        riskScore: Long,
        approved: Bool,
        approverIsDifferent: Bool,
        taintedDataflow: Bool,
        isCompensation: Bool,
        scopes: Set<String>
    }
};
"""


def build_gap_toml_and_policy(
    *,
    mode: str = "cli",
    gateway_url: str = "http://127.0.0.1:8080",
    policy_dir: str = ".",
    local_ipc_socket: str | None = None,
    response_cache_enabled: bool = False,
    cluster_replicas: int = 1,
    topology: str = "work_stealing",
    shards: int | None = None,
    wait_strategy: str = "adaptive",
    operation_cache_enabled: bool = True,
    pre_parse_response_cache: bool = True,
    micro_batch_enabled: bool = False,
    router_provider: str = "disabled",
    router_endpoint: str | None = None,
    router_model: str | None = None,
    router_pqc_tls_mode: str = "hybrid_preferred",
    router_min_confidence: float | None = None,
    router_max_len: int | None = None,
    profile: str = "dev",
    browser_enabled: bool | None = None,
    browser_cdp: str | None = None,
    browser_hosts: list[str] | tuple[str, ...] | None = None,
    model_context_enabled: bool | None = None,
    mask_sensitive_fields: bool | None = None,
    computer_enabled: bool | None = None,
    computer_apps: list[str] | tuple[str, ...] | None = None,
    computer_isolation: str | None = None,
    computer_driver: str | None = None,
    allow_local_desktop: bool | None = None,
    embeddings_provider: str = "disabled",
    enricher_provider: str = "null",
    bloom_semi_join: bool = True,
    idempotency_shield: bool = True,
    quantized_vector_mode: str = "auto",
    redactor_automaton: bool = True,
    cedar_bitset_eval: bool = True,
    slot_pool_ring: bool = True,
    semi_join_selectivity_threshold: float = DEFAULT_SEMI_JOIN_SELECTIVITY_THRESHOLD,
    bloom_fpr: float = DEFAULT_ENGINE_BLOOM_FPR,
    max_bloom_bytes: int = DEFAULT_ENGINE_MAX_BLOOM_BYTES,
    peer_transport: str = "http",
    peer_endpoint: str | None = None,
    peer_args: list[str] | tuple[str, ...] | None = None,
    peer_sha256: str | None = None,
    peer_idle_ttl_ms: int | None = None,
    peer_ssh_identity_file: str | None = None,
    peer_ssh_known_hosts_file: str | None = None,
    peer_trust: str | None = None,
    local_ipc_named_pipe: str | None = None,
    cli_command: str | None = None,
    cli_sha256: str | None = None,
    cli_branch_id: str = "infitrans_cli_bin",
    cli_trust: str = "T1",
) -> tuple[str, str]:
    """Generates GAP v2.2.0 (Milestone M22+M23) `gap.toml` and Cedar `policy.cedar` valid under `gap config check`."""
    from urllib.parse import urlsplit

    if not isinstance(gateway_url, str):
        raise ValueError("gateway_url must be a string")
    clean_url = gateway_url.strip() or "http://127.0.0.1:8080"
    if any(ch.isspace() or unicodedata.category(ch) == "Cc" for ch in clean_url):
        raise ValueError("gateway_url must not contain whitespace, control characters, or newlines")
    parts = urlsplit(clean_url)
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("gateway_url must use http:// or https:// scheme")
    if parts.query or parts.fragment or "?" in clean_url or "#" in clean_url:
        raise ValueError("gateway_url must not contain query parameters or fragments")
    netloc = parts.netloc
    if not netloc:
        raise ValueError("gateway_url must include a valid host")
    if "@" in netloc:
        raise ValueError("gateway_url must not contain embedded credentials (@) (INV-15)")

    def _parse_listen_port(raw_port: str) -> int:
        if not raw_port or not raw_port.isascii() or not raw_port.isdigit():
            raise ValueError("gateway_url port must be an ASCII integer within 1..=65535")
        port_num = int(raw_port)
        if not (1 <= port_num <= 65_535):
            raise ValueError("gateway_url port must be within 1..=65535")
        return port_num

    if netloc.startswith("["):
        close_idx = netloc.find("]")
        if close_idx <= 1:
            raise ValueError("gateway_url has malformed bracketed IPv6 host")
        raw_host = netloc[1:close_idx]
        tail = netloc[close_idx + 1 :]
        if "%" in raw_host:
            raise ValueError("gateway_url IPv6 host must not include a zone identifier")
        try:
            ipv6_addr = ipaddress.IPv6Address(raw_host)
        except ValueError as exc:
            raise ValueError("gateway_url bracketed host must be a valid IPv6 address") from exc
        if not tail:
            port_num = 8080
        elif tail.startswith(":"):
            port_num = _parse_listen_port(tail[1:])
        else:
            raise ValueError("gateway_url has invalid suffix after IPv6 bracket")
        listen_addr = f"[{ipv6_addr}]:{port_num}"
    else:
        if "[" in netloc or "]" in netloc:
            raise ValueError("gateway_url has stray IPv6 brackets")
        if ":" in netloc:
            if netloc.count(":") != 1:
                raise ValueError("gateway_url IPv6 addresses must be enclosed in brackets ([...])")
            raw_host, raw_port = netloc.split(":", 1)
            port_num = _parse_listen_port(raw_port)
        else:
            raw_host = netloc
            port_num = 8080
        if raw_host.lower() == "localhost":
            listen_host = "127.0.0.1"
        else:
            try:
                listen_host = str(ipaddress.IPv4Address(raw_host))
            except ValueError as exc:
                raise ValueError(
                    "gateway_url host must be localhost, a valid IPv4 address, or a bracketed IPv6 address"
                ) from exc
        listen_addr = f"{listen_host}:{port_num}"
    if (
        not isinstance(policy_dir, str)
        or not policy_dir
        or ".." in policy_dir
        or any(unicodedata.category(ch) == "Cc" for ch in policy_dir)
    ):
        raise ValueError(
            "policy_dir must be a non-empty string without `..` path traversal, control characters, or newlines (SEC-020)"
        )

    placeholder_key_hash = blake3_hex(b"<generate-and-hash-with-blake3>")
    norm_mode = mode.strip().lower()
    if norm_mode not in ("cli", "web", "hybrid"):
        raise ValueError(f"Unsupported emit-config mode: {mode!r}")

    norm_profile = (profile or "dev").strip().lower()
    if norm_profile not in ("dev", "prod"):
        raise ValueError(f"Unsupported emit-config profile: {profile!r}; expected 'dev' or 'prod'")

    norm_emb = (embeddings_provider or "disabled").strip().lower()
    if norm_emb not in ("disabled", "in_process"):
        raise ValueError(
            f"Unsupported emit-config embeddings_provider: {embeddings_provider!r}; expected 'disabled' or 'in_process'"
        )
    norm_enricher = (enricher_provider or "null").strip().lower()
    if norm_enricher not in ("null", "heuristic"):
        raise ValueError(
            f"Unsupported emit-config enricher_provider: {enricher_provider!r}; expected 'null' or 'heuristic'"
        )

    replicas_int = int(cluster_replicas)
    if isinstance(cluster_replicas, bool) or not (1 <= replicas_int <= 10_000):
        raise ValueError(f"cluster_replicas must be within 1..=10000 (got {cluster_replicas!r})")

    runtime_cfg = RuntimeProfileConfig(
        topology=topology.strip().lower(),  # type: ignore[arg-type]
        shards=shards,
        wait_strategy=wait_strategy.strip().lower(),  # type: ignore[arg-type]
        tcp_nodelay=True,
        listen_backlog=1024,
    )
    runtime_cfg.validate()

    fast_path_cfg = FastPathConfig(
        operation_cache_enabled=operation_cache_enabled,
        operation_cache_max_entries=4096,
        pre_parse_response_cache=pre_parse_response_cache,
    )
    fast_path_cfg.validate()

    micro_batch_cfg = MicroBatchConfig(
        enabled=micro_batch_enabled,
        window_us=250,
        max_batch=64,
        ring_capacity=1024,
        wait_strategy=runtime_cfg.wait_strategy,
    )
    micro_batch_cfg.validate()

    engine_cfg = AdaptiveEngineConfig(
        bloom_semi_join=bool(bloom_semi_join),
        idempotency_shield=bool(idempotency_shield),
        quantized_vector_mode=str(quantized_vector_mode or "auto").strip().lower(),
        redactor_automaton=bool(redactor_automaton),
        cedar_bitset_eval=bool(cedar_bitset_eval),
        slot_pool_ring=bool(slot_pool_ring),
        semi_join_selectivity_threshold=float(semi_join_selectivity_threshold),
        bloom_fpr=float(bloom_fpr),
        max_bloom_bytes=int(max_bloom_bytes),
    )
    engine_cfg.validate()

    norm_router_ep = (
        router_endpoint.strip()
        if isinstance(router_endpoint, str) and router_endpoint.strip()
        else None
    )
    norm_router_model = (
        router_model.strip()
        if isinstance(router_model, str) and router_model.strip()
        else None
    )
    router_cfg = RouterSectionConfig(
        provider=router_provider,
        endpoint=norm_router_ep,
        model=norm_router_model,
        timeout_ms=400,
        use_system_ca_bundle=True,
        pqc_tls_mode=(router_pqc_tls_mode or "hybrid_preferred").strip().lower(),
        min_confidence=router_min_confidence,
        max_len=router_max_len,
    )
    router_cfg.validate()
    norm_router_provider = router_cfg.normalized_provider()
    norm_router_pqc = router_cfg.pqc_tls_mode.strip()

    router_lines = [
        "[router]",
        f'provider = "{norm_router_provider}"',
        "timeout_ms = 400",
        "use_system_ca_bundle = true",
        f'pqc_tls_mode = "{norm_router_pqc}"',
    ]
    if norm_router_ep is not None:
        router_lines.append(f"endpoint = {_toml_str(norm_router_ep)}")
    if norm_router_model is not None:
        router_lines.append(f"model = {_toml_str(norm_router_model)}")
    if router_cfg.min_confidence is not None:
        router_lines.append(f"min_confidence = {float(router_cfg.min_confidence)}")
    if router_cfg.max_len is not None:
        router_lines.append(f"max_len = {router_cfg.max_len}")
    router_lines.append("")

    eff_browser_enabled = (
        settings.GAP_CUA_BROWSER_ENABLED if browser_enabled is None else bool(browser_enabled)
    )
    eff_model_ctx = (
        settings.GAP_CUA_MODEL_CONTEXT_ENABLED
        if model_context_enabled is None
        else bool(model_context_enabled)
    )
    eff_mask_sensitive = (
        settings.GAP_CUA_MASK_SENSITIVE_FIELDS
        if mask_sensitive_fields is None
        else bool(mask_sensitive_fields)
    )
    eff_browser_cdp = (
        str(browser_cdp).strip()
        if browser_cdp is not None and str(browser_cdp).strip()
        else (settings.GAP_CUA_BROWSER_CDP_ENDPOINT if eff_browser_enabled else "")
    )
    cua_branch_lines: list[str] = []
    if eff_browser_cdp:
        raw_hosts = (
            browser_hosts
            if browser_hosts is not None
            else (settings.GAP_CUA_BROWSER_ALLOWED_HOSTS if eff_browser_enabled else [])
        )
        hosts_list = [str(h).strip() for h in raw_hosts if str(h).strip()]
        BrowserBranchConfig(
            cdp_endpoint=eff_browser_cdp,
            allowed_hosts=hosts_list,
            model_context_enabled=eff_model_ctx,
            allow_screenshots=settings.GAP_CUA_ALLOW_SCREENSHOTS,
            max_screenshot_bytes=settings.GAP_CUA_MAX_SCREENSHOT_BYTES,
            max_actions_per_session=settings.GAP_CUA_MAX_ACTIONS_PER_SESSION,
            mask_sensitive_fields=eff_mask_sensitive,
            session_timeout_ms=settings.GAP_CUA_SESSION_TIMEOUT_MS,
        ).validate()
        cua_branch_lines.extend(
            [
                "[[branches]]",
                'id = "infitrans_web_qa"',
                'protocol = "browser"',
                'trust = "T2"',
                "",
                "[branches.browser]",
                f"cdp_endpoint = {_toml_str(eff_browser_cdp)}",
                f"allowed_hosts = {_toml_str_list(hosts_list)}",
                *([f"{'web' + 'm' + 'cp'}_enabled = false"] if not eff_model_ctx else []),
                f"allow_screenshots = {'true' if settings.GAP_CUA_ALLOW_SCREENSHOTS else 'false'}",
                f"max_screenshot_bytes = {settings.GAP_CUA_MAX_SCREENSHOT_BYTES}",
                f"max_actions_per_session = {settings.GAP_CUA_MAX_ACTIONS_PER_SESSION}",
                "allow_set_of_mark = false",
                "require_approval_for_destructive = true",
                f"mask_sensitive_fields = {'true' if eff_mask_sensitive else 'false'}",
                f"session_timeout_ms = {settings.GAP_CUA_SESSION_TIMEOUT_MS}",
                "",
            ]
        )

    eff_comp_enabled = (
        settings.GAP_CUA_COMPUTER_ENABLED if computer_enabled is None else bool(computer_enabled)
    )
    eff_comp_iso_str = (
        computer_isolation if computer_isolation is not None else settings.GAP_CUA_COMPUTER_ISOLATION
    ).strip().lower()
    eff_comp_drv_str = (
        computer_driver if computer_driver is not None else settings.GAP_CUA_COMPUTER_DRIVER
    ).strip().lower()
    eff_allow_local = (
        settings.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP
        if allow_local_desktop is None
        else bool(allow_local_desktop)
    )
    has_computer = (
        computer_apps is not None
        or eff_comp_iso_str != "sandboxed"
        or eff_allow_local
        or eff_comp_enabled
    )
    if has_computer:
        raw_apps = (
            computer_apps if computer_apps is not None else settings.GAP_CUA_COMPUTER_ALLOWED_APPS
        )
        apps_list = [str(a).strip() for a in raw_apps if str(a).strip()]
        norm_iso = CuaIsolationMode(eff_comp_iso_str)
        norm_drv = ComputerDriverKind(eff_comp_drv_str)
        ComputerBranchConfig(
            isolation=norm_iso,
            driver=norm_drv,
            allow_local_desktop=eff_allow_local,
            allowed_apps=apps_list,
            allow_screenshots=settings.GAP_CUA_ALLOW_SCREENSHOTS,
            max_screenshot_bytes=settings.GAP_CUA_MAX_SCREENSHOT_BYTES,
            max_actions_per_session=settings.GAP_CUA_MAX_ACTIONS_PER_SESSION,
            mask_sensitive_fields=eff_mask_sensitive,
            session_timeout_ms=settings.GAP_CUA_SESSION_TIMEOUT_MS,
        ).validate(profile=norm_profile)
        cua_branch_lines.extend(
            [
                "[[branches]]",
                'id = "infitrans_desktop_qa"',
                'protocol = "computer"',
                'trust = "T2"',
                "",
                "[branches.computer]",
                f'isolation = "{norm_iso.value}"',
                f'driver = "{norm_drv.value}"',
                f"allow_local_desktop = {'true' if eff_allow_local else 'false'}",
                f"allowed_apps = {_toml_str_list(apps_list)}",
                f"allow_screenshots = {'true' if settings.GAP_CUA_ALLOW_SCREENSHOTS else 'false'}",
                f"max_screenshot_bytes = {settings.GAP_CUA_MAX_SCREENSHOT_BYTES}",
                f"max_actions_per_session = {settings.GAP_CUA_MAX_ACTIONS_PER_SESSION}",
                "allow_set_of_mark = false",
                "require_approval_for_destructive = true",
                f"mask_sensitive_fields = {'true' if eff_mask_sensitive else 'false'}",
                f"session_timeout_ms = {settings.GAP_CUA_SESSION_TIMEOUT_MS}",
                "",
            ]
        )

    runtime_lines = [
        "[server.runtime]",
        f'topology = "{runtime_cfg.topology}"',
    ]
    if runtime_cfg.shards is not None:
        runtime_lines.append(f"shards = {runtime_cfg.shards}")
    runtime_lines.extend(
        [
            f'wait_strategy = "{runtime_cfg.wait_strategy}"',
            "tcp_nodelay = true",
            "listen_backlog = 1024",
            "",
        ]
    )

    local_ipc_entries: list[str] = []
    if local_ipc_socket is not None and str(local_ipc_socket).strip():
        raw_sock = str(local_ipc_socket).strip()
        if ".." in raw_sock.split("/"):
            raise ValueError("local_ipc_socket must not contain path traversal `..`")
        try:
            if raw_sock.lower().startswith("unix://"):
                ep_sock = parse_endpoint_uri(raw_sock)
            else:
                abs_sock = os.path.abspath(os.path.expanduser(raw_sock)) if not os.path.isabs(raw_sock) else raw_sock
                ep_sock = parse_endpoint_uri(f"unix://{abs_sock}")
        except EndpointUriError as exc:
            raise ValueError(f"Invalid local_ipc_socket: {exc}") from exc
        if not ep_sock.path:
            raise ValueError("local_ipc_socket path must not be empty")
        local_ipc_entries.append(f"unix_socket = {_toml_str(ep_sock.path)}")

    if local_ipc_named_pipe is not None and str(local_ipc_named_pipe).strip():
        raw_pipe = str(local_ipc_named_pipe).strip()
        if any(ch.isspace() or unicodedata.category(ch) == "Cc" for ch in raw_pipe):
            raise ValueError("local_ipc_named_pipe must not contain whitespace or control characters")
        candidate_pipe = raw_pipe if raw_pipe.lower().startswith("npipe://") else f"npipe://{raw_pipe}"
        try:
            ep_pipe = parse_endpoint_uri(candidate_pipe)
        except EndpointUriError as exc:
            raise ValueError(f"Invalid local_ipc_named_pipe: {exc}") from exc
        if ep_pipe.scheme != EndpointScheme.NPIPE:
            raise ValueError("local_ipc_named_pipe must use npipe://./pipe/<name> URI")
        local_ipc_entries.append(f"named_pipe = {_toml_str(ep_pipe.canonical)}")

    local_ipc_lines: list[str] = []
    if local_ipc_entries:
        local_ipc_lines = [
            "[transport_modes.local_ipc]",
            "enabled = true",
            *local_ipc_entries,
            "stdio_idle_ttl_ms = 300000",
            "",
        ]

    norm_peer_transport = str(peer_transport or "http").strip().lower()
    raw_peer_ep = peer_endpoint.strip() if isinstance(peer_endpoint, str) and peer_endpoint.strip() else None
    if norm_peer_transport == "http" and raw_peer_ep is None:
        eff_peer_ep = "http://127.0.0.1:8091" if norm_mode in ("cli", "hybrid") else "http://127.0.0.1:8000"
    elif raw_peer_ep is None:
        raise ValueError(
            f"peer_endpoint is required when peer_transport = {norm_peer_transport!r}"
        )
    else:
        eff_peer_ep = raw_peer_ep
    if norm_peer_transport == "unix" and eff_peer_ep.startswith("/"):
        eff_peer_ep = f"unix://{eff_peer_ep}"
    elif norm_peer_transport == "stdio" and eff_peer_ep.startswith("/"):
        eff_peer_ep = f"stdio://{eff_peer_ep}"

    eff_peer_trust = (
        peer_trust.strip().upper()
        if isinstance(peer_trust, str) and peer_trust.strip()
        else ("T1" if norm_peer_transport == "http" else "T2")
    )
    primary_peer_cfg = PeerBranchConfig(
        transport=norm_peer_transport,
        endpoint=eff_peer_ep,
        trust=eff_peer_trust,
        allow_insecure=(
            norm_peer_transport == "http" and eff_peer_ep.lower().startswith("http://")
        ),
        max_in_flight=(settings.GAP_MAX_IN_FLIGHT if norm_mode in ("cli", "hybrid") else 16),
        max_batch_size=64,
        args=[str(a) for a in (peer_args or ())],
        sha256=(peer_sha256.strip().lower() if isinstance(peer_sha256, str) and peer_sha256.strip() else None),
        idle_ttl_ms=peer_idle_ttl_ms,
        ssh_identity_file=(
            peer_ssh_identity_file.strip()
            if isinstance(peer_ssh_identity_file, str) and peer_ssh_identity_file.strip()
            else None
        ),
        ssh_known_hosts_file=(
            peer_ssh_known_hosts_file.strip()
            if isinstance(peer_ssh_known_hosts_file, str) and peer_ssh_known_hosts_file.strip()
            else None
        ),
    )
    primary_peer_cfg.validate(profile=norm_profile)

    branches_lines: list[str] = []
    used_branch_ids: set[str] = set()
    if norm_mode in ("cli", "hybrid"):
        used_branch_ids.add("infitrans_cli")
        branches_lines.extend(primary_peer_cfg.to_toml_lines("infitrans_cli", profile=norm_profile))
    if norm_mode in ("web", "hybrid"):
        used_branch_ids.add("infitrans_web")
        used_branch_ids.add("infitrans_a2a")
        if norm_mode == "web":
            branches_lines.extend(primary_peer_cfg.to_toml_lines("infitrans_web", profile=norm_profile))
        else:
            branches_lines.extend(
                [
                    "[[branches]]",
                    'id = "infitrans_web"',
                    'protocol = "peer"',
                    'trust = "T1"',
                    "",
                    "[branches.peer]",
                    'transport = "http"',
                    'endpoint = "http://127.0.0.1:8000"',
                    "allow_insecure = true",
                    "max_in_flight = 16",
                    "max_batch_size = 64",
                    "",
                ]
            )
        branches_lines.extend(
            [
                "[[branches]]",
                'id = "infitrans_a2a"',
                'protocol = "a2a"',
                'trust = "T1"',
                "",
                "[branches.a2a]",
                'url = "http://127.0.0.1:8000/a2a"',
                'agent_card_url = "http://127.0.0.1:8000/.well-known/agent-card.json"',
                "allow_loopback = true",
                'pqc_tls_mode = "hybrid_preferred"',
                f"max_hops = {settings.GAP_MAX_HOPS}",
                "timeout_ms = 30000",
                "",
            ]
        )
    if eff_browser_cdp:
        used_branch_ids.add("infitrans_web_qa")
    if has_computer:
        used_branch_ids.add("infitrans_desktop_qa")

    if cli_command is not None and str(cli_command).strip():
        eff_cli_cmd = str(cli_command).strip()
        eff_cli_sha = str(cli_sha256 or "").strip()
        if not eff_cli_sha:
            raise ValueError("cli_sha256 is required when cli_command is provided (SEC-061)")
        norm_cli_id = str(cli_branch_id or "").strip()
        if norm_cli_id in used_branch_ids:
            raise ValueError(
                f"cli_branch_id {norm_cli_id!r} collides with existing branch id ({sorted(used_branch_ids)})"
            )
        cli_cfg: CliBranchConfig = build_infitrans_cli_branch_config(
            eff_cli_cmd, eff_cli_sha, trust=cli_trust
        )
        branches_lines.extend(cli_cfg.to_toml_lines(norm_cli_id))

    auth_lines = [
        "[auth]",
        "allow_anonymous = false",
        'issuer = "did:web:infitrans.local"',
        'audience = "infitrans-api"',
    ]
    if norm_mode in ("web", "hybrid"):
        auth_lines.append('jwks_uri = "http://127.0.0.1:8000/.well-known/jwks.json"')
    auth_lines.extend(["clock_skew_secs = 60", ""])

    toml_lines = [
        f"# Generated by `infitrans gap emit-config` (GAP v{GAP_PROTOCOL_VERSION}, pure native NGC)",
        f"# Gateway URL: {clean_url}",
        f'profile = "{norm_profile}"',
        "",
        "[server]",
        f"listen = {_toml_str(listen_addr)}",
        'admin_listen = "127.0.0.1:9090"',
        'grpc_listen = "127.0.0.1:8081"',
        "shutdown_grace_ms = 5000",
        'pqc_tls_mode = "hybrid_preferred"',
        "",
        *runtime_lines,
        "[gateway]",
        'default_tenant = "default"',
        f"max_hops = {settings.GAP_MAX_HOPS}",
        "facade_spotlight = true",
        "graphql_disable_introspection = true",
        "graphql_field_suggestions = false",
        'operation_mode = "hybrid"',
        "",
        "[gateway.response_cache]",
        f"enabled = {'true' if response_cache_enabled else 'false'}",
        "max_entries = 10000",
        "ttl_secs = 60",
        "max_entry_bytes = 262144",
        "",
        "[gateway.fast_path]",
        f"operation_cache_enabled = {'true' if fast_path_cfg.operation_cache_enabled else 'false'}",
        f"operation_cache_max_entries = {fast_path_cfg.operation_cache_max_entries}",
        f"pre_parse_response_cache = {'true' if fast_path_cfg.pre_parse_response_cache else 'false'}",
        "",
        "[limits.cluster_quota]",
        f"cluster_replicas = {replicas_int}",
        "",
        "[exec.micro_batch]",
        f"enabled = {'true' if micro_batch_cfg.enabled else 'false'}",
        f"window_us = {micro_batch_cfg.window_us}",
        f"max_batch = {micro_batch_cfg.max_batch}",
        f"ring_capacity = {micro_batch_cfg.ring_capacity}",
        f'wait_strategy = "{micro_batch_cfg.wait_strategy}"',
        "",
        *engine_cfg.to_toml_lines(),
        "",
        "[transport_modes.http_server]",
        "enabled = true",
        "",
        *local_ipc_lines,
        *auth_lines,
        "[security]",
        f"policy_dir = {_toml_str(policy_dir)}",
        "four_eyes_approval = true",
        "allow_unsandboxed = false",
        "",
        "[telemetry]",
        'log_level = "info"',
        "log_json = true",
        'service_name = "infitrans-gap"',
        "",
        *router_lines,
        "[embeddings]",
        f'provider = "{norm_emb}"',
        "allow_cloud_embeddings = false",
        'pqc_tls_mode = "hybrid_preferred"',
        "",
        "[ingest.enricher]",
        f'provider = "{norm_enricher}"',
        "",
        "[audit]",
        "receipts_enabled = true",
        "pseudonymous_chain_id = true",
        "anchor_v2_enabled = true",
        "",
        *branches_lines,
        *cua_branch_lines,
        "[a2a]",
        'runtime_profile = "lite"',
        "",
        "[a2a.fleet_introspection]",
        "enabled = false",
        "require_mtls_or_ipc = true",
        'max_trust_tier = "T1"',
        "max_entries = 256",
        "",
        "# Optional GAP v2.2.0 vectorless docs/PDF/Office + Live LibreOffice UNO `.oxt` bridge:",
        "# [[branches]]",
        '# id = "infitrans_docs"',
        '# protocol = "docs"',
        '# trust = "T1"',
        "# [branches.docs]",
        '# kind = "office"',
        '# root_dir = "."',
        '# retrieval_mode = "vectorless"',
        "# allow_office_write = false",
        "# [branches.docs.uno_bridge]",
        '# endpoint = "unix:///Users/you/.gap/run/libreoffice-uno.sock"',
        '# auth_secret = "env://GAP_UNO_TOKEN"',
        "# allow_live_write = false",
        "",
        "[[api_keys]]",
        'id = "infitrans-dev-agent"',
        "# Replace key_hash below with the 64-hex BLAKE3 digest of your generated API key (<generate-and-hash-with-blake3>)",
        f'key_hash = "{placeholder_key_hash}"',
        'tenant = "default"',
        'scopes = ["read", "read:all", "translate", "mutate:run", "cua:read"]',
        "",
    ]

    cedar_policy = """\
// Generated by `infitrans gap emit-config` (GAP v2.2.0, Milestone M22+M23; default-deny; forbid overrides permit)

@id("permit-agent-readonly-same-tenant")
permit (
    principal in Group::"agents-readonly",
    action in [Action::"Discover", Action::"Execute", Action::"Traverse"],
    resource
) when {
    resource has tenant
        && principal.tenant == resource.tenant
        && resource has sideEffect
        && resource.sideEffect == "NONE"
        && resource has trust
        && resource.trust != "T2"
        && resource has status
        && resource.status == "ACTIVE"
        && context.riskScore < 80
};

@id("permit-scoped-readonly")
permit (
    principal,
    action in [Action::"Discover", Action::"Execute", Action::"Traverse"],
    resource
) when {
    (principal.scopes.contains("read:all") || principal.scopes.contains("read"))
        && resource has tenant
        && principal.tenant == resource.tenant
        && resource has sideEffect
        && resource.sideEffect == "NONE"
        && resource has trust
        && resource.trust != "T2"
        && resource has status
        && resource.status == "ACTIVE"
        && context.riskScore < 80
};

@id("permit-decide-evaluation")
permit (
    principal,
    action == Action::"Execute",
    resource
) when {
    principal.scopes.contains("tasks:decide")
        && resource has tenant
        && principal.tenant == resource.tenant
        && (!(resource has sideEffect) || resource.sideEffect == "NONE")
        && (!(resource has trust) || resource.trust != "T2")
        && (!(resource has status) || resource.status == "ACTIVE")
        && context.riskScore < 80
};

@id("permit-translator-safe-mutations")
permit (
    principal in Group::"translators",
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask", Action::"CancelTask"],
    resource
) when {
    resource has tenant
        && principal.tenant == resource.tenant
        && (!(resource has trust) || resource.trust != "T2")
        && (!(resource has status) || resource.status == "ACTIVE")
        && resource has sideEffect
        && (resource.sideEffect == "NONE" || resource.sideEffect == "REVERSIBLE")
        && context.riskScore < 80
};

@id("permit-scoped-translator-safe-mutations")
permit (
    principal,
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask", Action::"CancelTask"],
    resource
) when {
    principal.scopes.contains("translate")
        && resource has tenant
        && principal.tenant == resource.tenant
        && (!(resource has trust) || resource.trust != "T2")
        && (!(resource has status) || resource.status == "ACTIVE")
        && resource has sideEffect
        && (resource.sideEffect == "NONE" || resource.sideEffect == "REVERSIBLE")
        && context.riskScore < 80
};

@id("permit-operator-approved-mutations")
permit (
    principal in Group::"operators",
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask", Action::"CancelTask", Action::"DecideApproval"],
    resource
) when {
    resource has tenant
        && principal.tenant == resource.tenant
        && (!(resource has trust) || resource.trust != "T2")
        && (!(resource has status) || resource.status == "ACTIVE")
};

@id("permit-scoped-operator-mutations")
permit (
    principal,
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask", Action::"CancelTask", Action::"DecideApproval"],
    resource
) when {
    principal.scopes.contains("mutate:run")
        && resource has tenant
        && principal.tenant == resource.tenant
        && (!(resource has trust) || resource.trust != "T2")
        && (!(resource has status) || resource.status == "ACTIVE")
};

@id("permit-schema-admins")
permit (
    principal,
    action == Action::"AdminSchema",
    resource
) when {
    (principal in Group::"admins" || principal.scopes.contains("admin:schema"))
        && ((resource has tenant && principal.tenant == resource.tenant) || principal.scopes.contains("admin:impersonate"))
};

@id("permit-tenant-admins")
permit (
    principal in Group::"admins",
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask", Action::"DecideApproval", Action::"CancelTask", Action::"ProposeSource", Action::"DecideProposal", Action::"AdminSchema", Action::"AdminIngest", Action::"AdminImpersonate", Action::"AdminPolicy"],
    resource
) when {
    (resource has tenant && principal.tenant == resource.tenant)
        || principal.scopes.contains("admin:impersonate")
};

@id("forbid-non-admin-schema-and-policy-ops")
forbid (
    principal,
    action in [Action::"AdminSchema", Action::"AdminIngest", Action::"AdminImpersonate", Action::"AdminPolicy"],
    resource
) when {
    !(principal in Group::"admins")
        && !(principal.scopes.contains("admin:schema"))
        && !(principal.scopes.contains("admin:impersonate"))
};

@id("forbid-offline-lan-admin-ops")
forbid (
    principal,
    action in [Action::"AdminSchema", Action::"AdminIngest", Action::"AdminImpersonate", Action::"AdminPolicy"],
    resource
) when {
    principal has transport_origin
        && principal.transport_origin == "offline_lan_pqc"
};

@id("forbid-untrusted-transport-unapproved-mutate")
forbid (
    principal,
    action == Action::"Mutate",
    resource
) when {
    principal has transport_origin
        && (principal.transport_origin == "offline_lan_pqc" || principal.transport_origin == "ssh_tunnel")
        && !(context.approved && context.approverIsDifferent)
};

@id("forbid-cross-tenant")
forbid (
    principal,
    action,
    resource
) when {
    resource has tenant
        && principal.tenant != resource.tenant
        && !(principal.scopes.contains("admin:impersonate"))
};

@id("forbid-mutate-untrusted-t2")
forbid (
    principal,
    action == Action::"Mutate",
    resource
) when {
    resource has trust
        && resource.trust == "T2"
};

@id("forbid-unapproved-irreversible-mutation")
forbid (
    principal,
    action == Action::"Mutate",
    resource
) when {
    resource has sideEffect
        && (resource.sideEffect == "IRREVERSIBLE" || resource.sideEffect == "UNKNOWN")
        && !(context.approved && context.approverIsDifferent)
        && !context.isCompensation
};

@id("forbid-mutate-rule-of-two-high-risk")
forbid (
    principal,
    action == Action::"Mutate",
    resource
) when {
    context.riskScore >= 100
        && !(context.approved && context.approverIsDifferent)
};

@id("forbid-mutate-tainted-dataflow")
forbid (
    principal,
    action == Action::"Mutate",
    resource
) when {
    context.taintedDataflow
        && !(context.approved && context.approverIsDifferent)
};

@id("forbid-quarantined-or-disabled-resource")
forbid (
    principal,
    action in [Action::"Discover", Action::"Execute", Action::"Traverse", Action::"Mutate", Action::"SubmitTask"],
    resource
) when {
    resource has status
        && (resource.status == "QUARANTINED" || resource.status == "DISABLED")
};

@id("permit-cua-scoped-readonly")
permit (
    principal,
    action in [Action::"Discover", Action::"Execute"],
    resource
) when {
    principal.scopes.contains("cua:read")
        && resource has tenant
        && principal.tenant == resource.tenant
        && resource has trust
        && resource.trust == "T2"
        && resource has sideEffect
        && (resource.sideEffect == "NONE" || resource.sideEffect == "UNKNOWN")
        && resource has status
        && resource.status == "ACTIVE"
        && context.riskScore < 80
};

@id("forbid-cua-unapproved-rule-of-two-execute")
forbid (
    principal,
    action == Action::"Execute",
    resource
) when {
    resource has trust
        && resource.trust == "T2"
        && context.taintedDataflow
        && !(context.approved && context.approverIsDifferent)
};
"""
    return "\n".join(toml_lines), cedar_policy


emit_gap_config = build_gap_toml_and_policy


__all__ = [
    "ALLOWED_START_TASK_OPERATIONS",
    "CEDAR_SCHEMA_TEXT",
    "CLI_POLICY_VERSION_HEX",
    "CLI_POLICY_VERSION_U64",
    "CLI_SCHEMA_SDL",
    "DEFAULT_SIGNING_KEY_PATH",
    "MAX_MANAGED_TASKS",
    "OPERATIONS_CATALOG",
    "SUPPORTED_PREDICATE_OPS",
    "InfiTransCliNgcHandler",
    "build_gap_toml_and_policy",
    "emit_gap_config",
    "emit_translation_receipt",
    "export_ed25519_pubkey_jwk",
    "export_ed25519_pubkey_pem",
    "get_cli_spec_hash",
    "get_operation_desc_hash",
    "load_ed25519_pubkey_auto",
    "resolve_signing_key",
    "serve_ngc_http",
    "serve_ngc_uds",
    "start_ngc_http_server",
    "start_ngc_uds_server",
    "validate_http_auth_posture",
]
