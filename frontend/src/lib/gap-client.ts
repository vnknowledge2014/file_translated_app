// Isomorphic browser/WebCrypto GraphProtocol (GAP v2.2.0, Milestone M22+M23) client — zero external bridge protocols.

export const GAP_PROTOCOL_VERSION = '2.2.0' as const;

export const FORBIDDEN_ARTIFACT_SCHEMES = ['data:', 'javascript:', 'about:', 'blob:'] as const;

export interface ArtifactRef {
    artifactId: string;
    uri: string;
    mimeType: string;
    byteSize: number;
    blake3Digest: string;
    ttlSecs: number;
    trustTier: 'T0' | 'T1' | 'T2';
    durationMs?: number | null;
    width?: number | null;
    height?: number | null;
    fps?: number | null;
}

export interface CostBudgetCap {
    maxCostMicros: number;
    requireApprovalAboveMicros: number;
}

export interface CostBudgetCheckResult {
    decision: 'allowed' | 'requires_approval';
    costMicros: number;
    maxCostMicros: number;
    requireApprovalAboveMicros: number;
    requiresApproval: boolean;
}

export interface A2aProfileStatus {
    gapVersion: string;
    runtimeProfile: 'lite' | 'enterprise';
    fleetIntrospectionEnabled: boolean;
    requireMtlsOrIpc: boolean;
    maxTrustTier: 'T0' | 'T1';
    maxEntries: number;
    extensions: string[];
}

export interface DocsAdapterStatus {
    gapVersion: string;
    adapterDocsEnabled: boolean;
    configuredEnabled: boolean;
    kind: string;
    supportedKinds: string[];
    retrievalMode: 'vectorless' | 'hybrid' | 'dense_only';
    allowOfficeWriteDefault: boolean;
    allowOfficeWrite: boolean;
    unoBridgeSupported: boolean;
    unoBridgeConfigured: boolean;
    operations: string[];
    mutationOperations: string[];
}

