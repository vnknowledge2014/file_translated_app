import {
    CUA_FORBIDDEN_SCHEMES,
    CUA_LIVE_OP_PREFIXES,
    CUA_NORMALIZED_COORD_MAX,
    DEFAULT_CUA_DENIED_APPS,
    DEFAULT_CUA_MAX_ACTIONS_PER_SESSION,
    DEFAULT_CUA_MAX_SCREENSHOT_BYTES,
    DEFAULT_CUA_SESSION_TIMEOUT_MS,
    DEFAULT_ENGINE_BLOOM_FPR,
    DEFAULT_ENGINE_MAX_BLOOM_BYTES,
    DEFAULT_SEMI_JOIN_SELECTIVITY_THRESHOLD,
    GAPB_MAGIC,
    GAPB_VERSION_V1,
    MAX_CUA_MAX_ACTIONS_PER_SESSION,
    MAX_CUA_MAX_SCREENSHOT_BYTES,
    MAX_CUA_SESSION_TIMEOUT_MS,
    MAX_FILTER_BYTES,
    MIN_CUA_SESSION_TIMEOUT_MS,
    MIN_ENGINE_BLOOM_BYTES,
    getExecutionTierPriority,
    isCuaLiveOperation,
    isModelContextToolsPolicyAllowed,
    validateAdaptiveEngineConfig,
    validateBrowserBranchConfig,
    validateComputerBranchConfig,
    validateEndpointUri,
    validateNoulCriteria,
    type AdaptiveEngineConfig,
    type AdaptiveEngineStatusResponse,
    type BranchProtocol,
    type BrowserBranchConfig,
    type ComputerBranchConfig,
    type ComputerDriverKind,
    type CuaActionGateInput,
    type CuaActionGateResult,
    type CuaAxNode,
    type CuaBoundsNorm,
    type CuaBrowserStatusSummary,
    type CuaCompiledMacro,
    type CuaCompiledMacroStep,
    type CuaComputerStatusSummary,
    type CuaExecutionTier,
    type CuaIsolationMode,
    type CuaStatusResponse,
    type DecisionWarningCode,
    type EndpointScheme,
    type EndpointUriValidationResult,
    type FastPathTelemetry,
    type GapStatusResponse,
    type HardwareProfile,
    type ResponseCacheStats,
    type RouterPqcTlsMode,
    type RouterProvider,
    type RuntimeTopology,
    type SimdTier,
    type TransportModesSummary,
    type TransportOrigin,
    type VectorQuantMode,
    type WaitStrategy
} from '$lib/gap-client';
import { API_BASE, callGapOperation, gapClient } from '$lib/gap-operations';

export {
    CUA_FORBIDDEN_SCHEMES,
    CUA_LIVE_OP_PREFIXES,
    CUA_NORMALIZED_COORD_MAX,
    DEFAULT_CUA_DENIED_APPS,
    DEFAULT_CUA_MAX_ACTIONS_PER_SESSION,
    DEFAULT_CUA_MAX_SCREENSHOT_BYTES,
    DEFAULT_CUA_SESSION_TIMEOUT_MS,
    DEFAULT_ENGINE_BLOOM_FPR,
    DEFAULT_ENGINE_MAX_BLOOM_BYTES,
    DEFAULT_SEMI_JOIN_SELECTIVITY_THRESHOLD,
    GAPB_MAGIC,
    GAPB_VERSION_V1,
    MAX_CUA_MAX_ACTIONS_PER_SESSION,
    MAX_CUA_MAX_SCREENSHOT_BYTES,
    MAX_CUA_SESSION_TIMEOUT_MS,
    MAX_FILTER_BYTES,
    MIN_CUA_SESSION_TIMEOUT_MS,
    MIN_ENGINE_BLOOM_BYTES,
    getExecutionTierPriority,
    isCuaLiveOperation,
    isModelContextToolsPolicyAllowed,
    validateAdaptiveEngineConfig,
    validateBrowserBranchConfig,
    validateComputerBranchConfig,
    validateEndpointUri,
    validateNoulCriteria,
    type AdaptiveEngineConfig,
    type AdaptiveEngineStatusResponse,
    type BranchProtocol,
    type BrowserBranchConfig,
    type ComputerBranchConfig,
    type ComputerDriverKind,
    type CuaActionGateInput,
    type CuaActionGateResult,
    type CuaAxNode,
    type CuaBoundsNorm,
    type CuaBrowserStatusSummary,
    type CuaCompiledMacro,
    type CuaCompiledMacroStep,
    type CuaComputerStatusSummary,
    type CuaExecutionTier,
    type CuaIsolationMode,
    type CuaStatusResponse,
    type DecisionWarningCode,
    type EndpointScheme,
    type EndpointUriValidationResult,
    type FastPathTelemetry,
    type GapStatusResponse,
    type HardwareProfile,
    type ResponseCacheStats,
    type RouterPqcTlsMode,
    type RouterProvider,
    type RuntimeTopology,
    type SimdTier,
    type TransportModesSummary,
    type TransportOrigin,
    type VectorQuantMode,
    type WaitStrategy
};

