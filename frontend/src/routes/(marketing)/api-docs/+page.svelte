<script lang="ts">
    const API_BASE = 'https://your-infitrans-instance.com';
    let copiedIdx = -1;

    const endpoints = [
        {
            method: 'POST',
            path: '/api/upload',
            desc: 'Upload a document for translation',
            auth: 'translate',
            params: [
                { name: 'file', type: 'File', required: true, desc: 'Document file (.docx, .xlsx, .pptx, .epub, .pdf, .svg, .html, .htm, .csv, .txt, .md, .png, .jpg, .jpeg, .webp, .tiff)' },
                { name: 'source_lang', type: 'string', required: false, desc: 'Source language code (default: configured SOURCE_LANG / auto)' },
                { name: 'target_lang', type: 'string', required: false, desc: 'Target language code (default: configured TARGET_LANG)' },
                { name: 'domain', type: 'string', required: false, desc: 'Translation domain: general, it, medical, legal, finance, marketing' },
                { name: 'model', type: 'string', required: false, desc: 'Optional text translation model override (validated against ALLOWED_MODELS / production policy)' },
                { name: 'vision_model', type: 'string', required: false, desc: 'Optional vision model override for PDF, raster image, and embedded-image translation' },
                { name: 'vision_lane', type: 'string', required: false, desc: 'Visual reconstruction lane: auto, measure, or regenerate' },
                { name: 'layout_mode', type: 'string', required: false, desc: 'Publishing layout constraint mode: publish (default), strict, or reflow' },
                { name: 'translate_embedded_images', type: 'boolean', required: false, desc: 'Tri-state embedded-image toggle: omit for auto (enabled on hybrid PDFs, disabled on Office/EPUB), or pass true/false explicitly' },
                { name: 'export_xliff', type: 'boolean', required: false, desc: 'Export XLIFF alongside translated file (default: false)' },
                { name: 'xliff_version', type: 'string', required: false, desc: 'XLIFF version when export_xliff=true (default: "2.1")' },
                { name: 'no_translate', type: 'boolean', required: false, desc: 'Extract/export segments without LLM translation (default: false)' },
                { name: 'webhook_url', type: 'string', required: false, desc: 'HTTPS URL to receive job completion callback' },
            ],
            curl: `curl -X POST ${API_BASE}/api/upload \\
  -H "X-API-Key: itk_translate_your_key_here" \\
  -F "file=@document.docx" \\
  -F "target_lang=vi" \\
  -F "domain=general"`,
            response: `{
  "job_id": "jobs:abc123",
  "filename": "document.docx",
  "file_type": "docx",
  "status": "queued",
  "queue_depth": 1,
  "active_jobs": 0
}`,
        },
        {
            method: 'GET',
            path: '/api/download/{job_id}',
            desc: 'Download translated document',
            auth: 'read',
            params: [
                { name: 'xliff', type: 'boolean', required: false, desc: 'Set to true to download XLIFF instead' },
            ],
            curl: `curl -O ${API_BASE}/api/download/jobs:abc123 \\
  -H "X-API-Key: itk_read_your_key_here"`,
            response: '# Binary file download (Content-Disposition: attachment)',
        },
        {
            method: 'POST',
            path: '/api/jobs/{job_id}/segments/reconstruct',
            desc: 'Reconstruct output file using reviewed segments and stream download',
            auth: 'translate',
            params: [],
            curl: `curl -O -J -X POST ${API_BASE}/api/jobs/jobs:abc123/segments/reconstruct \\
  -H "X-API-Key: itk_translate_your_key_here"`,
            response: '# Binary file download (application/octet-stream, Content-Disposition: attachment)',
        },
        {
            method: 'POST',
            path: '/api/import-xliff',
            desc: 'Import a reviewed XLIFF file alongside its original document and download reconstructed output',
            auth: 'translate',
            params: [
                { name: 'xliff_file', type: 'File', required: true, desc: 'Reviewed XLIFF (.xlf) file' },
                { name: 'original_file', type: 'File', required: true, desc: 'Original source document (.docx, .xlsx, .pptx, .epub, .md, .txt, .csv)' }
            ],
            curl: `curl -O -J -X POST ${API_BASE}/api/import-xliff \\
  -H "X-API-Key: itk_translate_your_key_here" \\
  -F "xliff_file=@translated.xlf" \\
  -F "original_file=@document.docx"`,
            response: '# Binary file download (application/octet-stream, Content-Disposition: attachment)',
        },
        {
            method: 'POST',
            path: '/api/jobs/{job_id}/xliff',
            desc: 'Re-import a reviewed XLIFF file for an existing translation job',
            auth: 'translate',
            params: [
                { name: 'file', type: 'File', required: true, desc: 'Reviewed XLIFF (.xlf) file' }
            ],
            curl: `curl -X POST ${API_BASE}/api/jobs/jobs:abc123/xliff \\
  -H "X-API-Key: itk_translate_your_key_here" \\
  -F "file=@translated.xlf"`,
            response: `{\n  "status": "completed",\n  "job_id": "jobs:abc123",\n  "output_path": "s3://outputs/jobs:abc123/document_vi.docx"\n}`,
        },
        {
            method: 'POST',
            path: '/api/upload/{job_id}/xliff',
            desc: 'Upload a reviewed XLIFF file to reconstruct the translated document immediately',
            auth: 'translate',
            params: [
                { name: 'file', type: 'File', required: true, desc: 'Reviewed XLIFF (.xlf) file' }
            ],
            curl: `curl -X POST ${API_BASE}/api/upload/jobs:abc123/xliff \\
  -H "X-API-Key: itk_translate_your_key_here" \\
  -F "file=@translated.xlf"`,
            response: `{\n  "status": "completed",\n  "job_id": "jobs:abc123",\n  "output_path": "s3://outputs/jobs:abc123/document_vi.docx"\n}`,
        },
        {
            method: 'POST',
            path: '/api/glossary/upload',
            desc: 'Upload a glossary file (.csv, .tsv, .xlsx, or .json; max 5MB)',
            auth: 'translate',
            params: [
                { name: 'file', type: 'File', required: true, desc: 'Glossary file (.csv, .tsv, .xlsx, or .json)' },
                { name: 'replace', type: 'boolean', required: false, desc: 'Replace existing terms in scope (default: true)' },
                { name: 'source_lang', type: 'string', required: false, desc: 'Source language code (default: configured SOURCE_LANG)' },
                { name: 'target_lang', type: 'string', required: false, desc: 'Target language code (default: configured TARGET_LANG)' },
                { name: 'domain', type: 'string', required: false, desc: 'Translation domain (default: general)' },
            ],
            curl: `curl -X POST ${API_BASE}/api/glossary/upload \\
  -H "X-API-Key: itk_translate_your_key_here" \\
  -F "file=@glossary.csv" \\
  -F "replace=true" \\
  -F "domain=general"`,
            response: `{
  "status": "success",
  "added": 500,
  "replaced": true,
  "source_lang": "en",
  "target_lang": "vi",
  "domain": "general"
}`,
        },
        {
            method: 'GET',
            path: '/api/glossary/export',
            desc: 'Stream glossary terms as a UTF-8 CSV attachment',
            auth: 'read',
            params: [
                { name: 'source_lang', type: 'string', required: false, desc: 'Source language code' },
                { name: 'target_lang', type: 'string', required: false, desc: 'Target language code' },
                { name: 'domain', type: 'string', required: false, desc: 'Translation domain (default: general)' },
            ],
            curl: `curl -O -J "${API_BASE}/api/glossary/export?source_lang=en&target_lang=vi&domain=general" \\
  -H "X-API-Key: itk_read_your_key_here"`,
            response: '# Binary CSV download (text/csv, Content-Disposition: attachment)',
        },
        {
            method: 'GET',
            path: '/api/health',
            desc: 'System health check',
            auth: 'none',
            params: [],
            curl: `curl ${API_BASE}/api/health`,
            response: `{
  "status": "ok"
}`,
        },
    ];

    const gapEndpoints = [
        {
            method: 'POST',
            path: '/graphql',
            desc: 'Canonical Native GraphProtocol (GAP v2.2.0, Milestone M22+M23) GraphQL endpoint: jobs, ArtifactRef envelopes (BLAKE3, no inline base64), CostBudgetCap checks, A2A dual-tier profiles (a2aProfile), vectorless docs/PDF/Office + UNO status (docsStatus), columnar @format(as: COLUMNAR) segments, glossary, billing, admin, W3C VC receipts, APQ persisted queries, Cedar-isolated OperationCache, pre-parse ResponseCache, anti-spoof provenance guard (OPS-056), System-1 Decision v2 (Query.gap.decide), M21 Adaptive Engine (engineStatus), M19 CUA primitives, and M20 r7-r12 zero-unsafe hardening.',
            auth: 'Bearer / X-API-Key',
            params: [
                { name: 'query', type: 'string', required: false, desc: 'GraphQL query or mutation string (may be omitted when using pre-registered APQ)' },
                { name: 'variables', type: 'object', required: false, desc: 'Operation variables JSON object' },
                { name: 'operationName', type: 'string', required: false, desc: 'Operation name to execute' },
                { name: 'extensions.persistedQuery', type: 'object', required: false, desc: 'Automatic Persisted Queries ({ version: 1, sha256Hash }); batch arrays [...] rejected with HTTP 422' },
            ],
            curl: `curl -X POST ${API_BASE}/graphql \\
  -H "Authorization: Bearer <eddsa_jwt>" \\
  -H "Content-Type: application/json" \\
  -d '{
    "operationName": "JobSegmentsColumnar",
    "query": "query JobSegmentsColumnar($jobId: ID!) { jobSegments(jobId: $jobId) @format(as: COLUMNAR) { index source target edited confidence status location } }",
    "variables": { "jobId": "jobs:abc123" },
    "extensions": { "persistedQuery": { "version": 1, "sha256Hash": "<64-hex-sha256>" } }
  }'`,
            response: `{
  "data": {
    "jobSegments": {
      "columns": ["confidence", "edited", "index", "location", "source", "status", "target"],
      "rows": [[0.96, null, 0, "body/p[0]", "Hello World", "pending", "Xin chào thế giới"]]
    }
  }
}`,
        },
        {
            method: 'POST',
            path: '/graphql (Query.gap.decide)',
            desc: 'System-1 Decision v2 engine (outputTokens: 0) with calibrated CHOICE, SCORE (1..5), and NOUL (omitted or exact 2-key {"true","false"} criteria) evaluation, conformal warnings (GAP_DECISION_ABSTAIN, GAP_DECISION_REVIEW, GAP_DECISION_TRUNCATED), and laya_serve / jev_lts / gemini_decisions routing.',
            auth: 'Bearer / X-API-Key',
            params: [
                { name: 'input.state', type: 'JSON', required: true, desc: 'Context payload (e.g., filename, sourceLang, targetLang)' },
                { name: 'input.questions', type: 'DecisionQuestionInput[]', required: true, desc: 'Up to 32 CHOICE (max 16 choices), SCORE, or NOUL questions' },
            ],
            curl: `curl -X POST ${API_BASE}/graphql \\
  -H "Authorization: Bearer <eddsa_jwt>" \\
  -H "Content-Type: application/json" \\
  -d '{
    "query": "query GapDecide($input: DecideInput!) { gap { decide(input: $input) { status model router inputTokens outputTokens answers { key kind choice confidence } } } }",
    "variables": {
      "input": {
        "state": { "filename": "clinical_trial_protocol.pdf", "sourceLang": "en", "targetLang": "vi" },
        "questions": [{
          "key": "domain",
          "kind": "CHOICE",
          "instructions": "Select best translation domain for file",
          "criteria": [
            { "key": "general", "description": "General domain" },
            { "key": "it", "description": "Software & IT" },
            { "key": "medical", "description": "Clinical & healthcare" },
            { "key": "legal", "description": "Legal & contracts" }
          ]
        }]
      }
    }
  }'`,
            response: `{
  "data": {
    "gap": {
      "decide": {
        "status": "COMPLETED",
        "model": "system1-laya",
        "router": "deterministic",
        "inputTokens": 42,
        "outputTokens": 0,
        "answers": [
          { "key": "domain", "kind": "CHOICE", "choice": "medical", "confidence": 0.94 }
        ]
      }
    }
  }
}`,
        },
        {
            method: 'POST',
            path: '/graphql/stream',
            desc: 'GraphQL-over-SSE (graphql-sse) streaming subscription endpoint for live jobEvents and gapTaskEvents. Requires Authorization: Bearer or X-API-Key headers (query-string JWTs are forbidden).',
            auth: 'Bearer / X-API-Key',
            params: [
                { name: 'query', type: 'string', required: true, desc: 'Subscription document (e.g., subscription JobEvents($jobId: ID) { jobEvents(jobId: $jobId) })' },
                { name: 'variables', type: 'object', required: false, desc: 'Optional { jobId } or { taskId }' },
            ],
            curl: `curl -N -X POST ${API_BASE}/graphql/stream \\
  -H "Authorization: Bearer <eddsa_jwt>" \\
  -H "Accept: text/event-stream" \\
  -H "Content-Type: application/json" \\
  -d '{"query":"subscription { jobEvents }"}'`,
            response: `event: next
data: {"data":{"jobEvents":{"job_id":"jobs:abc123","event_type":"progress","status":"translating","progress":0.62}}}

event: complete
data: {}`,
        },
        {
            method: 'POST',
            path: '/graphql (VC Receipt + Hybrid PQC)',
            desc: 'Retrieve (jobReceipt) and cryptographically verify (verifyReceipt) W3C VC v2.0 execution receipts supporting both classical Ed25519 (eddsa-jcs-2022) and hybrid post-quantum ML-DSA-65 (mldsa65-jcs-2026) proofs.',
            auth: 'Bearer / X-API-Key',
            params: [
                { name: 'jobId', type: 'ID', required: true, desc: 'Translation job ID for jobReceipt(jobId)' },
                { name: 'receipt', type: 'JSON', required: true, desc: 'Full W3C VC v2.0 receipt for verifyReceipt(receipt, publicKeyHex, requireAnchor)' },
            ],
            curl: `curl -X POST ${API_BASE}/graphql \\
  -H "Authorization: Bearer <eddsa_jwt>" \\
  -H "Content-Type: application/json" \\
  -d '{"query":"query { jobReceipt(jobId: \\"jobs:abc123\\") }"}'`,
            response: `{
  "data": {
    "jobReceipt": {
      "id": "urn:uuid:0196f8a2-...",
      "type": ["VerifiableCredential", "GapExecutionReceipt"],
      "issuer": "did:web:infitrans.local",
      "proof": [
        { "type": "DataIntegrityProof", "cryptosuite": "eddsa-jcs-2022", "verificationMethod": "did:web:infitrans.local#infitrans-ed25519-v1" },
        { "type": "DataIntegrityProof", "cryptosuite": "mldsa65-jcs-2026", "verificationMethod": "did:web:infitrans.local#infitrans-mldsa65-v1" }
      ]
    }
  }
}`,
        },
        {
            method: 'POST',
            path: '/a2a',
            desc: 'A2A v1.0 JSON-RPC 2.0 runtime (SendMessage, SendStreamingMessage, GetTask, ListTasks, CancelTask, SubscribeToTask; HTTP+JSON aliases /message:send, /tasks). Supports structured { data: { gapql, variables } } and natural text routed via Query.gap.decide, with TraceExtension loop guard (INV-20).',
            auth: 'Bearer / X-API-Key',
            params: [
                { name: 'jsonrpc', type: 'string', required: true, desc: '"2.0"' },
                { name: 'method', type: 'string', required: true, desc: 'Canonical A2A v1.0 method name (or v0.2/v0.3 alias)' },
                { name: 'params.message', type: 'A2aMessage', required: false, desc: 'Structured data { gapql, variables } or plain text parts' },
            ],
            curl: `curl -X POST ${API_BASE}/a2a \\
  -H "Authorization: Bearer <eddsa_jwt>" \\
  -H "A2A-Version: 1.0" \\
  -H "Content-Type: application/json" \\
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "SendMessage",
    "params": {
      "message": {
        "messageId": "msg-1",
        "role": "ROLE_USER",
        "parts": [{ "data": { "gapql": "query { jobs { id status } }" } }]
      }
    }
  }'`,
            response: `{
  "jsonrpc": "2.0",
  "id": 1,
  "result": {
    "task": {
      "id": "task-0196...",
      "status": { "state": "TASK_STATE_COMPLETED" },
      "artifacts": [{ "parts": [{ "data": { "jobs": [] } }] }]
    }
  }
}`,
        },
        {
            method: 'GET',
            path: '/.well-known/agent.json',
            desc: 'Discover the InfiTrans A2A v1.0 AgentCard (also at /.well-known/agent-card.json) advertising GAP v2.2.0 capabilities (a2aRuntimeProfile, artifactRefEnvelope, costBudgetCap, docsAdapter, unoBridgeSupported, adaptiveEngine, negativeOnlyFilters, hardwareProfile, engine, supportedBranchProtocols, approvalProofV2, zeroUnsafeGateway, cuaSemanticFirst, cuaProtocols, s1DecisionV2, transportModes, responseCache, fastPath, gapbFraming), jwksUri, A2A JSON-RPC + HTTP+JSON interfaces, TraceExtension, and detached JWS signatures.',
            auth: 'none',
            params: [],
            curl: `curl ${API_BASE}/.well-known/agent.json`,
            response: `{
  "name": "infitrans-web",
  "description": "InfiTrans deterministic document translation agent over Native GAP v2.2.0",
  "version": "2.4.0",
  "gapVersion": "2.2.0",
  "jwksUri": "https://your-infitrans-instance.com/.well-known/jwks.json",
  "supportedInterfaces": [
    { "url": "https://your-infitrans-instance.com/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0" },
    { "url": "https://your-infitrans-instance.com", "protocolBinding": "HTTP+JSON", "protocolVersion": "1.0" }
  ],
  "capabilities": {
    "streaming": true,
    "gapbFraming": "v1",
    "supportedBranchProtocols": 15,
    "cuaSemanticFirst": true,
    "cuaProtocols": ["browser", "computer"],
    "cuaModelContext": true,
    "cuaExecutionTierPriority": true,
    "cuaResponseCacheExcluded": true,
    "s1DecisionV2": true,
    "noulTwoKeyCriteria": true,
    "transportModes": ["http_server", "local_unix_socket", "offline_lan_pqc"],
    "responseCache": { "enabled": false, "ttlSecs": 60 },
    "fastPath": { "operationCacheEnabled": true, "preParseResponseCache": true },
    "extensions": [
      { "uri": "https://gap-protocol.org/ext/trace/v1", "required": false }
    ]
  }
}`,
        },
        {
            method: 'GET',
            path: '/.well-known/jwks.json',
            desc: 'RFC 8037 Ed25519 (OKP / EdDSA) JSON Web Key Set for verifying InfiTrans EdDSA session and service JWTs (Cache-Control: public, max-age=300).',
            auth: 'none',
            params: [],
            curl: `curl ${API_BASE}/.well-known/jwks.json`,
            response: `{
  "keys": [
    {
      "kty": "OKP",
      "crv": "Ed25519",
      "alg": "EdDSA",
      "use": "sig",
      "kid": "infitrans-jwt-ed25519-v1",
      "x": "base64url-32-byte-public-key"
    }
  ]
}`,
        },
        {
            method: 'POST',
            path: '/ag-ui',
            desc: 'Stream AG-UI v1.0 Server-Sent Events (text/event-stream) for interactive review and Human-in-the-Loop (HITL) interrupt/resume workflows.',
            auth: 'Bearer / X-API-Key',
            params: [
                { name: 'threadId', type: 'string', required: true, desc: 'Conversation thread identifier' },
                { name: 'messages', type: 'AgUiMessage[]', required: false, desc: 'Conversation history messages for natural intent dispatch' },
                { name: 'forwardedProps', type: 'object', required: false, desc: 'Optional GAP-QL payload and target job context' },
                { name: 'resume', type: 'InterruptResume[]', required: false, desc: 'Follow-up approval payload resolving RUN_FINISHED.outcome.interrupts' },
            ],
            curl: `curl -N -X POST ${API_BASE}/ag-ui \\
  -H "Authorization: Bearer <eddsa_jwt>" \\
  -H "Accept: text/event-stream" \\
  -H "Content-Type: application/json" \\
  -d '{
    "threadId": "thread-review-1",
    "messages": [{ "role": "user", "content": "Approve high confidence segments for jobs:abc123" }]
  }'`,
            response: `data: {"type":"RUN_STARTED","threadId":"thread-review-1","runId":"run-01","timestamp":1777630500000}

data: {"type":"RUN_FINISHED","threadId":"thread-review-1","runId":"run-01","outcome":{"type":"interrupt","interrupts":[{"id":"seg_review:abc123","reason":"segment_review_required"}]}}`,
        },
        {
            method: 'POST',
            path: '/graphql (M19 CUA)',
            desc: 'Semantic-first Computer-Use Automation primitives (Milestone M19, CUA-001..CUA-016): Query.gap.{cuaStatus, executionTier, spotlightAxTree} and Mutation.gap.{compileCuaMacro, evaluateCuaActionGate} enforcing AX secret masking ([REDACTED_SECRET]), untrusted spotlighting, [0..1000] coordinate normalization, tier routing (0..4), SecretRef-only macros, ApprovalProof + idempotencyKey + Rule-of-Two gating, and ResponseCache exclusion.',
            auth: 'Bearer / X-API-Key',
            params: [
                { name: 'protocol', type: 'String!', required: false, desc: 'Branch protocol for executionTier ("browser", "computer", or structured API)' },
                { name: 'operation', type: 'String!', required: false, desc: 'Operation name for executionTier tiering (0..4)' },
                { name: 'snapshot', type: 'JSON!', required: false, desc: 'AX tree snapshot for spotlightAxTree masking & spotlighting' },
                { name: 'branchId / trace', type: 'ID! / [JSON!]!', required: false, desc: 'Branch ID/kind and verified trace steps for compileCuaMacro (SecretRef only)' },
                { name: 'input', type: 'JSON!', required: false, desc: 'Action gate payload with destructiveHint/hotkey, ApprovalProof, and idempotencyKey' },
            ],
            curl: `curl -X POST ${API_BASE}/graphql \\
  -H "Authorization: Bearer <eddsa_jwt>" \\
  -H "Content-Type: application/json" \\
  -d '{
    "query": "query CuaCheck { gap { cuaStatus executionTier(protocol: \\"browser\\", operation: \\"browserModelContextListTools\\") } }"
  }'`,
            response: `{
  "data": {
    "gap": {
      "cuaStatus": {
        "gapVersion": "2.2.0",
        "supportedBranchProtocols": 18,
        "cuaSemanticFirst": true,
        "protocols": ["browser", "computer"],
        "modelContext": true,
        "executionTierPriority": true,
        "responseCacheExcluded": true,
        "approvalProofV2": true,
        "zeroUnsafeGateway": true
      },
      "executionTier": 1
    }
  }
}`,
        },
        {
            method: 'POST',
            path: '/gap/ngc/v1/Describe',
            desc: 'Retrieve the InfiTrans NGC v2.2.0 branch capability manifest, 18 supported branch protocols, ArtifactRef/CostBudgetCap, docsAdapter/unoBridgeSupported, a2aRuntimeProfile, M21 adaptiveEngine/negativeOnlyFilters flags, M20 approvalProofV2/zeroUnsafeGateway flags, CUA semantic-first flags, limits, cluster quota scaling, System-1 Decision v2 flags, GAPB v1 binary framing support, deterministic specHash, and canonical GraphQL SDL.',
            auth: 'none',
            params: [
                { name: 'knownSpecHash', type: 'string', required: false, desc: 'Return notModified: true when matching current specHash' },
            ],
            curl: `curl -X POST ${API_BASE}/gap/ngc/v1/Describe \\
  -H "Content-Type: application/json" \\
  -d '{"knownSpecHash": ""}'`,
            response: `{
  "notModified": false,
  "description": {
    "connectorId": "infitrans-web",
    "ngcVersion": "2.2.0",
    "specHash": "7f9a...c21e",
    "capabilities": { "foreachBatch": true, "subscribe": true, "dryRun": true, "idempotency": true, "transportOrigin": true, "responseCache": true, "operationCache": true, "preParseResponseCache": true, "s1DecisionV2": true, "noulTwoKeyCriteria": true, "cuaSemanticFirst": true, "cuaModelContext": true, "cuaExecutionTierPriority": true, "cuaResponseCacheExcluded": true, "approvalProofV2": true, "zeroUnsafeGateway": true, "supportedBranchProtocols": 15, "gapbFraming": "v1", "endpointUriV13": true, "clusterQuota": true }
  }
}`,
        },
        {
            method: 'POST',
            path: '/gap/ngc/v1/Query',
            desc: 'Execute read-only NGC queries (including decideDomain, decideQuality, listJobs, listJobSegments) over application/x-ndjson RowSetChunk frames with foreach batching.',
            auth: 'read | connector',
            params: [
                { name: 'operation', type: 'string', required: true, desc: 'Read-only operation name (e.g., listJobSegments, decideDomain, decideQuality)' },
                { name: 'foreach', type: 'VariableSet[]', required: false, desc: 'Batched [{ index, values }] inputs deduplicated via canonical JCS' },
            ],
            curl: `curl -X POST ${API_BASE}/gap/ngc/v1/Query \\
  -H "X-API-Key: itk_read_your_key_here" \\
  -H "Content-Type: application/json" \\
  -d '{"operation":"decideDomain","arguments":{"text_sample":"This Master Services Agreement governs software licensing terms.","domains":{"general":"General","legal":"Legal contracts","it":"Software & IT"}}}'`,
            response: `{"rows":{"foreachIndex":0,"rows":[{"domain":"legal","confidence":0.92,"outputTokens":0}],"lastForIndex":true}}
{"complete":{"rowsTotal":"1","upstreamCalls":1,"latencyUs":910}}`,
        },
        {
            method: 'POST',
            path: '/gap/ngc/v1/Mutate',
            desc: 'Execute idempotent NGC mutations (updateSegment, approveHighSegments, deleteJob) supporting dryRun simulation and signed Ed25519 ApprovalProof enforcement.',
            auth: 'translate | connector',
            params: [
                { name: 'operation', type: 'string', required: true, desc: 'Mutation name (e.g., updateSegment, approveHighSegments, deleteJob)' },
                { name: 'ctx.idempotencyKey', type: 'string', required: false, desc: 'Deduplication key bound to JCS arguments' },
                { name: 'dryRun', type: 'boolean', required: false, desc: 'Simulate preconditions without mutating state' },
                { name: 'approval', type: 'ApprovalProof', required: false, desc: 'Signed gap-approval-v2 proof required for destructive ops' },
            ],
            curl: `curl -X POST ${API_BASE}/gap/ngc/v1/Mutate \\
  -H "X-API-Key: itk_translate_your_key_here" \\
  -H "Content-Type: application/json" \\
  -d '{"ctx":{"idempotencyKey":"idem-1"},"operation":"approveHighSegments","arguments":{"job_id":"jobs:abc123"},"dryRun":true}'`,
            response: `{
  "result": { "ok": true, "job_id": "jobs:abc123", "approved": 142 },
  "outcome": "OUTCOME_DRY_RUN",
  "wasReplayed": false
}`,
        },
    ];

    function copyCode(text: string, idx: number) {
        navigator.clipboard.writeText(text);
        copiedIdx = idx;
        setTimeout(() => copiedIdx = -1, 2000);
    }

    function methodColor(m: string) {
        if (m === 'POST') return '#22c55e';
        if (m === 'GET') return '#3b82f6';
        if (m === 'DELETE') return '#ef4444';
        return '#a78bfa';
    }
