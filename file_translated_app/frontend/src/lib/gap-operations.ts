/**
 * Canonical GAP v2.2.0 (Milestone M22+M23) GraphQL operations, APQ registry setup, and browser singleton.
 *
 * Strictly native GAP v2.2.0, zero Node.js built-ins, zero query-string tokens.
 */

import {
    GapClient,
    GapSdkError,
    decodeColumnar,
    unwrapGraphqlData,
    type AdaptiveEngineStatusResponse,
    type ColumnarTable,
    type CuaActionGateInput,
    type CuaActionGateResult,
    type CuaCompiledMacro,
    type CuaExecutionTier,
    type CuaStatusResponse,
    type DecideInput,
    type DecisionBatch,
    type ExecuteOptions,
    type SseEventFrame
} from '$lib/gap-client';

export const API_BASE = '';

export const GAP_OPERATIONS = {
    // ── System & Reference Queries ──
    Health: `query Health { health { status } }`,
    Languages: `query Languages {
  languages {
    languages {
      code
      name
      native_name
      flag
    }
    source
    target
  }
}`,
    Domains: `query Domains {
  domains {
    code
    name
    icon
  }
}`,
    ModelRoutes: `query ModelRoutes { modelRoutes }`,

    // ── Auth & Account ──
    Me: `query Me {
  me {
    id
    username
    wallet_address
    role
    plan
    pages_used_month
    pages_limit
    plan_expires_at
    is_active
    created_at
  }
}`,
    WalletChallenge: `mutation WalletChallenge($walletAddress: String!) {
  walletChallenge(walletAddress: $walletAddress) {
    nonce
    message
    expires_at
  }
}`,
    WalletVerify: `mutation WalletVerify($walletAddress: String!, $signature: String!, $message: String!, $nonce: String!) {
  walletVerify(walletAddress: $walletAddress, signature: $signature, message: $message, nonce: $nonce) {
    access_token
    token_type
    user {
      id
      username
      wallet_address
      role
      plan
      pages_used_month
      pages_limit
      plan_expires_at
      is_active
      created_at
    }
  }
}`,
    WalletLink: `mutation WalletLink($walletAddress: String!, $signature: String!, $message: String!, $nonce: String!) {
  walletLink(walletAddress: $walletAddress, signature: $signature, message: $message, nonce: $nonce) {
    id
    username
    wallet_address
    role
    plan
    pages_used_month
    pages_limit
    plan_expires_at
    is_active
    created_at
  }
}`,
    UpdateProfile: `mutation UpdateProfile($username: String!) {
  updateProfile(username: $username) {
    id
    username
    wallet_address
    role
    plan
    pages_used_month
    pages_limit
    plan_expires_at
    is_active
    created_at
  }
}`,
    Logout: `mutation Logout {
  logout {
    ok
    message
  }
}`,

    // ── API Keys ──
    ApiKeys: `query ApiKeys {
  apiKeys {
    id
    name
    prefix
    scope
    requests_count
    requests_limit
    pages_used
    pages_limit
    last_used_at
    is_revoked
    created_at
  }
}`,
    CreateApiKey: `mutation CreateApiKey($name: String!, $scope: String!) {
  createApiKey(name: $name, scope: $scope) {
    id
    name
    key
    prefix
    scope
    created_at
  }
}`,
    RevokeApiKey: `mutation RevokeApiKey($keyId: ID!) {
  revokeApiKey(keyId: $keyId) {
    ok
    deleted
    message
  }
}`,

    // ── Translation Jobs & Verifiable Receipts ──
    Jobs: `query Jobs($status: String, $limit: Int, $offset: Int) {
  jobs(status: $status, limit: $limit, offset: $offset) {
    id
    filename
    file_type
    status
    progress
    progress_message
    error_message
    segments_count
    output_path
    xliff_path
    export_xliff
    xliff_version
    no_translate
    duration_seconds
    source_lang
    target_lang
    domain
    gap_receipt_id
    created_at
    updated_at
  }
}`,
    Job: `query Job($jobId: ID!) {
  job(jobId: $jobId) {
    id
    filename
    file_type
    status
    progress
    progress_message
    error_message
    segments_count
    output_path
    xliff_path
    export_xliff
    xliff_version
    no_translate
    duration_seconds
    source_lang
    target_lang
    domain
    gap_receipt_id
    created_at
    updated_at
  }
}`,
    JobAttempts: `query JobAttempts($jobId: ID!) {
  jobAttempts(jobId: $jobId) {
    attempt
    phase
    success
    error_message
    duration_seconds
    created_at
  }
}`,
    JobReceipt: `query JobReceipt($jobId: ID!) {
  jobReceipt(jobId: $jobId)
}`,
    VerifyReceipt: `mutation VerifyReceipt($receipt: JSON!, $publicKeyHex: String, $requireAnchor: Boolean) {
  verifyReceipt(receipt: $receipt, publicKeyHex: $publicKeyHex, requireAnchor: $requireAnchor) {
    valid
    receipt_id
    decision
    audit_seq
    proof_suites
    pqc_present
    pqc_verified
    anchor_verified
    error
  }
}`,
    RetryJob: `mutation RetryJob($jobId: ID!, $model: String, $visionModel: String, $visionLane: String, $layoutMode: String, $translateEmbeddedImages: Boolean, $sourceLang: String, $targetLang: String, $domain: String) {
  retryJob(jobId: $jobId, model: $model, visionModel: $visionModel, visionLane: $visionLane, layoutMode: $layoutMode, translateEmbeddedImages: $translateEmbeddedImages, sourceLang: $sourceLang, targetLang: $targetLang, domain: $domain) {
    id
    filename
    file_type
    status
    progress
    progress_message
    error_message
    segments_count
    source_lang
    target_lang
    domain
    model
    vision_model
    vision_lane
    layout_mode
    translate_embedded_images
    created_at
    updated_at
  }
}`,
    DeleteJob: `mutation DeleteJob($jobId: ID!) {
  deleteJob(jobId: $jobId) {
    ok
    deleted
    message
  }
}`,

    // ── Bilingual Segments (`@format(as: COLUMNAR)`) ──
    JobSegmentsColumnar: `query JobSegmentsColumnar($jobId: ID!, $status: String, $limit: Int, $offset: Int) {
  jobSegments(jobId: $jobId, status: $status, limit: $limit, offset: $offset) @format(as: COLUMNAR) {
    index
    source
    target
    edited
    confidence
    status
    location
  }
}`,
    UpdateSegment: `mutation UpdateSegment($jobId: ID!, $index: Int!, $translated: String!, $status: String) {
  updateSegment(jobId: $jobId, index: $index, translated: $translated, status: $status) {
    id
    job_id
    index
    source
    target
    edited
    confidence
    status
    location
    created_at
  }
}`,
    ApproveAllSegments: `mutation ApproveAllSegments($jobId: ID!) {
  approveAllSegments(jobId: $jobId) {
    ok
    approved
    message
  }
}`,

    // ── Glossary ──
    Glossary: `query Glossary($sourceLang: String, $targetLang: String, $domain: String, $search: String) {
  glossary(sourceLang: $sourceLang, targetLang: $targetLang, domain: $domain, search: $search) {
    id
    source_lang
    target_lang
    domain
    source_text
    target_text
    context
    created_at
  }
}`,
    DeleteGlossaryTerm: `mutation DeleteGlossaryTerm($termId: ID!) {
  deleteGlossaryTerm(termId: $termId) {
    ok
    deleted
    message
  }
}`,

    // ── Billing ──
    BillingStatus: `query BillingStatus {
  billingStatus {
    plan
    pages_used
    pages_limit
    plan_expires_at
    solana_network
  }
}`,
    BillingHistory: `query BillingHistory($limit: Int, $offset: Int) {
  billingHistory(limit: $limit, offset: $offset) {
    id
    owner_id
    plan
    amount_usdc
    tx_signature
    status
    created_at
  }
}`,
    CreatePayment: `mutation CreatePayment($plan: String!) {
  createPayment(plan: $plan) {
    reference
    amount_usdc
    token_mint
    recipient
    rpc_url
    plan
  }
}`,
    ConfirmPayment: `mutation ConfirmPayment($paymentId: ID!, $txSignature: String!) {
  confirmPayment(paymentId: $paymentId, txSignature: $txSignature) {
    id
    owner_id
    plan
    amount_usdc
    tx_signature
    status
    created_at
  }
}`,

    // ── Admin Console ──
    AdminStats: `query AdminStats { adminStats }`,
    AdminUsers: `query AdminUsers($search: String, $role: String, $plan: String, $isActive: Boolean, $page: Int, $limit: Int, $offset: Int) {
  adminUsers(search: $search, role: $role, plan: $plan, isActive: $isActive, page: $page, limit: $limit, offset: $offset) {
    users {
      id
      username
      wallet_address
      role
      plan
      pages_used_month
      pages_limit
      is_active
      created_at
    }
    total
    page
    limit
    pages
  }
}`,
    AdminUser: `query AdminUser($userId: ID!) {
  adminUser(userId: $userId) {
    id
    username
    wallet_address
    role
    plan
    pages_used_month
    pages_limit
    plan_expires_at
    is_active
    created_at
  }
}`,
    AdminUpdateUser: `mutation AdminUpdateUser($userId: ID!, $role: String, $plan: String, $pagesLimit: Int, $isDisabled: Boolean) {
  adminUpdateUser(userId: $userId, role: $role, plan: $plan, pagesLimit: $pagesLimit, isDisabled: $isDisabled) {
    id
    username
    wallet_address
    role
    plan
    pages_used_month
    pages_limit
    plan_expires_at
    is_active
    created_at
  }
}`,
    AdminDisableUser: `mutation AdminDisableUser($userId: ID!, $disabled: Boolean!) {
  adminDisableUser(userId: $userId, disabled: $disabled) {
    id
    username
    wallet_address
    role
    plan
    pages_used_month
    pages_limit
    plan_expires_at
    is_active
    created_at
  }
}`,
    AdminJobs: `query AdminJobs($status: String, $ownerId: String, $page: Int, $limit: Int, $offset: Int) {
  adminJobs(status: $status, ownerId: $ownerId, page: $page, limit: $limit, offset: $offset) {
    jobs {
      id
      filename
      file_type
      status
      progress
      progress_message
      error_message
      segments_count
      duration_seconds
      source_lang
      target_lang
      domain
      gap_receipt_id
      created_at
      updated_at
    }
    total
    page
    limit
    pages
  }
}`,
    AdminJob: `query AdminJob($jobId: ID!) {
  adminJob(jobId: $jobId) {
    id
    filename
    file_type
    status
    progress
    progress_message
    error_message
    segments_count
    output_path
    xliff_path
    export_xliff
    xliff_version
    no_translate
    duration_seconds
    source_lang
    target_lang
    domain
    gap_receipt_id
    created_at
    updated_at
  }
}`,
    AdminDeleteJob: `mutation AdminDeleteJob($jobId: ID!) {
  adminDeleteJob(jobId: $jobId) {
    ok
    deleted
    message
  }
}`,
    AdminBillingRevenue: `query AdminBillingRevenue($period: String) {
  adminBillingRevenue(period: $period)
}`,
    AdminBillingPayments: `query AdminBillingPayments($status: String, $page: Int, $limit: Int, $offset: Int) {
  adminBillingPayments(status: $status, page: $page, limit: $limit, offset: $offset) {
    payments {
      id
      owner_id
      plan
      amount_usdc
      tx_signature
      status
      created_at
    }
    total
    page
    limit
    pages
  }
}`,
    AdminSystemHealth: `query AdminSystemHealth { adminSystemHealth }`,
    AdminSystemConfig: `query AdminSystemConfig { adminSystemConfig }`,
    AdminUpdateSystemConfig: `mutation AdminUpdateSystemConfig($config: JSON!) {
  adminUpdateSystemConfig(config: $config)
}`,

    // ── System-1 Decision Engine (`Query.gap.decide`) ──
    GapDecide: `query GapDecide($input: DecideInput!) {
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
}`,

    // ── M21 Adaptive Engine Diagnostics (`GAP v2.2.0`, `OPT-001`..`OPT-016`) ──
    GapEngineStatus: `query GapEngineStatus { engineStatus }`,

    // ── Computer-Use & Browser Automation Primitives (`GAP v2.2.0`, Milestone M19/M20/M21/M22/M23) ──
    GapCuaStatus: `query GapCuaStatus { gap { cuaStatus } }`,
    GapExecutionTier: `query GapExecutionTier($protocolTag: String!, $operation: String!) {
  gap {
    executionTier(protocolTag: $protocolTag, operation: $operation)
  }
}`,
    GapSpotlightAxTree: `query GapSpotlightAxTree(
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
}`,
    GapCompileCuaMacro: `mutation GapCompileCuaMacro(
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
}`,
    GapEvaluateCuaActionGate: `mutation GapEvaluateCuaActionGate($input: JSON!) {
  gap {
    evaluateCuaActionGate(input: $input)
  }
}`,

    // ── GraphQL Subscriptions (`POST /graphql/stream`) ──
    JobEvents: `subscription JobEvents($jobId: ID) {
  jobEvents(jobId: $jobId) {
    job_id
    event_type
    status
    progress
    message
    data
  }
}`,
    GapTaskEvents: `subscription GapTaskEvents($taskId: ID!, $fromSeq: Int) {
  gapTaskEvents(taskId: $taskId, fromSeq: $fromSeq)
}`
} as const;