export function getLastFastPathTelemetry(): FastPathTelemetry | null {
    return gapClient.lastTelemetry;
}

// ── AG-UI v1.0 Types (matches gap-agui/src/events.rs & input.rs) ──

export type AgUiEventType =
    | 'RUN_STARTED'
    | 'RUN_FINISHED'
    | 'RUN_ERROR'
    | 'STEP_STARTED'
    | 'STEP_FINISHED'
    | 'TEXT_MESSAGE_START'
    | 'TEXT_MESSAGE_CONTENT'
    | 'TEXT_MESSAGE_END'
    | 'TOOL_CALL_START'
    | 'TOOL_CALL_ARGS'
    | 'TOOL_CALL_END'
    | 'TOOL_CALL_RESULT'
    | 'STATE_SNAPSHOT'
    | 'STATE_DELTA'
    | 'ACTIVITY_SNAPSHOT'
    | 'RAW'
    | 'CUSTOM';

export interface AgUiInterrupt {
    id: string;
    reason: string;
    payload?: unknown;
}

export type AgUiRunOutcome =
    | { type: 'success' }
    | { type: 'interrupt'; interrupts: AgUiInterrupt[] };

export interface AgUiEvent {
    type: AgUiEventType;
    timestamp?: number;
    metadata?: Record<string, unknown>;
    subagentRunId?: string;
    rawEvent?: unknown;
    threadId?: string;
    runId?: string;
    parentRunId?: string;
    stepName?: string;
    messageId?: string;
    role?: string;
    delta?: string;
    toolCallId?: string;
    toolCallName?: string;
    content?: string;
    snapshot?: unknown;
    deltaOps?: Array<Record<string, unknown>>;
    result?: unknown;
    outcome?: AgUiRunOutcome;
    message?: string;
    code?: string;
    name?: string;
    value?: unknown;
}

export interface AgUiMessage {
    id?: string;
    role: string;
    content?: unknown;
}

export interface AgUiInterruptResume {
    interruptId: string;
    status: 'approve' | 'deny' | 'input' | string;
    payload?: unknown;
}

export interface AgUiRunInput {
    threadId: string;
    runId?: string;
    parentRunId?: string;
    state?: unknown;
    messages?: AgUiMessage[];
    tools?: unknown[];
    context?: unknown[];
    forwardedProps?: {
        gapql?:
            | string
            | {
                  query?: string;
                  operationName?: string;
                  variables?: Record<string, unknown>;
                  extensions?: Record<string, unknown>;
              };
        variables?: Record<string, unknown>;
        operationName?: string;
        approval?: Record<string, unknown>;
        [key: string]: unknown;
    };
    resume?: AgUiInterruptResume[];
}

export interface AgUiStreamCallbacks {
    onEvent?: (event: AgUiEvent) => void;
    onInterrupt?: (interrupts: AgUiInterrupt[], event: AgUiEvent) => void;
    onError?: (error: Error, event?: AgUiEvent) => void;
    onFinish?: (event: AgUiEvent) => void;
}

// ── W3C VC v2.0 GapExecutionReceipt Types ──

export interface GapReceiptBranchBinding {
    branchUid: string;
    branchId: string;
    trustTier: string;
    specHash: string;
    pinnedDescHash: string;
    operationId: string;
    operationDescHash: string;
}