</script>

<svelte:head>
    <title>API Documentation — InfiTrans</title>
    <meta name="description" content="InfiTrans API documentation for third-party integration. Translate documents programmatically." />
</svelte:head>

<div class="docs-page">
    <div class="docs-header">
        <h1>API Documentation</h1>
        <p class="docs-subtitle">Integrate InfiTrans document translation into your applications</p>
    </div>

    <!-- Quick Start -->
    <section class="docs-section" id="quickstart">
        <h2>Quick Start</h2>
        <div class="steps">
            <div class="step">
                <span class="step-num">1</span>
                <div>
                    <strong>Get an API Key</strong>
                    <p>Go to <a href="/settings">Settings → API Keys</a> and create a key with <code>translate</code> scope.</p>
                </div>
            </div>
            <div class="step">
                <span class="step-num">2</span>
                <div>
                    <strong>Upload a document</strong>
                    <p><code>POST /api/upload</code> with your file and API key.</p>
                </div>
            </div>
            <div class="step">
                <span class="step-num">3</span>
                <div>
                    <strong>Stream or query status</strong>
                    <p><code>POST /graphql</code> (<code>query &#123; job(jobId: "...") &#125;</code>) or <code>POST /graphql/stream</code> (<code>subscription &#123; jobEvents &#125;</code>) until <code>status: "completed"</code>.</p>
                </div>
            </div>
            <div class="step">
                <span class="step-num">4</span>
                <div>
                    <strong>Download result &amp; VC receipt</strong>
                    <p><code>GET /api/download/&#123;job_id&#125;</code> for the translated file, plus <code>POST /graphql</code> <code>jobReceipt</code> for W3C VC v2.0 + hybrid PQC verification.</p>
                </div>
            </div>
        </div>
    </section>

    <!-- Authentication -->
    <section class="docs-section" id="auth">
        <h2>Authentication</h2>
        <p>Pass an API key via <code>X-API-Key</code> or an RFC 8037 EdDSA (<code>Ed25519</code>) JWT via <code>Authorization: Bearer</code> (verify tokens using <code>GET /.well-known/jwks.json</code>):</p>
        <div class="code-block">
            <pre>X-API-Key: itk_translate_your_key_here
Authorization: Bearer &lt;eddsa_jwt&gt;</pre>
        </div>
        <h3>Scopes</h3>
        <div class="scope-table">
            <div class="scope-row">
                <code class="scope read">read</code>
                <span>View jobs, download files, list languages/domains</span>
            </div>
            <div class="scope-row">
                <code class="scope translate">translate</code>
                <span>Everything in <code>read</code> + upload files, manage glossary</span>
            </div>
            <div class="scope-row">
                <code class="scope admin">admin</code>
                <span>Everything in <code>translate</code> + admin/superadmin API-key role access (excludes JWT-only key &amp; account management)</span>
            </div>
        </div>
    </section>

    <!-- Webhooks -->
    <section class="docs-section" id="webhooks">
        <h2>Webhooks</h2>
        <p>Add <code>webhook_url</code> when uploading to receive a callback when the job completes:</p>
        <div class="code-block">
            <pre>{`POST /api/upload
  -F "webhook_url=https://your-app.com/hooks/translation"`}</pre>
        </div>
        <p>InfiTrans will <code>POST</code> to your URL with:</p>
        <div class="code-block">
            <pre>{`{
  "event": "job.completed",
  "job_id": "jobs:abc123",
  "filename": "document.docx",
  "status": "completed",
  "download_url": "/api/download/jobs:abc123",
  "segments_count": 142,
  "duration_seconds": 45.2,
  "error": null,
  "timestamp": "2026-05-01T10:30:00Z"
}`}</pre>
        </div>
        <p>Verify the <code>X-InfiTrans-Signature</code> header (HMAC-SHA256) to ensure authenticity.</p>
    </section>

    <!-- Binary Streaming & Health Endpoints -->
    <section class="docs-section" id="endpoints">
        <h2>Binary Transfer &amp; Health Endpoints</h2>
        <p>
            All JSON metadata, jobs, segments, glossary queries, billing, and admin operations have cut over to
            <code>POST /graphql</code> and <code>POST /graphql/stream</code>. Only binary multipart/stream file transfers
            and <code>GET /api/health</code> remain on HTTP REST paths.
        </p>

        {#each endpoints as ep, i}
            <div class="endpoint" id={ep.path.replace(/[^a-z]/g, '-')}>
                <div class="endpoint-header">
                    <span class="method-badge" style="background: {methodColor(ep.method)}">{ep.method}</span>
                    <code class="endpoint-path">{ep.path}</code>
                    {#if ep.auth !== 'none'}
                        <span class="auth-badge">{ep.auth}</span>
                    {/if}
                </div>
                <p class="endpoint-desc">{ep.desc}</p>

                {#if ep.params.length > 0}
                    <table class="params-table">
                        <thead>
                            <tr><th>Parameter</th><th>Type</th><th>Required</th><th>Description</th></tr>
                        </thead>
                        <tbody>
                            {#each ep.params as p}
                                <tr>
                                    <td><code>{p.name}</code></td>
                                    <td>{p.type}</td>
                                    <td>{p.required ? '✓' : '—'}</td>
                                    <td>{p.desc}</td>
                                </tr>
                            {/each}
                        </tbody>
                    </table>
                {/if}

                <div class="code-example">
                    <div class="code-header">
                        <span>curl</span>
                        <button class="copy-btn" on:click={() => copyCode(ep.curl, i)}>
                            {copiedIdx === i ? '✓ Copied' : 'Copy'}
                        </button>
                    </div>
                    <pre>{ep.curl}</pre>
                </div>

                <div class="code-example response">
                    <div class="code-header"><span>Response</span></div>
                    <pre>{ep.response}</pre>
                </div>
            </div>
        {/each}
    </section>

    <!-- Native GraphProtocol (GAP v2.2.0 — Milestone M22+M23) -->
    <section class="docs-section" id="gap">
        <h2>Native GraphProtocol (GAP v2.2.0)</h2>
        <p>
            InfiTrans operates on a <strong>pure-native GraphProtocol (GAP v2.2.0, Milestone M22+M23)</strong> policy
            (all legacy external tool-bridge routes return <code>404</code>): <strong>Semantic-First Computer-Use
            Automation (<code>CUA-001</code>..<code>CUA-016</code>)</strong> across <code>15</code> supported branch
            protocols (<code>browser</code> CDP + W3C <code>navigator.modelContext</code> / <code>modelContextTools</code>,
            sandboxed or OS-AX <code>computer</code>, AX sensitive masking + spotlighting, Rule-of-Two
            <code>ApprovalProof</code> gates, SecretRef-only macros, and live-action <code>ResponseCache</code>
            exclusion), <strong>System-1 Decision v2</strong> via <code>Query.gap.decide</code>
            (<code>gemini_decisions</code>, <code>jev_lts</code>, <code>laya_serve</code> <code>0.6.0</code> /
            <code>Vega-U</code> <code>73,728</code> ctx, 2-key <code>NOUL</code> criteria
            <code>&#123;"true", "false"&#125;</code>, conformal warnings <code>GAP_DECISION_ABSTAIN</code>,
            <code>GAP_DECISION_REVIEW</code>, <code>GAP_DECISION_TRUNCATED</code>, and native PQC HTTPS TLS
            <code>[router]</code>), <code>POST /graphql</code> (APQ persisted queries,
            <code>@format(as: COLUMNAR)</code> segments, Cedar-isolated <code>OperationCache</code>, pre-parse
            <code>ResponseCache</code> fast-path), <code>POST /graphql/stream</code> (Bearer header auth only),
            <strong>A2A v1.0</strong> (<code>POST /a2a</code>), <strong>AG-UI v1.0</strong> (<code>POST /ag-ui</code>),
            <strong>RFC 8037 EdDSA</strong> JWKS (<code>GET /.well-known/jwks.json</code>), typed <code>gap.ngc.v1</code>
            NDJSON / <code>GAPB</code> v1 binary framing, BLAKE3-verified <code>SnapshotCache</code> envelopes,
            <code>TenantMicroBatchCoalescer</code>, and <strong>W3C VC v2.0</strong> execution receipts with classical
            (<code>eddsa-jcs-2022</code>) and hybrid post-quantum (<code>mldsa65-jcs-2026</code>) proofs.
        </p>
        <p>
            Public API and protocol endpoints authenticate with <code>Authorization: Bearer &lt;eddsa_jwt&gt;</code>
            or <code>X-API-Key</code> headers and enforce strict per-tenant isolation and server-verified
            <code>transport_origin</code> provenance (caller-supplied provenance keys fail closed with <code>403</code>).
        </p>

        <h3>GAP v2.2.0 (`M22+M23`): ArtifactRef &amp; CostBudgetCap, Vectorless Docs/UNO, A2A Dual-Tier Profiles, M21 Engine &amp; CUA</h3>
        <div class="scope-table">
            <div class="scope-row">
                <code class="scope read">CUA Branches &amp; Tiering</code>
                <span>
                    Execution tier priority (<code>0</code> structured API &lt; <code>1</code> browser
                    <code>modelContext</code> &lt; <code>2</code> browser AX tree &lt; <code>3</code> computer AX tree
                    &lt; <code>4</code> screen capture opt-in), <code>Permissions-Policy: tools=...</code> fail-closed,
                    <code>[REDACTED_SECRET]</code> password/PIN/OTP/card masking + untrusted AX spotlighting, optional
                    Set-of-Mark, incremental <code>nodeId</code> AX diffs, and <code>[0..1000]</code> normalized bounds.
                </span>
            </div>
            <div class="scope-row">
                <code class="scope translate">CUA Security &amp; Macros</code>
                <span>
                    Fail-closed URL validation (blocking <code>file:</code>, <code>javascript:</code>, <code>data:</code>,
                    <code>chrome:</code>, <code>about:</code>, embedded credentials), 23 default denied secret managers
                    &amp; shells, <code>prod</code> rejection of <code>local_desktop</code>, <code>ApprovalProof</code>
                    + <code>idempotencyKey</code> + Rule-of-Two escalation (<code>403 GAP_APPROVAL_REQUIRED</code>),
                    deterministic SecretRef-only macros, and live CUA exclusion from <code>ResponseCache</code> / pre-parse cache.
                </span>
            </div>
            <div class="scope-row">
                <code class="scope read">System-1 Decision v2</code>
                <span>
                    Zero-output-token routing via <code>gemini_decisions</code>, <code>jev_lts</code>, and
                    <code>laya_serve</code> <code>0.6.0</code> (<code>Vega-U</code> <code>73,728</code> context window),
                    enforcing 2-key <code>NOUL</code> criteria <code>&#123;"true", "false"&#125;</code>, conformal
                    warning codes (<code>GAP_DECISION_ABSTAIN</code>, <code>GAP_DECISION_REVIEW</code>,
                    <code>GAP_DECISION_TRUNCATED</code>), and native PQC HTTPS TLS <code>[router]</code> modes
                    (<code>hybrid_preferred</code>, <code>hybrid_strict</code>, <code>classical_only</code>).
                </span>
            </div>
            <div class="scope-row">
                <code class="scope translate">Runtime, GAPB v1 &amp; Caches</code>
                <span>
                    LMAX Disruptor ring-buffer execution (<code>work_stealing</code> / <code>ThreadPerCore</code>),
                    <code>TenantMicroBatchCoalescer</code>, <code>GAPB</code> v1 binary IPC (<code>MAGIC = "GAPB"</code>),
                    Cedar-isolated <code>OperationCache</code>, pre-parse <code>ResponseCache</code> fast-path (bypassing
                    live CUA, receipts, dry-run, tainted flows, and SSE), and atomic BLAKE3 <code>SnapshotCacheEnvelope</code>.
                </span>
            </div>
            <div class="scope-row">
                <code class="scope read">CLI &amp; Native Policy</code>
                <span>
                    Supports <code>gap &#123;exec, ls, search, schema, decide, hub&#125;</code> and
                    <code>infitrans gap &#123;query, decide, a2a, stream, validate-uri, sas, cua-validate, cua-tier, cua-compile-macro, cua-spotlight&#125;</code>
                    with <code>EdDSA</code> JWKS verification and 9-scheme <code>EndpointUri</code> validation.
                    Strictly native-only policy: all legacy external bridge routes return <code>404</code>.
                </span>
            </div>
        </div>

        {#each gapEndpoints as ep, i}
            <div class="endpoint" id={'gap-' + ep.path.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '')}>
                <div class="endpoint-header">
                    <span class="method-badge" style="background: {methodColor(ep.method)}">{ep.method}</span>
                    <code class="endpoint-path">{ep.path}</code>
                    {#if ep.auth !== 'none'}
                        <span class="auth-badge">{ep.auth}</span>
                    {/if}
                </div>
                <p class="endpoint-desc">{ep.desc}</p>

                {#if ep.params.length > 0}
                    <table class="params-table">
                        <thead>
                            <tr><th>Parameter</th><th>Type</th><th>Required</th><th>Description</th></tr>
                        </thead>
                        <tbody>
                            {#each ep.params as p}
                                <tr>
                                    <td><code>{p.name}</code></td>
                                    <td>{p.type}</td>
                                    <td>{p.required ? '✓' : '—'}</td>
                                    <td>{p.desc}</td>
                                </tr>
                            {/each}
                        </tbody>
                    </table>
                {/if}

                <div class="code-example">
                    <div class="code-header">
                        <span>curl</span>
                        <button class="copy-btn" on:click={() => copyCode(ep.curl, endpoints.length + i)}>
                            {copiedIdx === endpoints.length + i ? '✓ Copied' : 'Copy'}
                        </button>
                    </div>
                    <pre>{ep.curl}</pre>
                </div>

                <div class="code-example response">
                    <div class="code-header"><span>Response</span></div>
                    <pre>{ep.response}</pre>
                </div>
            </div>
        {/each}
    </section>

    <!-- Error Codes -->
    <section class="docs-section" id="errors">
        <h2>Error Codes</h2>
        <table class="params-table">
            <thead><tr><th>Code</th><th>Meaning</th></tr></thead>
            <tbody>
                <tr><td><code>400</code></td><td>Bad request — invalid parameters</td></tr>
                <tr><td><code>401</code></td><td>Unauthorized — missing or invalid API key</td></tr>
                <tr><td><code>403</code></td><td>Forbidden — insufficient scope, registration disabled, or spoofed transport provenance (<code>OPS-056</code>)</td></tr>
                <tr><td><code>404</code></td><td>Not found — unknown, retired REST, or disabled legacy external bridge route</td></tr>
                <tr><td><code>413</code></td><td>File too large (default limit: 50MB)</td></tr>
                <tr><td><code>422</code></td><td>GAP_VALIDATION_ERROR — GraphQL batch array rejected or gated introspection query</td></tr>
                <tr><td><code>429</code></td><td>Rate limited — too many requests or quota exceeded</td></tr>
                <tr><td><code>500</code></td><td>Internal server error</td></tr>
            </tbody>
        </table>
    </section>
</div>

<style>
    .docs-page {
        max-width: 860px;
        margin: 0 auto;
        padding: 40px 24px 80px;
        font-family: 'Inter', -apple-system, sans-serif;
    }

    .docs-header {
        margin-bottom: 40px;
    }

    .docs-header h1 {
        font-size: 2rem;
        font-weight: 800;
        color: var(--text-primary, #f4f4f5);
        margin: 8px 0 4px;
    }

    .docs-subtitle {
        color: var(--text-muted, #71717a);
        font-size: 1rem;
    }

    .docs-section {
        margin-bottom: 48px;
    }

    .docs-section h2 {
        font-size: 1.4rem;
        font-weight: 700;
        color: var(--text-primary, #f4f4f5);
        margin: 0 0 16px;
        padding-bottom: 8px;
        border-bottom: 1px solid rgba(255,255,255,0.08);
    }

    .docs-section h3 {
        font-size: 1.05rem;
        font-weight: 600;
        color: var(--text-primary, #f4f4f5);
        margin: 20px 0 10px;
    }

    .docs-section p {
        color: var(--text-secondary, #a1a1aa);
        font-size: 0.92rem;
        line-height: 1.6;
        margin: 0 0 12px;
    }

    /* Steps */
    .steps {
        display: grid;
        gap: 16px;
    }

    .step {
        display: flex;
        gap: 14px;
        align-items: flex-start;
        padding: 16px;
        background: rgba(255,255,255,0.03);
        border: 1px solid rgba(255,255,255,0.06);
        border-radius: 10px;
    }

    .step-num {
        min-width: 28px;
        height: 28px;
        display: flex;
        align-items: center;
        justify-content: center;
        background: var(--accent, #a78bfa);
        color: #fff;
        font-size: 0.82rem;
        font-weight: 700;
        border-radius: 50%;
    }

    .step strong {
        color: var(--text-primary, #f4f4f5);
        display: block;
        margin-bottom: 2px;
    }

    .step p {
        margin: 0;
        font-size: 0.85rem;
    }

    /* Scope table */
    .scope-table { display: grid; gap: 8px; margin-top: 8px; }

    .scope-row {
        display: flex;
        gap: 12px;
        align-items: center;
        font-size: 0.88rem;
        color: var(--text-secondary, #a1a1aa);
    }

    .scope {
        padding: 3px 10px;
        border-radius: 4px;
        font-size: 0.78rem;
        font-weight: 700;
    }

    .scope.read { background: rgba(59,130,246,0.15); color: #3b82f6; }
    .scope.translate { background: rgba(167,139,250,0.15); color: #a78bfa; }
    .scope.admin { background: rgba(239,68,68,0.15); color: #ef4444; }

    /* Endpoint */
    .endpoint {
        margin-bottom: 32px;
        padding: 20px;
        background: rgba(255,255,255,0.02);
        border: 1px solid rgba(255,255,255,0.06);
        border-radius: 12px;
    }

    .endpoint-header {
        display: flex;
        align-items: center;
        gap: 10px;
        margin-bottom: 8px;
    }

    .method-badge {
        padding: 3px 8px;
        border-radius: 4px;
        font-size: 0.72rem;
        font-weight: 800;
        color: #fff;
    }

    .endpoint-path {
        font-size: 0.95rem;
        color: var(--text-primary, #f4f4f5);
    }

    .auth-badge {
        font-size: 0.72rem;
        padding: 2px 8px;
        border-radius: 4px;
        background: rgba(167,139,250,0.12);
        color: #a78bfa;
        font-weight: 600;
    }

    .endpoint-desc {
        margin: 0 0 12px;
    }

    /* Tables */
    .params-table {
        width: 100%;
        border-collapse: collapse;
        font-size: 0.85rem;
        margin-bottom: 16px;
    }

    .params-table th {
        text-align: left;
        padding: 8px 10px;
        color: var(--text-muted, #71717a);
        font-size: 0.75rem;
        text-transform: uppercase;
        letter-spacing: 0.05em;
        border-bottom: 1px solid rgba(255,255,255,0.08);
    }

    .params-table td {
        padding: 8px 10px;
        color: var(--text-secondary, #a1a1aa);
        border-bottom: 1px solid rgba(255,255,255,0.04);
    }

    .params-table code {
        font-size: 0.82rem;
        color: var(--accent, #a78bfa);
    }

    /* Code blocks */
    .code-block, .code-example {
        background: rgba(0,0,0,0.3);
        border: 1px solid rgba(255,255,255,0.06);
        border-radius: 8px;
        overflow: hidden;
        margin-bottom: 12px;
    }

    .code-block pre, .code-example pre {
        padding: 14px 16px;
        margin: 0;
        font-size: 0.82rem;
        line-height: 1.5;
        color: #d4d4d8;
        overflow-x: auto;
        white-space: pre-wrap;
        word-break: break-word;
    }

    .code-header {
        display: flex;
        justify-content: space-between;
        align-items: center;
        padding: 6px 14px;
        background: rgba(255,255,255,0.04);
        font-size: 0.75rem;
        color: var(--text-muted, #71717a);
        font-weight: 600;
        text-transform: uppercase;
        letter-spacing: 0.04em;
    }

    .copy-btn {
        padding: 2px 10px;
        background: transparent;
        border: 1px solid rgba(255,255,255,0.1);
        color: var(--text-muted, #71717a);
        border-radius: 4px;
        font-size: 0.72rem;
        cursor: pointer;
        transition: all 0.15s;
    }

    .copy-btn:hover {
        background: rgba(255,255,255,0.06);
        color: var(--text-primary, #f4f4f5);
    }

    .response pre {
        color: #86efac;
    }

    code {
        font-size: 0.85em;
        background: rgba(255,255,255,0.06);
        padding: 1px 5px;
        border-radius: 3px;
        color: var(--accent, #a78bfa);
    }

    @media (max-width: 640px) {
        .docs-page { padding: 24px 16px 60px; }
        .endpoint { padding: 14px; }
    }
</style>