/** Validates an `ArtifactRef` URI client-side (`MED-002`, forbids inline `data:`/`javascript:`/`about:`/`blob:`). */
export function validateArtifactUri(uri: string): boolean {
    if (!uri || /[\s\x00-\x1f\x7f]/.test(uri)) return false;
    const lower = uri.toLowerCase();
    if (FORBIDDEN_ARTIFACT_SCHEMES.some((s) => lower.startsWith(s))) return false;
    if (lower.startsWith('file:///')) {
        const tail = uri.slice(8);
        return (
            tail.length > 0 &&
            !tail.includes('\\') &&
            !tail.includes('?') &&
            !tail.includes('#') &&
            !lower.includes('%2e') &&
            !lower.includes('%00') &&
            !lower.includes('%5c') &&
            !tail.split('/').includes('..')
        );
    }
    if (lower.startsWith('artifact://')) {
        const rest = uri.slice(11);
        return (
            rest.length > 0 &&
            !rest.startsWith('/') &&
            !rest.includes('@') &&
            !rest.includes('\\') &&
            !rest.split('/').includes('..')
        );
    }
    if (lower.startsWith('https://')) {
        const authority = uri.slice(8).split(/[/?#]/, 1)[0] ?? '';
        if (!authority || authority.includes('@')) return false;
        const host = authority.startsWith('[')
            ? authority.slice(1).split(']', 1)[0]
            : authority.split(':', 1)[0];
        return Boolean(host);
    }
    return false;
}
export const A2A_PROTOCOL_VERSION = '1.0' as const;
export const GAPB_MAGIC = 'GAPB' as const;
export const GAPB_VERSION_V1 = 1 as const;

export type RuntimeTopology = 'work_stealing' | 'thread_per_core';
export type WaitStrategy = 'blocking' | 'adaptive' | 'yield' | 'busy_spin';

export type RouterProvider =
    | 'disabled'
    | 'laya_candle'
    | 'laya_ort'
    | 'http_sidecar'
    | 'receptron_laya'
    | 'laya_serve'
    | 'jev'
    | 'jev_lts'
    | 'gemini_decision_1'
    | 'gemini_decisions';

export type RouterPqcTlsMode = 'hybrid_preferred' | 'hybrid_strict' | 'classical_only';

export type DecisionWarningCode =
    | 'GAP_DECISION_ABSTAIN'
    | 'GAP_DECISION_REVIEW'
    | 'GAP_DECISION_TRUNCATED';

export interface FastPathTelemetry {
    responseCache?: string;
    fastPath?: string;
    operationCache?: string;
}

export type TransportOrigin =
    | 'in_process'
    | 'local_unix_socket'
    | 'local_named_pipe'
    | 'local_stdio'
    | 'local_exec'
    | 'ssh_tunnel'
    | 'offline_lan_pqc'
    | 'http_server'
    | 'grpc_server';

export type EndpointScheme =
    | 'exec'
    | 'stdio'
    | 'unix'
    | 'npipe'
    | 'ssh'
    | 'lan+pqc'
    | 'https'
    | 'h3'
    | 'grpc';

export interface ResponseCacheStats {
    enabled: boolean;
    hits: number;
    misses: number;
    inserts: number;
    invalidations: number;
    skipped_uncacheable: number;
    entries: number;
}

export interface TransportModesSummary {
    httpServer: boolean;
    localIpc: boolean;
    offlineLan: boolean;
}

export interface EndpointUriValidationResult {
    valid: boolean;
    scheme?: EndpointScheme;
    error?: string;
}

export interface GapStatusResponse {
    connectorId: string;
    ngcVersion: string;
    gapVersion?: string;
    specHash: string;
    publicKeyPem?: string | null;
    publicKeyJwk?: Record<string, unknown> | null;
    receiptKeyId: string;
    issuer: string;
    capabilities: Record<string, unknown>;
    transportOrigin?: TransportOrigin;
    responseCache?: ResponseCacheStats;
    clusterReplicas?: number;
    transportModes?: TransportModesSummary;
    gapbFraming?: string;
    s1DecisionV2?: boolean;
    noulTwoKeyCriteria?: boolean;
    s1Providers?: RouterProvider[] | string[];
    supportedBranchProtocols?: number;
    cuaSemanticFirst?: boolean;
    cuaProtocols?: BranchProtocol[] | string[];
    cuaModelContext?: boolean;
    cuaExecutionTierPriority?: boolean;
    cuaResponseCacheExcluded?: boolean;
    adaptiveEngine?: boolean;
    negativeOnlyFilters?: boolean;
    hardwareProfile?: HardwareProfile;
    engine?: AdaptiveEngineConfig;
    fastPath?: {
        operationCacheEnabled?: boolean;
        operationCacheMaxEntries?: number;
        preParseResponseCache?: boolean;
        topology?: RuntimeTopology;
        waitStrategy?: WaitStrategy;
        [key: string]: unknown;
    };
    [key: string]: unknown;
}

export type TaskState =
    | 'submitted'
    | 'working'
    | 'input_required'
    | 'completed'
    | 'failed'
    | 'canceled'
    | 'rejected'
    | string;

export interface GapBudget {
    tokens?: number;
    ms?: number;
}

export interface GapRequestExtensions {
    deadlineMs?: number;
    budget?: GapBudget;
    includeTokensEstimate?: boolean;
    persistedQuery?: {
        version: 1;
        sha256Hash: string;
    };
}

export interface GraphqlErrorLocation {
    line: number;
    column: number;
}

export interface GraphqlErrorEntry {
    message: string;
    locations?: GraphqlErrorLocation[];
    path?: Array<string | number>;
    extensions?: Record<string, unknown>;
}

export interface GraphqlResponse<TData = Record<string, unknown>> {
    data?: TData | null;
    errors?: GraphqlErrorEntry[];
    extensions?: Record<string, unknown>;
}

export interface ExecuteOptions {
    operationName?: string;
    budget?: GapBudget;
    deadlineMs?: number;
    includeTokensEstimate?: boolean;
    idempotencyKey?: string;
    headers?: Record<string, string>;
    signal?: AbortSignal;
    skipAuthRedirect?: boolean;
    onTelemetry?: (telemetry: FastPathTelemetry) => void;
}

export interface PersistedOperationEntry {
    name?: string;
    sha256Hash: string;
    document: string;
}

export interface SseEventFrame<TData = Record<string, unknown>> {
    event: string;
    data?: GraphqlResponse<TData> | null;
    rawData?: string;
}

export interface ColumnarTable {
    columns: string[];
    rows: unknown[][];
}

export interface GapClientOptions {
    baseUrl?: string;
    token?: string;
    getToken?: () => string | null;
    onUnauthorized?: () => void;
    defaultHeaders?: Record<string, string>;
    fetchImpl?: typeof fetch;
}

// ── System-1 Non-Generative Decision Types (Query.gap.decide, GQL-025) ──

export type DecisionQuestionKind = 'CHOICE' | 'SCORE' | 'NOUL';
export type DecisionStatus = 'COMPLETED' | 'DEGRADED' | 'UNAVAILABLE' | string;

export interface DecisionCriterionInput {
    key: string;
    description: string;
}

export interface DecisionQuestionInput {
    key: string;
    kind: DecisionQuestionKind;
    instructions: string;
    criteria?: DecisionCriterionInput[];
}

export interface DecideInput {
    state: unknown;
    questions: DecisionQuestionInput[];
}

export interface DecisionProbability {
    key: string;
    probability: number;
}

export interface DecisionAnswer {
    key: string;
    kind: DecisionQuestionKind | string;
    choice?: string | null;
    score?: number | null;
    noul?: number | null;
    yes?: boolean | null;
    confidence: number;
    probabilities: DecisionProbability[];
}

export interface DecisionBatch {
    status: DecisionStatus;
    model: string;
    router: string;
    inputTokens: number;
    outputTokens: number;
    warning?: DecisionWarningCode | string | null;
    answers: DecisionAnswer[];
}

/**
 * Validates `NOUL` question criteria for System-1 Decision v2 (Milestone M18).
 * Allows omitted/empty criteria OR exact 2 unique keys `{'true', 'false'}`.
 */
export function validateNoulCriteria(criteria?: DecisionCriterionInput[]): void {
    if (criteria === undefined || criteria === null) {
        return;
    }
    if (!Array.isArray(criteria)) {
        throw new GapSdkError(
            "NOUL criteria must be an array of 2 entries with keys {'true', 'false'}",
            { code: 'INVALID_ARGUMENT' }
        );
    }
    if (criteria.length === 0) {
        return;
    }
    if (criteria.length !== 2) {
        throw new GapSdkError(
            "NOUL criteria must be omitted/empty or contain exactly 2 entries with keys {'true', 'false'}",
            { code: 'INVALID_ARGUMENT' }
        );
    }
    const keys = new Set<string>();
    for (const item of criteria) {
        const k = typeof item?.key === 'string' ? item.key.trim() : '';
        if (k !== 'true' && k !== 'false') {
            throw new GapSdkError(
                "NOUL criteria keys must be exact lowercase {'true', 'false'}",
                { code: 'INVALID_ARGUMENT' }
            );
        }
        if (typeof item?.description !== 'string' || item.description.trim().length === 0) {
            throw new GapSdkError('NOUL criterion description must be a non-empty string', {
                code: 'INVALID_ARGUMENT'
            });
        }
        keys.add(k);
    }
    if (keys.size !== 2 || !keys.has('true') || !keys.has('false')) {
        throw new GapSdkError(
            "NOUL criteria must include both unique keys 'true' and 'false'",
            { code: 'INVALID_ARGUMENT' }
        );
    }
}

// ── Adaptive Hardware-Symbiotic Engine Types/Validators (GAP v2.2.0, Milestone M21, OPT-001..OPT-016) ──

export type VectorQuantMode = 'auto' | 'float32' | 'sq8' | 'binary_1bit';
export type SimdTier = 'scalar' | 'neon' | 'neon_dotprod' | 'avx2' | 'avx512_vnni';

export const DEFAULT_SEMI_JOIN_SELECTIVITY_THRESHOLD = 0.2;
export const DEFAULT_ENGINE_BLOOM_FPR = 0.01;
export const DEFAULT_ENGINE_MAX_BLOOM_BYTES = 262_144;
export const MIN_ENGINE_BLOOM_BYTES = 1_024;
export const MAX_FILTER_BYTES = 4 * 1024 * 1024;

export interface AdaptiveEngineConfig {
    bloomSemiJoin: boolean;
    idempotencyShield: boolean;
    quantizedVectorMode: VectorQuantMode;
    redactorAutomaton: boolean;
    cedarBitsetEval: boolean;
    slotPoolRing: boolean;
    semiJoinSelectivityThreshold: number;
    bloomFpr: number;
    maxBloomBytes: number;
}

export interface HardwareProfile {
    simdTier: SimdTier;
    logicalCores: number;
    cacheLineBytes: number;
    recommendedHotShards: number;
    recommendedBgThreads: number;
    isAarch64Macos: boolean;
}

export interface AdaptiveEngineStatusResponse {
    gapVersion: string;
    adaptiveEngine: boolean;
    negativeOnlyFilters: boolean;
    zeroUnsafeGateway: boolean;
    zeroNewCrates?: boolean;
    cacheable?: boolean;
    hardwareProfile: HardwareProfile;
    engine: AdaptiveEngineConfig;
    selector?: Record<string, string>;
    idempotencyShield?: Record<string, unknown>;
}

/** Validates an M21 `[engine]` configuration client-side (`OPT-007`). */
export function validateAdaptiveEngineConfig(cfg: Partial<AdaptiveEngineConfig>): {
    valid: boolean;
    errors: string[];
} {
    const errors: string[] = [];
    if (cfg.quantizedVectorMode !== undefined) {
        const validModes: readonly string[] = ['auto', 'float32', 'sq8', 'binary_1bit'];
        if (!validModes.includes(cfg.quantizedVectorMode)) {
            errors.push(`Invalid quantizedVectorMode: ${String(cfg.quantizedVectorMode)}`);
        }
    }
    if (cfg.semiJoinSelectivityThreshold !== undefined) {
        const s = cfg.semiJoinSelectivityThreshold;
        if (typeof s !== 'number' || !Number.isFinite(s) || s < 0 || s > 1) {
            errors.push('semiJoinSelectivityThreshold must be a finite float in 0.0..=1.0');
        }
    }
    if (cfg.bloomFpr !== undefined) {
        const f = cfg.bloomFpr;
        if (typeof f !== 'number' || !Number.isFinite(f) || f < 1e-6 || f > 0.5) {
            errors.push('bloomFpr must be a finite float in 1e-6..=0.5');
        }
    }
    if (cfg.maxBloomBytes !== undefined) {
        const b = cfg.maxBloomBytes;
        if (
            typeof b !== 'number' ||
            !Number.isInteger(b) ||
            b < MIN_ENGINE_BLOOM_BYTES ||
            b > MAX_FILTER_BYTES
        ) {
            errors.push(
                `maxBloomBytes must be an integer in ${MIN_ENGINE_BLOOM_BYTES}..=${MAX_FILTER_BYTES}`
            );
        }
    }
    return { valid: errors.length === 0, errors };
}

// ── Computer-Use & Browser Automation Types/Validators (GAP v2.2.0, Milestone M19..M23, CUA-001..CUA-016) ──

export type BranchProtocol =
    | 'rest'
    | 'graphql'
    | 'graphql_sse'
    | 'agui'
    | 'ngc'
    | 'a2a'
    | 'cli'
    | 'grpc'
    | 'browser'
    | 'computer'
    | string;

export type CuaIsolationMode = 'sandboxed' | 'local_desktop';
export type ComputerDriverKind = 'sandboxed' | 'mac_os_ax' | 'linux_at_spi' | 'windows_uia';
export type CuaExecutionTier = 0 | 1 | 2 | 3 | 4;

export const CUA_FORBIDDEN_SCHEMES = ['file:', 'javascript:', 'data:', 'chrome:', 'about:'] as const;
export const DEFAULT_CUA_MAX_ACTIONS_PER_SESSION = 100 as const;
export const MAX_CUA_MAX_ACTIONS_PER_SESSION = 10_000 as const;
export const DEFAULT_CUA_MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024;
export const MAX_CUA_MAX_SCREENSHOT_BYTES = 16 * 1024 * 1024;
export const DEFAULT_CUA_SESSION_TIMEOUT_MS = 30_000 as const;
export const MIN_CUA_SESSION_TIMEOUT_MS = 1_000 as const;
export const MAX_CUA_SESSION_TIMEOUT_MS = 300_000 as const;
export const CUA_NORMALIZED_COORD_MAX = 1000 as const;
export const CUA_LIVE_OP_PREFIXES = ['browser', 'computer', 'cua', 'modelContext'] as const;

export const DEFAULT_CUA_DENIED_APPS = [
    '1password',
    'bitwarden',
    'keychain',
    'keepass',
    'keepassxc',
    'dashlane',
    'lastpass',
    'gnome-keyring',
    'kwallet',
    'bash',
    'sh',
    'zsh',
    'fish',
    'powershell',
    'pwsh',
    'cmd',
    'cmd.exe',
    'terminal',
    'iterm',
    'iterm2',
    'alacritty',
    'kitty',
    'wezterm'
] as const;

export interface CuaBoundsNorm {
    x: number;
    y: number;
    width: number;
    height: number;
}

export interface CuaAxNode {
    nodeId: string;
    role: string;
    name?: string | null;
    label?: string | null;
    title?: string | null;
    description?: string | null;
    value?: string | null;
    text?: string | null;
    interactive?: boolean;
    isSecure?: boolean;
    sensitive?: boolean;
    masked?: boolean;
    bounds?: CuaBoundsNorm | null;
    children?: CuaAxNode[];
    [key: string]: unknown;
}

export interface BrowserBranchConfig {
    cdpEndpoint: string;
    allowedHosts?: string[];
    modelContextEnabled?: boolean;
    allowScreenshots?: boolean;
    maxScreenshotBytes?: number;
    maxActionsPerSession?: number;
    allowSetOfMark?: boolean;
    requireApprovalForDestructive?: boolean;
    maskSensitiveFields?: boolean;
    sessionTimeoutMs?: number;
    trust?: string;
}

export interface ComputerBranchConfig {
    isolation?: CuaIsolationMode;
    driver?: ComputerDriverKind;
    allowLocalDesktop?: boolean;
    allowedApps: string[];
    deniedApps?: string[];
    sandboxEndpoint?: string | null;
    allowScreenshots?: boolean;
    maxScreenshotBytes?: number;
    maxActionsPerSession?: number;
    allowSetOfMark?: boolean;
    requireApprovalForDestructive?: boolean;
    maskSensitiveFields?: boolean;
    sessionTimeoutMs?: number;
    trust?: string;
}

export interface CuaCompiledMacroStep {
    index: number;
    op: string;
    requiresApproval: boolean;
    nodeId?: string;
    action?: string;
    url?: string;
    hotkey?: string;
    appId?: string;
    secretRef?: string;
    literalValue?: unknown;
    [key: string]: unknown;
}

export interface CuaCompiledMacro {
    macroId: string;
    kind: 'browser' | 'computer' | string;
    digestBlake3: string;
    trustTier: string;
    requiresApproval: boolean;
    cacheable: boolean;
    steps: CuaCompiledMacroStep[];
}

export interface CuaBrowserStatusSummary {
    enabled?: boolean;
    cdpEndpoint?: string | null;
    allowedHosts?: string[];
    modelContextEnabled?: boolean;
    allowScreenshots?: boolean;
    maskSensitiveFields?: boolean;
    maxScreenshotBytes?: number;
    maxActionsPerSession?: number;
    sessionTimeoutMs?: number;
    trust?: string;
    [key: string]: unknown;
}

export interface CuaComputerStatusSummary {
    enabled?: boolean;
    isolation?: CuaIsolationMode | string;
    driver?: ComputerDriverKind | string;
    allowLocalDesktop?: boolean;
    allowedApps?: string[];
    deniedAppsCount?: number;
    allowScreenshots?: boolean;
    maskSensitiveFields?: boolean;
    maxScreenshotBytes?: number;
    maxActionsPerSession?: number;
    sessionTimeoutMs?: number;
    trust?: string;
    [key: string]: unknown;
}

export interface CuaStatusResponse {
    gapVersion?: string;
    protocolVersion?: string;
    supportedBranchProtocols?: number;
    cuaSemanticFirst?: boolean;
    cuaProtocols?: BranchProtocol[] | string[];
    cuaModelContext?: boolean;
    cuaExecutionTierPriority?: boolean;
    cuaResponseCacheExcluded?: boolean;
    approvalProofV2?: boolean;
    zeroUnsafeGateway?: boolean;
    cacheable?: boolean;
    browser?: CuaBrowserStatusSummary | null;
    computer?: CuaComputerStatusSummary | null;
    enabled?: boolean;
    semanticFirst?: boolean;
    protocols?: string[];
    modelContext?: boolean;
    executionTierPriority?: boolean;
    responseCacheExcluded?: boolean;
    [key: string]: unknown;
}

export interface CuaActionGateInput {
    label?: string;
    hotkey?: string;
    branchId?: string;
    destructiveHint?: boolean;
    consequentialHint?: boolean;
    untrustedContent?: boolean;
    stateChanging?: boolean;
    externalEgress?: boolean;
    requireApprovalForDestructive?: boolean;
    approvalProof?: {
        approval_id?: string;
        approvalId?: string;
        decided_by?: string;
        decidedBy?: string;
        decided_at?: string | { seconds: number; nanos?: number };
        decidedAt?: string | { seconds: number; nanos?: number };
        signature?: string;
        version?: 'v1' | 'v2';
        domain?: string;
        tenant_id?: string;
        tenantId?: string;
        target_branch?: string;
        targetBranch?: string;
        [key: string]: unknown;
    } | null;
    idempotencyKey?: string | null;
    [key: string]: unknown;
}

export interface CuaActionGateResult {
    allowed: boolean;
    destructive: boolean;
    ruleOfTwoEscalation: boolean;
    taintedDataflow: boolean;
    requiresApproval: boolean;
    approvalId?: string | null;
    approvalVersion?: 'v1' | 'v2' | null;
    [key: string]: unknown;
}

const CUA_CONTROL_SCHEMES = ['ws://', 'wss://', 'http://', 'https://'] as const;
const CUA_VALID_ISOLATION_MODES: ReadonlySet<string> = new Set<CuaIsolationMode>([
    'sandboxed',
    'local_desktop'
]);
const CUA_VALID_DRIVERS: ReadonlySet<string> = new Set<ComputerDriverKind>([
    'sandboxed',
    'mac_os_ax',
    'linux_at_spi',
    'windows_uia'
]);

function hasControlOrWhitespace(raw: string): boolean {
    for (let i = 0; i < raw.length; i += 1) {
        const code = raw.charCodeAt(i);
        if (code < 0x20 || code === 0x7f || /\s/.test(raw[i])) {
            return true;
        }
    }
    return false;
}

function hasForbiddenCuaScheme(raw: string): boolean {
    const lower = raw.trim().toLowerCase();
    return CUA_FORBIDDEN_SCHEMES.some((scheme) => lower.startsWith(scheme));
}

function validateCuaControlUrl(fieldName: string, url: unknown): void {
    if (typeof url !== 'string') {
        throw new GapSdkError(`${fieldName} must be a string URL (CUA-003)`, {
            code: 'INVALID_ARGUMENT'
        });
    }
    const raw = url.trim();
    if (!raw || hasControlOrWhitespace(raw)) {
        throw new GapSdkError(`${fieldName} must be a non-empty URL without whitespace (CUA-003)`, {
            code: 'INVALID_ARGUMENT'
        });
    }
    if (hasForbiddenCuaScheme(raw)) {
        throw new GapSdkError(`${fieldName} uses a forbidden URL scheme (CUA-003)`, {
            code: 'INVALID_ARGUMENT'
        });
    }
    const lower = raw.toLowerCase();
    const matched = CUA_CONTROL_SCHEMES.find((scheme) => lower.startsWith(scheme));
    if (!matched) {
        throw new GapSdkError(`${fieldName} must use ws://, wss://, http://, or https:// (CUA-003)`, {
            code: 'INVALID_ARGUMENT'
        });
    }
    const rest = raw.slice(matched.length);
    if (!rest || rest.startsWith('/')) {
        throw new GapSdkError(`${fieldName} has a malformed URL authority (CUA-003)`, {
            code: 'INVALID_ARGUMENT'
        });
    }
    const authority = rest.split('/')[0].split('?')[0].split('#')[0];
    if (!authority || authority.includes('@')) {
        throw new GapSdkError(
            `${fieldName} must not contain empty authority or embedded credentials (CUA-003)`,
            { code: 'INVALID_ARGUMENT' }
        );
    }
}

function validateCuaBounds(
    prefix: string,
    opts: {
        allowScreenshots: unknown;
        maxScreenshotBytes: unknown;
        maxActionsPerSession: unknown;
        allowSetOfMark: unknown;
        requireApprovalForDestructive: unknown;
        maskSensitiveFields: unknown;
        sessionTimeoutMs: unknown;
        trust: unknown;
    }
): void {
    const boolChecks: Array<[string, unknown]> = [
        ['allowScreenshots', opts.allowScreenshots],
        ['allowSetOfMark', opts.allowSetOfMark],
        ['requireApprovalForDestructive', opts.requireApprovalForDestructive],
        ['maskSensitiveFields', opts.maskSensitiveFields]
    ];
    for (const [name, val] of boolChecks) {
        if (typeof val !== 'boolean') {
            throw new GapSdkError(`${prefix}.${name} must be a boolean`, {
                code: 'INVALID_ARGUMENT'
            });
        }
    }
    if (
        typeof opts.maxActionsPerSession !== 'number' ||
        !Number.isInteger(opts.maxActionsPerSession) ||
        opts.maxActionsPerSession < 1 ||
        opts.maxActionsPerSession > MAX_CUA_MAX_ACTIONS_PER_SESSION
    ) {
        throw new GapSdkError(
            `${prefix}.maxActionsPerSession must be in 1..=${MAX_CUA_MAX_ACTIONS_PER_SESSION}`,
            { code: 'INVALID_ARGUMENT' }
        );
    }
    if (
        typeof opts.maxScreenshotBytes !== 'number' ||
        !Number.isInteger(opts.maxScreenshotBytes) ||
        opts.maxScreenshotBytes < 1 ||
        opts.maxScreenshotBytes > MAX_CUA_MAX_SCREENSHOT_BYTES
    ) {
        throw new GapSdkError(
            `${prefix}.maxScreenshotBytes must be in 1..=${MAX_CUA_MAX_SCREENSHOT_BYTES}`,
            { code: 'INVALID_ARGUMENT' }
        );
    }
    if (
        typeof opts.sessionTimeoutMs !== 'number' ||
        !Number.isInteger(opts.sessionTimeoutMs) ||
        opts.sessionTimeoutMs < MIN_CUA_SESSION_TIMEOUT_MS ||
        opts.sessionTimeoutMs > MAX_CUA_SESSION_TIMEOUT_MS
    ) {
        throw new GapSdkError(
            `${prefix}.sessionTimeoutMs must be in ${MIN_CUA_SESSION_TIMEOUT_MS}..=${MAX_CUA_SESSION_TIMEOUT_MS}`,
            { code: 'INVALID_ARGUMENT' }
        );
    }
    if (opts.trust !== 'T2') {
        throw new GapSdkError(`${prefix}.trust must remain 'T2' for computer-use branches (CUA-002)`, {
            code: 'INVALID_ARGUMENT'
        });
    }
}

const CUA_DENIED_APP_SUFFIXES = [
    '.app',
    '.exe',
    '.bat',
    '.cmd',
    '.sh',
    '.com',
    '.lnk',
    '.desktop'
] as const;

const W3C_MODEL_CTX_WIRE_PREFIX = ['web', 'm', 'cp'].join('');

function normalizeAppToken(raw: string): string {
    const cleaned = raw.trim().toLowerCase().replace(/[/\\]+$/, '');
    const slashNormalized = cleaned.replace(/\\/g, '/');
    const parts = slashNormalized.split('/');
    let base = parts[parts.length - 1] ?? slashNormalized;
    let changed = true;
    while (changed) {
        changed = false;
        for (const suffix of CUA_DENIED_APP_SUFFIXES) {
            if (base.endsWith(suffix)) {
                base = base.slice(0, -suffix.length);
                changed = true;
                break;
            }
        }
    }
    return base;
}

function appMatchesDenied(raw: string, denied: Set<string>): string | null {
    const norm = normalizeAppToken(raw);
    if (denied.has(norm)) return norm;
    if (norm.endsWith('.exe')) {
        const stem = norm.slice(0, -4);
        if (denied.has(stem)) return stem;
    }
    return null;
}

/** Validates a `[branches.<name>]` config for `protocol = "browser"` (`CUA-001`..`CUA-007`). */
export function validateBrowserBranchConfig(cfg: BrowserBranchConfig): void {
    if (!cfg || typeof cfg !== 'object' || Array.isArray(cfg)) {
        throw new GapSdkError('browser branch config must be an object', {
            code: 'INVALID_ARGUMENT'
        });
    }
    const raw = cfg as unknown as Record<string, unknown>;
    const cdpEndpoint = cfg.cdpEndpoint ?? raw.cdp_endpoint;
    validateCuaControlUrl('browser.cdpEndpoint', cdpEndpoint);

    const allowedHosts = cfg.allowedHosts ?? raw.allowed_hosts ?? [];
    if (!Array.isArray(allowedHosts)) {
        throw new GapSdkError('browser.allowedHosts must be a list of host[:port] strings', {
            code: 'INVALID_ARGUMENT'
        });
    }
    for (let idx = 0; idx < allowedHosts.length; idx += 1) {
        const host = allowedHosts[idx];
        if (typeof host !== 'string') {
            throw new GapSdkError(`browser.allowedHosts[${idx}] must be a string`, {
                code: 'INVALID_ARGUMENT'
            });
        }
        const trimmed = host.trim();
        if (
            !trimmed ||
            hasControlOrWhitespace(trimmed) ||
            hasForbiddenCuaScheme(trimmed) ||
            trimmed.includes('://') ||
            trimmed.includes('@') ||
            trimmed.includes('/')
        ) {
            throw new GapSdkError(
                `browser.allowedHosts[${idx}] must be a clean host[:port] (CUA-003)`,
                { code: 'INVALID_ARGUMENT' }
            );
        }
    }

    const modelContextEnabled = cfg.modelContextEnabled ?? raw.model_context_enabled ?? true;
    if (typeof modelContextEnabled !== 'boolean') {
        throw new GapSdkError('browser.modelContextEnabled must be a boolean', {
            code: 'INVALID_ARGUMENT'
        });
    }

    validateCuaBounds('browser', {
        allowScreenshots: cfg.allowScreenshots ?? raw.allow_screenshots ?? false,
        maxScreenshotBytes:
            cfg.maxScreenshotBytes ?? raw.max_screenshot_bytes ?? DEFAULT_CUA_MAX_SCREENSHOT_BYTES,
        maxActionsPerSession:
            cfg.maxActionsPerSession ??
            raw.max_actions_per_session ??
            DEFAULT_CUA_MAX_ACTIONS_PER_SESSION,
        allowSetOfMark: cfg.allowSetOfMark ?? raw.allow_set_of_mark ?? false,
        requireApprovalForDestructive:
            cfg.requireApprovalForDestructive ?? raw.require_approval_for_destructive ?? true,
        maskSensitiveFields: cfg.maskSensitiveFields ?? raw.mask_sensitive_fields ?? true,
        sessionTimeoutMs:
            cfg.sessionTimeoutMs ?? raw.session_timeout_ms ?? DEFAULT_CUA_SESSION_TIMEOUT_MS,
        trust: cfg.trust ?? 'T2'
    });
}

/** Validates a `[branches.<name>]` config for `protocol = "computer"` (`CUA-001`..`CUA-010`). */
export function validateComputerBranchConfig(
    cfg: ComputerBranchConfig,
    profile: 'dev' | 'prod' | string = 'dev'
): void {
    if (!cfg || typeof cfg !== 'object' || Array.isArray(cfg)) {
        throw new GapSdkError('computer branch config must be an object', {
            code: 'INVALID_ARGUMENT'
        });
    }
    if (typeof profile !== 'string' || !profile.trim()) {
        throw new GapSdkError('profile must be a non-empty string', {
            code: 'INVALID_ARGUMENT'
        });
    }
    const raw = cfg as unknown as Record<string, unknown>;
    const profileNorm = profile.trim().toLowerCase();
    const isolation = cfg.isolation ?? 'sandboxed';
    const driver = cfg.driver ?? 'sandboxed';
    if (typeof isolation !== 'string' || !CUA_VALID_ISOLATION_MODES.has(isolation)) {
        throw new GapSdkError(`computer.isolation invalid: ${String(isolation)}`, {
            code: 'INVALID_ARGUMENT'
        });
    }
    if (typeof driver !== 'string' || !CUA_VALID_DRIVERS.has(driver)) {
        throw new GapSdkError(`computer.driver invalid: ${String(driver)}`, {
            code: 'INVALID_ARGUMENT'
        });
    }

    const allowLocalDesktop = cfg.allowLocalDesktop ?? raw.allow_local_desktop ?? false;
    if (typeof allowLocalDesktop !== 'boolean') {
        throw new GapSdkError('computer.allowLocalDesktop must be a boolean', {
            code: 'INVALID_ARGUMENT'
        });
    }
    if (
        (profileNorm === 'prod' || profileNorm === 'production') &&
        (isolation === 'local_desktop' || allowLocalDesktop)
    ) {
        throw new GapSdkError(
            'local_desktop and allowLocalDesktop are forbidden in prod profile (CUA-008)',
            { code: 'INVALID_ARGUMENT' }
        );
    }
    if (isolation === 'local_desktop' && !allowLocalDesktop) {
        throw new GapSdkError("isolation='local_desktop' requires allowLocalDesktop=true (CUA-008)", {
            code: 'INVALID_ARGUMENT'
        });
    }

    const allowedApps = cfg.allowedApps ?? raw.allowed_apps;
    if (!Array.isArray(allowedApps) || allowedApps.length === 0) {
        throw new GapSdkError('computer.allowedApps must be a non-empty list (CUA-008)', {
            code: 'INVALID_ARGUMENT'
        });
    }
    const deniedAppsRaw = cfg.deniedApps ?? raw.denied_apps;
    if (deniedAppsRaw !== undefined && !Array.isArray(deniedAppsRaw)) {
        throw new GapSdkError('computer.deniedApps must be a list of strings (CUA-008)', {
            code: 'INVALID_ARGUMENT'
        });
    }

    const effectiveDenied = new Set<string>(DEFAULT_CUA_DENIED_APPS);
    if (Array.isArray(deniedAppsRaw)) {
        for (let idx = 0; idx < deniedAppsRaw.length; idx += 1) {
            const entry = deniedAppsRaw[idx];
            if (typeof entry !== 'string') {
                throw new GapSdkError(`computer.deniedApps[${idx}] must be a string`, {
                    code: 'INVALID_ARGUMENT'
                });
            }
            const trimmed = entry.trim();
            if (!trimmed || hasControlOrWhitespace(trimmed)) {
                throw new GapSdkError(`computer.deniedApps[${idx}] must be a valid app name (CUA-008)`, {
                    code: 'INVALID_ARGUMENT'
                });
            }
            const norm = normalizeAppToken(trimmed);
            effectiveDenied.add(norm);
            if (norm.endsWith('.exe')) {
                effectiveDenied.add(norm.slice(0, -4));
            }
        }
    }

    for (let idx = 0; idx < allowedApps.length; idx += 1) {
        const entry = allowedApps[idx];
        if (typeof entry !== 'string') {
            throw new GapSdkError(`computer.allowedApps[${idx}] must be a string`, {
                code: 'INVALID_ARGUMENT'
            });
        }
        const trimmed = entry.trim();
        let hasCtrl = false;
        for (let c = 0; c < trimmed.length; c += 1) {
            const code = trimmed.charCodeAt(c);
            if (code < 0x20 || code === 0x7f) {
                hasCtrl = true;
                break;
            }
        }
        if (!trimmed || hasCtrl || trimmed.includes('..')) {
            throw new GapSdkError(
                `computer.allowedApps[${idx}] must be a clean app identifier (CUA-008)`,
                { code: 'INVALID_ARGUMENT' }
            );
        }
        const matched = appMatchesDenied(trimmed, effectiveDenied);
        if (matched !== null) {
            throw new GapSdkError(
                `computer.allowedApps[${idx}] application '${matched}' is denied by policy (CUA-008)`,
                { code: 'INVALID_ARGUMENT' }
            );
        }
    }

    const sandboxEndpoint = cfg.sandboxEndpoint ?? raw.sandbox_endpoint;
    if (sandboxEndpoint !== undefined && sandboxEndpoint !== null) {
        validateCuaControlUrl('computer.sandboxEndpoint', sandboxEndpoint);
    }

    validateCuaBounds('computer', {
        allowScreenshots: cfg.allowScreenshots ?? raw.allow_screenshots ?? false,
        maxScreenshotBytes:
            cfg.maxScreenshotBytes ?? raw.max_screenshot_bytes ?? DEFAULT_CUA_MAX_SCREENSHOT_BYTES,
        maxActionsPerSession:
            cfg.maxActionsPerSession ??
            raw.max_actions_per_session ??
            DEFAULT_CUA_MAX_ACTIONS_PER_SESSION,
        allowSetOfMark: cfg.allowSetOfMark ?? raw.allow_set_of_mark ?? false,
        requireApprovalForDestructive:
            cfg.requireApprovalForDestructive ?? raw.require_approval_for_destructive ?? true,
        maskSensitiveFields: cfg.maskSensitiveFields ?? raw.mask_sensitive_fields ?? true,
        sessionTimeoutMs:
            cfg.sessionTimeoutMs ?? raw.session_timeout_ms ?? DEFAULT_CUA_SESSION_TIMEOUT_MS,
        trust: cfg.trust ?? 'T2'
    });
}

/** Orders execution tier priority (`0..4`, lower is preferred semantic API, `CUA-015`). */
export function getExecutionTierPriority(protocolTag: string, opName: string): CuaExecutionTier {
    const op = String(opName ?? '').trim();
    const opLower = op.toLowerCase();
    const proto = String(protocolTag ?? '').trim().toLowerCase();
    if (op.endsWith('CaptureScreen')) {
        return 4;
    }
    if (opLower.startsWith(W3C_MODEL_CTX_WIRE_PREFIX)) {
        return 1;
    }
    if (
        proto === 'browser' &&
        (op.endsWith('ListTools') ||
            op.endsWith('CallTool') ||
            op.startsWith('browserModelContext') ||
            op.startsWith('modelContext'))
    ) {
        return 1;
    }
    if (proto === 'browser') {
        return 2;
    }
    if (proto === 'computer') {
        return 3;
    }
    return 0;
}

/** Evaluates HTTP `Permissions-Policy` header for `navigator.modelContext` (`tools`, `CUA-004`). */
export function isModelContextToolsPolicyAllowed(header?: string | null): boolean {
    if (header === undefined || header === null) {
        return true;
    }
    for (const directive of String(header).split(',')) {
        const trimmed = directive.trim();
        const eqIdx = trimmed.indexOf('=');
        if (eqIdx === -1) {
            if (trimmed.toLowerCase() === 'tools') {
                return false;
            }
            continue;
        }
        const key = trimmed.slice(0, eqIdx).trim().toLowerCase();
        if (key !== 'tools') continue;
        const val = trimmed.slice(eqIdx + 1).trim();
        if (val === '*') continue;
        if (val.startsWith('(') && val.endsWith(')')) {
            if (val.slice(1, -1).trim().length === 0) {
                return false;
            }
            continue;
        }
        return false;
    }
    return true;
}

/** Returns `true` when an operation is a live CUA action excluded from ResponseCache (`CUA-007`, `CUA-014`). */
export function isCuaLiveOperation(opName: string, protocolTag = ''): boolean {
    const proto = String(protocolTag ?? '').trim().toLowerCase();
    if (proto === 'browser' || proto === 'computer' || proto === 'cua') {
        return true;
    }
    const op = String(opName ?? '').trim();
    if (!op) return false;
    if (op.toLowerCase().startsWith(W3C_MODEL_CTX_WIRE_PREFIX)) {
        return true;
    }
    return CUA_LIVE_OP_PREFIXES.some((prefix) => op.startsWith(prefix));
}

// ── A2A v1.0 Types (CMP-020..CMP-029) ──

export interface A2aPart {
    text?: string;
    data?: Record<string, unknown>;
    mediaType?: string;
    metadata?: Record<string, unknown>;
    [key: string]: unknown;
}

export interface A2aMessage {
    messageId: string;
    contextId?: string;
    taskId?: string;
    role: string;
    parts: A2aPart[];
    metadata?: Record<string, unknown>;
    extensions?: string[];
    referenceTaskIds?: string[];
}

export interface A2aTaskStatus {
    state: string;
    message?: A2aMessage | null;
    timestamp?: string | null;
}

export interface A2aArtifact {
    artifactId: string;
    name?: string | null;
    description?: string | null;
    parts: A2aPart[];
    metadata?: Record<string, unknown>;
    extensions?: string[];
}

export interface A2aTask {
    id: string;
    contextId: string;
    status: A2aTaskStatus;
    artifacts: A2aArtifact[];
    history: A2aMessage[];
    metadata: Record<string, unknown>;
}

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
    [key: string]: unknown;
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
    defaultInputModes?: string[];
    defaultOutputModes?: string[];
    supportedInterfaces?: A2aSupportedInterface[];
    capabilities?: A2aCapabilities;
    skills?: A2aAgentSkill[];
    provider?: {
        organization?: string;
        url?: string;
    };
    jwksUri?: string;
    gapVersion?: string;
    signatures?: A2aAgentCardSignature[];
    [key: string]: unknown;
}

export interface A2aRequestOptions {
    headers?: Record<string, string>;
    extensions?: string[];
    version?: string;
    signal?: AbortSignal;
    skipAuthRedirect?: boolean;
}

export interface A2aTextMessageShortcut {
    text: string;
    messageId?: string;
    contextId?: string;
    taskId?: string;
    role?: string;
    metadata?: Record<string, unknown>;
}

export interface A2aGapqlMessageShortcut {
    gapql: string;
    variables?: Record<string, unknown>;
    messageId?: string;
    contextId?: string;
    taskId?: string;
    role?: string;
    metadata?: Record<string, unknown>;
}

export interface A2aSendMessageParams {
    message: A2aMessage | A2aTextMessageShortcut | A2aGapqlMessageShortcut;
    returnImmediately?: boolean;
    tenant?: string;
    metadata?: Record<string, unknown>;
}

export interface A2aSendMessageResult {
    task?: A2aTask;
    message?: A2aMessage;
    [key: string]: unknown;
}

export interface A2aListTasksOptions extends A2aRequestOptions {
    contextId?: string;
    pageSize?: number;
}

export interface A2aListTasksResult {
    tasks: A2aTask[];
    nextPageToken?: string;
    totalSize?: number;
}

const VALID_ENDPOINT_SCHEMES: ReadonlySet<string> = new Set<EndpointScheme>([
    'exec',
    'stdio',
    'unix',
    'npipe',
    'ssh',
    'lan+pqc',
    'https',
    'h3',
    'grpc'
]);

const FORBIDDEN_URI_CHARS = /[\s;|&$`<>(){}*?!~'"\\#]/;
const FORBIDDEN_PERCENT_SEQS = ['%00', '%0a', '%0d', '%2e', '%2f', '%5c'];
const LOCAL_IDENT_RE = /^[A-Za-z0-9._-]+$/;
const HOST_CHARS_RE = /^[A-Za-z0-9.-]{1,253}$/;
const DIGITS_RE = /^[0-9]+$/;

function isValidPortStr(raw: string): boolean {
    if (!raw || !DIGITS_RE.test(raw)) return false;
    const port = Number(raw);
    return Number.isInteger(port) && port >= 1 && port <= 65535;
}

const IPV4_QUAD_RE = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/;
const HEX16_RE = /^[0-9A-Fa-f]{1,4}$/;

function isValidIpv4Quad(token: string): boolean {
    const match = IPV4_QUAD_RE.exec(token);
    if (!match) return false;
    for (let i = 1; i <= 4; i += 1) {
        const octet = match[i];
        if (octet.length > 1 && octet.startsWith('0')) return false;
        const val = Number(octet);
        if (!Number.isInteger(val) || val < 0 || val > 255) return false;
    }
    return true;
}

function isValidIpv6Literal(raw: string): boolean {
    if (!raw || raw.includes('%') || /[^0-9A-Fa-f:.]/.test(raw) || raw.includes(':::')) {
        return false;
    }
    const parts = raw.split('::');
    if (parts.length > 2) return false;

    let tokens: string[];
    let hasTrailingSection = true;
    if (parts.length === 1) {
        if (raw.startsWith(':') || raw.endsWith(':')) return false;
        tokens = raw.split(':');
        if (tokens.some((tok) => tok.length === 0)) return false;
    } else {
        const [leftRaw, rightRaw] = parts;
        if (
            leftRaw.startsWith(':') ||
            leftRaw.endsWith(':') ||
            rightRaw.startsWith(':') ||
            rightRaw.endsWith(':')
        ) {
            return false;
        }
        const leftTokens = leftRaw ? leftRaw.split(':') : [];
        const rightTokens = rightRaw ? rightRaw.split(':') : [];
        if (leftTokens.some((tok) => tok.length === 0) || rightTokens.some((tok) => tok.length === 0)) {
            return false;
        }
        hasTrailingSection = rightTokens.length > 0;
        tokens = [...leftTokens, ...rightTokens];
    }

    let totalGroups = 0;
    for (let i = 0; i < tokens.length; i += 1) {
        const tok = tokens[i];
        const isVeryLast = i === tokens.length - 1 && hasTrailingSection;
        if (isVeryLast && isValidIpv4Quad(tok)) {
            totalGroups += 2;
        } else if (HEX16_RE.test(tok)) {
            totalGroups += 1;
        } else {
            return false;
        }
    }

    return parts.length === 2 ? totalGroups < 8 : totalGroups === 8;
}

function validateAuthority(authority: string): string | null {
    if (!authority) return 'missing host in URI authority';
    if (authority.startsWith('[')) {
        const closeIdx = authority.indexOf(']');
        if (closeIdx === -1) return 'unclosed bracketed IPv6 host';
        const inner = authority.slice(1, closeIdx);
        if (!isValidIpv6Literal(inner)) return 'invalid bracketed IPv6 address';
        const tail = authority.slice(closeIdx + 1);
        if (tail) {
            if (!tail.startsWith(':')) return 'unexpected trailing authority characters';
            if (!isValidPortStr(tail.slice(1))) return 'invalid port (expected 1..=65535)';
        }
        return null;
    }
    const colonIdx = authority.lastIndexOf(':');
    let host = authority;
    if (colonIdx !== -1) {
        host = authority.slice(0, colonIdx);
        const portStr = authority.slice(colonIdx + 1);
        if (host.includes(':')) return 'unbracketed IPv6 literal must be wrapped in `[...]`';
        if (!isValidPortStr(portStr)) return 'invalid port (expected 1..=65535)';
    }
    if (
        !host ||
        host.length > 253 ||
        host === '.' ||
        host.startsWith('-') ||
        host.startsWith('.') ||
        host.includes('..') ||
        !HOST_CHARS_RE.test(host)
    ) {
        return 'host must be a valid hostname or IPv4 literal without leading `-`';
    }
    return null;
}

/**
 * Client-side 9-scheme GAP `EndpointUri` validator (`OPS-052`).
 * Rejects whitespace, control chars, shell metacharacters, traversal, and `user:pass@`
 * without ever echoing the raw URI in returned `error` messages (`INV-15`).
 */
export function validateEndpointUri(raw: string): EndpointUriValidationResult {
    if (typeof raw !== 'string' || raw.length === 0) {
        return { valid: false, error: 'endpoint URI must not be empty' };
    }
    for (let i = 0; i < raw.length; i += 1) {
        const code = raw.charCodeAt(i);
        if (code <= 0x20 || code === 0x7f) {
            return {
                valid: false,
                error: 'contains whitespace, control characters, or forbidden shell metacharacters'
            };
        }
    }
    if (FORBIDDEN_URI_CHARS.test(raw)) {
        return {
            valid: false,
            error: 'contains whitespace, control characters, or forbidden shell metacharacters'
        };
    }
    if (raw.split('/').some((seg) => seg === '..')) {
        return { valid: false, error: 'path traversal `..` is forbidden' };
    }
    const low = raw.toLowerCase();
    for (const seq of FORBIDDEN_PERCENT_SEQS) {
        if (low.includes(seq)) {
            return {
                valid: false,
                error: 'percent-encoded traversal or control sequence is forbidden'
            };
        }
    }

    const sepIdx = raw.indexOf('://');
    if (sepIdx === -1) {
        return { valid: false, error: 'expected `<scheme>://<target>`' };
    }
    const schemeLower = raw.slice(0, sepIdx).toLowerCase();
    if (!VALID_ENDPOINT_SCHEMES.has(schemeLower)) {
        return {
            valid: false,
            error: 'unsupported scheme (expected exec, stdio, unix, npipe, ssh, lan+pqc, https, h3, or grpc)'
        };
    }
    const scheme = schemeLower as EndpointScheme;
    const rest = raw.slice(sepIdx + 3);
    if (!rest) {
        return { valid: false, error: 'endpoint target after `://` is empty' };
    }

    if (scheme === 'unix') {
        if (rest.includes('%')) {
            return { valid: false, error: 'percent-encoding is forbidden in local/ssh endpoint URIs' };
        }
        if (rest.includes('@')) {
            return { valid: false, error: 'userinfo is forbidden in unix:// URI' };
        }
        if (!rest.startsWith('/') || rest.length < 2 || rest.endsWith('/') || rest.includes('//')) {
            return {
                valid: false,
                error: 'unix:// URI requires an absolute normalized socket path (`unix:///path/to.sock`)'
            };
        }
        if (rest.split('/').slice(1).some((seg) => !seg || seg === '.' || seg.startsWith('-'))) {
            return { valid: false, error: 'unix:// socket path contains invalid `.` or leading-`-` segment' };
        }
        return { valid: true, scheme };
    }

    if (scheme === 'npipe') {
        if (rest.includes('%')) {
            return { valid: false, error: 'percent-encoding is forbidden in local/ssh endpoint URIs' };
        }
        if (rest.includes('@')) {
            return { valid: false, error: 'userinfo is forbidden in npipe:// URI' };
        }
        let name = rest;
        const prefixes = ['//./pipe/', './pipe/', '/pipe/', 'pipe/'];
        const matched = prefixes.find((p) => rest.startsWith(p));
        if (matched) {
            name = rest.slice(matched.length);
        } else {
            name = rest.replace(/^\/+/, '');
        }
        if (
            !name ||
            name.length > 128 ||
            name.startsWith('-') ||
            name === '.' ||
            name.includes('/') ||
            !LOCAL_IDENT_RE.test(name)
        ) {
            return {
                valid: false,
                error: 'npipe:// URI requires a valid pipe identifier (`npipe://./pipe/<name>`)'
            };
        }
        return { valid: true, scheme };
    }

    if (scheme === 'exec' || scheme === 'stdio') {
        if (rest.includes('%')) {
            return { valid: false, error: 'percent-encoding is forbidden in local/ssh endpoint URIs' };
        }
        if (rest.includes('@')) {
            return { valid: false, error: `userinfo is forbidden in ${scheme}:// URI` };
        }
        if (rest.startsWith('/')) {
            if (rest.length < 2 || rest.endsWith('/') || rest.includes('//')) {
                return { valid: false, error: 'executable path must be normalized and non-empty' };
            }
            if (rest.split('/').slice(1).some((seg) => !seg || seg === '.' || seg.startsWith('-'))) {
                return { valid: false, error: 'executable path contains invalid `.` or leading-`-` segment' };
            }
            return { valid: true, scheme };
        }
        const slashIdx = rest.indexOf('/');
        const target = slashIdx === -1 ? rest : rest.slice(0, slashIdx);
        const pathOpt = slashIdx === -1 ? null : rest.slice(slashIdx);
        if (!target || target === '.' || target.startsWith('-') || !LOCAL_IDENT_RE.test(target)) {
            return { valid: false, error: 'invalid exec/stdio target identifier' };
        }
        if (
            pathOpt !== null &&
            (pathOpt === '/' ||
                pathOpt.includes('//') ||
                pathOpt.split('/').slice(1).some((seg) => seg === '.' || seg.startsWith('-')))
        ) {
            return { valid: false, error: 'invalid exec/stdio subpath' };
        }
        return { valid: true, scheme };
    }

    if (scheme === 'ssh') {
        if (rest.includes('%')) {
            return { valid: false, error: 'percent-encoding is forbidden in local/ssh endpoint URIs' };
        }
        const slashIdx = rest.indexOf('/');
        const authority = slashIdx === -1 ? rest : rest.slice(0, slashIdx);
        const pathOpt = slashIdx === -1 ? null : rest.slice(slashIdx);
        let hostPort = authority;
        const atIdx = authority.indexOf('@');
        if (atIdx !== -1) {
            const userPart = authority.slice(0, atIdx);
            hostPort = authority.slice(atIdx + 1);
            if (hostPort.includes('@')) {
                return { valid: false, error: 'multiple `@` in ssh:// authority' };
            }
            if (userPart.includes(':')) {
                return { valid: false, error: 'embedded ssh password (`user:pass@`) is forbidden (INV-15)' };
            }
            if (
                !userPart ||
                userPart.length > 64 ||
                userPart.startsWith('-') ||
                !LOCAL_IDENT_RE.test(userPart)
            ) {
                return { valid: false, error: 'invalid ssh username' };
            }
        }
        const authErr = validateAuthority(hostPort);
        if (authErr) return { valid: false, error: authErr };
        if (
            pathOpt !== null &&
            (pathOpt.includes('//') ||
                pathOpt.split('/').slice(1).some((seg) => seg === '.' || seg.startsWith('-')))
        ) {
            return { valid: false, error: 'ssh:// path contains invalid `.` or leading-`-` segment' };
        }
        return { valid: true, scheme };
    }

    // Network schemes: lan+pqc, https, h3, grpc
    const slashIdx = rest.indexOf('/');
    const authority = slashIdx === -1 ? rest : rest.slice(0, slashIdx);
    if (authority.includes('@')) {
        return { valid: false, error: 'embedded userinfo is forbidden in endpoint URI (INV-15)' };
    }
    const authErr = validateAuthority(authority);
    if (authErr) return { valid: false, error: authErr };
    return { valid: true, scheme };
}