export type GapOperationName = keyof typeof GAP_OPERATIONS;

export function registerInfiTransOperations(client: GapClient): Record<GapOperationName, string> {
    const hashes = {} as Record<GapOperationName, string>;
    for (const [name, document] of Object.entries(GAP_OPERATIONS) as Array<[GapOperationName, string]>) {
        const entry = client.registerPersistedOperation(document, name);
        hashes[name] = entry.sha256Hash;
    }
    return hashes;
}

export function createBrowserGapClient(): GapClient {
    const client = new GapClient({
        baseUrl: API_BASE,
        getToken: () => {
            if (typeof window === 'undefined' || typeof localStorage === 'undefined') {
                return null;
            }
            return localStorage.getItem('access_token');
        },
        onUnauthorized: () => {
            if (typeof window !== 'undefined' && typeof localStorage !== 'undefined') {
                localStorage.removeItem('access_token');
                localStorage.removeItem('cached_username');
                window.location.reload();
            }
        }
    });
    registerInfiTransOperations(client);
    return client;
}

export const gapClient = createBrowserGapClient();
export const GAP_OPERATION_HASHES = registerInfiTransOperations(gapClient);

/**
 * Executes a registered GAP persisted GraphQL operation (`POST /graphql`)
 * and extracts the single top-level field value from `data`.
 */