export interface GapReceiptApprovalProofRef {
    approvalId: string;
    decidedBy: string;
    decidedAt: string;
    approvalSignatureHash: string;
}

export interface GapReceiptTaintSummary {
    untrustedInput: boolean;
    sensitiveAccess: boolean;
    sideEffect: boolean;
}

export interface GapReceiptSubReceiptRef {
    peerNodeId: string;
    peerSpecHash: string;
    peerResultHash: string;
}

export interface GapReceiptCredentialSubject {
    id: string;
    auditChainCommitment: string;
    requestId: string;
    snapshotGeneration: string;
    branchSetHash: string;
    planHash: string;
    policyVersionU64: string;
    policyVersionHex: string;
    decision: 'ALLOW' | 'PARTIAL_ALLOW' | 'DENY' | string;
    actorChain: string[];
    approvalProofRef: GapReceiptApprovalProofRef | null;
    branches: GapReceiptBranchBinding[];
    argsHash: string;
    resultHash: string;
    taintSummary?: GapReceiptTaintSummary;
    anchorProof?: Record<string, unknown>;
    subReceipts?: GapReceiptSubReceiptRef[];
    auditSeq: string;
    auditPrevHash: string;
    auditRecordHash: string;
}

export interface GapDataIntegrityProof {
    type: 'DataIntegrityProof' | string;
    cryptosuite:
        | 'eddsa-jcs-2022'
        | 'mldsa65-jcs-2026'
        | 'mldsa87-jcs-2026'
        | 'ed25519-mldsa65-jcs-2026'
        | string;
    created: string;
    verificationMethod: string;
    proofPurpose: 'assertionMethod' | string;
    proofValue: string;
}

export interface GapReceiptProofInspection {
    proof_suites: string[];
    pqc_present: boolean;
    classical_present: boolean;
    is_hybrid: boolean;
    verified: boolean;
    proof_count: number;
    pqc_verified: boolean;
    primary_suite: string | null;
}

export interface GapExecutionReceipt {
    '@context': string[];
    id: string;
    type: string[];
    issuer: string;
    validFrom: string;
    credentialSubject: GapReceiptCredentialSubject;
    proof: GapDataIntegrityProof | GapDataIntegrityProof[];
}

export interface GapVerificationResult {
    valid: boolean;
    error?: string | null;
    receipt_id?: string | null;
    request_id?: string | null;
    decision?: string | null;
    snapshot_generation?: string | null;
    policy_version_hex?: string | null;
    policy_version_u64?: string | null;
    audit_seq?: string | null;
    anchor_verified?: boolean;
    branches_count?: number;
    proof_suites?: string[];
    pqc_present?: boolean;
    pqc_verified?: boolean;
    classical_present?: boolean;
}

// ── GAP Status & A2A v1.0 AgentCard Types ──

export type GapStatusInfo = GapStatusResponse;

export interface A2aSupportedInterface {
    url: string;
    protocolBinding: 'HTTP+JSON' | 'JSONRPC' | 'GRPC' | string;
    protocolVersion: string;
    tenant?: string;
}

export interface A2aCapabilityExtension {
    uri: string;
    description?: string;
    required?: boolean;
}

export interface A2aCapabilities {
    streaming: boolean;
    pushNotifications: boolean;
    extendedAgentCard: boolean;
    extensions?: A2aCapabilityExtension[];
}

export interface A2aAgentSkill {
    id: string;
    name: string;
    description: string;
    tags: string[];
}

export interface A2aAgentCardSignature {
    protected: string;
    signature: string;
}

export interface A2aAgentCard {
    name: string;
    description: string;
    version: string;
    defaultInputModes: string[];
    defaultOutputModes: string[];
    supportedInterfaces: A2aSupportedInterface[];
    capabilities: A2aCapabilities;
    skills: A2aAgentSkill[];
    provider?: {
        organization?: string;
        url?: string;
    };
    signatures?: A2aAgentCardSignature[];
}

// ── Internal Helpers ──

