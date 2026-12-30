/**
 * DeepSeek-Harness (`@deepseek-agent/cli`) Cordis Plugin for InfiTrans & Omni (GAP v2.2.0, Strict Native).
 *
 * Registers `infitrans_translate`, `infitrans_verify_pair`,
 * `infitrans_gap_verify_receipt`, `infitrans_gap_query`,
 * `infitrans_gap_decide`, and `infitrans_gap_a2a_send` on `ctx.tools`
 * following the 3-part Capability Seam contract (`ctx.subprocess` + `packages/spill`).
 */

export interface ToolExecutionContext {
  subprocess?: {
    exec(cmd: string, args: string[], opts?: { cwd?: string; timeoutMs?: number }): Promise<{
      exitCode: number
      stdout: string
      stderr: string
    }>
  }
}

export interface CordisContext extends ToolExecutionContext {
  tools?: {
    register(spec: {
      name: string
      description: string
      parameters: Record<string, unknown>
      execute(args: Record<string, unknown>, ctx: ToolExecutionContext): Promise<unknown>
    }): void
  }
}

export const name = 'infitrans-omni-plugin'

export function apply(ctx: CordisContext): void {
  if (!ctx.tools) return

  ctx.tools.register({
    name: 'infitrans_translate',
    description:
      'Translate documents (docx, xlsx, pptx, epub, md, txt, csv, pdf, png, jpg, jpeg, webp, tiff) with layout preservation, System-1 calibrated QE confidence, auto-domain routing, and incremental .i18n.yaml section-hash pairing.',
    parameters: {
      type: 'object',
      required: ['file', 'target'],
      properties: {
        file: { type: 'string', description: 'Path to source document' },
        target: { type: 'string', description: 'Target ISO 639-1 language code (e.g. vi, en, ja)' },
        source: { type: 'string', default: 'auto', description: 'Source language code or auto' },
        domain: {
          type: 'string',
          default: 'auto',
          description: 'Domain code (auto, general, it_software, legal, medical, finance, marketing)',
        },
        incremental: {
          type: 'boolean',
          default: false,
          description: 'Reuse unchanged sections via .i18n.yaml section-hash sidecar',
        },
        output: { type: 'string', description: 'Custom output directory path' },
        glossary: { type: 'string', description: 'Path to CSV, TSV, XLSX, or JSON glossary file' },
        sidecar: { type: 'string', description: 'Explicit path to .i18n.yaml sidecar' },
        spill: { type: 'boolean', default: false, description: 'Spill oversized output to disk' },
        export_xliff: { type: 'boolean', default: false, description: 'Also export bilingual XLIFF' },
        xliff_version: { type: 'string', default: '2.1', description: 'XLIFF version (1.2 or 2.1)' },
        no_translate: { type: 'boolean', default: false, description: 'Export blank XLIFF only' },
        import_xliff: { type: 'string', description: 'Import reviewed XLIFF to reconstruct document' },
        emit_receipt: { type: 'boolean', default: false, description: 'Emit signed W3C VC v2.0 GAP execution receipt beside output' },
        receipt_key: { type: 'string', description: 'Optional Ed25519 PKCS#8 PEM private key path for GAP receipt signing' },
      },
    },
    async execute(args, execCtx) {
      const cliArgs = [
        'translate',
        '-f',
        String(args.file),
        '-t',
        String(args.target),
        '-s',
        String(args.source ?? 'auto'),
        '--domain',
        String(args.domain ?? 'auto'),
        '--json',
      ]
      if (args.incremental) {
        cliArgs.push('--incremental')
      }
      if (args.output) {
        cliArgs.push('-o', String(args.output))
      }
      if (args.glossary) {
        cliArgs.push('--glossary', String(args.glossary))
      }
      if (args.sidecar) {
        cliArgs.push('--sidecar', String(args.sidecar))
      }
      if (args.spill) {
        cliArgs.push('--spill')
      }
      if (args.export_xliff) {
        cliArgs.push('--export-xliff')
      }
      if (args.xliff_version) {
        cliArgs.push('--xliff-version', String(args.xliff_version))
      }
      if (args.no_translate) {
        cliArgs.push('--no-translate')
      }
      if (args.import_xliff) {
        cliArgs.push('--import-xliff', String(args.import_xliff))
      }
      if (args.emit_receipt) {
        cliArgs.push('--emit-receipt')
      }
      if (args.receipt_key) {
        cliArgs.push('--receipt-key', String(args.receipt_key))
      }
      if (!execCtx.subprocess) {
        throw new Error('Capability seam ctx.subprocess is required to run infitrans')
      }
      const res = await execCtx.subprocess.exec('infitrans', cliArgs, { timeoutMs: 3_600_000 })
      try {
        return JSON.parse(res.stdout)
      } catch {
        return {
          status: res.exitCode === 0 ? 'completed' : 'failed',
          raw_stdout: res.stdout,
          raw_stderr: res.stderr,
          exit_code: res.exitCode,
        }
      }
    },
  })

  ctx.tools.register({
    name: 'infitrans_verify_pair',
    description:
      'Verify structural alignment and per-section SHA-256 hashes between a source Markdown document, its translation, and its .i18n.yaml sidecar.',
    parameters: {
      type: 'object',
      required: ['source', 'target'],
      properties: {
        source: { type: 'string', description: 'Path to source Markdown file' },
        target: { type: 'string', description: 'Path to translated Markdown file' },
        write: { type: 'boolean', default: false, description: 'Write/update the .i18n.yaml sidecar' },
      },
    },
    async execute(args, execCtx) {
      const cliArgs = [
        'verify-pair',
        '-s',
        String(args.source),
        '-t',
        String(args.target),
        '--json',
      ]
      if (args.write) {
        cliArgs.push('--write')
      }
      if (!execCtx.subprocess) {
        throw new Error('Capability seam ctx.subprocess is required to run infitrans')
      }
      const res = await execCtx.subprocess.exec('infitrans', cliArgs, { timeoutMs: 60_000 })
      try {
        return JSON.parse(res.stdout)
      } catch {
        return {
          status: res.exitCode === 0 ? 'completed' : 'failed',
          raw_stdout: res.stdout,
          raw_stderr: res.stderr,
          exit_code: res.exitCode,
        }
      }
    },
  })

  ctx.tools.register({
    name: 'infitrans_gap_verify_receipt',
    description:
      'Verify a W3C VC v2.0 EdDSA-JCS-2022 GAP execution receipt offline against an Ed25519 SPKI PEM or OKP JWK public key.',
    parameters: {
      type: 'object',
      required: ['receipt_file', 'pubkey'],
      properties: {
        receipt_file: { type: 'string', description: 'Path to *.receipt.vc.json file' },
        pubkey: {
          type: 'string',
          description: 'Ed25519 SPKI PEM / OKP JWK public key file path (or inline PEM/JWK)',
        },
        expected_spec_hash: {
          type: 'string',
          description: 'Optional expected 64-hex BLAKE3 spec hash',
        },
        expected_policy_version: {
          type: 'string',
          description: 'Optional expected Cedar policy version hex string',
        },
      },
    },
    async execute(args, execCtx) {
      const cliArgs = [
        'gap',
        'verify-receipt',
        String(args.receipt_file),
        '--pubkey',
        String(args.pubkey),
        '--json',
      ]
      if (args.expected_spec_hash) {
        cliArgs.push('--expected-spec-hash', String(args.expected_spec_hash))
      }
      if (args.expected_policy_version) {
        cliArgs.push('--expected-policy-version', String(args.expected_policy_version))
      }
      if (!execCtx.subprocess) {
        throw new Error('Capability seam ctx.subprocess is required to run infitrans')
      }
      const res = await execCtx.subprocess.exec('infitrans', cliArgs, { timeoutMs: 30_000 })
      try {
        return JSON.parse(res.stdout)
      } catch {
        return {
          status: res.exitCode === 0 ? 'completed' : 'failed',
          raw_stdout: res.stdout,
          raw_stderr: res.stderr,
          exit_code: res.exitCode,
        }
      }
    },
  })

  const runInfiTransJson = async (execCtx: any, cliArgs: string[]) => {
    if (!execCtx.subprocess) {
      throw new Error('Capability seam ctx.subprocess is required to run infitrans')
    }
    const res = await execCtx.subprocess.exec('infitrans', cliArgs, { timeoutMs: 60_000 })
    try {
      return JSON.parse(res.stdout)
    } catch {
      return {
        status: res.exitCode === 0 ? 'completed' : 'failed',
        raw_stdout: res.stdout,
        raw_stderr: res.stderr,
        exit_code: res.exitCode,
      }
    }
  }

  ctx.tools.register({
    name: 'infitrans_gap_query',
    description:
      'Execute a native GraphProtocol (GAP v2.2.0) GraphQL query or mutation against a GAP Gateway (HTTP/HTTPS or unix:// local IPC with auto/json/GAPB v1 binary framing; supports APQ and columnar decode).',
    parameters: {
      type: 'object',
      required: ['query'],
      properties: {
        query: { type: 'string', description: 'GraphQL query or mutation string' },
        endpoint: { type: 'string', description: 'GAP Gateway URL or unix:///path/to.sock (defaults to GAP_GATEWAY_URL)' },
        variables: { type: 'string', description: 'JSON object string of GraphQL variables' },
        operation_name: { type: 'string', description: 'Optional GraphQL operation name' },
        token_env: {
          type: 'string',
          description: 'Environment variable holding Bearer token (defaults to GAP_GATEWAY_TOKEN)',
        },
        receipt: {
          type: 'boolean',
          default: false,
          description: 'Request GAP execution receipt (X-GAP-Receipt: true)',
        },
        persisted: {
          type: 'boolean',
          default: false,
          description: 'Use APQ SHA-256 persisted operation negotiation',
        },
        columnar: {
          type: 'boolean',
          default: false,
          description: 'Decode columnar Table payloads in response JSON',
        },
        framing: {
          type: 'string',
          default: 'auto',
          description: 'Unix socket framing mode: auto, json, or binary (GAPB v1)',
        },
      },
    },
    async execute(args, execCtx) {
      const cliArgs = ['gap', 'query', '--query', String(args.query), '--json']
      if (args.endpoint) {
        cliArgs.push('--endpoint', String(args.endpoint))
      }
      if (args.variables) {
        cliArgs.push('--variables', String(args.variables))
      }
      if (args.operation_name) {
        cliArgs.push('--operation-name', String(args.operation_name))
      }
      if (args.token_env) {
        cliArgs.push('--token-env', String(args.token_env))
      }
      if (args.receipt) {
        cliArgs.push('--receipt')
      }
      if (args.persisted) {
        cliArgs.push('--persisted')
      }
      if (args.columnar) {
        cliArgs.push('--columnar')
      }
      if (args.framing) {
        cliArgs.push('--framing', String(args.framing))
      }
      return runInfiTransJson(execCtx, cliArgs)
    },
  })

  ctx.tools.register({
    name: 'infitrans_gap_decide',
    description:
      'Run a GAP v2.2.0 System-1 Decision v2 query (CHOICE, SCORE, or NOUL with optional 2-key {"true","false"} criteria) via a GAP Gateway (HTTP/unix://) or local InfiTrans System-1 fallback.',
    parameters: {
      type: 'object',
      required: ['question'],
      properties: {
        question: { type: 'string', description: 'Decision question prompt' },
        kind: {
          type: 'string',
          default: 'choice',
          description: 'Question kind: choice, score, or noul',
        },
        choices: { type: 'string', description: 'Comma-separated or JSON array/object of candidate choices' },
        criteria: {
          type: 'string',
          description: 'Optional JSON object criteria (e.g. 2-key {"true":"...","false":"..."} for NOUL)',
        },
        context: { type: 'string', description: 'Optional JSON object context payload' },
        key: { type: 'string', default: 'decision', description: 'Answer key name' },
        gateway: { type: 'string', description: 'Optional GAP Gateway base URL (uses local System-1 if omitted)' },
        token_env: {
          type: 'string',
          description: 'Environment variable holding Bearer token (defaults to GAP_GATEWAY_TOKEN)',
        },
      },
    },
    async execute(args, execCtx) {
      const cliArgs = ['gap', 'decide', '--question', String(args.question), '--json']
      if (args.kind) {
        cliArgs.push('--kind', String(args.kind))
      }
      if (args.choices) {
        cliArgs.push('--choices', String(args.choices))
      }
      if (args.criteria) {
        cliArgs.push('--criteria', String(args.criteria))
      }
      if (args.context) {
        cliArgs.push('--context', String(args.context))
      }
      if (args.key) {
        cliArgs.push('--key', String(args.key))
      }
      if (args.gateway) {
        cliArgs.push('--gateway', String(args.gateway))
      }
      if (args.token_env) {
        cliArgs.push('--token-env', String(args.token_env))
      }
      return runInfiTransJson(execCtx, cliArgs)
    },
  })

  ctx.tools.register({
    name: 'infitrans_gap_a2a_send',
    description:
      'Send an A2A message (plain text or native GraphQL payload) to a GAP v2.2.0 A2A Gateway endpoint.',
    parameters: {
      type: 'object',
      properties: {
        text: { type: 'string', description: 'Plain-text A2A message body' },
        gapql: {
          type: 'string',
          description: 'GraphQL query/mutation string sent as an A2A application/gapql DataPart',
        },
        variables: { type: 'string', description: 'Optional JSON object string for GraphQL variables' },
        context_id: { type: 'string', description: 'Optional A2A conversation contextId' },
        gateway: { type: 'string', description: 'GAP Gateway base URL (defaults to GAP_GATEWAY_URL)' },
        token_env: {
          type: 'string',
          description: 'Environment variable holding Bearer token (defaults to GAP_GATEWAY_TOKEN)',
        },
      },
    },
    async execute(args, execCtx) {
      const cliArgs = ['gap', 'a2a', 'send', '--json']
      if (args.text) {
        cliArgs.push('--text', String(args.text))
      }
      if (args.gapql) {
        cliArgs.push('--gapql', String(args.gapql))
      }
      if (args.variables) {
        cliArgs.push('--variables', String(args.variables))
      }
      if (args.context_id) {
        cliArgs.push('--context-id', String(args.context_id))
      }
      if (args.gateway) {
        cliArgs.push('--gateway', String(args.gateway))
      }
      if (args.token_env) {
        cliArgs.push('--token-env', String(args.token_env))
      }
      return runInfiTransJson(execCtx, cliArgs)
    },
  })
}