export async function callGapOperation<TResult = unknown>(
    operation: GapOperationName,
    rootField: string,
    variables?: Record<string, unknown>,
    options?: ExecuteOptions & { allowNull?: boolean }
): Promise<TResult> {
    const res = await gapClient.executePersisted<Record<string, TResult>>(
        operation,
        variables,
        { ...options, operationName: operation }
    );
    const data = unwrapGraphqlData(res, `GAP operation ${operation} failed`);
    const value = data[rootField];
    if (value === undefined && !options?.allowNull) {
        throw new GapSdkError(`GAP operation ${operation} missing data.${rootField}`, {
            details: data
        });
    }
    return value as TResult;
}

export interface JobSegmentRow {
    index: number;
    source?: string;
    source_text?: string;
    target?: string | null;
    target_text?: string | null;
    edited?: string | null;
    confidence?: number;
    confidence_score?: number;
    status?: string;
    location?: string | null;
    [key: string]: unknown;
}

export interface JobSegmentsQueryResult {
    segments: JobSegmentRow[];
    isColumnar: boolean;
    columnCount: number;
    rowCount: number;
    total?: number;
}

/**
 * Fetches bilingual job segments over `POST /graphql` requesting `@format(as: COLUMNAR)`
 * and decodes columnar tables cleanly back into typed row objects.
 */