async function parseErrorMessage(res: Response, fallback: string): Promise<string> {
    const text = await res.text().catch(() => '');
    if (!text) return `${fallback} (${res.status})`;
    try {
        const parsed = JSON.parse(text) as Record<string, unknown>;
        const msg = parsed.detail ?? parsed.error ?? parsed.message;
        if (typeof msg === 'string' && msg.trim()) return msg;
    } catch {
        // Not JSON; return plain text snippet
    }
    return text.slice(0, 300);
}

function getAuthHeaders(): Record<string, string> {
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    if (typeof window !== 'undefined' && typeof localStorage !== 'undefined') {
        const token = localStorage.getItem('access_token');
        if (token) {
            headers.Authorization = `Bearer ${token}`;
        }
    }
    return headers;
}

/** Browser-native SHA-256 hex digest using Web Crypto (`crypto.subtle`). */
export async function sha256Hex(input: string | Uint8Array): Promise<string> {
    const bytes = typeof input === 'string' ? new TextEncoder().encode(input) : new Uint8Array(input);
    const digest = await crypto.subtle.digest('SHA-256', bytes);
    return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
}

/** Normalizes single or hybrid `proof` entries on a W3C VC v2.0 execution receipt (`REC-011`). */
export function getReceiptProofs(
    receipt: GapExecutionReceipt | null | undefined
): GapDataIntegrityProof[] {
    if (!receipt?.proof) return [];
    return Array.isArray(receipt.proof) ? receipt.proof.filter(Boolean) : [receipt.proof];
}

/** Inspects classical Ed25519 (`eddsa-jcs-2022`) and PQC (`mldsa65-jcs-2026`, `mldsa87-jcs-2026`, `ed25519-mldsa65-jcs-2026`) proofs on a receipt. */
export function inspectReceiptProofs(
    receipt: GapExecutionReceipt | null | undefined
): GapReceiptProofInspection {
    const proofs = getReceiptProofs(receipt);
    const proof_suites: string[] = [];
    for (const p of proofs) {
        const suite = String(p?.cryptosuite || p?.type || '').trim();
        if (suite && !proof_suites.includes(suite)) {
            proof_suites.push(suite);
        }
    }
    const classical_present = proof_suites.some(
        (s) => s === 'eddsa-jcs-2022' || s === 'ed25519-mldsa65-jcs-2026'
    );
    const pqc_present = proof_suites.some(
        (s) =>
            s === 'mldsa65-jcs-2026' ||
            s === 'mldsa87-jcs-2026' ||
            s === 'ed25519-mldsa65-jcs-2026'
    );
    return {
        proof_suites,
        pqc_present,
        classical_present,
        is_hybrid:
            (pqc_present && classical_present) ||
            proof_suites.includes('ed25519-mldsa65-jcs-2026'),
        verified: false,
        proof_count: proofs.length,
        pqc_verified: false,
        primary_suite: proof_suites[0] ?? null
    };
}

/** Extracts the primary `eddsa-jcs-2022` proof block from a W3C VC v2.0 receipt. */
export function getPrimaryReceiptProof(
    receipt: GapExecutionReceipt | null | undefined
): GapDataIntegrityProof | null {
    const proofs = getReceiptProofs(receipt);
    if (proofs.length === 0) return null;
    return proofs.find((p) => p?.cryptosuite === 'eddsa-jcs-2022') ?? proofs[0] ?? null;
}

/** Triggers a browser download of a W3C VC v2.0 receipt as `.receipt.vc.json`. */
export function downloadReceiptJsonLd(receipt: GapExecutionReceipt, filenameBase?: string): void {
    const safeBase = (filenameBase || receipt.credentialSubject?.requestId || 'receipt').replace(
        /[/\\]/g,
        '_'
    );
    const downloadName = safeBase.endsWith('.receipt.vc.json')
        ? safeBase
        : `${safeBase}.receipt.vc.json`;
    const blob = new Blob([JSON.stringify(receipt, null, 2)], { type: 'application/ld+json' });
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = downloadName;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
}

// ── GAP Discovery & Status Helpers (Native GAP v2.2.0, Milestone M22+M23) ──

export async function fetchJwks(): Promise<{ keys: Array<Record<string, unknown>> }> {
    const res = await fetch(`${API_BASE}/.well-known/jwks.json`, {
        headers: { Accept: 'application/json' }
    });
    if (!res.ok) {
        throw new Error(await parseErrorMessage(res, 'Failed to fetch JWKS'));
    }
    return (await res.json()) as { keys: Array<Record<string, unknown>> };
}