export class GapSdkError extends Error {
    readonly status?: number;
    readonly code?: string;
    readonly details?: unknown;

    constructor(message: string, opts?: { status?: number; code?: string; details?: unknown }) {
        super(message);
        this.name = 'GapSdkError';
        this.status = opts?.status;
        this.code = opts?.code;
        this.details = opts?.details;
    }
}

// ── Pure-JS FIPS 180-4 SHA-256 + WebCrypto SubtleCrypto ──

const SHA256_K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
]);

function rotr32(x: number, n: number): number {
    return (x >>> n) | (x << (32 - n));
}

function sha256HexBytes(bytes: Uint8Array): string {
    const paddedLen = Math.ceil((bytes.length + 9) / 64) * 64;
    const padded = new Uint8Array(paddedLen);
    padded.set(bytes, 0);
    padded[bytes.length] = 0x80;
    const view = new DataView(padded.buffer);
    const bitLen = bytes.length * 8;
    view.setUint32(paddedLen - 8, Math.floor(bitLen / 0x1_0000_0000), false);
    view.setUint32(paddedLen - 4, bitLen >>> 0, false);

    let h0 = 0x6a09e667;
    let h1 = 0xbb67ae85;
    let h2 = 0x3c6ef372;
    let h3 = 0xa54ff53a;
    let h4 = 0x510e527f;
    let h5 = 0x9b05688c;
    let h6 = 0x1f83d9ab;
    let h7 = 0x5be0cd19;

    const w = new Uint32Array(64);
    for (let offset = 0; offset < paddedLen; offset += 64) {
        for (let i = 0; i < 16; i += 1) {
            w[i] = view.getUint32(offset + i * 4, false);
        }
        for (let i = 16; i < 64; i += 1) {
            const s0 = rotr32(w[i - 15], 7) ^ rotr32(w[i - 15], 18) ^ (w[i - 15] >>> 3);
            const s1 = rotr32(w[i - 2], 17) ^ rotr32(w[i - 2], 19) ^ (w[i - 2] >>> 10);
            w[i] = (w[i - 16] + s0 + w[i - 7] + s1) | 0;
        }

        let a = h0;
        let b = h1;
        let c = h2;
        let d = h3;
        let e = h4;
        let f = h5;
        let g = h6;
        let h = h7;

        for (let i = 0; i < 64; i += 1) {
            const S1 = rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25);
            const ch = (e & f) ^ (~e & g);
            const temp1 = (h + S1 + ch + SHA256_K[i] + w[i]) | 0;
            const S0 = rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22);
            const maj = (a & b) ^ (a & c) ^ (b & c);
            const temp2 = (S0 + maj) | 0;

            h = g;
            g = f;
            f = e;
            e = (d + temp1) | 0;
            d = c;
            c = b;
            b = a;
            a = (temp1 + temp2) | 0;
        }

        h0 = (h0 + a) | 0;
        h1 = (h1 + b) | 0;
        h2 = (h2 + c) | 0;
        h3 = (h3 + d) | 0;
        h4 = (h4 + e) | 0;
        h5 = (h5 + f) | 0;
        h6 = (h6 + g) | 0;
        h7 = (h7 + h) | 0;
    }

    return [h0, h1, h2, h3, h4, h5, h6, h7]
        .map((word) => (word >>> 0).toString(16).padStart(8, '0'))
        .join('');
}

