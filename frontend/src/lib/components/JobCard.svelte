<script lang="ts">
    import * as m from '$lib/paraglide/messages';
    import { showToast } from '$lib/stores/toast';
    import { downloadJob, downloadXliff, uploadXliff, retryJob, deleteJob } from '$lib/api';
    import {
        fetchJobReceipt,
        verifyJobReceipt,
        getPrimaryReceiptProof,
        inspectReceiptProofs,
        downloadReceiptJsonLd,
        type GapExecutionReceipt,
        type GapVerificationResult
    } from '$lib/gap';
    import { createEventDispatcher } from 'svelte';
    import IconSpinner from '$lib/components/icons/IconSpinner.svelte';
    import IconDownload from '$lib/components/icons/IconDownload.svelte';
    import IconEdit from '$lib/components/icons/IconEdit.svelte';
    import IconFileText from '$lib/components/icons/IconFileText.svelte';
    import IconUpload from '$lib/components/icons/IconUpload.svelte';
    import IconCheckCircle from '$lib/components/icons/IconCheckCircle.svelte';
    import IconAlertTriangle from '$lib/components/icons/IconAlertTriangle.svelte';
    import IconFile from '$lib/components/icons/IconFile.svelte';

    export let job: any;

    const dispatch = createEventDispatcher();

    // ── Phases pipeline ──
    const VISUAL_FORMATS = ['pdf', 'png', 'jpg', 'jpeg', 'webp', 'tiff', 'tif'];
    const PHASES = [
        'queued',
        'extracting',
        'importing',
        'translating',
        'scoring',
        'exporting',
        'reconstructing',
        'verifying',
        'completed'
    ];
    const PHASE_LABELS: Record<string, string> = {
        queued: 'queued',
        extracting: 'extracting',
        importing: 'importing',
        translating: 'translating',
        scoring: 'scoring',
        exporting: 'exporting',
        reconstructing: 'reconstructing',
        verifying: 'verifying',
        completed: 'completed'
    };

    $: getStatusText = () => {
        const s = job.status;
        if (s === 'queued') return m.job_queued();
        if (s === 'extracting') return m.job_extracting();
        if (s === 'importing') return 'Importing';
        if (s === 'translating') return m.job_translating();
        if (s === 'scoring') return 'Scoring';
        if (s === 'exporting') return 'Exporting';
        if (s === 'reconstructing') return m.job_reconstructing();
        if (s === 'verifying') return 'Verifying';
        if (s === 'completed') return m.job_completed();
        if (s === 'failed') return m.job_failed();
        return PHASE_LABELS[s] || s;
    };

    $: progressPercent = (() => {
        const s = job.status;
        if (s === 'queued') return 5;
        if (s === 'extracting') return 18;
        if (s === 'importing') return 25;
        if (s === 'translating') return 30 + Math.floor((job.progress || 0) * 45);
        if (s === 'scoring') return 78;
        if (s === 'exporting') return 84;
        if (s === 'reconstructing') return 90;
        if (s === 'verifying') return 96;
        if (s === 'completed') return 100;
        if (s === 'failed') return 100;
        return 0;
    })();

    $: currentPhaseIndex = PHASES.indexOf(job.status === 'failed' ? 'queued' : job.status);

    $: completionInfo = (() => {
        if (job.status !== 'completed') return '';
        const segs = job.segments_count || 0;
        const dur = job.duration_seconds ? job.duration_seconds.toFixed(1) : '0';
        return `${segs} segments, ${dur}s`;
    })();

    $: progressMessage = (() => {
        if (job.status === 'completed') return completionInfo;
        if (job.status === 'failed') return job.error_message || 'Error';
        return job.progress_message || `${job.status}...`;
    })();

    $: isVisualFormat = VISUAL_FORMATS.includes((job.file_type || '').toLowerCase());
    $: canRetry = [
        'failed',
        'completed',
        'extracting',
        'importing',
        'translating',
        'scoring',
        'exporting',
        'reconstructing',
        'verifying'
    ].includes(job.status);
    $: canDownload = job.status === 'completed' && !job.no_translate;
    $: canReview = job.status === 'completed' && !job.no_translate && !isVisualFormat;
    $: canViewReceipt = job.status === 'completed';
    $: hasMainActions = canDownload || canReview;
    $: hasXliff = Boolean(job.xliff_path || job.has_xliff);
    $: canUploadXliff = hasXliff && !isVisualFormat;

    let fileInput: HTMLInputElement;

    async function handleDownload() {
        try {
            await downloadJob(job.id);
        } catch (e: any) {
            showToast(e?.message || 'Download failed', 'error');
        }
    }

    async function handleDownloadXliff() {
        try {
            await downloadXliff(job.id);
        } catch (e: any) {
            showToast(e?.message || 'Download failed', 'error');
        }
    }

    // ── Retry state ──
    let retrying = false;

    async function handleRetry() {
        if (retrying) return; // Prevent double-click spam
        retrying = true;
        try {
            await retryJob(job.id);
            dispatch('retry', job.id);
        } catch (err: any) {
            showToast('Retry failed: ' + err.message, 'error');
        } finally {
            retrying = false;
        }
    }

    // ── Remove state (2-step confirmation) ──
    let removeStep: 0 | 1 | 2 = 0;
    let removing = false;

    function startRemove() { removeStep = 1; }
    function cancelRemove() { removeStep = 0; }
    function confirmStep2() { removeStep = 2; }

    async function handleRemoveConfirmed() {
        if (removing) return; // Prevent double-click spam
        removing = true;
        try {
            await deleteJob(job.id);
            dispatch('remove', job.id);
        } catch (err: any) {
            showToast('Delete failed: ' + err.message, 'error');
            removeStep = 0;
        } finally {
            removing = false;
        }
    }

    async function handleXliffUpload(e: Event) {
        const target = e.target as HTMLInputElement;
        if (!target.files?.length) return;
        try {
            await uploadXliff(job.id, target.files[0]);
            showToast('XLIFF imported and document reconstructed successfully.', 'success');
            dispatch('retry', job.id);
        } catch (err: any) {
            showToast('XLIFF upload failed: ' + err.message, 'error');
        } finally {
            target.value = '';
        }
    }

    // ── GAP W3C VC v2.0 Execution Receipt state ──
    let receiptOpen = false;
    let receiptLoading = false;
    let receiptVerifying = false;
    let receiptError: string | null = null;
    let verifyError: string | null = null;
    let receipt: GapExecutionReceipt | null = null;
    let verification: GapVerificationResult | null = null;
    let loadedReceiptJobId: string | null = null;
    let copiedReceiptField: string | null = null;

    $: if (loadedReceiptJobId !== null && (job.id !== loadedReceiptJobId || job.status !== 'completed')) {
        receipt = null;
        verification = null;
        receiptError = null;
        verifyError = null;
        loadedReceiptJobId = null;
        if (job.status !== 'completed') {
            receiptOpen = false;
        }
    }

    $: primaryProof = getPrimaryReceiptProof(receipt);
    $: proofInfo = inspectReceiptProofs(receipt);
    $: proofSuites = verification?.proof_suites?.length ? verification.proof_suites : proofInfo.proof_suites;
    $: hasClassicalProof = Boolean(verification?.classical_present ?? proofInfo.classical_present);
    $: hasPqcProof = Boolean(verification?.pqc_present || proofInfo.pqc_present);
    $: pqcVerified = Boolean(verification?.pqc_verified);

    async function runReceiptVerification(targetReceipt: GapExecutionReceipt | null = receipt) {
        if (!targetReceipt || receiptVerifying) return;
        receiptVerifying = true;
        verifyError = null;
        try {
            verification = await verifyJobReceipt(targetReceipt);
        } catch (err: any) {
            verification = null;
            verifyError = err?.message || 'Receipt verification failed';
        } finally {
            receiptVerifying = false;
        }
    }

    async function loadAndVerifyReceipt(forceReload = false) {
        if (receiptLoading) return;
        if (!forceReload && receipt && loadedReceiptJobId === job.id) {
            return;
        }
        receiptLoading = true;
        receiptError = null;
        verifyError = null;
        verification = null;
        try {
            const fetched = await fetchJobReceipt(job.id);
            receipt = fetched;
            loadedReceiptJobId = job.id;
            await runReceiptVerification(fetched);
        } catch (err: any) {
            receiptError = err?.message || 'Failed to load VC receipt';
        } finally {
            receiptLoading = false;
        }
    }

    async function toggleReceipt() {
        receiptOpen = !receiptOpen;
        if (receiptOpen && (!receipt || loadedReceiptJobId !== job.id)) {
            await loadAndVerifyReceipt();
        }
    }

    function truncateDigest(val: string | null | undefined, head = 12, tail = 8): string {
        if (!val) return '—';
        if (val.length <= head + tail + 3) return val;
        return `${val.slice(0, head)}…${val.slice(-tail)}`;
    }

    async function copyReceiptValue(field: string, value: string | null | undefined) {
        if (!value) return;
        try {
            await navigator.clipboard.writeText(value);
            copiedReceiptField = field;
            setTimeout(() => {
                if (copiedReceiptField === field) copiedReceiptField = null;
            }, 1800);
        } catch {
            showToast('Failed to copy to clipboard', 'error');
        }
    }

    function handleDownloadReceipt() {
        if (!receipt) return;
        try {
            downloadReceiptJsonLd(receipt, job.filename || job.id);
        } catch (err: any) {
            showToast(err?.message || 'Failed to download VC receipt', 'error');
        }
    }