export async function fetchGapStatus(): Promise<GapStatusResponse> {
    const [describeRes, card, agUiCaps] = await Promise.all([
        fetch(`${API_BASE}/gap/ngc/v1/Describe`, {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify({})
        }),
        gapClient.agentCard().catch(() => null),
        fetch(`${API_BASE}/ag-ui/capabilities`, {
            headers: { Accept: 'application/json' }
        })
            .then((r) => (r.ok ? r.json() : null))
            .catch(() => null)
    ]);
    if (!describeRes.ok) {
        throw new Error(await parseErrorMessage(describeRes, 'Failed to fetch GAP status'));
    }
    const described = (await describeRes.json()) as Record<string, unknown>;
    const descObj =
        described.description && typeof described.description === 'object'
            ? (described.description as Record<string, unknown>)
            : described;
    const cardCaps =
        card?.capabilities && typeof card.capabilities === 'object'
            ? (card.capabilities as unknown as Record<string, unknown>)
            : {};
    const agCaps =
        agUiCaps && typeof agUiCaps === 'object' ? (agUiCaps as Record<string, unknown>) : {};
    const transportList = [
        ...(Array.isArray(cardCaps.transportModes) ? (cardCaps.transportModes as unknown[]) : []),
        ...(Array.isArray(descObj.transportModes) ? (descObj.transportModes as unknown[]) : [])
    ].filter((mode): mode is string => typeof mode === 'string' && mode.length > 0);
    const descTransportObj =
        descObj.transportModes &&
        typeof descObj.transportModes === 'object' &&
        !Array.isArray(descObj.transportModes)
            ? (descObj.transportModes as Record<string, unknown>)
            : null;
    const transportModes: TransportModesSummary | undefined = descTransportObj
        ? {
              httpServer: Boolean(descTransportObj.httpServer),
              localIpc: Boolean(descTransportObj.localIpc),
              offlineLan: Boolean(descTransportObj.offlineLan)
          }
        : transportList.length > 0
          ? {
                httpServer: transportList.includes('http_server'),
                localIpc: transportList.includes('local_unix_socket'),
                offlineLan: transportList.includes('offline_lan_pqc')
            }
          : undefined;

    return {
        ...descObj,
        connectorId: String(descObj.connectorId ?? 'infitrans-translator'),
        ngcVersion: String(descObj.ngcVersion ?? descObj.version ?? '2.2.0'),
        gapVersion: String(
            descObj.gapVersion ?? card?.gapVersion ?? agCaps.gapVersion ?? '2.2.0'
        ),
        specHash: String(descObj.specHash ?? ''),
        receiptKeyId: String(descObj.receiptKeyId ?? ''),
        issuer: String(descObj.issuer ?? 'did:web:infitrans.local'),
        capabilities: (descObj.capabilities as Record<string, unknown>) ?? {},
        transportOrigin:
            (descObj.transportOrigin as TransportOrigin | undefined) ?? 'http_server',
        responseCache:
            (descObj.responseCache as ResponseCacheStats | undefined) ??
            (cardCaps.responseCache as ResponseCacheStats | undefined),
        clusterReplicas:
            typeof descObj.clusterReplicas === 'number' ? descObj.clusterReplicas : undefined,
        transportModes,
        gapbFraming:
            typeof (descObj.gapbFraming ?? cardCaps.gapbFraming) === 'string'
                ? String(descObj.gapbFraming ?? cardCaps.gapbFraming)
                : undefined,
        s1DecisionV2:
            typeof (descObj.s1DecisionV2 ?? cardCaps.s1DecisionV2) === 'boolean'
                ? Boolean(descObj.s1DecisionV2 ?? cardCaps.s1DecisionV2)
                : undefined,
        noulTwoKeyCriteria:
            typeof (descObj.noulTwoKeyCriteria ?? cardCaps.noulTwoKeyCriteria) === 'boolean'
                ? Boolean(descObj.noulTwoKeyCriteria ?? cardCaps.noulTwoKeyCriteria)
                : undefined,
        s1Providers: Array.isArray(descObj.s1Providers ?? cardCaps.s1Providers)
            ? ((descObj.s1Providers ?? cardCaps.s1Providers) as string[])
            : undefined,
        supportedBranchProtocols:
            typeof (descObj.supportedBranchProtocols ?? cardCaps.supportedBranchProtocols) === 'number'
                ? Number(descObj.supportedBranchProtocols ?? cardCaps.supportedBranchProtocols)
                : undefined,
        cuaSemanticFirst:
            typeof (descObj.cuaSemanticFirst ?? cardCaps.cuaSemanticFirst) === 'boolean'
                ? Boolean(descObj.cuaSemanticFirst ?? cardCaps.cuaSemanticFirst)
                : undefined,
        cuaProtocols: Array.isArray(descObj.cuaProtocols ?? cardCaps.cuaProtocols)
            ? ((descObj.cuaProtocols ?? cardCaps.cuaProtocols) as string[])
            : undefined,
        cuaModelContext:
            typeof (descObj.cuaModelContext ?? cardCaps.cuaModelContext) === 'boolean'
                ? Boolean(descObj.cuaModelContext ?? cardCaps.cuaModelContext)
                : undefined,
        cuaExecutionTierPriority:
            typeof (descObj.cuaExecutionTierPriority ?? cardCaps.cuaExecutionTierPriority) ===
            'boolean'
                ? Boolean(descObj.cuaExecutionTierPriority ?? cardCaps.cuaExecutionTierPriority)
                : undefined,
        cuaResponseCacheExcluded:
            typeof (descObj.cuaResponseCacheExcluded ?? cardCaps.cuaResponseCacheExcluded) ===
            'boolean'
                ? Boolean(descObj.cuaResponseCacheExcluded ?? cardCaps.cuaResponseCacheExcluded)
                : undefined,
        fastPath:
            descObj.fastPath && typeof descObj.fastPath === 'object'
                ? (descObj.fastPath as GapStatusResponse['fastPath'])
                : cardCaps.fastPath && typeof cardCaps.fastPath === 'object'
                  ? (cardCaps.fastPath as GapStatusResponse['fastPath'])
                  : undefined,
        agentCard: card ?? undefined
    };
}