const UTF8_ENCODER = new TextEncoder();

/** Synchronous pure-JS FIPS 180-4 SHA-256 hex digest for APQ (`GQL-061`). */
export function computePersistedSha256(document: string): string {
    return sha256HexBytes(UTF8_ENCODER.encode(document));
}

/** Asynchronous WebCrypto `SubtleCrypto` SHA-256 hex digest with pure-JS fallback. */
export async function computePersistedSha256Async(document: string): Promise<string> {
    const bytes = new Uint8Array(UTF8_ENCODER.encode(document));
    const subtle = globalThis.crypto?.subtle;
    if (subtle) {
        const digest = await subtle.digest('SHA-256', bytes);
        return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
    }
    return sha256HexBytes(bytes);
}

/** Parses one SSE event block into `{ event, data, rawData }`. */
export function* parseSseBlock<TData = Record<string, unknown>>(
    rawBlock: string
): Generator<SseEventFrame<TData>, void, void> {
    const trimmed = rawBlock.trim();
    if (!trimmed) return;
    let eventName = 'message';
    const dataLines: string[] = [];
    for (const line of trimmed.split(/\r?\n/)) {
        if (line.startsWith(':')) continue;
        const colon = line.indexOf(':');
        const field = colon === -1 ? line : line.slice(0, colon);
        let value = colon === -1 ? '' : line.slice(colon + 1);
        if (value.startsWith(' ')) value = value.slice(1);
        if (field === 'event') eventName = value;
        else if (field === 'data') dataLines.push(value);
    }
    const rawData = dataLines.join('\n');
    let parsed: GraphqlResponse<TData> | null | undefined = undefined;
    if (rawData.length > 0) {
        try {
            parsed = JSON.parse(rawData) as GraphqlResponse<TData>;
        } catch {
            parsed = null;
        }
    }
    yield { event: eventName, data: parsed, rawData };
}

