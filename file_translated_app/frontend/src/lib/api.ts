/**
 * Frontend API layer — Native GAP v2.2.0 (`POST /graphql` + `POST /graphql/stream`).
 *
 * Strictly native GAP v2.2.0, zero Node.js built-ins, zero query-string JWTs.
 * Only binary file upload/download/XLIFF/glossary-CSV transfers remain on HTTP streaming endpoints.
 */

import {
    API_BASE as GAP_API_BASE,
    callGapOperation,
    gapClient,
    streamGapSubscription
} from '$lib/gap-operations';

export const API_BASE = GAP_API_BASE;

export function getHeaders(isFormData: boolean = false): HeadersInit {
    const token = typeof localStorage !== 'undefined' ? localStorage.getItem('access_token') : null;
    const headers: Record<string, string> = {};
    if (token) {
        headers['Authorization'] = `Bearer ${token}`;
    }
    if (!isFormData) {
        headers['Content-Type'] = 'application/json';
    }
    return headers;
}

/** Wrapper around fetch for binary transfer endpoints that auto-handles 401 by logging out. */
export async function authFetch(url: string, init?: RequestInit): Promise<Response> {
    const res = await fetch(url, init);
    if (res.status === 401 && typeof window !== 'undefined' && typeof localStorage !== 'undefined') {
        localStorage.removeItem('access_token');
        localStorage.removeItem('cached_username');
        window.location.reload();
    }
    return res;
}