export const getGapStatus = fetchGapStatus;

export async function fetchGapSchema(): Promise<string> {
    const res = await fetch(`${API_BASE}/gap/ngc/v1/Describe`, {
        method: 'POST',
        headers: getAuthHeaders(),
        body: JSON.stringify({})
    });
    if (!res.ok) {
        throw new Error(await parseErrorMessage(res, 'Failed to fetch GAP GraphQL schema'));
    }
    const described = (await res.json()) as { schemaSdl?: string };
    return typeof described.schemaSdl === 'string' ? described.schemaSdl : '';
}

export async function fetchAgentCard(): Promise<A2aAgentCard> {
    return (await gapClient.agentCard()) as unknown as A2aAgentCard;
}

// ── W3C VC v2.0 Execution Receipt Helpers (`POST /graphql`) ──

export async function fetchJobReceipt(jobId: string): Promise<GapExecutionReceipt> {
    const data = await callGapOperation<GapExecutionReceipt & { receipt?: GapExecutionReceipt }>(
        'JobReceipt',
        'jobReceipt',
        { jobId }
    );
    if (data && !data.credentialSubject && data.receipt) {
        return data.receipt;
    }
    return data;
}

export async function verifyJobReceipt(
    receipt: GapExecutionReceipt,
    publicKeyHex?: string,
    requireAnchor?: boolean
): Promise<GapVerificationResult> {
    const variables: Record<string, unknown> = { receipt };
    if (publicKeyHex !== undefined && publicKeyHex !== null && publicKeyHex.trim() !== '') {
        variables.publicKeyHex = publicKeyHex.trim();
    }
    if (requireAnchor !== undefined) {
        variables.requireAnchor = requireAnchor;
    }
    const raw = await callGapOperation<GapVerificationResult>(
        'VerifyReceipt',
        'verifyReceipt',
        variables
    );
    const inspected = inspectReceiptProofs(receipt);
    return {
        ...raw,
        proof_suites: raw.proof_suites?.length ? raw.proof_suites : inspected.proof_suites,
        pqc_present: raw.pqc_present ?? inspected.pqc_present,
        pqc_verified: Boolean(raw.pqc_verified),
        classical_present: raw.classical_present ?? inspected.classical_present
    };
}