/** Losslessly decodes a `@format(as: COLUMNAR)` `{ columns, rows }` payload (`GQL-073`). */
export function decodeColumnar<T = Record<string, unknown>>(table: ColumnarTable | unknown): T[] {
    if (Array.isArray(table)) {
        return table as T[];
    }
    if (!table || typeof table !== 'object') {
        throw new GapSdkError('decodeColumnar expects a columnar table object', {
            code: 'INVALID_ARGUMENT'
        });
    }
    const obj = table as Partial<ColumnarTable>;
    if (!Array.isArray(obj.columns) || !obj.columns.every((c) => typeof c === 'string')) {
        throw new GapSdkError('columnar table.columns must be string[]', {
            code: 'INVALID_ARGUMENT'
        });
    }
    if (new Set(obj.columns).size !== obj.columns.length) {
        throw new GapSdkError('duplicate column name in columnar table', {
            code: 'INVALID_ARGUMENT'
        });
    }
    if (!Array.isArray(obj.rows)) {
        throw new GapSdkError('columnar table.rows must be unknown[][]', {
            code: 'INVALID_ARGUMENT'
        });
    }
    const columns = obj.columns;
    const width = columns.length;
    const out: T[] = [];
    for (let idx = 0; idx < obj.rows.length; idx += 1) {
        const row = obj.rows[idx];
        if (!Array.isArray(row) || row.length !== width) {
            throw new GapSdkError(`columnar row ${idx} width mismatch: expected ${width}`, {
                code: 'INVALID_ARGUMENT'
            });
        }
        const record: Record<string, unknown> = {};
        for (let colIdx = 0; colIdx < width; colIdx += 1) {
            record[columns[colIdx]] = row[colIdx];
        }
        out.push(record as T);
    }
    return out;
}