/** Parse RFC 5987 filename*=UTF-8''... or standard filename="..." from Content-Disposition. */
export function extractDispositionFilename(header: string | null, fallback: string): string {
    if (!header) return fallback;

    const rfc5987 = /filename\*\s*=\s*UTF-8''([^;\r\n]+)/i.exec(header);
    if (rfc5987 && rfc5987[1]) {
        try {
            const decoded = decodeURIComponent(rfc5987[1].trim().replace(/^["']|["']$/g, ''));
            if (decoded) return decoded;
        } catch {
            // Fall through to standard filename parameter
        }
    }

    const quoted = /filename\s*=\s*"([^"]+)"/i.exec(header);
    if (quoted && quoted[1]) {
        return quoted[1].trim();
    }

    const unquoted = /filename\s*=\s*([^;\r\n]+)/i.exec(header);
    if (unquoted && unquoted[1]) {
        const cleaned = unquoted[1].trim().replace(/^['"]|['"]$/g, '');
        if (cleaned) return cleaned;
    }

    return fallback;
}

// ── Auth & Wallet Auth (GraphQL `POST /graphql`) ──

export async function fetchMe(options?: { skipAuthRedirect?: boolean }) {
    try {
        return await callGapOperation<Record<string, any> | null>('Me', 'me', undefined, {
            allowNull: true,
            skipAuthRedirect: options?.skipAuthRedirect
        });
    } catch {
        return null;
    }
}

export async function updateUsername(username: string) {
    return await callGapOperation<Record<string, any>>('UpdateProfile', 'updateProfile', {
        username
    });
}

export async function logoutSession(): Promise<void> {
    try {
        await callGapOperation('Logout', 'logout', undefined, {
            allowNull: true,
            skipAuthRedirect: true
        });
    } catch {
        // Ignore logout network/session errors during client-side sign-out
    }
}

export async function walletChallenge(walletAddress: string) {
    return await callGapOperation<{ nonce: string; message: string; wallet_address?: string }>(
        'WalletChallenge',
        'walletChallenge',
        { walletAddress },
        { skipAuthRedirect: true }
    );
}

export async function walletVerify(
    walletAddress: string,
    signature: string,
    nonce: string,
    message: string = ''
) {
    const data = await callGapOperation<Record<string, any>>(
        'WalletVerify',
        'walletVerify',
        {
            walletAddress,
            signature,
            nonce,
            message
        },
        { skipAuthRedirect: true }
    );
    if (data?.access_token && typeof localStorage !== 'undefined') {
        localStorage.setItem('access_token', String(data.access_token));
    }
    return data;
}

export async function walletLink(
    walletAddress: string,
    signature: string,
    nonce: string,
    message: string = ''
) {
    return await callGapOperation<Record<string, any>>('WalletLink', 'walletLink', {
        walletAddress,
        signature,
        nonce,
        message
    });
}

// ── Billing (GraphQL `POST /graphql`) ──

export async function getBillingStatus() {
    try {
        return await callGapOperation<Record<string, any> | null>(
            'BillingStatus',
            'billingStatus',
            undefined,
            { allowNull: true }
        );
    } catch {
        return null;
    }
}

export async function getBillingHistory(limit?: number, offset?: number) {
    return await callGapOperation<any>('BillingHistory', 'billingHistory', {
        ...(limit !== undefined ? { limit } : {}),
        ...(offset !== undefined ? { offset } : {})
    });
}

export async function createPayment(plan: string) {
    return await callGapOperation<Record<string, any>>('CreatePayment', 'createPayment', { plan });
}

export async function confirmPayment(reference: string, txSignature: string) {
    return await callGapOperation<Record<string, any>>('ConfirmPayment', 'confirmPayment', {
        paymentId: reference,
        txSignature
    });
}

// ── Config & Reference Queries (GraphQL `POST /graphql`) ──

export async function fetchLanguages() {
    return await callGapOperation<any>('Languages', 'languages');
}

export async function fetchDomains() {
    return await callGapOperation<any>('Domains', 'domains');
}

export async function fetchModelRoutes() {
    return await callGapOperation<any>('ModelRoutes', 'modelRoutes');
}

// ── Binary Upload (Multipart HTTP streaming) ──

export async function uploadDocument(formData: FormData) {
    const res = await authFetch(`${API_BASE}/api/upload`, {
        method: 'POST',
        body: formData,
        headers: getHeaders(true)
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || data.error || `Upload failed (${res.status})`);
    if (data.error) throw new Error(data.error);
    return data;
}

// ── Glossary (GraphQL queries/mutations + Binary upload/export) ──

export async function fetchGlossary(
    domain: string,
    sourceLang?: string,
    targetLang?: string,
    search?: string
) {
    const data = await callGapOperation<any>('Glossary', 'glossary', {
        domain,
        ...(sourceLang ? { sourceLang } : {}),
        ...(targetLang ? { targetLang } : {}),
        ...(search ? { search } : {})
    });
    const rawTerms = Array.isArray(data) ? data : (data?.terms ?? []);
    const terms = rawTerms.map((t: Record<string, any>) => ({
        ...t,
        jp: t.jp ?? t.source_text ?? '',
        vi: t.vi ?? t.target_text ?? ''
    }));
    if (Array.isArray(data)) {
        return {
            source_lang: sourceLang || 'auto',
            target_lang: targetLang || 'en',
            terms
        };
    }
    return { ...data, terms };
}

export async function deleteGlossaryTerm(id: string) {
    await callGapOperation('DeleteGlossaryTerm', 'deleteGlossaryTerm', { termId: id }, { allowNull: true });
}

export async function uploadGlossary(formData: FormData) {
    const res = await authFetch(`${API_BASE}/api/glossary/upload`, {
        method: 'POST',
        body: formData,
        headers: getHeaders(true)
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || data.error || `Upload failed (${res.status})`);
    if (data.status !== 'success') throw new Error(data.detail || 'Upload failed');
    return data;
}

export function exportGlossaryCsvUrl(
    domain: string,
    sourceLang?: string,
    targetLang?: string
): string {
    const params = new URLSearchParams({ domain });
    if (sourceLang) params.set('source_lang', sourceLang);
    if (targetLang) params.set('target_lang', targetLang);
    return `${API_BASE}/api/glossary/export?${params.toString()}`;
}

// ── Translation Jobs (`POST /graphql` + `POST /graphql/stream`) ──

export async function fetchJobs(params?: { status?: string; limit?: number; offset?: number }) {
    return await callGapOperation<any>('Jobs', 'jobs', {
        ...(params?.status ? { status: params.status } : {}),
        ...(params?.limit !== undefined ? { limit: params.limit } : {}),
        ...(params?.offset !== undefined ? { offset: params.offset } : {})
    });
}

export async function fetchJob(jobId: string) {
    return await callGapOperation<any>('Job', 'job', { jobId });
}

function unwrapJobEventPayload(raw: unknown): Record<string, any> | null {
    if (!raw || typeof raw !== 'object') return null;
    const outer = raw as Record<string, any>;
    const root = outer.data && typeof outer.data === 'object' ? outer.data : outer;
    const evt = root.jobEvents !== undefined ? root.jobEvents : root;
    if (Array.isArray(evt)) {
        return { event: 'init', jobs: evt };
    }
    if (evt && typeof evt === 'object') {
        const obj = evt as Record<string, any>;
        const nestedData =
            obj.data && typeof obj.data === 'object' && !Array.isArray(obj.data)
                ? (obj.data as Record<string, any>)
                : {};
        const jobId = obj.job_id ?? obj.jobId ?? nestedData.id ?? obj.id;
        return {
            ...nestedData,
            ...obj,
            ...(jobId ? { id: nestedData.id ?? jobId, job_id: jobId } : {})
        };
    }
    return null;
}

/**
 * Subscribe to live job status updates over `POST /graphql/stream` (`gapClient.streamOperation`).
 * Authenticates via `Authorization: Bearer <token>` header ONLY (never query-string JWT).
 */
export function subscribeJobEvents(
    callbacks: {
        onInit: (jobs: any[]) => void;
        onProgress: (data: any) => void;
        onCompleted: (data: any) => void;
        onFailed: (data: any) => void;
        onQueued: (data: any) => void;
    },
    jobId?: string
): () => void {
    let abortController: AbortController | null = null;
    let isIntentionallyClosed = false;
    let reconnectTimer: ReturnType<typeof setTimeout> | undefined;

    if (typeof window === 'undefined' || typeof localStorage === 'undefined') {
        return () => {};
    }
    const token = localStorage.getItem('access_token');
    if (!token) return () => {};

    function dispatchFrame(eventName: string, rawData: unknown) {
        const payload = unwrapJobEventPayload(rawData);
        if (!payload) return;

        const kind = String(
            payload.event ??
                payload.event_type ??
                payload.type ??
                (eventName !== 'next' ? eventName : payload.status ?? '')
        ).toLowerCase();

        if (kind === 'init') {
            callbacks.onInit(Array.isArray(payload.jobs) ? payload.jobs : []);
            return;
        }

        const normalized = {
            ...payload,
            job_id: payload.job_id ?? payload.jobId ?? payload.id,
            id: payload.id ?? payload.job_id ?? payload.jobId
        };

        if (kind === 'completed' || kind === 'job.completed') {
            callbacks.onCompleted(normalized);
        } else if (kind === 'failed' || kind === 'job.failed' || kind === 'error') {
            callbacks.onFailed(normalized);
        } else if (kind === 'queued' || kind === 'job.queued' || kind === 'pending') {
            callbacks.onQueued(normalized);
        } else {
            callbacks.onProgress(normalized);
        }
    }

    async function connect() {
        if (isIntentionallyClosed) return;
        const activeToken =
            typeof localStorage !== 'undefined' ? localStorage.getItem('access_token') : null;
        if (!activeToken) return;

        abortController = new AbortController();
        try {
            const variables = jobId ? { jobId } : undefined;
            for await (const frame of streamGapSubscription<Record<string, unknown>>(
                'JobEvents',
                variables,
                { signal: abortController.signal }
            )) {
                if (isIntentionallyClosed) break;
                if (frame.event === 'complete') continue;
                dispatchFrame(frame.event, frame.data);
            }
            if (!isIntentionallyClosed) {
                reconnectTimer = setTimeout(connect, 3000);
            }
        } catch (err: unknown) {
            const isAbort =
                (err instanceof DOMException && err.name === 'AbortError') ||
                (typeof err === 'object' && err !== null && (err as { name?: string }).name === 'AbortError');
            if (!isIntentionallyClosed && !isAbort) {
                console.warn('GraphQL SSE stream closed or errored, reconnecting in 3s...', err);
                clearTimeout(reconnectTimer);
                reconnectTimer = setTimeout(connect, 3000);
            }
        }
    }

    void connect();

    return () => {
        isIntentionallyClosed = true;
        clearTimeout(reconnectTimer);
        if (abortController) {
            abortController.abort();
            abortController = null;
        }
    };
}

// ── Binary File Downloads & XLIFF Upload ──

export async function downloadJob(jobId: string) {
    const res = await authFetch(`${API_BASE}/api/download/${jobId}`, {
        headers: getHeaders()
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || err.error || 'Failed to download file');
    }

    const blob = await res.blob();
    const url = window.URL.createObjectURL(blob);
    const filename = extractDispositionFilename(
        res.headers.get('content-disposition'),
        `translated_${jobId}`
    );

    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
}

export async function downloadXliff(jobId: string) {
    const res = await authFetch(`${API_BASE}/api/download/${jobId}?xliff=true`, {
        headers: getHeaders()
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || err.error || 'Failed to download XLIFF');
    }

    const blob = await res.blob();
    const url = window.URL.createObjectURL(blob);
    const filename = extractDispositionFilename(
        res.headers.get('content-disposition'),
        `${jobId}.xlf`
    );

    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
}

export async function uploadXliff(jobId: string, file: File) {
    const fd = new FormData();
    fd.append('file', file);
    const res = await authFetch(`${API_BASE}/api/upload/${jobId}/xliff`, {
        method: 'POST',
        body: fd,
        headers: getHeaders(true)
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || data.error || `Upload failed (${res.status})`);
    if (data.error) throw new Error(data.error);
    return data;
}

export async function retryJob(
    jobId: string,
    opts?: {
        model?: string;
        visionModel?: string;
        visionLane?: string;
        layoutMode?: string;
        translateEmbeddedImages?: boolean | null;
        sourceLang?: string;
        targetLang?: string;
        domain?: string;
    }
) {
    return await callGapOperation<Record<string, any>>('RetryJob', 'retryJob', {
        jobId,
        ...(opts?.model ? { model: opts.model } : {}),
        ...(opts?.visionModel ? { visionModel: opts.visionModel } : {}),
        ...(opts?.visionLane ? { visionLane: opts.visionLane } : {}),
        ...(opts?.layoutMode ? { layoutMode: opts.layoutMode } : {}),
        ...(opts?.translateEmbeddedImages !== undefined
            ? { translateEmbeddedImages: opts.translateEmbeddedImages }
            : {}),
        ...(opts?.sourceLang ? { sourceLang: opts.sourceLang } : {}),
        ...(opts?.targetLang ? { targetLang: opts.targetLang } : {}),
        ...(opts?.domain ? { domain: opts.domain } : {})
    });
}

export async function deleteJob(jobId: string) {
    return await callGapOperation<Record<string, any>>(
        'DeleteJob',
        'deleteJob',
        { jobId },
        { allowNull: true }
    );
}

// ── API Key Management (GraphQL `POST /graphql`) ──

export interface ApiKeyInfo {
    id: string;
    name: string;
    key_prefix: string;
    scope: string;
    requests_count: number;
    requests_limit: number | null;
    pages_used: number;
    pages_limit: number | null;
    last_used: string | null;
    is_active: boolean;
    created_at: string;
}

export interface CreateKeyResponse {
    id: string;
    name: string;
    key: string;
    key_prefix: string;
    scope: string;
    message: string;
}

export async function createApiKey(
    name: string,
    scope: string = 'translate'
): Promise<CreateKeyResponse> {
    const res = await callGapOperation<Record<string, any>>('CreateApiKey', 'createApiKey', {
        name,
        scope
    });
    return {
        id: String(res.id ?? ''),
        name: String(res.name ?? name),
        key: String(res.key ?? ''),
        key_prefix: String(res.key_prefix ?? res.prefix ?? ''),
        scope: String(res.scope ?? scope),
        message: String(res.message ?? 'API key created')
    };
}

export async function listApiKeys(): Promise<ApiKeyInfo[]> {
    const res = await callGapOperation<Record<string, any>[] | { keys?: Record<string, any>[] }>(
        'ApiKeys',
        'apiKeys'
    );
    const items = Array.isArray(res) ? res : Array.isArray(res?.keys) ? res.keys : [];
    return items.map((k) => ({
        id: String(k.id ?? ''),
        name: String(k.name ?? ''),
        key_prefix: String(k.key_prefix ?? k.prefix ?? ''),
        scope: String(k.scope ?? 'read'),
        requests_count: Number(k.requests_count ?? 0),
        requests_limit: k.requests_limit ?? null,
        pages_used: Number(k.pages_used ?? 0),
        pages_limit: k.pages_limit ?? null,
        last_used: k.last_used ?? k.last_used_at ?? null,
        is_active: k.is_active !== undefined ? Boolean(k.is_active) : !Boolean(k.is_revoked),
        created_at: String(k.created_at ?? '')
    }));
}

export async function deleteApiKey(id: string): Promise<void> {
    await callGapOperation('RevokeApiKey', 'revokeApiKey', { keyId: id }, { allowNull: true });
}

// ── Admin Console (GraphQL `POST /graphql`) ──

export async function adminGetStats() {
    return await callGapOperation<Record<string, any>>('AdminStats', 'adminStats');
}

export async function adminListUsers(
    params: {
        page?: number;
        limit?: number;
        search?: string;
        plan?: string;
        role?: string;
        is_active?: boolean;
        isActive?: boolean;
    } = {}
) {
    const limit = params.limit ?? 50;
    const page = params.page ?? 1;
    const offset = Math.max(0, (page - 1) * limit);
    const isActiveVal = params.isActive !== undefined ? params.isActive : params.is_active;
    const res = await callGapOperation<any>('AdminUsers', 'adminUsers', {
        page,
        limit,
        offset,
        ...(params.search ? { search: params.search } : {}),
        ...(params.plan ? { plan: params.plan } : {}),
        ...(params.role ? { role: params.role } : {}),
        ...(isActiveVal !== undefined ? { isActive: isActiveVal } : {})
    });
    if (Array.isArray(res)) {
        return { users: res, total: res.length, page, limit, pages: 1 };
    }
    const users = Array.isArray(res?.users) ? res.users : [];
    const total = typeof res?.total === 'number' ? res.total : users.length;
    const resPage = typeof res?.page === 'number' ? res.page : page;
    const resLimit = typeof res?.limit === 'number' ? res.limit : limit;
    const pages = typeof res?.pages === 'number' ? res.pages : Math.max(1, Math.ceil(total / limit));
    return { ...res, users, total, page: resPage, limit: resLimit, pages };
}

export async function adminGetUser(userId: string) {
    return await callGapOperation<Record<string, any>>('AdminUser', 'adminUser', { userId });
}

export async function adminUpdateUser(userId: string, data: Record<string, any>) {
    const variables: Record<string, unknown> = { userId };
    if (data.role !== undefined) variables.role = data.role;
    if (data.plan !== undefined) variables.plan = data.plan;
    const pagesLimit = data.pagesLimit ?? data.pages_limit;
    if (pagesLimit !== undefined) variables.pagesLimit = pagesLimit;
    const isDisabled =
        data.isDisabled ??
        data.is_disabled ??
        (data.is_active !== undefined ? !data.is_active : undefined);
    if (isDisabled !== undefined) variables.isDisabled = isDisabled;

    return await callGapOperation<Record<string, any>>('AdminUpdateUser', 'adminUpdateUser', variables);
}

export async function adminDisableUser(userId: string, isActive: boolean) {
    return await callGapOperation<Record<string, any>>('AdminDisableUser', 'adminDisableUser', {
        userId,
        disabled: !isActive
    });
}

export async function adminListJobs(
    params: {
        page?: number;
        limit?: number;
        status?: string;
        owner_id?: string;
    } = {}
) {
    const limit = params.limit ?? 20;
    const page = params.page ?? 1;
    const offset = Math.max(0, (page - 1) * limit);
    const res = await callGapOperation<any>('AdminJobs', 'adminJobs', {
        page,
        limit,
        offset,
        ...(params.status ? { status: params.status } : {}),
        ...(params.owner_id ? { ownerId: params.owner_id } : {})
    });
    if (Array.isArray(res)) {
        return { jobs: res, total: res.length, page, pages: 1 };
    }
    const jobs = Array.isArray(res?.jobs) ? res.jobs : [];
    const total = typeof res?.total === 'number' ? res.total : jobs.length;
    const resPage = typeof res?.page === 'number' ? res.page : page;
    const pages = typeof res?.pages === 'number' ? res.pages : Math.max(1, Math.ceil(total / limit));
    return { ...res, jobs, total, page: resPage, pages };
}

export async function adminDeleteJob(jobId: string) {
    await callGapOperation('AdminDeleteJob', 'adminDeleteJob', { jobId }, { allowNull: true });
}

export async function adminGetRevenue(period: string = '30d') {
    return await callGapOperation<Record<string, any>>(
        'AdminBillingRevenue',
        'adminBillingRevenue',
        { period }
    );
}

export async function adminGetPayments(page: number = 1, limit: number = 50, status?: string) {
    const offset = Math.max(0, (page - 1) * limit);
    const res = await callGapOperation<any>('AdminBillingPayments', 'adminBillingPayments', {
        page,
        limit,
        offset,
        ...(status ? { status } : {})
    });
    if (Array.isArray(res)) {
        return { payments: res, total: res.length, page, pages: 1 };
    }
    const payments = Array.isArray(res?.payments) ? res.payments : [];
    const total = typeof res?.total === 'number' ? res.total : payments.length;
    const resPage = typeof res?.page === 'number' ? res.page : page;
    const pages = typeof res?.pages === 'number' ? res.pages : Math.max(1, Math.ceil(total / limit));
    return { ...res, payments, total, page: resPage, pages };
}

export async function adminGetHealth() {
    return await callGapOperation<Record<string, any>>('AdminSystemHealth', 'adminSystemHealth');
}

export async function adminGetConfig() {
    return await callGapOperation<Record<string, any>>('AdminSystemConfig', 'adminSystemConfig');
}

export async function adminUpdateConfig(data: Record<string, any>) {
    return await callGapOperation<Record<string, any>>(
        'AdminUpdateSystemConfig',
        'adminUpdateSystemConfig',
        { config: data }
    );
}

export { gapClient };