// ── AG-UI v1.0 Streaming Helper (Root `/ag-ui` via fetch + ReadableStream SSE) ──

function dispatchAgUiFrame(
    rawData: string,
    callbacks: AgUiStreamCallbacks,
    state: { finishedEvent: AgUiEvent | null }
): void {
    let event: AgUiEvent;
    try {
        event = JSON.parse(rawData) as AgUiEvent;
    } catch (err: unknown) {
        const parseErr = err instanceof Error ? err : new Error('Invalid AG-UI SSE JSON frame');
        callbacks.onError?.(parseErr);
        return;
    }

    callbacks.onEvent?.(event);

    if (event.type === 'RUN_ERROR') {
        const msg = event.message || event.code || 'AG-UI run error';
        callbacks.onError?.(new Error(msg), event);
        return;
    }

    if (event.type === 'RUN_FINISHED') {
        state.finishedEvent = event;
        if (event.outcome?.type === 'interrupt') {
            const interrupts = Array.isArray(event.outcome.interrupts)
                ? event.outcome.interrupts
                : [];
            callbacks.onInterrupt?.(interrupts, event);
        }
        callbacks.onFinish?.(event);
    }
}

export async function streamAgUiRun(
    input: AgUiRunInput,
    callbacks: AgUiStreamCallbacks = {},
    signal?: AbortSignal
): Promise<AgUiEvent | null> {
    const state: { finishedEvent: AgUiEvent | null } = { finishedEvent: null };

    try {
        const res = await fetch(`${API_BASE}/ag-ui`, {
            method: 'POST',
            headers: {
                ...getAuthHeaders(),
                Accept: 'text/event-stream'
            },
            body: JSON.stringify(input),
            signal
        });

        if (res.status === 401 && typeof window !== 'undefined' && typeof localStorage !== 'undefined') {
            localStorage.removeItem('access_token');
            localStorage.removeItem('cached_username');
            window.location.reload();
        }

        if (!res.ok || !res.body) {
            const err = new Error(await parseErrorMessage(res, 'AG-UI stream request failed'));
            if (callbacks.onError) {
                callbacks.onError(err);
                return null;
            }
            throw err;
        }

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let dataLines: string[] = [];

        const flushFrame = () => {
            if (dataLines.length === 0) return;
            const rawData = dataLines.join('\n').trim();
            dataLines = [];
            if (rawData) {
                dispatchAgUiFrame(rawData, callbacks, state);
            }
        };

        try {
            while (true) {
                const { done, value } = await reader.read();
                if (done) break;

                buffer += decoder.decode(value, { stream: true });
                const lines = buffer.split(/\r?\n/);
                buffer = lines.pop() ?? '';

                for (const line of lines) {
                    if (line === '') {
                        flushFrame();
                        continue;
                    }
                    if (line.startsWith(':')) {
                        continue;
                    }
                    if (line.startsWith('data:')) {
                        dataLines.push(line.slice(5).replace(/^ /, ''));
                    }
                }
            }

            buffer += decoder.decode();
            if (buffer.trim()) {
                for (const line of buffer.split(/\r?\n/)) {
                    if (line.startsWith('data:')) {
                        dataLines.push(line.slice(5).replace(/^ /, ''));
                    }
                }
            }
            flushFrame();
        } finally {
            await reader.cancel().catch(() => {});
            reader.releaseLock();
        }

        return state.finishedEvent;
    } catch (err: unknown) {
        if (err instanceof DOMException && err.name === 'AbortError') {
            return state.finishedEvent;
        }
        if (typeof err === 'object' && err !== null && (err as { name?: string }).name === 'AbortError') {
            return state.finishedEvent;
        }
        const runErr = err instanceof Error ? err : new Error('AG-UI stream failed');
        if (callbacks.onError) {
            callbacks.onError(runErr);
            return state.finishedEvent;
        }
        throw runErr;
    }
}