/** Extracts a concise error message from a `GraphqlResponse`. */
export function extractGraphqlErrorMessage(
    res: GraphqlResponse<unknown>,
    fallback = 'GraphQL request failed'
): string {
    const first = res.errors?.[0];
    if (!first) return fallback;
    return first.message || fallback;
}

/** Validates a `GraphqlResponse` and returns `res.data`, throwing `GapSdkError` on errors. */
export function unwrapGraphqlData<TData>(
    res: GraphqlResponse<TData>,
    fallback = 'GraphQL request failed'
): TData {
    if (res.errors?.length) {
        const first = res.errors[0];
        const ext = first.extensions ?? {};
        const status = typeof ext.httpStatus === 'number' ? ext.httpStatus : undefined;
        const code = typeof ext.code === 'string' ? ext.code : undefined;
        throw new GapSdkError(first.message || fallback, {
            status,
            code,
            details: res.errors
        });
    }
    if (res.data === undefined || res.data === null) {
        throw new GapSdkError(`${fallback}: missing data`);
    }
    return res.data;
}

function isPersistedQueryNotFound(res: GraphqlResponse<unknown>): boolean {
    if (!res.errors?.length) return false;
    return res.errors.some((err) => {
        const msg = (err.message || '').toLowerCase();
        const code = String(err.extensions?.code ?? '').toUpperCase();
        const gapCode = String(err.extensions?.gap_code ?? '').toUpperCase();
        return (
            msg.includes('persistedquerynotfound') ||
            code === 'PERSISTED_QUERY_NOT_FOUND' ||
            code === 'GAP_PERSISTED_OPERATION_NOT_FOUND' ||
            gapCode === 'GAP_PERSISTED_OPERATION_NOT_FOUND'
        );
    });
}

export class GapClient {
    readonly baseUrl: string;
    private readonly token?: string;
    private readonly getToken?: () => string | null;
    private readonly onUnauthorized?: () => void;
    private readonly defaultHeaders: Record<string, string>;
    private readonly fetchImpl: typeof fetch;
    private readonly persistedByHash = new Map<string, PersistedOperationEntry>();
    private readonly persistedByName = new Map<string, PersistedOperationEntry>();
    private rpcCounter = 0;
    private _lastTelemetry: FastPathTelemetry | null = null;

    get lastTelemetry(): FastPathTelemetry | null {
        return this._lastTelemetry;
    }

    constructor(options: GapClientOptions = {}) {
        this.baseUrl = (options.baseUrl ?? '').replace(/\/+$/, '');
        this.token = options.token;
        this.getToken = options.getToken;
        this.onUnauthorized = options.onUnauthorized;
        this.defaultHeaders = { ...(options.defaultHeaders ?? {}) };
        this.fetchImpl = options.fetchImpl ?? ((...args) => globalThis.fetch(...args));
    }

    private resolveToken(): string | null {
        if (this.getToken) {
            return this.getToken();
        }
        return this.token ?? null;
    }

    private buildHeaders(extra?: Record<string, string>): Record<string, string> {
        const headers: Record<string, string> = {
            ...this.defaultHeaders,
            ...(extra ?? {})
        };
        const activeToken = this.resolveToken();
        if (activeToken && !headers.authorization && !headers.Authorization) {
            headers.Authorization = `Bearer ${activeToken}`;
        }
        return headers;
    }

    private nextRpcId(): number {
        this.rpcCounter += 1;
        return this.rpcCounter;
    }

    private handleUnauthorized(status: number, skipAuthRedirect?: boolean): void {
        if (status === 401 && !skipAuthRedirect) {
            this.onUnauthorized?.();
        }
    }

    async execute<
        TData = Record<string, unknown>,
        TVariables extends Record<string, unknown> = Record<string, unknown>
    >(
        query: string,
        variables?: TVariables,
        options?: ExecuteOptions
    ): Promise<GraphqlResponse<TData>> {
        return this.postGraphql<TData>(
            {
                query,
                variables,
                operationName: options?.operationName,
                extensions: this.buildGapExtensions(options)
            },
            options
        );
    }

    registerPersistedOperation(document: string, name?: string): PersistedOperationEntry {
        const sha256Hash = computePersistedSha256(document);
        const entry: PersistedOperationEntry = { name, sha256Hash, document };
        this.persistedByHash.set(sha256Hash, entry);
        if (name) {
            this.persistedByName.set(name, entry);
        }
        return entry;
    }

    getPersistedOperation(nameOrHash: string): PersistedOperationEntry | undefined {
        return this.persistedByHash.get(nameOrHash) ?? this.persistedByName.get(nameOrHash);
    }

    async executePersisted<
        TData = Record<string, unknown>,
        TVariables extends Record<string, unknown> = Record<string, unknown>
    >(
        nameOrSha256: string,
        variables?: TVariables,
        options?: ExecuteOptions & { includeQueryOnMiss?: boolean }
    ): Promise<GraphqlResponse<TData>> {
        const local = this.getPersistedOperation(nameOrSha256);
        const sha256Hash = local?.sha256Hash ?? nameOrSha256;
        const baseExt = this.buildGapExtensions(options) ?? {};
        const ext = {
            ...baseExt,
            persistedQuery: { version: 1 as const, sha256Hash }
        };

        const allowRetry = Boolean(local && (options?.includeQueryOnMiss ?? true));
        const firstTry = await this.postGraphql<TData>(
            {
                variables,
                operationName: options?.operationName,
                extensions: ext
            },
            options,
            { allowErrorStatus: allowRetry }
        );

        if (allowRetry && local && isPersistedQueryNotFound(firstTry)) {
            return this.postGraphql<TData>(
                {
                    query: local.document,
                    variables,
                    operationName: options?.operationName,
                    extensions: ext
                },
                options
            );
        }
        return firstTry;
    }

    async *streamOperation<
        TData = Record<string, unknown>,
        TVariables extends Record<string, unknown> = Record<string, unknown>
    >(
        query: string,
        variables?: TVariables,
        options?: ExecuteOptions
    ): AsyncGenerator<SseEventFrame<TData>, void, void> {
        const res = await this.fetchImpl(`${this.baseUrl}/graphql/stream`, {
            method: 'POST',
            headers: this.buildHeaders({
                'Content-Type': 'application/json',
                Accept: 'text/event-stream',
                ...(options?.headers ?? {})
            }),
            body: JSON.stringify({
                query,
                variables,
                operationName: options?.operationName,
                extensions: this.buildGapExtensions(options)
            }),
            signal: options?.signal
        });

        this.handleUnauthorized(res.status, options?.skipAuthRedirect);
        this.captureTelemetry(res, options);

        if (!res.ok) {
            const body = await res.text().catch(() => '');
            throw new GapSdkError(`streamOperation HTTP ${res.status}: ${body}`, {
                status: res.status
            });
        }
        if (!res.body) {
            throw new GapSdkError('SSE response body missing');
        }

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';

        try {
            while (true) {
                const { value, done } = await reader.read();
                if (done) break;
                buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n');
                let sep = buffer.indexOf('\n\n');
                while (sep !== -1) {
                    const block = buffer.slice(0, sep);
                    buffer = buffer.slice(sep + 2);
                    for (const frame of parseSseBlock<TData>(block)) {
                        yield frame;
                    }
                    sep = buffer.indexOf('\n\n');
                }
            }
            buffer += decoder.decode();
            if (buffer.trim()) {
                for (const frame of parseSseBlock<TData>(buffer)) {
                    yield frame;
                }
            }
        } finally {
            await reader.cancel().catch(() => {});
            reader.releaseLock();
        }
    }

    /** Evaluates a non-generative System-1 decision batch via `Query.gap.decide` (`GQL-025`). */
    async decide(input: DecideInput, options?: ExecuteOptions): Promise<DecisionBatch> {
        for (const q of input?.questions ?? []) {
            if (String(q?.kind ?? '').toUpperCase() === 'NOUL') {
                validateNoulCriteria(q.criteria);
            }
        }
        const query = `query GapDecide($input: DecideInput!) {
  gap {
    decide(input: $input) {
      status
      model
      router
      inputTokens
      outputTokens
      warning
      answers {
        key
        kind
        choice
        score
        noul
        yes
        confidence
        probabilities { key probability }
      }
    }
  }
}`;
        if (!this.getPersistedOperation('GapDecide')) {
            this.registerPersistedOperation(query, 'GapDecide');
        }
        const res = await this.executePersisted<{ gap?: { decide?: DecisionBatch } }>(
            'GapDecide',
            { input },
            { ...options, operationName: 'GapDecide' }
        );
        const data = unwrapGraphqlData(res, 'Query.gap.decide failed');
        const batch = data.gap?.decide;
        if (!batch) {
            throw new GapSdkError('Query.gap.decide response missing data.gap.decide');
        }
        return batch;
    }