</script>

<div class="job-card" class:completed={job.status === 'completed'} class:failed={job.status === 'failed'}>
    <!-- Header: Filename + Status Badge -->
    <div class="job-header">
        <div class="job-header-left">
            <div class="job-icon" class:icon-done={job.status === 'completed'} class:icon-fail={job.status === 'failed'}>
                {#if job.status === 'completed'}
                    <IconCheckCircle size={22} color="var(--success)" />
                {:else if job.status === 'failed'}
                    <IconAlertTriangle size={22} color="var(--danger)" />
                {:else}
                    <IconFile size={22} color="var(--accent)" />
                {/if}
            </div>
            <div>
                <div class="job-filename">{job.filename}</div>
                <div class="job-meta">
                    {(job.source_lang || 'auto').toUpperCase()} → {(job.target_lang || 'en').toUpperCase()} | 
                    {job.created_at ? new Date(job.created_at).toLocaleTimeString() : ''}
                </div>
            </div>
        </div>
        <div class="status-badge status-{job.status}">
            {getStatusText()}
        </div>
    </div>

    <!-- Phase Steps Pipeline -->
    {#if job.status !== 'failed'}
        <div class="phase-steps">
            {#each PHASES as phase, i}
                <div
                    class="phase-step"
                    class:done={i < currentPhaseIndex}
                    class:active={i === currentPhaseIndex}
                ></div>
            {/each}
        </div>
        <div class="phase-labels">
            {#each PHASES as phase, i}
                <span
                    class:done={i < currentPhaseIndex}
                    class:active={i === currentPhaseIndex}
                >{PHASE_LABELS[phase] || phase}</span>
            {/each}
        </div>
    {/if}

    <!-- Progress Bar with % -->
    {#if job.status !== 'completed' && job.status !== 'failed'}
        <div class="progress-container">
            <div class="progress-bar">
                <div class="progress-fill" style="width: {progressPercent}%"></div>
            </div>
            <div class="progress-info">
                <span class="progress-message">{progressMessage}</span>
                <span class="progress-pct">{progressPercent}%</span>
            </div>
        </div>
    {/if}

    <!-- Completion Info -->
    {#if job.status === 'completed' && completionInfo}
        <div class="completion-info">
            <IconCheckCircle size={16} color="var(--success)" />
            {completionInfo}
        </div>
    {/if}

    <!-- Error Message -->
    {#if job.error_message && job.status === 'failed'}
        <div class="job-error">
            <IconAlertTriangle size={16} /> {job.error_message}
        </div>
    {/if}
    
    <!-- ═══ Primary Action Buttons ═══ -->
    {#if hasMainActions || hasXliff || canViewReceipt}
        <div class="job-actions-primary">
            {#if canDownload && !job.no_translate}
                <button class="btn btn-download" on:click={handleDownload}>
                    <IconDownload size={16} /> {m.job_download()}
                </button>
            {/if}
            {#if canReview}
                <button class="btn btn-review" on:click={() => dispatch('review', job.id)}>
                    <IconEdit size={16} /> {m.job_review()}
                </button>
            {/if}
            
            {#if hasXliff}
                <button class="btn btn-xliff" on:click={handleDownloadXliff}>
                    <IconFileText size={16} /> {m.job_download_xliff()}
                </button>
                {#if canUploadXliff}
                    <button class="btn btn-xliff" on:click={() => fileInput.click()}>
                        <IconUpload size={16} /> {m.job_upload_xliff()}
                    </button>
                    <input type="file" bind:this={fileInput} on:change={handleXliffUpload} accept=".xlf,.xliff" style="display:none;">
                {/if}
            {/if}

            {#if canViewReceipt}
                <button
                    class="btn btn-receipt"
                    class:active={receiptOpen}
                    on:click={toggleReceipt}
                    aria-expanded={receiptOpen}
                >
                    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                        <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path>
                        <polyline points="9 12 11 14 15 10"></polyline>
                    </svg>
                    VC Receipt
                </button>
            {/if}
        </div>
    {/if}

    <!-- ═══ Expandable GAP W3C VC v2.0 Execution Receipt ═══ -->
    {#if receiptOpen && canViewReceipt}
        <div class="vc-receipt-panel">
            <div class="vc-receipt-header">
                <div class="vc-receipt-title-group">
                    <span class="vc-receipt-title">W3C VC v2.0 Execution Receipt</span>
                    {#if receipt}
                        {#if receiptVerifying}
                            <span class="vc-status-badge vc-status-verifying">
                                <IconSpinner size={12} /> Verifying...
                            </span>
                        {:else if verification?.valid}
                            <span class="vc-status-badge vc-status-verified">
                                <IconCheckCircle size={12} /> Verified
                            </span>
                        {:else if verification || verifyError}
                            <span class="vc-status-badge vc-status-failed">
                                <IconAlertTriangle size={12} /> Failed
                            </span>
                        {/if}
                        {#if hasPqcProof && hasClassicalProof}
                            {#if pqcVerified}
                                <span class="vc-suite-badge vc-suite-hybrid" title="Classical Ed25519 + Post-Quantum ML-DSA Verified">
                                    Hybrid PQC · Verified
                                </span>
                            {:else}
                                <span class="vc-suite-badge vc-suite-pqc-unverified" title="Ed25519 verified; ML-DSA proof present (unverified without external PQC verifier)">
                                    Hybrid PQC · PQC Unverified
                                </span>
                            {/if}
                        {:else if hasPqcProof}
                            {#if pqcVerified}
                                <span class="vc-suite-badge vc-suite-hybrid">
                                    PQC · ML-DSA Verified
                                </span>
                            {:else}
                                <span class="vc-suite-badge vc-suite-pqc-unverified" title="PQC proof present (unverified)">
                                    PQC · Unverified
                                </span>
                            {/if}
                        {:else if hasClassicalProof}
                            <span class="vc-suite-badge vc-suite-classical">
                                EdDSA · Ed25519
                            </span>
                        {/if}
                    {/if}
                </div>
                <button class="vc-close-btn" on:click={() => (receiptOpen = false)} aria-label="Close VC receipt">
                    &times;
                </button>
            </div>

            {#if receiptLoading}
                <div class="vc-receipt-state">
                    <IconSpinner size={15} />
                    <span>Loading W3C Verifiable Credential...</span>
                </div>
            {:else if receiptError}
                <div class="vc-receipt-error">
                    <IconAlertTriangle size={15} />
                    <span>{receiptError}</span>
                    <button class="btn-secondary" on:click={() => loadAndVerifyReceipt(true)}>
                        Retry
                    </button>
                </div>
            {:else if receipt}
                {#if (verification && !verification.valid && verification.error) || verifyError}
                    <div class="vc-verify-error">
                        <IconAlertTriangle size={14} />
                        <span>{verification?.error || verifyError}</span>
                    </div>
                {/if}

                <div class="vc-receipt-grid">
                    <div class="vc-field vc-field-wide">
                        <span class="vc-label">Receipt ID</span>
                        <div class="vc-value-row">
                            <code class="vc-value" title={receipt.id}>{truncateDigest(receipt.id, 18, 10)}</code>
                            <button
                                class="vc-copy-chip"
                                on:click={() => copyReceiptValue('id', receipt?.id)}
                            >
                                {copiedReceiptField === 'id' ? 'Copied' : m.settings_copy()}
                            </button>
                        </div>
                    </div>

                    <div class="vc-field">
                        <span class="vc-label">Cryptosuite{proofSuites.length > 1 ? 's' : ''}</span>
                        {#if proofSuites.length > 0}
                            <div class="vc-suites-list">
                                {#each proofSuites as suite}
                                    <code class="vc-value vc-suite-chip" class:vc-suite-chip-pqc={suite.includes('mldsa65')}>{suite}</code>
                                {/each}
                            </div>
                        {:else}
                            <code class="vc-value">{primaryProof?.cryptosuite || 'eddsa-jcs-2022'}</code>
                        {/if}
                    </div>

                    <div class="vc-field">
                        <span class="vc-label">Audit Seq</span>
                        <code class="vc-value">{receipt.credentialSubject?.auditSeq ?? '—'}</code>
                    </div>

                    <div class="vc-field vc-field-wide">
                        <span class="vc-label">Issuer</span>
                        <code class="vc-value" title={receipt.issuer}>{receipt.issuer}</code>
                    </div>

                    <div class="vc-field">
                        <span class="vc-label">Policy Version Hex</span>
                        <div class="vc-value-row">
                            <code class="vc-value" title={receipt.credentialSubject?.policyVersionHex}>
                                {truncateDigest(receipt.credentialSubject?.policyVersionHex, 10, 8)}
                            </code>
                            {#if receipt.credentialSubject?.policyVersionHex}
                                <button
                                    class="vc-copy-chip"
                                    on:click={() => copyReceiptValue('policy', receipt?.credentialSubject?.policyVersionHex)}
                                >
                                    {copiedReceiptField === 'policy' ? 'Copied' : m.settings_copy()}
                                </button>
                            {/if}
                        </div>
                    </div>

                    <div class="vc-field">
                        <span class="vc-label">Result Hash</span>
                        <div class="vc-value-row">
                            <code class="vc-value" title={receipt.credentialSubject?.resultHash}>
                                {truncateDigest(receipt.credentialSubject?.resultHash, 10, 8)}
                            </code>
                            {#if receipt.credentialSubject?.resultHash}
                                <button
                                    class="vc-copy-chip"
                                    on:click={() => copyReceiptValue('resultHash', receipt?.credentialSubject?.resultHash)}
                                >
                                    {copiedReceiptField === 'resultHash' ? 'Copied' : m.settings_copy()}
                                </button>
                            {/if}
                        </div>
                    </div>
                </div>

                <div class="vc-receipt-actions">
                    <button
                        class="btn-secondary"
                        on:click={() => runReceiptVerification()}
                        disabled={receiptVerifying}
                    >
                        {receiptVerifying ? 'Verifying...' : 'Re-verify'}
                    </button>
                    <button class="btn btn-vc-download" on:click={handleDownloadReceipt}>
                        <IconDownload size={14} /> Download VC JSON-LD
                    </button>
                </div>
            {/if}
        </div>
    {/if}

    <!-- ═══ Secondary Actions (Retry / Remove) — always at bottom ═══ -->
    {#if removeStep === 0}
        <div class="job-actions-secondary">
            {#if canRetry}
                <button class="btn-secondary btn-sec-retry" on:click={handleRetry} disabled={retrying}>
                    {#if retrying}
                        <IconSpinner size={14} /> {m.job_retrying()}
                    {:else}
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                            <polyline points="23 4 23 10 17 10"></polyline>
                            <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path>
                        </svg>
                        {m.job_retry()}
                    {/if}
                </button>
            {/if}
            <button class="btn-secondary btn-sec-remove" on:click={startRemove}>
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <polyline points="3 6 5 6 21 6"></polyline>
                    <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path>
                </svg>
                {m.job_remove()}
            </button>
        </div>
    {/if}

    <!-- ═══ Remove Confirmation (2-step) ═══ -->
    {#if removeStep >= 1}
        <div class="remove-confirm-panel" class:step-final={removeStep === 2}>
            {#if removeStep === 1}
                <div class="remove-warning">
                    <IconAlertTriangle size={16} />
                    <span>{m.job_remove_warn()}</span>
                </div>
                <div class="remove-actions">
                    <button class="btn-secondary" on:click={cancelRemove}>
                        {m.job_remove_cancel()}
                    </button>
                    <button class="btn-secondary btn-sec-continue" on:click={confirmStep2}>
                        {m.job_remove_continue()}
                    </button>
                </div>
            {:else}
                <div class="remove-actions">
                    <button class="btn-secondary" on:click={cancelRemove}>
                        {m.job_remove_cancel()}
                    </button>
                    <button class="btn btn-danger-confirm" on:click={handleRemoveConfirmed} disabled={removing}>
                        {#if removing}
                            <IconSpinner size={14} /> {m.job_removing()}
                        {:else}
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                                <polyline points="3 6 5 6 21 6"></polyline>
                                <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path>
                            </svg>
                            {m.job_remove_confirm()}
                        {/if}
                    </button>
                </div>
            {/if}
        </div>
    {/if}
</div>

<style>
    /* ── Card Container ── */
    .job-card {
        background: var(--bg-card);
        border: 1px solid var(--border-subtle);
        border-radius: var(--radius);
        padding: 20px 24px;
        margin-bottom: 12px;
        transition: all var(--transition-slow);
        animation: slideIn 0.4s ease-out;
    }

    @keyframes slideIn {
        from { opacity: 0; transform: translateY(20px); }
        to { opacity: 1; transform: translateY(0); }
    }

    .job-card.completed { border-color: rgba(34, 197, 94, 0.3); }
    .job-card.failed { border-color: rgba(239, 68, 68, 0.3); }

    /* ── Header ── */
    .job-header {
        display: flex;
        justify-content: space-between;
        align-items: center;
        margin-bottom: 14px;
    }

    .job-header-left {
        display: flex;
        gap: 12px;
        align-items: center;
        min-width: 0;
    }

    .job-icon {
        background: var(--bg-elevated);
        width: 40px; height: 40px;
        border-radius: 10px;
        display: flex;
        align-items: center;
        justify-content: center;
        flex-shrink: 0;
    }

    .job-icon.icon-done { background: var(--success-muted); }
    .job-icon.icon-fail { background: var(--danger-muted); }

    .job-filename {
        font-weight: 600;
        font-size: 0.9rem;
        margin-bottom: 2px;
        word-break: break-all;
    }

    .job-meta {
        font-size: 0.72rem;
        color: var(--text-muted);
        font-variant-numeric: tabular-nums;
    }

    /* ── Status Badge ── */
    .status-badge {
        padding: 4px 14px;
        border-radius: 100px;
        font-size: 0.68rem;
        font-weight: 600;
        letter-spacing: 0.5px;
        text-transform: uppercase;
        flex-shrink: 0;
        white-space: nowrap;
    }

    .status-queued { background: var(--warning-muted); color: var(--warning); }
    .status-extracting, .status-importing { background: rgba(139, 92, 246, 0.15); color: #8b5cf6; }
    .status-translating, .status-scoring { background: var(--accent-muted); color: var(--accent); }
    .status-exporting, .status-reconstructing, .status-verifying { background: var(--warning-muted); color: var(--warning); }
    .status-completed { background: var(--success-muted); color: var(--success); }
    .status-failed { background: var(--danger-muted); color: var(--danger); }

    /* ── Phase Steps Pipeline ── */
    .phase-steps {
        display: flex;
        gap: 4px;
        margin: 10px 0 4px;
    }

    .phase-step {
        flex: 1;
        height: 3px;
        border-radius: 100px;
        background: var(--bg-elevated);
        transition: all 0.4s ease;
    }

    .phase-step.active {
        background: var(--accent);
        box-shadow: 0 0 8px var(--accent-muted);
    }

    .phase-step.done { background: var(--success); }

    .phase-labels {
        display: flex;
        justify-content: space-between;
        font-size: 0.58rem;
        color: var(--text-muted);
        text-transform: uppercase;
        letter-spacing: 1px;
        font-weight: 600;
        margin-bottom: 10px;
    }

    .phase-labels span.active { color: var(--accent); }
    .phase-labels span.done { color: var(--success); }

    /* ── Progress Bar ── */
    .progress-container { margin: 6px 0 12px; }

    .progress-bar {
        height: 5px;
        background: var(--bg-elevated);
        border-radius: 100px;
        overflow: hidden;
    }

    .progress-fill {
        height: 100%;
        background: linear-gradient(90deg, var(--accent), var(--accent-hover));
        border-radius: 100px;
        transition: width 0.5s ease;
        position: relative;
    }

    .progress-fill::after {
        content: '';
        position: absolute;
        right: 0; top: 0;
        width: 30px; height: 100%;
        background: linear-gradient(90deg, transparent, rgba(255,255,255,0.3));
        animation: shimmer 1.5s infinite;
    }

    @keyframes shimmer {
        0% { opacity: 0; }
        50% { opacity: 1; }
        100% { opacity: 0; }
    }

    .progress-info {
        display: flex;
        justify-content: space-between;
        margin-top: 6px;
        font-size: 0.78rem;
        color: var(--text-muted);
    }

    .progress-pct {
        font-weight: 600;
        color: var(--accent);
        font-variant-numeric: tabular-nums;
    }

    /* ── Completion Info ── */
    .completion-info {
        display: flex;
        align-items: center;
        gap: 8px;
        padding: 8px 14px;
        margin-bottom: 12px;
        border-radius: var(--radius-sm);
        background: var(--success-muted);
        color: var(--success);
        font-size: 0.82rem;
        font-weight: 500;
    }

    /* ── Error ── */
    .job-error {
        display: flex;
        align-items: center;
        gap: 8px;
        margin-bottom: 12px;
        padding: 10px 14px;
        background: var(--danger-muted);
        color: var(--danger);
        border-radius: var(--radius-sm);
        font-size: 0.82rem;
    }

    /* ════════════════════════════════════════
       Primary Action Buttons (Download/Review/XLIFF)
       ════════════════════════════════════════ */
    .job-actions-primary {
        display: flex;
        gap: 8px;
        flex-wrap: wrap;
        margin-bottom: 0;
    }

    .btn {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        padding: 8px 16px;
        border-radius: var(--radius-sm);
        font-size: 0.78rem;
        font-weight: 600;
        font-family: inherit;
        cursor: pointer;
        border: none;
        transition: all var(--transition-base);
        text-decoration: none;
    }

    .btn:active { transform: scale(0.98); }
    .btn:disabled { opacity: 0.6; cursor: not-allowed; }

    .btn-download {
        background: var(--accent);
        color: #fff;
    }

    .btn-download:hover {
        background: var(--accent-hover);
        transform: translateY(-1px);
        box-shadow: var(--accent-glow);
    }

    .btn-review {
        background: var(--success);
        color: #fff;
    }

    .btn-review:hover {
        transform: translateY(-1px);
        box-shadow: 0 4px 12px rgba(34, 197, 94, 0.3);
    }

    .btn-xliff {
        background: var(--bg-elevated);
        color: var(--text-secondary);
        border: 1px solid var(--border);
    }

    .btn-xliff:hover {
        color: var(--text-primary);
        border-color: var(--accent);
    }

    .btn-receipt {
        background: var(--bg-elevated);
        color: var(--text-secondary);
        border: 1px solid var(--border);
    }

    .btn-receipt:hover,
    .btn-receipt.active {
        color: var(--accent);
        border-color: var(--accent);
        background: var(--accent-muted);
    }

    /* ════════════════════════════════════════
       W3C VC v2.0 Execution Receipt Panel
       ════════════════════════════════════════ */
    .vc-receipt-panel {
        margin-top: 12px;
        padding: 12px 14px;
        border-radius: var(--radius-sm);
        background: var(--bg-primary);
        border: 1px solid var(--border-subtle);
        animation: fadeSlide 0.2s ease-out;
    }

    .vc-receipt-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        margin-bottom: 10px;
    }

    .vc-receipt-title-group {
        display: flex;
        align-items: center;
        gap: 8px;
        flex-wrap: wrap;
    }

    .vc-receipt-title {
        font-size: 0.76rem;
        font-weight: 700;
        color: var(--text-primary);
        letter-spacing: 0.02em;
    }

    .vc-status-badge {
        display: inline-flex;
        align-items: center;
        gap: 4px;
        padding: 2px 8px;
        border-radius: 100px;
        font-size: 0.68rem;
        font-weight: 600;
        text-transform: uppercase;
        letter-spacing: 0.04em;
    }

    .vc-status-verifying {
        background: var(--accent-muted);
        color: var(--accent);
    }

    .vc-status-verified {
        background: var(--success-muted);
        color: var(--success);
    }

    .vc-status-failed {
        background: var(--danger-muted);
        color: var(--danger);
    }

    .vc-suite-badge {
        display: inline-flex;
        align-items: center;
        padding: 2px 8px;
        border-radius: 100px;
        font-size: 0.66rem;
        font-weight: 700;
        letter-spacing: 0.03em;
        font-family: var(--font-mono);
    }

    .vc-suite-classical {
        background: rgba(59, 130, 246, 0.14);
        color: #60a5fa;
        border: 1px solid rgba(59, 130, 246, 0.25);
    }

    .vc-suite-hybrid {
        background: rgba(168, 85, 247, 0.15);
        color: #c084fc;
        border: 1px solid rgba(168, 85, 247, 0.3);
    }

    .vc-suite-pqc-unverified {
        background: var(--warning-muted);
        color: var(--warning);
        border: 1px solid rgba(245, 158, 11, 0.35);
    }

    .vc-suites-list {
        display: flex;
        flex-wrap: wrap;
        gap: 4px;
    }

    .vc-suite-chip {
        font-size: 0.7rem;
    }

    .vc-suite-chip-pqc {
        color: #c084fc;
        border-color: rgba(168, 85, 247, 0.3);
    }

    .vc-close-btn {
        background: transparent;
        border: none;
        color: var(--text-muted);
        font-size: 1.1rem;
        line-height: 1;
        padding: 2px 6px;
        cursor: pointer;
        border-radius: 4px;
        transition: color var(--transition-base);
    }

    .vc-close-btn:hover {
        color: var(--text-primary);
    }

    .vc-receipt-state {
        display: flex;
        align-items: center;
        gap: 8px;
        font-size: 0.78rem;
        color: var(--text-muted);
        padding: 6px 0;
    }

    .vc-receipt-error,
    .vc-verify-error {
        display: flex;
        align-items: center;
        gap: 8px;
        padding: 8px 10px;
        margin-bottom: 10px;
        border-radius: var(--radius-sm);
        background: var(--danger-muted);
        color: var(--danger);
        font-size: 0.76rem;
        flex-wrap: wrap;
    }

    .vc-receipt-error span,
    .vc-verify-error span {
        flex: 1;
        min-width: 160px;
    }

    .vc-receipt-grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 8px 12px;
        margin-bottom: 10px;
    }

    .vc-field {
        display: flex;
        flex-direction: column;
        gap: 2px;
        min-width: 0;
    }

    .vc-field-wide {
        grid-column: span 2;
    }

    .vc-label {
        font-size: 0.65rem;
        text-transform: uppercase;
        letter-spacing: 0.05em;
        color: var(--text-muted);
        font-weight: 600;
    }

    .vc-value-row {
        display: flex;
        align-items: center;
        gap: 6px;
        min-width: 0;
    }

    .vc-value {
        font-family: var(--font-mono);
        font-size: 0.74rem;
        color: var(--text-secondary);
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
    }

    .vc-copy-chip {
        flex-shrink: 0;
        padding: 1px 6px;
        font-size: 0.65rem;
        font-family: inherit;
        font-weight: 600;
        border-radius: 4px;
        border: 1px solid var(--border-subtle);
        background: var(--bg-elevated);
        color: var(--text-muted);
        cursor: pointer;
        transition: all var(--transition-base);
    }

    .vc-copy-chip:hover {
        color: var(--text-primary);
        border-color: var(--accent);
    }

    .vc-receipt-actions {
        display: flex;
        justify-content: flex-end;
        align-items: center;
        gap: 8px;
        padding-top: 8px;
        border-top: 1px solid var(--border-subtle);
        flex-wrap: wrap;
    }

    .btn-vc-download {
        padding: 6px 12px;
        font-size: 0.74rem;
        background: var(--accent);
        color: #fff;
    }

    .btn-vc-download:hover {
        background: var(--accent-hover);
    }

    @media (max-width: 640px) {
        .vc-receipt-grid {
            grid-template-columns: 1fr;
        }

        .vc-field-wide {
            grid-column: span 1;
        }
    }

    /* ════════════════════════════════════════
       Secondary Actions (Retry / Remove) — subtle, right-aligned
       ════════════════════════════════════════ */
    .job-actions-secondary {
        display: flex;
        gap: 6px;
        justify-content: flex-end;
        margin-top: 10px;
        padding-top: 10px;
        border-top: 1px solid var(--border-subtle);
    }

    .btn-secondary {
        display: inline-flex;
        align-items: center;
        gap: 5px;
        padding: 5px 12px;
        border-radius: var(--radius-sm);
        font-size: 0.72rem;
        font-weight: 500;
        font-family: inherit;
        cursor: pointer;
        border: 1px solid var(--border-subtle);
        background: transparent;
        color: var(--text-muted);
        transition: all var(--transition-base);
    }

    .btn-secondary:hover {
        color: var(--text-secondary);
        border-color: var(--border);
    }

    .btn-secondary:active { transform: scale(0.97); }
    .btn-secondary:disabled { opacity: 0.5; cursor: not-allowed; }

    .btn-sec-retry:hover {
        color: #fbbf24;
        border-color: rgba(251, 191, 36, 0.35);
        background: rgba(251, 191, 36, 0.06);
    }

    .btn-sec-remove:hover {
        color: var(--danger);
        border-color: rgba(239, 68, 68, 0.35);
        background: rgba(239, 68, 68, 0.06);
    }

    .btn-sec-continue {
        color: #fbbf24;
        border-color: rgba(251, 191, 36, 0.3);
    }

    .btn-sec-continue:hover {
        background: rgba(251, 191, 36, 0.08);
    }

    /* ════════════════════════════════════════
       Remove Confirmation Panel
       ════════════════════════════════════════ */
    .remove-confirm-panel {
        margin-top: 10px;
        padding: 12px 14px;
        border-radius: var(--radius-sm);
        background: rgba(239, 68, 68, 0.05);
        border: 1px solid rgba(239, 68, 68, 0.15);
        animation: fadeSlide 0.2s ease-out;
    }

    .remove-confirm-panel.step-final {
        background: rgba(239, 68, 68, 0.08);
        border-color: rgba(239, 68, 68, 0.3);
    }

    @keyframes fadeSlide {
        from { opacity: 0; transform: translateY(-6px); }
        to { opacity: 1; transform: translateY(0); }
    }

    .remove-warning {
        display: flex;
        gap: 8px;
        align-items: flex-start;
        margin-bottom: 10px;
        color: var(--danger);
    }

    .remove-warning span {
        font-size: 0.8rem;
        line-height: 1.45;
    }

    .remove-actions {
        display: flex;
        gap: 8px;
        justify-content: flex-end;
    }

    .btn-danger-confirm {
        background: #ef4444;
        color: #fff;
        border: 1px solid #ef4444;
        padding: 6px 14px;
        font-size: 0.75rem;
    }

    .btn-danger-confirm:hover:not(:disabled) {
        background: #dc2626;
        transform: translateY(-1px);
        box-shadow: 0 4px 12px rgba(239, 68, 68, 0.3);
    }
</style>