export async function fetchJobSegmentsColumnar(
    jobId: string,
    opts?: { status?: string; limit?: number; offset?: number; signal?: AbortSignal }
): Promise<JobSegmentsQueryResult> {
    const variables: Record<string, unknown> = { jobId };
    if (opts?.status) variables.status = opts.status;
    if (opts?.limit !== undefined) variables.limit = opts.limit;
    if (opts?.offset !== undefined) variables.offset = opts.offset;

    const raw = await callGapOperation<
        ColumnarTable | JobSegmentRow[] | { segments?: ColumnarTable | JobSegmentRow[]; total?: number }
    >('JobSegmentsColumnar', 'jobSegments', variables, {
        signal: opts?.signal,
        allowNull: true
    });

    if (Array.isArray(raw)) {
        return {
            segments: raw,
            isColumnar: false,
            columnCount: 0,
            rowCount: raw.length,
            total: raw.length
        };
    }

    if (raw && typeof raw === 'object') {
        const maybeCol = raw as ColumnarTable;
        if (Array.isArray(maybeCol.columns) && Array.isArray(maybeCol.rows)) {
            const segments = decodeColumnar<JobSegmentRow>(maybeCol);
            return {
                segments,
                isColumnar: true,
                columnCount: maybeCol.columns.length,
                rowCount: segments.length,
                total: segments.length
            };
        }

        const nested = raw as { segments?: ColumnarTable | JobSegmentRow[]; total?: number };
        if (Array.isArray(nested.segments)) {
            return {
                segments: nested.segments,
                isColumnar: false,
                columnCount: 0,
                rowCount: nested.segments.length,
                total: nested.total ?? nested.segments.length
            };
        }
        if (
            nested.segments &&
            typeof nested.segments === 'object' &&
            Array.isArray((nested.segments as ColumnarTable).columns) &&
            Array.isArray((nested.segments as ColumnarTable).rows)
        ) {
            const col = nested.segments as ColumnarTable;
            const segments = decodeColumnar<JobSegmentRow>(col);
            return {
                segments,
                isColumnar: true,
                columnCount: col.columns.length,
                rowCount: segments.length,
                total: nested.total ?? segments.length
            };
        }
    }

    return { segments: [], isColumnar: false, columnCount: 0, rowCount: 0, total: 0 };
}