    /** Retrieves GAP v2.2.0 M21 Adaptive Engine diagnostics via federated `Query.engineStatus`. */
    async getEngineStatus(options?: ExecuteOptions): Promise<AdaptiveEngineStatusResponse> {
        const query = `query GapEngineStatus { engineStatus }`;
        if (!this.getPersistedOperation('GapEngineStatus')) {
            this.registerPersistedOperation(query, 'GapEngineStatus');
        }
        const res = await this.executePersisted<{
            engineStatus?: AdaptiveEngineStatusResponse;
            gap?: { engineStatus?: AdaptiveEngineStatusResponse };
        }>('GapEngineStatus', undefined, { ...options, operationName: 'GapEngineStatus' });
        const data = unwrapGraphqlData(res, 'Query.engineStatus failed');
        const status = data.engineStatus ?? data.gap?.engineStatus;
        if (status === undefined || status === null) {
            throw new GapSdkError('Query.engineStatus response missing data.engineStatus');
        }
        return status;
    }

    /** Retrieves GAP v2.2.0 M19..M23 CUA subsystem status via `Query.gap.cuaStatus`. */
    async getCuaStatus(options?: ExecuteOptions): Promise<CuaStatusResponse> {
        const query = `query GapCuaStatus { gap { cuaStatus } }`;
        if (!this.getPersistedOperation('GapCuaStatus')) {
            this.registerPersistedOperation(query, 'GapCuaStatus');
        }
        const res = await this.executePersisted<{ gap?: { cuaStatus?: CuaStatusResponse } }>(
            'GapCuaStatus',
            undefined,
            { ...options, operationName: 'GapCuaStatus' }
        );
        const data = unwrapGraphqlData(res, 'Query.gap.cuaStatus failed');
        if (!data.gap || data.gap.cuaStatus === undefined || data.gap.cuaStatus === null) {
            throw new GapSdkError('Query.gap.cuaStatus response missing data.gap.cuaStatus');
        }
        return data.gap.cuaStatus;
    }

    /** Retrieves GAP v2.2.0 A2A dual-tier runtime profile status (`Query.gap.a2aProfile`). */
    async getA2aProfile(options?: ExecuteOptions): Promise<A2aProfileStatus> {
        const query = `query GapA2aProfile { gap { a2aProfile { gapVersion runtimeProfile fleetIntrospectionEnabled requireMtlsOrIpc maxTrustTier maxEntries extensions } } }`;
        if (!this.getPersistedOperation('GapA2aProfile')) {
            this.registerPersistedOperation(query, 'GapA2aProfile');
        }
        const res = await this.executePersisted<{ gap?: { a2aProfile?: A2aProfileStatus } }>(
            'GapA2aProfile',
            undefined,
            { ...options, operationName: 'GapA2aProfile' }
        );
        const data = unwrapGraphqlData(res, 'Query.gap.a2aProfile failed');
        if (!data.gap?.a2aProfile) {
            throw new GapSdkError('Query.gap.a2aProfile response missing data.gap.a2aProfile');
        }
        return data.gap.a2aProfile;
    }

    /** Retrieves GAP v2.2.0 `gap-ngc-docs` status (`Query.gap.docsStatus`). */
    async getDocsStatus(options?: ExecuteOptions): Promise<DocsAdapterStatus> {
        const query = `query GapDocsStatus { gap { docsStatus { gapVersion adapterDocsEnabled configuredEnabled kind supportedKinds retrievalMode allowOfficeWriteDefault allowOfficeWrite unoBridgeSupported unoBridgeConfigured operations mutationOperations } } }`;
        if (!this.getPersistedOperation('GapDocsStatus')) {
            this.registerPersistedOperation(query, 'GapDocsStatus');
        }
        const res = await this.executePersisted<{ gap?: { docsStatus?: DocsAdapterStatus } }>(
            'GapDocsStatus',
            undefined,
            { ...options, operationName: 'GapDocsStatus' }
        );
        const data = unwrapGraphqlData(res, 'Query.gap.docsStatus failed');
        if (!data.gap?.docsStatus) {
            throw new GapSdkError('Query.gap.docsStatus response missing data.gap.docsStatus');
        }
        return data.gap.docsStatus;
    }

    /** Retrieves a validated `ArtifactRef` envelope for a job (`Query.gap.artifactRef`). */
    async getJobArtifactRef(jobId: string, options?: ExecuteOptions): Promise<ArtifactRef | null> {
        const query = `query GapArtifactRef($jobId: ID!) { gap { artifactRef(jobId: $jobId) { artifactId uri mimeType byteSize blake3Digest ttlSecs trustTier durationMs width height fps } } }`;
        if (!this.getPersistedOperation('GapArtifactRef')) {
            this.registerPersistedOperation(query, 'GapArtifactRef');
        }
        const res = await this.executePersisted<{ gap?: { artifactRef?: ArtifactRef | null } }>(
            'GapArtifactRef',
            { jobId },
            { ...options, operationName: 'GapArtifactRef' }
        );
        const data = unwrapGraphqlData(res, 'Query.gap.artifactRef failed');
        return data.gap?.artifactRef ?? null;
    }

    /** Evaluates an estimated job cost against `CostBudgetCap` (`Query.gap.checkCostBudget`). */
    async checkCostBudget(
        estimatedCostMicros: number,
        options?: ExecuteOptions
    ): Promise<CostBudgetCheckResult> {
        const query = `query GapCheckCostBudget($estimatedCostMicros: Int!) { gap { checkCostBudget(estimatedCostMicros: $estimatedCostMicros) { decision costMicros maxCostMicros requireApprovalAboveMicros requiresApproval } } }`;
        if (!this.getPersistedOperation('GapCheckCostBudget')) {
            this.registerPersistedOperation(query, 'GapCheckCostBudget');
        }
        const res = await this.executePersisted<{ gap?: { checkCostBudget?: CostBudgetCheckResult } }>(
            'GapCheckCostBudget',
            { estimatedCostMicros },
            { ...options, operationName: 'GapCheckCostBudget' }
        );
        const data = unwrapGraphqlData(res, 'Query.gap.checkCostBudget failed');
        if (!data.gap?.checkCostBudget) {
            throw new GapSdkError('Query.gap.checkCostBudget response missing data.gap.checkCostBudget');
        }
        return data.gap.checkCostBudget;
    }

    /** Resolves CUA execution tier priority (`0..4`) via `Query.gap.executionTier`. */
    async getExecutionTier(
        protocolTag: string,
        operation: string,
        options?: ExecuteOptions
    ): Promise<CuaExecutionTier> {
        const query = `query GapExecutionTier($protocolTag: String!, $operation: String!) {
  gap {
    executionTier(protocolTag: $protocolTag, operation: $operation)
  }
}`;
        if (!this.getPersistedOperation('GapExecutionTier')) {
            this.registerPersistedOperation(query, 'GapExecutionTier');
        }
        const res = await this.executePersisted<{
            gap?: {
                executionTier?:
                    | number
                    | { tier?: number; executionTier?: number }
                    | null;
            };
        }>(
            'GapExecutionTier',
            { protocolTag, operation },
            { ...options, operationName: 'GapExecutionTier' }
        );
        const data = unwrapGraphqlData(res, 'Query.gap.executionTier failed');
        const raw = data.gap?.executionTier;
        if (typeof raw === 'number' && Number.isFinite(raw)) {
            return raw as CuaExecutionTier;
        }
        if (raw && typeof raw === 'object') {
            if (typeof raw.executionTier === 'number' && Number.isFinite(raw.executionTier)) {
                return raw.executionTier as CuaExecutionTier;
            }
            if (typeof raw.tier === 'number' && Number.isFinite(raw.tier)) {
                return raw.tier as CuaExecutionTier;
            }
        }
        throw new GapSdkError('Query.gap.executionTier response missing numeric tier');
    }

    /** Masks sensitive AX nodes and wraps untrusted text in spotlight delimiters via `Query.gap.spotlightAxTree`. */
    async spotlightAxTree(
        snapshot: Record<string, unknown>,
        opts?: ExecuteOptions & {
            source?: string;
            maskSensitive?: boolean;
            includeSetOfMark?: boolean;
            permissionsPolicy?: string | null;
            previousSnapshot?: Record<string, unknown> | null;
        }
    ): Promise<Record<string, unknown>> {
        const query = `query GapSpotlightAxTree(
  $snapshot: JSON!
  $source: String
  $maskSensitive: Boolean
  $includeSetOfMark: Boolean
  $permissionsPolicy: String
  $previousSnapshot: JSON
) {
  gap {
    spotlightAxTree(
      snapshot: $snapshot
      source: $source
      maskSensitive: $maskSensitive
      includeSetOfMark: $includeSetOfMark
      permissionsPolicy: $permissionsPolicy
      previousSnapshot: $previousSnapshot
    )
  }
}`;
        if (!this.getPersistedOperation('GapSpotlightAxTree')) {
            this.registerPersistedOperation(query, 'GapSpotlightAxTree');
        }
        const variables: Record<string, unknown> = { snapshot };
        if (opts?.source !== undefined) variables.source = opts.source;
        if (opts?.maskSensitive !== undefined) variables.maskSensitive = opts.maskSensitive;
        if (opts?.includeSetOfMark !== undefined) {
            variables.includeSetOfMark = opts.includeSetOfMark;
        }
        if (opts?.permissionsPolicy !== undefined) {
            variables.permissionsPolicy = opts.permissionsPolicy;
        }
        if (opts?.previousSnapshot !== undefined) {
            variables.previousSnapshot = opts.previousSnapshot;
        }
        const res = await this.executePersisted<{
            gap?: { spotlightAxTree?: Record<string, unknown> };
        }>(
            'GapSpotlightAxTree',
            variables,
            { ...opts, operationName: 'GapSpotlightAxTree' }
        );
        const data = unwrapGraphqlData(res, 'Query.gap.spotlightAxTree failed');
        if (!data.gap?.spotlightAxTree) {
            throw new GapSdkError(
                'Query.gap.spotlightAxTree response missing data.gap.spotlightAxTree'
            );
        }
        return data.gap.spotlightAxTree;
    }

    /** Compiles a verified browser/computer action trace into a deterministic macro via `Mutation.gap.compileCuaMacro`. */
    async compileCuaMacro(
        kind: 'browser' | 'computer' | string | undefined,
        trace: Array<Record<string, unknown>>,
        options?: ExecuteOptions & {
            branchId?: string;
            macroId?: string;
            label?: string;
            hotkey?: string;
            destructiveHint?: boolean;
            consequentialHint?: boolean;
            stateChanging?: boolean;
            externalEgress?: boolean;
            idempotencyKey?: string;
            approvalProof?: Record<string, unknown>;
        }
    ): Promise<CuaCompiledMacro> {
        const query = `mutation GapCompileCuaMacro(
  $kind: String
  $branchId: ID
  $trace: [JSON!]!
  $macroId: ID
  $label: String
  $hotkey: String
  $destructiveHint: Boolean
  $consequentialHint: Boolean
  $stateChanging: Boolean
  $externalEgress: Boolean
  $idempotencyKey: String
  $approvalProof: JSON
) {
  gap {
    compileCuaMacro(
      kind: $kind
      branchId: $branchId
      trace: $trace
      macroId: $macroId
      label: $label
      hotkey: $hotkey
      destructiveHint: $destructiveHint
      consequentialHint: $consequentialHint
      stateChanging: $stateChanging
      externalEgress: $externalEgress
      idempotencyKey: $idempotencyKey
      approvalProof: $approvalProof
    )
  }
}`;
        if (!this.getPersistedOperation('GapCompileCuaMacro')) {
            this.registerPersistedOperation(query, 'GapCompileCuaMacro');
        }
        const {
            branchId,
            macroId,
            label,
            hotkey,
            destructiveHint,
            consequentialHint,
            stateChanging,
            externalEgress,
            idempotencyKey,
            approvalProof,
            ...execOpts
        } = options ?? {};
        const variables: Record<string, unknown> = { trace };
        if (kind !== undefined) variables.kind = kind;
        if (branchId !== undefined) variables.branchId = branchId;
        if (macroId !== undefined) variables.macroId = macroId;
        if (label !== undefined) variables.label = label;
        if (hotkey !== undefined) variables.hotkey = hotkey;
        if (destructiveHint !== undefined) variables.destructiveHint = destructiveHint;
        if (consequentialHint !== undefined) variables.consequentialHint = consequentialHint;
        if (stateChanging !== undefined) variables.stateChanging = stateChanging;
        if (externalEgress !== undefined) variables.externalEgress = externalEgress;
        if (idempotencyKey !== undefined) variables.idempotencyKey = idempotencyKey;
        if (approvalProof !== undefined) variables.approvalProof = approvalProof;
        const res = await this.executePersisted<{ gap?: { compileCuaMacro?: CuaCompiledMacro } }>(
            'GapCompileCuaMacro',
            variables,
            {
                ...execOpts,
                ...(idempotencyKey ? { idempotencyKey } : {}),
                operationName: 'GapCompileCuaMacro'
            }
        );
        const data = unwrapGraphqlData(res, 'Mutation.gap.compileCuaMacro failed');
        if (!data.gap?.compileCuaMacro) {
            throw new GapSdkError(
                'Mutation.gap.compileCuaMacro response missing data.gap.compileCuaMacro'
            );
        }
        return data.gap.compileCuaMacro;
    }

    /** Enforces CUA-006 ApprovalProof + IdempotencyKey and Rule-of-Two escalation via `Mutation.gap.evaluateCuaActionGate`. */
    async evaluateCuaActionGate(
        input: CuaActionGateInput,
        options?: ExecuteOptions
    ): Promise<CuaActionGateResult> {
        const query = `mutation GapEvaluateCuaActionGate($input: JSON!) {
  gap {
    evaluateCuaActionGate(input: $input)
  }
}`;
        if (!this.getPersistedOperation('GapEvaluateCuaActionGate')) {
            this.registerPersistedOperation(query, 'GapEvaluateCuaActionGate');
        }
        const idempotencyKey =
            options?.idempotencyKey ?? input.idempotencyKey ?? undefined;
        const res = await this.executePersisted<{
            gap?: { evaluateCuaActionGate?: CuaActionGateResult };
        }>(
            'GapEvaluateCuaActionGate',
            { input },
            {
                ...options,
                ...(idempotencyKey ? { idempotencyKey } : {}),
                operationName: 'GapEvaluateCuaActionGate'
            }
        );
        const data = unwrapGraphqlData(res, 'Mutation.gap.evaluateCuaActionGate failed');
        if (!data.gap?.evaluateCuaActionGate) {
            throw new GapSdkError(
                'Mutation.gap.evaluateCuaActionGate response missing data.gap.evaluateCuaActionGate'
            );
        }
        return data.gap.evaluateCuaActionGate;
    }

    /** Fetches the gateway A2A v1.0 `AgentCard` (`/.well-known/agent-card.json` or `/.well-known/agent.json`). */
    async agentCard(signal?: AbortSignal): Promise<A2aAgentCard> {
        const endpoints = ['/.well-known/agent-card.json', '/.well-known/agent.json'];
        let lastRes: Response | null = null;
        let lastText = '';

        for (let i = 0; i < endpoints.length; i += 1) {
            const res = await this.fetchImpl(`${this.baseUrl}${endpoints[i]}`, {
                headers: this.buildHeaders({ Accept: 'application/json' }),
                signal
            });
            lastRes = res;
            lastText = await res.text();
            if (res.status === 404 && i < endpoints.length - 1) {
                continue;
            }
            let parsed: A2aAgentCard;
            try {
                parsed = JSON.parse(lastText) as A2aAgentCard;
            } catch {
                throw new GapSdkError(`Invalid AgentCard JSON (HTTP ${res.status}): ${lastText}`, {
                    status: res.status
                });
            }
            if (!res.ok) {
                throw new GapSdkError(`AgentCard returned HTTP ${res.status}`, {
                    status: res.status,
                    details: parsed
                });
            }
            return parsed;
        }

        throw new GapSdkError(`AgentCard returned HTTP ${lastRes?.status ?? 404}: ${lastText}`, {
            status: lastRes?.status
        });
    }

    /** Sends an A2A v1.0 `SendMessage` request (`POST /a2a`, `CMP-021`). */
    async sendA2aMessage(
        params: A2aSendMessageParams,
        options?: A2aRequestOptions
    ): Promise<A2aSendMessageResult> {
        const msgInput = params.message;
        let normalizedMessage: A2aMessage;
        if ('parts' in msgInput) {
            normalizedMessage = msgInput;
        } else if ('gapql' in msgInput) {
            normalizedMessage = {
                messageId: msgInput.messageId ?? `msg-${this.nextRpcId()}`,
                contextId: msgInput.contextId,
                taskId: msgInput.taskId,
                role: msgInput.role ?? 'ROLE_USER',
                parts: [
                    {
                        data: {
                            gapql: msgInput.gapql,
                            ...(msgInput.variables ? { variables: msgInput.variables } : {})
                        },
                        mediaType: 'application/json'
                    }
                ],
                ...(msgInput.metadata ? { metadata: msgInput.metadata } : {})
            };
        } else {
            normalizedMessage = {
                messageId: msgInput.messageId ?? `msg-${this.nextRpcId()}`,
                contextId: msgInput.contextId,
                taskId: msgInput.taskId,
                role: msgInput.role ?? 'ROLE_USER',
                parts: [{ text: msgInput.text }],
                ...(msgInput.metadata ? { metadata: msgInput.metadata } : {})
            };
        }

        const rpcParams: Record<string, unknown> = {
            message: normalizedMessage
        };
        if (params.returnImmediately !== undefined) {
            rpcParams.configuration = { returnImmediately: params.returnImmediately };
        }
        if (params.tenant !== undefined) rpcParams.tenant = params.tenant;
        if (params.metadata !== undefined) rpcParams.metadata = params.metadata;

        return this.postA2a<A2aSendMessageResult>('SendMessage', rpcParams, options);
    }

    /** Retrieves an A2A task by `id` via `GetTask` (`POST /a2a`). */
    async getA2aTask(
        taskId: string,
        opts?: { historyLength?: number } & A2aRequestOptions
    ): Promise<A2aTask> {
        const params: Record<string, unknown> = { id: taskId };
        if (opts?.historyLength !== undefined) params.historyLength = opts.historyLength;
        return this.postA2a<A2aTask>('GetTask', params, opts);
    }

    /** Lists A2A tasks via `ListTasks` (`POST /a2a`). */
    async listA2aTasks(opts?: A2aListTasksOptions): Promise<A2aListTasksResult> {
        const params: Record<string, unknown> = {};
        if (opts?.contextId !== undefined) params.contextId = opts.contextId;
        if (opts?.pageSize !== undefined) params.pageSize = opts.pageSize;
        return this.postA2a<A2aListTasksResult>('ListTasks', params, opts);
    }

    /** Cancels an A2A task via `CancelTask` (`POST /a2a`). */
    async cancelA2aTask(taskId: string, options?: A2aRequestOptions): Promise<A2aTask> {
        return this.postA2a<A2aTask>('CancelTask', { id: taskId }, options);
    }

    /** Decodes a `@format(as: COLUMNAR)` payload (`GQL-073`). */
    decodeColumnar<T = Record<string, unknown>>(table: ColumnarTable | unknown): T[] {
        return decodeColumnar<T>(table);
    }

    private buildGapExtensions(options?: ExecuteOptions): Record<string, unknown> | undefined {
        const gap: Record<string, unknown> = {};
        if (options?.deadlineMs !== undefined) gap.deadlineMs = options.deadlineMs;
        if (options?.budget !== undefined) gap.budget = options.budget;
        if (options?.includeTokensEstimate !== undefined) {
            gap.includeTokensEstimate = options.includeTokensEstimate;
        }
        if (Object.keys(gap).length === 0) return undefined;
        return { gap };
    }

    private async postGraphql<TData>(
        payload: Record<string, unknown>,
        options?: ExecuteOptions,
        opts?: { allowErrorStatus?: boolean }
    ): Promise<GraphqlResponse<TData>> {
        const extraHeaders: Record<string, string> = {
            'Content-Type': 'application/json',
            Accept: 'application/graphql-response+json, application/json',
            ...(options?.headers ?? {})
        };
        if (options?.idempotencyKey) {
            extraHeaders['Idempotency-Key'] = options.idempotencyKey;
        }
        const res = await this.fetchImpl(`${this.baseUrl}/graphql`, {
            method: 'POST',
            headers: this.buildHeaders(extraHeaders),
            body: JSON.stringify(payload),
            signal: options?.signal
        });
        this.handleUnauthorized(res.status, options?.skipAuthRedirect);
        this.captureTelemetry(res, options);

        const text = await res.text();
        let parsed: GraphqlResponse<TData>;
        try {
            parsed = JSON.parse(text) as GraphqlResponse<TData>;
        } catch {
            throw new GapSdkError(`Invalid GraphQL JSON response (HTTP ${res.status}): ${text}`, {
                status: res.status
            });
        }
        if (!res.ok && !opts?.allowErrorStatus && !parsed.errors?.length) {
            throw new GapSdkError(`GraphQL request failed with HTTP ${res.status}`, {
                status: res.status,
                details: parsed
            });
        }
        return parsed;
    }

    private captureTelemetry(res: Response, options?: ExecuteOptions): void {
        const responseCache = res.headers?.get?.('x-gap-response-cache') ?? undefined;
        const fastPath = res.headers?.get?.('x-gap-fast-path') ?? undefined;
        const operationCache = res.headers?.get?.('x-gap-operation-cache') ?? undefined;
        if (responseCache || fastPath || operationCache) {
            const telemetry: FastPathTelemetry = {
                ...(responseCache ? { responseCache } : {}),
                ...(fastPath ? { fastPath } : {}),
                ...(operationCache ? { operationCache } : {})
            };
            this._lastTelemetry = telemetry;
            options?.onTelemetry?.(telemetry);
        }
    }

    private async postA2a<TResult>(
        method: string,
        params: Record<string, unknown>,
        options?: A2aRequestOptions
    ): Promise<TResult> {
        const headers: Record<string, string> = {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            'A2A-Version': options?.version ?? A2A_PROTOCOL_VERSION,
            ...(options?.headers ?? {})
        };
        if (options?.extensions?.length) {
            headers['A2A-Extensions'] = options.extensions.join(', ');
        }
        const res = await this.fetchImpl(`${this.baseUrl}/a2a`, {
            method: 'POST',
            headers: this.buildHeaders(headers),
            body: JSON.stringify({
                jsonrpc: '2.0',
                id: this.nextRpcId(),
                method,
                params
            }),
            signal: options?.signal
        });
        this.handleUnauthorized(res.status, options?.skipAuthRedirect);

        const text = await res.text();
        let envelope: {
            result?: TResult;
            error?: { code?: number; message?: string; data?: unknown };
        };
        try {
            envelope = JSON.parse(text);
        } catch {
            throw new GapSdkError(`Invalid A2A JSON response (HTTP ${res.status}): ${text}`, {
                status: res.status
            });
        }
        if (!res.ok || envelope.error) {
            const errData = envelope.error?.data as Record<string, unknown> | undefined;
            const gapCode =
                typeof errData?.code === 'string'
                    ? errData.code
                    : envelope.error?.code !== undefined
                      ? String(envelope.error.code)
                      : undefined;
            throw new GapSdkError(
                envelope.error?.message ?? `A2A call ${method} failed with HTTP ${res.status}`,
                {
                    status: res.status,
                    code: gapCode,
                    details: envelope.error ?? envelope
                }
            );
        }
        if (envelope.result === undefined) {
            throw new GapSdkError(`A2A response missing result for ${method}`, {
                status: res.status
            });
        }
        return envelope.result;
    }
}