/**
 * Evaluates a non-generative System-1 decision via `Query.gap.decide` (`outputTokens == 0`).
 */
export async function evaluateGapDecide(
    input: DecideInput,
    options?: ExecuteOptions
): Promise<DecisionBatch> {
    return gapClient.decide(input, options);
}

/** Retrieves GAP v2.2.0 M21 Adaptive Engine diagnostics (`Query.gap.engineStatus`). */
export async function fetchEngineStatus(
    options?: ExecuteOptions
): Promise<AdaptiveEngineStatusResponse> {
    return gapClient.getEngineStatus(options);
}

/** Retrieves GAP v2.2.0 M19..M23 CUA subsystem status (`Query.gap.cuaStatus`). */
export async function fetchCuaStatus(options?: ExecuteOptions): Promise<CuaStatusResponse> {
    return gapClient.getCuaStatus(options);
}

/** Resolves CUA execution tier priority (`0..4`) via `Query.gap.executionTier`. */
export async function resolveExecutionTier(
    protocolTag: string,
    operation: string,
    options?: ExecuteOptions
): Promise<CuaExecutionTier> {
    return gapClient.getExecutionTier(protocolTag, operation, options);
}

/** Masks sensitive AX nodes and wraps untrusted text in spotlight delimiters (`Query.gap.spotlightAxTree`). */
export async function spotlightCuaAxTree(
    snapshot: Record<string, unknown>,
    opts?: ExecuteOptions & {
        source?: string;
        maskSensitive?: boolean;
        includeSetOfMark?: boolean;
        permissionsPolicy?: string | null;
        previousSnapshot?: Record<string, unknown> | null;
    }
): Promise<Record<string, unknown>> {
    return gapClient.spotlightAxTree(snapshot, opts);
}

/** Compiles a verified browser/computer action trace into a deterministic macro (`Mutation.gap.compileCuaMacro`). */
export async function compileCuaMacro(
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
    return gapClient.compileCuaMacro(kind, trace, options);
}

/** Enforces CUA-006 ApprovalProof + IdempotencyKey and Rule-of-Two escalation (`Mutation.gap.evaluateCuaActionGate`). */
export async function evaluateCuaActionGate(
    input: CuaActionGateInput,
    options?: ExecuteOptions
): Promise<CuaActionGateResult> {
    return gapClient.evaluateCuaActionGate(input, options);
}

/**
 * Streams live GraphQL subscription events over `POST /graphql/stream` (`Authorization: Bearer`).
 */
export function streamGapSubscription<TData = Record<string, unknown>>(
    operation: 'JobEvents' | 'GapTaskEvents',
    variables?: Record<string, unknown>,
    options?: ExecuteOptions
): AsyncGenerator<SseEventFrame<TData>, void, void> {
    return gapClient.streamOperation<TData>(GAP_OPERATIONS[operation], variables, {
        ...options,
        operationName: operation
    });
}
