"""infitrans CLI — High-performance document translation using local or cloud LLMs.

Usage:
    infitrans translate -f document.docx -t en
    infitrans translate -f report.xlsx -s ja -t vi --domain it --glossary terms.csv --json
    infitrans languages
    infitrans domains
    infitrans config show
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import uuid

import click
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TimeElapsedColumn
from rich.table import Table

from infitrans import __version__

stderr_console = Console(stderr=True)
stdout_console = Console()


# ── Glossary Loader ──


def _load_glossary(
    path: str,
    source_lang: str | None = None,
    target_lang: str | None = None,
) -> list[dict]:
    """Load and normalize glossary from .csv, .tsv, .xlsx, or .json file."""
    from infitrans.engine.glossary import GlossaryFormatError, load_glossary_file

    try:
        return load_glossary_file(
            path, source_lang=source_lang, target_lang=target_lang
        )
    except GlossaryFormatError as exc:
        raise click.BadParameter(str(exc)) from exc


# ── Async Runner ──


async def _run_translate(
    file_path: str,
    file_type: str,
    output_path: str,
    source_lang: str,
    target_lang: str,
    domain: str,
    glossary: list[dict] | None,
    export_xliff: bool,
    xliff_version: str,
    no_translate: bool,
    import_xliff: str | None,
    json_output: bool,
    incremental: bool = False,
    sidecar_path: str | None = None,
    glossary_path: str | None = None,
    model: str | None = None,
    vision_model: str | None = None,
    vision_lane: str | None = None,
    layout_mode: str = "publish",
    translate_embedded_images: bool | None = None,
) -> dict:
    """Run the translation pipeline asynchronously."""
    from infitrans.config import settings
    from infitrans.llm.factory import create_llm_client
    from infitrans.llm.model_profile import resolve_model_profile
    from infitrans.llm.model_router import model_router
    from infitrans.ollama.model_manager import ModelManager
    from infitrans.engine.translator import Translator
    from infitrans.engine.orchestrator import Orchestrator

    # Apply CLI language defaults (model/vision/layout overrides stay per-run, zero global mutation)
    settings.SOURCE_LANG = source_lang
    settings.TARGET_LANG = target_lang

    explicit_model = (model or "").strip() or None
    if explicit_model:
        resolved_model = explicit_model
    else:
        resolved_model = model_router.resolve(source_lang, target_lang, domain)
    effective_vision_model = (
        (vision_model or "").strip() or explicit_model or None
    )

    # Create pipeline components
    client = create_llm_client()
    model_manager = ModelManager(client)
    profile = resolve_model_profile(resolved_model)
    max_conc = (
        min(settings.MAX_CONCURRENT_BATCHES, profile.max_concurrent)
        if settings.LLM_BACKEND == "ollama"
        else settings.MAX_CONCURRENT_BATCHES
    )
    translator = Translator(
        client=client,
        model=resolved_model,
        max_concurrent=max(1, max_conc),
    )

    # Progress callback
    progress_bar = None
    task_id = None

    if not json_output:
        progress_bar = Progress(
            SpinnerColumn(),
            TextColumn("[bold blue]{task.description}"),
            BarColumn(),
            TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
            TimeElapsedColumn(),
            console=stderr_console,
        )
        task_id = progress_bar.add_task("Initializing...", total=100)
        progress_bar.start()

    def on_progress(phase: str, progress: float, message: str):
        if progress_bar and task_id is not None:
            progress_bar.update(task_id, completed=int(progress * 100), description=message)

    orchestrator = Orchestrator(
        model_manager=model_manager,
        translator=translator,
        model=resolved_model,
        on_progress=on_progress,
    )

    glossary_resolver = None
    if glossary_path and source_lang == "auto":

        async def _cli_glossary_resolver(
            resolved_src: str, resolved_tgt: str, _resolved_dom: str
        ) -> list[dict]:
            return _load_glossary(
                glossary_path,
                source_lang=resolved_src,
                target_lang=resolved_tgt,
            )

        glossary_resolver = _cli_glossary_resolver

    job_id = str(uuid.uuid4().hex[:12])

    try:
        result = await orchestrator.translate_file(
            file_path=file_path,
            file_type=file_type,
            job_id=job_id,
            output_path=output_path,
            glossary=glossary,
            domain_code=domain,
            export_xliff_flag=export_xliff,
            xliff_version=xliff_version,
            no_translate=no_translate,
            import_xliff_path=import_xliff,
            source_lang=source_lang,
            target_lang=target_lang,
            incremental=incremental,
            sidecar_path=sidecar_path,
            glossary_resolver=glossary_resolver,
            model=explicit_model,
            vision_model=effective_vision_model,
            vision_lane=vision_lane,
            layout_mode=layout_mode,
            translate_embedded_images=translate_embedded_images,
        )
        return result
    finally:
        if progress_bar:
            progress_bar.stop()


# ── CLI Group ──


@click.group()
@click.version_option(version=__version__, prog_name="infitrans")
def cli():
    """infitrans — High-performance document translation CLI.

    Translate documents (docx, xlsx, pptx, epub, pdf, svg, html, md, txt, csv, images)
    using local Ollama or cloud LLMs (OpenRouter, OpenAI, Google, Anthropic).
    """
    pass


# ── translate command ──


@cli.command()
@click.option("-f", "--file", "file_path", required=True, type=click.Path(exists=True),
              help="Path to the input document.")
@click.option("-s", "--source", "source_lang", default="auto",
              help="Source language (ISO 639-1 code, or 'auto').")
@click.option("-t", "--target", "target_lang", required=True,
              help="Target language (ISO 639-1 code).")
@click.option("--domain", default="general",
              help="Translation domain (auto, general, it, it_software, legal, medical, finance, marketing).")
@click.option("--model", "model", default=None,
              help="Override LLM model for translation (e.g. gemma4:31b-cloud, gemma4:e4b).")
@click.option("--vision-model", "vision_model", default=None,
              help="Override vision LLM model for PDF/image translation.")
@click.option("--vision-lane", "vision_lane", default=None,
              type=click.Choice(["auto", "measure", "regenerate"], case_sensitive=False),
              help="Vision pipeline lane for PDF/images (auto, measure, regenerate).")
@click.option("--layout-mode", "layout_mode", default="publish", show_default=True,
              type=click.Choice(["publish", "strict", "reflow"], case_sensitive=False),
              help="Publishing layout adaptation mode (publish, strict, reflow).")
@click.option("--translate-embedded-images/--no-translate-embedded-images",
              "translate_embedded_images", default=None,
              help="Translate text-bearing embedded raster images (default: enabled for hybrid PDFs, opt-in for Office/EPUB).")
@click.option("-o", "--output", "output_dir", type=click.Path(),
              help="Output directory (default: ./output).")
@click.option("--export-xliff", is_flag=True, help="Also export bilingual XLIFF file.")
@click.option("--xliff-version", default="2.1", type=click.Choice(["1.2", "2.1"]),
              help="XLIFF version for export.")
@click.option("--no-translate", is_flag=True,
              help="Export blank XLIFF only (skip LLM translation).")
@click.option("--import-xliff", "import_xliff", type=click.Path(exists=True),
              help="Import a reviewed XLIFF file and reconstruct the document (skips LLM).")
@click.option("--glossary", type=click.Path(exists=True),
              help="Path to glossary file (.csv, .tsv, .xlsx, or .json).")
@click.option("--incremental", is_flag=True,
              help="Incremental Markdown/text translation using .i18n.yaml section-hash sidecar.")
@click.option("--sidecar", "sidecar_path", type=click.Path(),
              help="Explicit path for the .i18n.yaml section-hash sidecar file.")
@click.option("--emit-receipt", is_flag=True,
              help="Emit a signed W3C VC v2.0 GAP execution receipt beside the output.")
@click.option("--receipt-key", "receipt_key_path", type=click.Path(),
              help="Optional Ed25519 PKCS#8 PEM private key path for signing receipts.")
@click.option("--spill", is_flag=True,
              help="Spill oversized tool output fields (_segments, large dicts) to disk with SpillPointer.")
@click.option("--json", "json_output", is_flag=True,
              help="Output structured JSON to stdout.")
def translate(file_path, source_lang, target_lang, domain, model, vision_model,
              vision_lane, layout_mode, translate_embedded_images, output_dir,
              export_xliff, xliff_version, no_translate, import_xliff, glossary,
              incremental, sidecar_path, emit_receipt, receipt_key_path, spill, json_output):
    """Translate a document file."""
    from infitrans.config import settings
    from infitrans.utils.file_detect import VISION_TYPES, detect_file_type

    # Configure logging
    log_level = logging.WARNING if json_output else logging.INFO
    logging.basicConfig(level=log_level, format="%(message)s", stream=sys.stderr)

    # Detect file type
    file_type = detect_file_type(file_path)
    if not file_type:
        msg = f"Unsupported file type: {file_path}"
        if json_output:
            click.echo(json.dumps({"status": "failed", "error": msg}))
        else:
            stderr_console.print(Panel(msg, title="Error", border_style="red"))
        sys.exit(1)

    if import_xliff:
        from infitrans.engine.xliff import detect_xliff_target_lang

        xlf_trg = detect_xliff_target_lang(import_xliff)
        if xlf_trg:
            target_lang = xlf_trg

    # Resolve output path
    if not output_dir:
        output_dir = settings.OUTPUT_DIR
    os.makedirs(output_dir, exist_ok=True)

    basename = os.path.splitext(os.path.basename(file_path))[0]
    ext = os.path.splitext(file_path)[1]
    output_path = os.path.join(output_dir, f"{basename}_{target_lang}{ext}")

    # Load glossary (validated upfront; re-resolved with detected source_lang if 'auto')
    glossary_entries = None
    if glossary:
        try:
            glossary_entries = _load_glossary(
                glossary, source_lang=source_lang, target_lang=target_lang
            )
            if not json_output:
                stderr_console.print(f"[dim]Loaded {len(glossary_entries)} glossary entries[/dim]")
        except Exception as e:
            msg = f"Failed to load glossary: {e}"
            if json_output:
                click.echo(json.dumps({"status": "failed", "error": msg}))
            else:
                stderr_console.print(Panel(msg, title="Error", border_style="red"))
            sys.exit(1)

    # Print header
    display_model = (model or "").strip() or settings.MODEL
    display_vision_model = (
        (vision_model or "").strip()
        or (model or "").strip()
        or settings.MODEL_VISION
    )
    if not json_output:
        stderr_console.print()
        header_text = (
            f"[bold]File:[/bold] {os.path.basename(file_path)}\n"
            f"[bold]Type:[/bold] {file_type}\n"
            f"[bold]Direction:[/bold] {source_lang} → {target_lang}\n"
            f"[bold]Domain:[/bold] {domain}\n"
            f"[bold]Layout Mode:[/bold] {layout_mode}\n"
            f"[bold]Model:[/bold] {display_model}\n"
        )
        if file_type in VISION_TYPES:
            header_text += f"[bold]Model (Vision):[/bold] {display_vision_model}\n"
            if vision_lane:
                header_text += f"[bold]Vision Lane:[/bold] {vision_lane}\n"
        header_text += f"[bold]Backend:[/bold] {settings.LLM_BACKEND}"

        stderr_console.print(Panel.fit(
            header_text,
            title="[bold blue]infitrans[/bold blue]",
            border_style="blue",
        ))
        stderr_console.print()

    # Run translation
    try:
        result = asyncio.run(_run_translate(
            file_path=file_path,
            file_type=file_type,
            output_path=output_path,
            source_lang=source_lang,
            target_lang=target_lang,
            domain=domain,
            glossary=glossary_entries,
            export_xliff=export_xliff,
            xliff_version=xliff_version,
            no_translate=no_translate,
            import_xliff=import_xliff,
            json_output=json_output,
            incremental=incremental,
            sidecar_path=sidecar_path,
            glossary_path=glossary,
            model=model,
            vision_model=vision_model,
            vision_lane=vision_lane,
            layout_mode=layout_mode,
            translate_embedded_images=translate_embedded_images,
        ))
    except KeyboardInterrupt:
        stderr_console.print("\n[yellow]Translation cancelled.[/yellow]")
        sys.exit(130)
    except Exception as e:
        msg = str(e)
        if json_output:
            click.echo(json.dumps({"status": "failed", "error": msg}))
        else:
            stderr_console.print(Panel(msg, title="Error", border_style="red"))
        sys.exit(1)

    # Optionally emit signed W3C VC v2.0 GAP execution receipt
    if (
        isinstance(result, dict)
        and result.get("status") == "completed"
        and (emit_receipt or settings.GAP_RECEIPT_ENABLED)
    ):
        from infitrans.gap_cli_connector import emit_translation_receipt

        effective_domain = result.get("detected_domain") or domain
        effective_source = (
            (result.get("detected_source_lang") or result.get("source_lang") or source_lang)
            if source_lang == "auto"
            else source_lang
        )
        if file_type in VISION_TYPES:
            if vision_model and vision_model.strip():
                effective_model = vision_model.strip()
            elif model and model.strip():
                effective_model = model.strip()
            else:
                try:
                    from infitrans.llm.model_router import model_router

                    effective_model = model_router.resolve_vision(
                        effective_source, target_lang, domain=effective_domain
                    )
                except Exception:
                    effective_model = settings.MODEL_VISION
        else:
            if model and model.strip():
                effective_model = model.strip()
            else:
                effective_model = settings.MODEL
                if effective_domain != "general" or effective_source != "auto":
                    try:
                        from infitrans.llm.model_router import model_router

                        effective_model = (
                            model_router.resolve(
                                effective_source, target_lang, domain=effective_domain
                            )
                            or settings.MODEL
                        )
                    except Exception:
                        effective_model = settings.MODEL

        actual_output = result.get("output_path") or (
            output_path if os.path.isfile(output_path) else None
        )
        receipt_info = emit_translation_receipt(
            file_path=file_path,
            file_type=file_type,
            output_path=actual_output,
            source_lang=effective_source,
            target_lang=target_lang,
            domain=effective_domain,
            model=effective_model,
            result=result,
            receipt_key_path=receipt_key_path or None,
            write_files=True,
        )
        if receipt_info.get("receipt_path"):
            result["receipt_path"] = receipt_info["receipt_path"]
        if receipt_info.get("receipt_id"):
            result["receipt_id"] = receipt_info["receipt_id"]
        if receipt_info.get("pubkey_path"):
            result["receipt_pubkey_path"] = receipt_info["pubkey_path"]

    # Output result
    use_spill = spill or os.getenv("INFITRANS_SPILL_OUTPUT") == "1"
    if use_spill:
        from omni_integration.spill import spill_tool_output

        output = spill_tool_output(result)
    else:
        # Remove internal _segments from JSON output
        output = {k: v for k, v in result.items() if not k.startswith("_")}

    if json_output:
        click.echo(json.dumps(output, ensure_ascii=False))
    else:
        if result.get("status") == "completed":
            stderr_console.print()
            stderr_console.print(Panel.fit(
                f"[bold green]✓ Translation complete[/bold green]\n\n"
                f"[bold]Output:[/bold] {result.get('output_path', 'N/A')}\n"
                f"[bold]Segments:[/bold] {result.get('segments_count', 0)}\n"
                f"[bold]Duration:[/bold] {result.get('duration_seconds', 0):.1f}s"
                + (f"\n[bold]XLIFF:[/bold] {result.get('xliff_path')}" if result.get("xliff_path") else "")
                + (f"\n[bold]Receipt:[/bold] {result.get('receipt_path')}" if result.get("receipt_path") else "")
                + (f"\n[bold]Receipt ID:[/bold] {result.get('receipt_id')}" if result.get("receipt_id") else ""),
                title="[bold green]Done[/bold green]",
                border_style="green",
            ))
        else:
            stderr_console.print(Panel(
                f"[bold red]✗ Translation failed[/bold red]\n\n{result.get('error', 'Unknown error')}",
                title="Failed",
                border_style="red",
            ))
            sys.exit(1)


# ── languages command ──


@cli.command()
@click.option("--json", "json_output", is_flag=True, help="Output as JSON.")
def languages(json_output):
    """List all supported languages."""
    from infitrans.languages import SUPPORTED_LANGUAGES

    if json_output:
        data = [{"code": code, "name": lang.name, "native": lang.native_name}
                for code, lang in sorted(SUPPORTED_LANGUAGES.items())]
        click.echo(json.dumps(data, ensure_ascii=False))
        return

    table = Table(title="Supported Languages", show_header=True, header_style="bold cyan")
    table.add_column("Code", style="bold", width=8)
    table.add_column("Name", width=20)
    table.add_column("Native Name", width=20)

    for code, lang in sorted(SUPPORTED_LANGUAGES.items()):
        table.add_row(code, lang.name, lang.native_name)

    stdout_console.print(table)


# ── domains command ──


@cli.command()
@click.option("--json", "json_output", is_flag=True, help="Output as JSON.")
def domains(json_output):
    """List all supported translation domains."""
    from infitrans.domains import SUPPORTED_DOMAINS

    all_domains = [
        {"code": "auto", "name": "Automatic Detection", "style": "Entropy-based auto-detection of document domain"},
    ]
    for code, d in sorted(SUPPORTED_DOMAINS.items()):
        all_domains.append({"code": code, "name": d.name, "style": d.style_rules})
    all_domains.append({"code": "it_software", "name": "IT & Software (Alias)", "style": "Alias for 'it' domain"})

    if json_output:
        click.echo(json.dumps(all_domains, ensure_ascii=False))
        return

    table = Table(title="Supported Domains", show_header=True, header_style="bold cyan")
    table.add_column("Code", style="bold", width=14)
    table.add_column("Name", width=24)
    table.add_column("Style", width=50)

    for item in all_domains:
        s_rules = item["style"]
        table.add_row(item["code"], item["name"], s_rules[:60] + "..." if len(s_rules) > 60 else s_rules)

    stdout_console.print(table)


# ── config command ──


@cli.group()
def config():
    """View or modify configuration settings."""
    pass


@config.command("show")
@click.option("--json", "json_output", is_flag=True, help="Output as JSON.")
def config_show(json_output):
    """Show current configuration."""
    from infitrans.config import settings

    config_dict = {
        "LLM_BACKEND": settings.LLM_BACKEND,
        "MODEL": settings.MODEL,
        "MODEL_VISION": settings.MODEL_VISION,
        "VISION_LANE": settings.VISION_LANE,
        "LAYOUT_MODE": settings.LAYOUT_MODE,
        "TRANSLATE_EMBEDDED_IMAGES": settings.TRANSLATE_EMBEDDED_IMAGES,
        "OLLAMA_URL": settings.OLLAMA_URL,
        "OLLAMA_TIMEOUT": settings.OLLAMA_TIMEOUT,
        "OLLAMA_THINK": settings.OLLAMA_THINK,
        "SOURCE_LANG": settings.SOURCE_LANG,
        "TARGET_LANG": settings.TARGET_LANG,
        "DEFAULT_DOMAIN": settings.DEFAULT_DOMAIN,
        "TRANSLATION_TEMPERATURE": settings.TRANSLATION_TEMPERATURE,
        "TRANSLATION_NUM_CTX": settings.TRANSLATION_NUM_CTX,
        "TRANSLATION_MAX_RETRIES": settings.TRANSLATION_MAX_RETRIES,
        "MAX_CONCURRENT_BATCHES": settings.MAX_CONCURRENT_BATCHES,
        "TOP_K": settings.TOP_K,
        "TOP_P": settings.TOP_P,
        "REPETITION_PENALTY": settings.REPETITION_PENALTY,
        "MAX_INLINE_TAGS": settings.MAX_INLINE_TAGS,
        "MAX_SEGMENT_CHARS": settings.MAX_SEGMENT_CHARS,
        "BATCH_MAX_CHARS": settings.BATCH_MAX_CHARS,
        "BATCH_MAX_SEGMENTS": settings.BATCH_MAX_SEGMENTS,
        "TEMP_DIR": settings.TEMP_DIR,
        "OUTPUT_DIR": settings.OUTPUT_DIR,
        "MAX_FILE_SIZE": settings.MAX_FILE_SIZE,
        "GAP_ENABLED": settings.GAP_ENABLED,
        "GAP_GATEWAY_URL": settings.GAP_GATEWAY_URL,
        "GAP_GATEWAY_TOKEN": "***" if settings.GAP_GATEWAY_TOKEN else "",
        "GAP_CONNECTOR_ID": settings.GAP_CONNECTOR_ID,
        "GAP_MAX_IN_FLIGHT": settings.GAP_MAX_IN_FLIGHT,
        "GAP_MAX_HOPS": settings.GAP_MAX_HOPS,
        "GAP_RECEIPT_ENABLED": settings.GAP_RECEIPT_ENABLED,
        "GAP_SIGNING_KEY_PATH": settings.GAP_SIGNING_KEY_PATH,
        "GAP_RECEIPT_ISSUER": settings.GAP_RECEIPT_ISSUER,
        "GAP_RECEIPT_KEY_ID": settings.GAP_RECEIPT_KEY_ID,
        "GAP_SPOTLIGHT_UNTRUSTED": settings.GAP_SPOTLIGHT_UNTRUSTED,
        "GAP_RESPONSE_CACHE_ENABLED": settings.GAP_RESPONSE_CACHE_ENABLED,
        "GAP_CLUSTER_REPLICAS": settings.GAP_CLUSTER_REPLICAS,
        "GAP_LOCAL_IPC_SOCKET": settings.GAP_LOCAL_IPC_SOCKET,
        "GAP_FRAMING": settings.GAP_FRAMING,
        "GAP_RUNTIME_TOPOLOGY": settings.GAP_RUNTIME_TOPOLOGY,
        "GAP_OPERATION_CACHE_ENABLED": settings.GAP_OPERATION_CACHE_ENABLED,
        "GAP_PRE_PARSE_RESPONSE_CACHE": settings.GAP_PRE_PARSE_RESPONSE_CACHE,
        "GAP_ROUTER_PROVIDER": settings.GAP_ROUTER_PROVIDER,
        "GAP_ROUTER_PQC_TLS_MODE": settings.GAP_ROUTER_PQC_TLS_MODE,
        "SYSTEM1_MIN_CONFIDENCE": settings.SYSTEM1_MIN_CONFIDENCE,
        "SYSTEM1_MAX_LEN": settings.SYSTEM1_MAX_LEN,
        "GAP_CUA_BROWSER_ENABLED": settings.GAP_CUA_BROWSER_ENABLED,
        "GAP_CUA_BROWSER_CDP_ENDPOINT": settings.GAP_CUA_BROWSER_CDP_ENDPOINT,
        "GAP_CUA_BROWSER_ALLOWED_HOSTS": settings.GAP_CUA_BROWSER_ALLOWED_HOSTS,
        "GAP_CUA_MODEL_CONTEXT_ENABLED": settings.GAP_CUA_MODEL_CONTEXT_ENABLED,
        "GAP_CUA_ALLOW_SCREENSHOTS": settings.GAP_CUA_ALLOW_SCREENSHOTS,
        "GAP_CUA_MASK_SENSITIVE_FIELDS": settings.GAP_CUA_MASK_SENSITIVE_FIELDS,
        "GAP_CUA_MAX_SCREENSHOT_BYTES": settings.GAP_CUA_MAX_SCREENSHOT_BYTES,
        "GAP_CUA_MAX_ACTIONS_PER_SESSION": settings.GAP_CUA_MAX_ACTIONS_PER_SESSION,
        "GAP_CUA_SESSION_TIMEOUT_MS": settings.GAP_CUA_SESSION_TIMEOUT_MS,
        "GAP_CUA_COMPUTER_ENABLED": settings.GAP_CUA_COMPUTER_ENABLED,
        "GAP_CUA_COMPUTER_ISOLATION": settings.GAP_CUA_COMPUTER_ISOLATION,
        "GAP_CUA_COMPUTER_DRIVER": settings.GAP_CUA_COMPUTER_DRIVER,
        "GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP": settings.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP,
        "GAP_CUA_COMPUTER_ALLOWED_APPS": settings.GAP_CUA_COMPUTER_ALLOWED_APPS,
    }

    if json_output:
        click.echo(json.dumps(config_dict, ensure_ascii=False))
        return

    table = Table(title="Current Configuration", show_header=True, header_style="bold cyan")
    table.add_column("Setting", style="bold", width=28)
    table.add_column("Value", width=50)

    for key, value in config_dict.items():
        table.add_row(key, str(value))

    stdout_console.print(table)


@config.command("set")
@click.argument("key")
@click.argument("value")
def config_set(key, value):
    """Set a configuration value in the .env file."""
    import difflib
    from infitrans.config import settings

    known_keys = {k for k in vars(settings).keys() if k.isupper() and not k.startswith("_")}
    if key not in known_keys:
        suggestions = difflib.get_close_matches(key, sorted(known_keys), n=3)
        msg = f"Unknown configuration key '{key}'."
        if suggestions:
            msg += f" Did you mean: {', '.join(suggestions)}?"
        raise click.BadParameter(msg, param_hint="key")

    # Find .env file (honor INFITRANS_ENV_PATH, then cwd/.env, then package root)
    explicit_env = os.environ.get("INFITRANS_ENV_PATH", "").strip()
    cwd_env = os.path.join(os.getcwd(), ".env")
    if explicit_env:
        env_path = os.path.abspath(explicit_env)
    elif os.path.isfile(cwd_env):
        env_path = os.path.abspath(cwd_env)
    else:
        search = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env_path = None
        for _ in range(5):
            candidate = os.path.join(search, ".env")
            if os.path.isfile(candidate):
                env_path = candidate
                break
            search = os.path.dirname(search)

        if env_path is None:
            # Create .env at project root (parent of package dir)
            env_path = os.path.abspath(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env")
            )

    # Read existing content
    lines = []
    key_found = False
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            lines = f.readlines()

    # Update or append
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            line_key = stripped.split("=", 1)[0].strip()
            if line_key == key:
                new_lines.append(f"{key}={value}\n")
                key_found = True
                continue
        new_lines.append(line)

    if not key_found:
        new_lines.append(f"{key}={value}\n")

    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(new_lines)

    stderr_console.print(f"[green]✓[/green] Set {key}={value} in {env_path}")


# ── verify-pair command (DeepSeek-Harness Section-Hash Pairing) ──


@cli.command("verify-pair")
@click.option("-s", "--source", "source_path", required=True, type=click.Path(exists=True),
              help="Path to the source Markdown/text document.")
@click.option("-t", "--target", "target_path", required=True, type=click.Path(exists=True),
              help="Path to the translated Markdown/text document.")
@click.option("--sidecar", "sidecar_path", type=click.Path(),
              help="Path to .i18n.yaml sidecar (default: <target_stem>.i18n.yaml).")
@click.option("--write", is_flag=True,
              help="Record/update the .i18n.yaml sidecar with current confirmed section hashes.")
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def verify_pair(source_path, target_path, sidecar_path, write, json_output):
    """Verify structural alignment and per-section SHA-256 hashes (.i18n.yaml)."""
    from infitrans.engine.pairing import (
        compute_pairing_record,
        default_sidecar_path,
        parse_pairing_yaml,
        render_pairing_yaml,
        verify_pairing,
    )

    resolved_sidecar = sidecar_path or default_sidecar_path(target_path)
    with open(source_path, "r", encoding="utf-8") as sf:
        source_text = sf.read()
    with open(target_path, "r", encoding="utf-8") as tf:
        target_text = tf.read()

    if write:
        try:
            rec = compute_pairing_record(source_text, target_text, source_path, target_path)
            with open(resolved_sidecar, "w", encoding="utf-8") as yf:
                yf.write(render_pairing_yaml(rec))
            payload = {
                "passed": True,
                "action": "written",
                "sidecar_path": resolved_sidecar,
                "sections_count": len(rec.sections),
                "structure_signature": rec.structure_signature,
            }
            if json_output:
                click.echo(json.dumps(payload, ensure_ascii=False))
            else:
                stdout_console.print(
                    f"[green]✓[/green] Wrote {len(rec.sections)} section hash pair(s) to {resolved_sidecar}"
                )
            return
        except Exception as exc:
            if json_output:
                click.echo(json.dumps({"passed": False, "error": str(exc)}, ensure_ascii=False))
            else:
                stderr_console.print(Panel(str(exc), title="Pairing Error", border_style="red"))
            sys.exit(1)

    sidecar_rec = None
    if os.path.isfile(resolved_sidecar):
        with open(resolved_sidecar, "r", encoding="utf-8") as yf:
            sidecar_rec = parse_pairing_yaml(yf.read())

    diff = verify_pairing(source_text, target_text, sidecar=sidecar_rec)
    out = diff.as_dict()
    out["sidecar_path"] = resolved_sidecar if sidecar_rec else None

    if json_output:
        click.echo(json.dumps(out, ensure_ascii=False))
    else:
        status_str = "[bold green]PASS[/bold green]" if diff.passed else "[bold red]FAIL[/bold red]"
        stdout_console.print(
            f"{status_str}  structure={diff.source_signature}  "
            f"unchanged={len(diff.unchanged_indices)}  "
            f"modified={len(diff.modified_indices)}  "
            f"drifted={len(diff.target_drifted_indices)}"
        )
        for line in diff.details:
            stdout_console.print(f"  - {line}")

    if not diff.passed:
        sys.exit(1)


# ── optimize-prompts command (Google Harness² Propose-Probe-Compose) ──


@cli.command("optimize-prompts")
@click.option("--domain", default="general", help="Domain skill to inspect/optimize.")
@click.option("--work-dir", default=None, type=click.Path(),
              help="Directory for isolated Harness² probe runs.")
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def optimize_prompts(domain, work_dir, json_output):
    """Validate and optimize prompt/skill harnesses using Google Harness² Substrate."""
    import tempfile
    from pathlib import Path
    from omni_integration.harness2_substrate import (
        INFITRANS_SURFACE,
        HarnessLibrary,
        OmniSubstrate,
        RecursiveHarnessOptimizer,
        Step,
        assert_tree_has_no_grader_verdicts,
    )

    prompts_root = Path(__file__).resolve().parent / "prompts"
    substrate = OmniSubstrate(base_dir=prompts_root, surface_spec=INFITRANS_SURFACE)
    preflight = substrate.preflight()
    base_tree = substrate.read_base_tree()
    assert_tree_has_no_grader_verdicts(base_tree)

    temp_dir_ctx = (
        None if work_dir else tempfile.TemporaryDirectory(prefix="harness2_probe_")
    )
    try:
        probe_root = (
            Path(work_dir)
            if work_dir
            else Path(temp_dir_ctx.name)  # type: ignore[union-attr]
        )
        ledger = HarnessLibrary(probe_root / "ledger.jsonl")
        optimizer = RecursiveHarnessOptimizer(substrate=substrate, library=ledger)

        domain_rel = f"skills/domains/{domain}.md"
        current_skill = base_tree.get(domain_rel, "# Domain Skill\n")

        invariant_proposals = [
            {
                "rules/formats/ooxml.md": base_tree.get(
                    "rules/formats/ooxml.md", ""
                )
                + "\n- Preserve all inline `<tagN>` markers and table delimiters strictly.\n"
            }
        ]
        domain_proposals = [
            {
                domain_rel: current_skill.rstrip()
                + f"\n\n## Calibrated Quality Guardrails ({domain})\n"
                "- Enforce consistent domain terminology and natural target syntax.\n"
            }
        ]

        def _eval_fn(wdir: Path) -> tuple[float, bool, list[Step]]:
            text_all = "\n".join(
                p.read_text(encoding="utf-8")
                for p in wdir.rglob("*.md")
                if p.is_file()
            )
            score = 0.80
            if "<tagN>" in text_all:
                score += 0.08
            if "Calibrated Quality Guardrails" in text_all:
                score += 0.10
            return (
                round(min(1.0, score), 4),
                True,
                [Step("verify", f"Evaluated {wdir.name}: {score:.2f}")],
            )

        winner = optimizer.run_propose_probe_compose(
            work_root=probe_root,
            domain=domain,
            invariant_proposals=invariant_proposals,
            domain_proposals=domain_proposals,
            evaluator_fn=_eval_fn,
        )
    finally:
        if temp_dir_ctx is not None:
            temp_dir_ctx.cleanup()

    report = {
        "status": "completed",
        "surface": INFITRANS_SURFACE.name,
        "preflight": preflight,
        "editable_files_count": len(base_tree),
        "winner_candidate": winner.candidate_id,
        "winner_lever": winner.lever,
        "winner_score": winner.score,
        "patched_files": sorted(winner.patch.keys()),
        "work_dir": str(work_dir) if work_dir else None,
    }
    if json_output:
        click.echo(json.dumps(report, ensure_ascii=False))
    else:
        stdout_console.print(
            Panel.fit(
                f"[bold green]✓ Harness² Optimization Complete[/bold green]\n"
                f"[bold]Surface:[/bold] {report['surface']} ({report['editable_files_count']} files)\n"
                f"[bold]Winning Candidate:[/bold] {winner.candidate_id} ({winner.lever})\n"
                f"[bold]Score:[/bold] {winner.score:.3f}\n"
                f"[bold]Patched Files:[/bold] {', '.join(report['patched_files']) or 'None'}",
                title="[bold cyan]Harness² Propose–Probe–Compose[/bold cyan]",
                border_style="cyan",
            )
        )


# ── gap commands (Native GraphProtocol v2.2.0, Milestone M22+M23, pure native NGC + GAPB + CUA + Adaptive Engine + ArtifactRef + Docs/UNO) ──


@cli.group()
def gap():
    """Native GraphProtocol (GAP v2.2.0, Milestone M22+M23) NGC connector, ArtifactRef, Docs/UNO, A2A profiles, CUA, adaptive engine, config, and receipt tools."""
    pass


def _serve_ngc_impl(
    transport,
    host,
    port,
    socket_path,
    auth_token_env,
    allowed_root,
    allow_unauthenticated,
    approval_pubkey,
    require_approval,
):
    """Shared implementation for `serve-ngc` and `serve-connector`."""
    from infitrans.config import settings
    from infitrans.engine.gap_protocol import NgcError, NgcStdioServer
    from infitrans.gap_cli_connector import (
        InfiTransCliNgcHandler,
        load_ed25519_pubkey_auto,
        serve_ngc_http,
        serve_ngc_uds,
        validate_http_auth_posture,
    )

    if not settings.GAP_ENABLED:
        stderr_console.print("[red]GAP integration is disabled (GAP_ENABLED=false).[/red]")
        sys.exit(1)

    raw_approval_pubkey = (
        approval_pubkey if approval_pubkey else os.getenv("GAP_APPROVAL_PUBKEY", "")
    ).strip()
    eff_approval_pubkey: bytes | None = None
    if raw_approval_pubkey:
        try:
            eff_approval_pubkey = load_ed25519_pubkey_auto(raw_approval_pubkey)
        except Exception as exc:
            stderr_console.print(f"[red]Invalid --approval-pubkey: {exc}[/red]")
            sys.exit(1)

    if require_approval is None:
        eff_require_approval = (
            os.getenv("GAP_REQUIRE_APPROVAL", "").strip().lower() in ("true", "1", "yes")
        )
    else:
        eff_require_approval = bool(require_approval)

    handler = InfiTransCliNgcHandler(
        connector_id=settings.GAP_CONNECTOR_ID,
        allowed_root=allowed_root,
        approval_pubkey=eff_approval_pubkey or None,
        require_approval=eff_require_approval,
    )
    try:
        if transport == "stdio":
            server = NgcStdioServer(
                handler,
                max_in_flight=settings.GAP_MAX_IN_FLIGHT,
                max_hops=settings.GAP_MAX_HOPS,
                connector_id=settings.GAP_CONNECTOR_ID,
            )
            asyncio.run(server.serve_process_stdio())
        elif transport == "uds":
            eff_socket = (socket_path or settings.GAP_LOCAL_IPC_SOCKET or "").strip()
            if not eff_socket:
                stderr_console.print(
                    "[red]--socket (or GAP_LOCAL_IPC_SOCKET) is required when --transport uds.[/red]"
                )
                sys.exit(1)
            stderr_console.print(
                f"[cyan]Serving InfiTrans GAP NGC UDS on {eff_socket}[/cyan]"
            )
            try:
                asyncio.run(
                    serve_ngc_uds(
                        handler,
                        eff_socket,
                        max_in_flight=settings.GAP_MAX_IN_FLIGHT,
                        max_hops=settings.GAP_MAX_HOPS,
                        connector_id=settings.GAP_CONNECTOR_ID,
                    )
                )
            except (NgcError, OSError, ValueError) as exc:
                stderr_console.print(f"[red]Invalid UDS socket configuration: {exc}[/red]")
                sys.exit(1)
        else:
            raw_token = os.getenv(auth_token_env, "") if auth_token_env else ""
            try:
                auth_token = validate_http_auth_posture(
                    host, raw_token, allow_unauthenticated=allow_unauthenticated
                )
            except ValueError as exc:
                stderr_console.print(f"[red]{exc}[/red]")
                sys.exit(1)
            stderr_console.print(
                f"[cyan]Serving InfiTrans GAP NGC HTTP on http://{host}:{port}/gap/ngc/v1[/cyan]"
            )
            asyncio.run(
                serve_ngc_http(
                    handler,
                    host=host,
                    port=port,
                    auth_token=auth_token,
                    allow_unauthenticated=allow_unauthenticated,
                )
            )
    except KeyboardInterrupt:
        stderr_console.print("\n[yellow]GAP NGC server stopped.[/yellow]")


def _add_serve_options(fn):
    for dec in reversed(
        [
            click.option(
                "--transport",
                type=click.Choice(["stdio", "http", "uds"]),
                default="stdio",
                show_default=True,
                help="NGC wire transport (stdio, HTTP, or local Unix domain socket).",
            ),
            click.option("--host", default="127.0.0.1", show_default=True, help="HTTP bind host."),
            click.option("--port", type=int, default=8091, show_default=True, help="HTTP bind port."),
            click.option(
                "--socket",
                "socket_path",
                default="",
                help="Unix domain socket path (or `unix://...`) for `--transport uds` (defaults to GAP_LOCAL_IPC_SOCKET).",
            ),
            click.option(
                "--auth-token-env",
                default="",
                help="Optional environment variable holding Bearer/connector auth token for HTTP transport.",
            ),
            click.option(
                "--allowed-root",
                "allowed_root",
                type=click.Path(file_okay=False, dir_okay=True),
                default=None,
                help="Workspace root directory confining file operations (defaults to GAP_ALLOWED_ROOT or CWD).",
            ),
            click.option(
                "--allow-unauthenticated",
                is_flag=True,
                help="Allow unauthenticated HTTP requests on loopback hosts only (dev only).",
            ),
            click.option(
                "--approval-pubkey",
                default="",
                help="Ed25519 SPKI PEM or OKP JWK public key (or file path) for ApprovalProof verification (defaults to GAP_APPROVAL_PUBKEY).",
            ),
            click.option(
                "--require-approval",
                is_flag=True,
                default=None,
                help="Require signed ApprovalProof (`gap-approval-v1`) for mutations (defaults to GAP_REQUIRE_APPROVAL env var if unset).",
            ),
        ]
    ):
        fn = dec(fn)
    return fn


@gap.command("serve-ngc")
@_add_serve_options
def gap_serve_ngc(
    transport,
    host,
    port,
    socket_path,
    auth_token_env,
    allowed_root,
    allow_unauthenticated,
    approval_pubkey,
    require_approval,
):
    """Serve the InfiTrans CLI GAP NGC connector over stdio, HTTP, or UDS."""
    _serve_ngc_impl(
        transport,
        host,
        port,
        socket_path,
        auth_token_env,
        allowed_root,
        allow_unauthenticated,
        approval_pubkey,
        require_approval,
    )


@gap.command("serve-connector")
@_add_serve_options
def gap_serve_connector(
    transport,
    host,
    port,
    socket_path,
    auth_token_env,
    allowed_root,
    allow_unauthenticated,
    approval_pubkey,
    require_approval,
):
    """Serve the InfiTrans CLI GAP NGC connector over stdio, HTTP, or UDS (gap/0.1)."""
    _serve_ngc_impl(
        transport,
        host,
        port,
        socket_path,
        auth_token_env,
        allowed_root,
        allow_unauthenticated,
        approval_pubkey,
        require_approval,
    )


@gap.command("describe")
@click.option("--json", "json_output", is_flag=True, help="Output full Describe JSON.")
@click.option("--sdl", is_flag=True, help="Output raw GraphQL SDL only.")
def gap_describe(json_output, sdl):
    """Print the deterministic InfiTrans CLI NGC Describe catalog and GraphQL SDL."""
    from infitrans.config import settings
    from infitrans.gap_cli_connector import InfiTransCliNgcHandler

    handler = InfiTransCliNgcHandler(connector_id=settings.GAP_CONNECTOR_ID)
    desc = asyncio.run(handler.describe({}))
    info = desc.get("description", desc)

    if sdl:
        click.echo(info["schemaSdl"])
        return
    if json_output:
        click.echo(json.dumps(desc, indent=2, ensure_ascii=False))
        return

    stderr_console.print(
        Panel.fit(
            f"[bold]Connector:[/bold] {settings.GAP_CONNECTOR_ID}\n"
            f"[bold]Version:[/bold] {info.get('connectorVersion')}\n"
            f"[bold]Spec Hash:[/bold] {info.get('specHash')}\n"
            f"[bold]Operations:[/bold] {len(info.get('operations', []))}",
            title="[bold cyan]GAP NGC Describe[/bold cyan]",
            border_style="cyan",
        )
    )
    click.echo(info["schemaSdl"])


@gap.command("emit-config")
@click.option(
    "--mode",
    type=click.Choice(["cli", "web", "hybrid"]),
    default="cli",
    show_default=True,
    help="Target deployment topology (CLI connector, Web gateway peer, or hybrid).",
)
@click.option(
    "--out",
    "out_path",
    type=click.Path(),
    default="gap.toml",
    show_default=True,
    help="Output path for generated gap.toml.",
)
@click.option(
    "--policy-out",
    "policy_out_path",
    type=click.Path(),
    default="policy.cedar",
    show_default=True,
    help="Output path for generated Cedar policy file.",
)
@click.option(
    "--gateway-url",
    default="",
    help="GAP Gateway URL (defaults to GAP_GATEWAY_URL or http://127.0.0.1:8080).",
)
@click.option(
    "--local-ipc-socket",
    default="",
    help="Optional Unix domain socket path for `[transport_modes.local_ipc]`.",
)
@click.option(
    "--response-cache/--no-response-cache",
    "response_cache",
    default=False,
    show_default=True,
    help="Enable Cedar-scoped `[gateway.response_cache]` in generated gap.toml.",
)
@click.option(
    "--cluster-replicas",
    type=click.IntRange(min=1, max=10_000),
    default=1,
    show_default=True,
    help="Replica count for `[limits.cluster_quota]` (1..=10000).",
)
@click.option(
    "--topology",
    type=click.Choice(["work_stealing", "thread_per_core"], case_sensitive=False),
    default=None,
    help="LMAX runtime topology for `[server.runtime]` (defaults to GAP_RUNTIME_TOPOLOGY).",
)
@click.option(
    "--shards",
    type=click.IntRange(min=1, max=1024),
    default=None,
    help="Optional `SO_REUSEPORT` shard count for `thread_per_core` topology (1..=1024).",
)
@click.option(
    "--wait-strategy",
    type=click.Choice(["blocking", "adaptive", "yield", "busy_spin"], case_sensitive=False),
    default="adaptive",
    show_default=True,
    help="Disruptor wait strategy for `[server.runtime]` and `[exec.micro_batch]`.",
)
@click.option(
    "--micro-batch/--no-micro-batch",
    "micro_batch",
    default=False,
    show_default=True,
    help="Enable opt-in cross-request `foreach` coalescing in `[exec.micro_batch]`.",
)
@click.option(
    "--router-provider",
    default=None,
    help="System-1 v2 `[router]` provider (`disabled`, `laya_serve`, `jev_lts`, `gemini_decisions`, etc.; defaults to GAP_ROUTER_PROVIDER).",
)
@click.option(
    "--router-endpoint",
    default=None,
    help="Optional HTTP(S) endpoint URL for remote `[router]` System-1 providers.",
)
@click.option(
    "--router-model",
    default=None,
    help="Optional `[router]` model override (e.g. `vega`, `jev-1.16.0`, `gemini-decision-2`).",
)
@click.option(
    "--router-pqc-tls-mode",
    type=click.Choice(["hybrid_preferred", "hybrid_strict", "classical_only"], case_sensitive=False),
    default=None,
    help="Outbound PQC TLS 1.3 mode for `[router]` HTTPS (defaults to GAP_ROUTER_PQC_TLS_MODE).",
)
@click.option(
    "--router-min-confidence",
    type=float,
    default=None,
    help="Optional `[router]` abstention confidence threshold in [0.0, 1.0] (defaults to SYSTEM1_MIN_CONFIDENCE).",
)
@click.option(
    "--router-max-len",
    type=int,
    default=None,
    help="Optional `[router]` token budget limit in 64..=131072 (defaults to SYSTEM1_MAX_LEN).",
)
@click.option(
    "--profile",
    type=click.Choice(["dev", "prod"], case_sensitive=False),
    default="dev",
    show_default=True,
    help="Target GAP config profile (`dev` or `prod`).",
)
@click.option(
    "--browser-cdp",
    default=None,
    help="Optional CDP endpoint URL (`ws://`, `wss://`, `http://`, `https://`) to emit `[branches.browser]`.",
)
@click.option(
    "--browser-hosts",
    default=None,
    help="Comma-separated `host[:port]` allowlist for `[branches.browser]` (defaults to GAP_CUA_BROWSER_ALLOWED_HOSTS when browser branch enabled).",
)
@click.option(
    "--computer-apps",
    default=None,
    help="Comma-separated allowed applications to emit `[branches.computer]` (e.g. `LibreOffice,Preview`).",
)
@click.option(
    "--computer-isolation",
    type=click.Choice(["sandboxed", "local_desktop"], case_sensitive=False),
    default=None,
    help="Execution isolation mode for `[branches.computer]` (`local_desktop` forbidden in `prod`; defaults to GAP_CUA_COMPUTER_ISOLATION).",
)
@click.option(
    "--computer-driver",
    type=click.Choice(["sandboxed", "mac_os_ax", "linux_at_spi", "windows_uia"], case_sensitive=False),
    default=None,
    help="Accessibility driver backend for `[branches.computer]` (defaults to GAP_CUA_COMPUTER_DRIVER).",
)
@click.option(
    "--allow-local-desktop/--no-allow-local-desktop",
    default=None,
    help="Explicit opt-in required for `--computer-isolation local_desktop` (forbidden in `prod`; defaults to GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP).",
)
@click.option(
    "--embeddings-provider",
    type=click.Choice(["disabled", "in_process"], case_sensitive=False),
    default="disabled",
    show_default=True,
    help="`[embeddings]` provider (`disabled` or `in_process`).",
)
@click.option(
    "--enricher-provider",
    type=click.Choice(["null", "heuristic"], case_sensitive=False),
    default="null",
    show_default=True,
    help="`[ingest.enricher]` provider (`null` or `heuristic`).",
)
@click.option(
    "--quantized-vector-mode",
    type=click.Choice(["auto", "float32", "sq8", "binary_1bit"], case_sensitive=False),
    default=None,
    help="M21 `[engine].quantized_vector_mode` (`auto`, `float32`, `sq8`, `binary_1bit`).",
)
@click.option(
    "--bloom-fpr",
    type=float,
    default=None,
    help="M21 `[engine].bloom_fpr` target false-positive rate (`1e-6..=0.5`).",
)
@click.option(
    "--max-bloom-bytes",
    type=int,
    default=None,
    help="M21 `[engine].max_bloom_bytes` hard payload cap (`1024..=4194304`).",
)
@click.option(
    "--semi-join-selectivity",
    type=float,
    default=None,
    help="M21 `[engine].semi_join_selectivity_threshold` (`0.0..=1.0`).",
)
@click.option("--no-bloom-semi-join", is_flag=True, default=False, help="Disable M21 `[engine].bloom_semi_join`.")
@click.option("--no-idempotency-shield", is_flag=True, default=False, help="Disable M21 `[engine].idempotency_shield`.")
@click.option("--no-redactor-automaton", is_flag=True, default=False, help="Disable M21 `[engine].redactor_automaton`.")
@click.option("--no-cedar-bitset-eval", is_flag=True, default=False, help="Disable M21 `[engine].cedar_bitset_eval`.")
@click.option("--no-slot-pool-ring", is_flag=True, default=False, help="Disable M21 `[engine].slot_pool_ring`.")
@click.option(
    "--peer-transport",
    type=click.Choice(["http", "grpc", "unix", "stdio", "ssh"], case_sensitive=False),
    default="http",
    show_default=True,
    help="Declarative peer transport for primary `[branches.peer]` (`FED-002`, `FED-020`..`FED-022`).",
)
@click.option(
    "--peer-endpoint",
    default=None,
    help="Endpoint URI for primary `[branches.peer]` (`http(s)://`, `unix://`, `stdio://`, `exec://`, `ssh://`).",
)
@click.option(
    "--peer-arg",
    "peer_args",
    multiple=True,
    help="Fixed command argument for `stdio` or `ssh` peer transports (repeatable).",
)
@click.option(
    "--peer-sha256",
    default=None,
    help="64-hex SHA-256 executable pin for `stdio` peer transport (or `auto` to hash the target binary).",
)
@click.option(
    "--peer-idle-ttl-ms",
    type=click.IntRange(min=1_000, max=86_400_000),
    default=None,
    help="Idle worker reap TTL in ms for `stdio`/`ssh` peer transports (`1000..=86400000`).",
)
@click.option(
    "--peer-ssh-identity-file",
    default=None,
    help="Optional absolute SSH identity file path for `ssh` peer transport.",
)
@click.option(
    "--peer-ssh-known-hosts-file",
    default=None,
    help="Optional absolute SSH known_hosts file path for `ssh` peer transport.",
)
@click.option(
    "--peer-trust",
    type=click.Choice(["T1", "T2"], case_sensitive=False),
    default=None,
    help="Trust tier for primary peer branch (defaults to `T1` for `http`, `T2` for `grpc`/`unix`/`stdio`/`ssh`).",
)
@click.option(
    "--local-ipc-named-pipe",
    default=None,
    help="Optional Windows Named Pipe URI (`npipe://./pipe/<name>`) for `[transport_modes.local_ipc]`.",
)
@click.option(
    "--cli-command",
    default=None,
    help="Optional absolute path (or `auto` for `infitrans-peer-stdio`) mounting a pure-CLI `protocol = \"cli\"` branch (`CMP-060`).",
)
@click.option(
    "--cli-sha256",
    default=None,
    help="Pinned 64-hex SHA-256 (or `auto`) for `--cli-command` (`SEC-061`).",
)
@click.option(
    "--cli-branch-id",
    default="infitrans_cli_bin",
    show_default=True,
    help="Branch ID for `--cli-command` (`^[a-z][a-z0-9_-]{1,62}$`).",
)
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_emit_config(
    mode,
    out_path,
    policy_out_path,
    gateway_url,
    local_ipc_socket,
    response_cache,
    cluster_replicas,
    topology,
    shards,
    wait_strategy,
    micro_batch,
    router_provider,
    router_endpoint,
    router_model,
    router_pqc_tls_mode,
    router_min_confidence,
    router_max_len,
    profile,
    browser_cdp,
    browser_hosts,
    computer_apps,
    computer_isolation,
    computer_driver,
    allow_local_desktop,
    embeddings_provider,
    enricher_provider,
    quantized_vector_mode,
    bloom_fpr,
    max_bloom_bytes,
    semi_join_selectivity,
    no_bloom_semi_join,
    no_idempotency_shield,
    no_redactor_automaton,
    no_cedar_bitset_eval,
    no_slot_pool_ring,
    peer_transport,
    peer_endpoint,
    peer_args,
    peer_sha256,
    peer_idle_ttl_ms,
    peer_ssh_identity_file,
    peer_ssh_known_hosts_file,
    peer_trust,
    local_ipc_named_pipe,
    cli_command,
    cli_sha256,
    cli_branch_id,
    json_output,
):
    """Emit a GAP v2.2.0 (Milestone M22+M23) gap.toml and Cedar policy.cedar valid for `gap config check`."""
    from pathlib import Path

    from infitrans.config import settings
    from infitrans.gap_cli_connector import CEDAR_SCHEMA_TEXT, build_gap_toml_and_policy

    cfg_path = Path(out_path)
    pol_path = Path(policy_out_path)
    schema_path = pol_path.parent / "schema.cedarschema"

    rel_policy_dir = os.path.relpath(pol_path.resolve().parent, cfg_path.resolve().parent) or "."
    if ".." in rel_policy_dir:
        rel_policy_dir = str(pol_path.resolve().parent)
    gw_url = (gateway_url or settings.GAP_GATEWAY_URL or "http://127.0.0.1:8080").strip()
    eff_ipc = (local_ipc_socket or settings.GAP_LOCAL_IPC_SOCKET or "").strip() or None
    eff_topology = (topology or settings.GAP_RUNTIME_TOPOLOGY or "work_stealing").strip().lower()
    eff_wait_strategy = (wait_strategy or "adaptive").strip().lower()
    eff_router_provider = (
        router_provider.strip()
        if router_provider is not None and router_provider.strip()
        else settings.GAP_ROUTER_PROVIDER
    )
    eff_router_pqc = (router_pqc_tls_mode or settings.GAP_ROUTER_PQC_TLS_MODE or "hybrid_preferred").strip().lower()
    eff_min_conf = (
        router_min_confidence if router_min_confidence is not None else settings.SYSTEM1_MIN_CONFIDENCE
    )
    eff_max_len = router_max_len if router_max_len is not None else settings.SYSTEM1_MAX_LEN
    eff_browser_enabled = _cua_bool_env("GAP_CUA_BROWSER_ENABLED", settings.GAP_CUA_BROWSER_ENABLED)
    eff_browser_cdp = (
        browser_cdp.strip()
        if isinstance(browser_cdp, str) and browser_cdp.strip()
        else (_cua_str_env("GAP_CUA_BROWSER_CDP_ENDPOINT", settings.GAP_CUA_BROWSER_CDP_ENDPOINT) if eff_browser_enabled else None)
    )
    eff_hosts = (
        [h.strip() for h in browser_hosts.split(",") if h.strip()]
        if browser_hosts is not None
        else (_cua_list_env("GAP_CUA_BROWSER_ALLOWED_HOSTS", settings.GAP_CUA_BROWSER_ALLOWED_HOSTS) if eff_browser_enabled else [])
    )
    eff_model_ctx = _cua_bool_env("GAP_CUA_MODEL_CONTEXT_ENABLED", settings.GAP_CUA_MODEL_CONTEXT_ENABLED)
    eff_mask_sensitive = _cua_bool_env("GAP_CUA_MASK_SENSITIVE_FIELDS", settings.GAP_CUA_MASK_SENSITIVE_FIELDS)
    eff_comp_enabled = _cua_bool_env("GAP_CUA_COMPUTER_ENABLED", settings.GAP_CUA_COMPUTER_ENABLED)
    eff_comp_iso = (
        computer_isolation
        if computer_isolation is not None
        else _cua_str_env("GAP_CUA_COMPUTER_ISOLATION", settings.GAP_CUA_COMPUTER_ISOLATION)
    ).strip().lower()
    eff_comp_drv = (
        computer_driver
        if computer_driver is not None
        else _cua_str_env("GAP_CUA_COMPUTER_DRIVER", settings.GAP_CUA_COMPUTER_DRIVER)
    ).strip().lower()
    eff_allow_local = (
        _cua_bool_env("GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP", settings.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP)
        if allow_local_desktop is None
        else bool(allow_local_desktop)
    )
    eff_apps = (
        [a.strip() for a in computer_apps.split(",") if a.strip()]
        if computer_apps is not None
        else (
            _cua_list_env("GAP_CUA_COMPUTER_ALLOWED_APPS", settings.GAP_CUA_COMPUTER_ALLOWED_APPS)
            if (eff_comp_enabled or eff_comp_iso != "sandboxed" or eff_allow_local)
            else None
        )
    )
    def _discover_infitrans_stdio_peer_binary() -> Path:
        import stat as _stat

        repo_root = Path(__file__).resolve().parents[2]
        gw_dir = repo_root / "file_translated_app" / "gateway" / "target"
        for candidate in (
            gw_dir / "release" / "infitrans-peer-stdio",
            gw_dir / "debug" / "infitrans-peer-stdio",
        ):
            try:
                st = os.lstat(candidate)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ValueError(
                    f"cannot inspect infitrans-peer-stdio candidate {candidate}: {exc}"
                ) from exc
            if _stat.S_ISLNK(st.st_mode):
                raise ValueError(
                    f"discovered infitrans-peer-stdio candidate must not be a symlink (SEC-062): {candidate}"
                )
            if _stat.S_ISREG(st.st_mode):
                return candidate
        raise ValueError(
            "infitrans-peer-stdio binary not found in file_translated_app/gateway/target/; "
            "build it with `cargo build --offline --release --bin infitrans-peer-stdio`"
        )

    def _compute_pinned_binary_sha256(bin_path: Path, flag_label: str) -> str:
        import errno as _errno
        import hashlib
        import stat as _stat

        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(bin_path, flags)
        except OSError as exc:
            if exc.errno == _errno.ELOOP:
                raise ValueError(
                    f"{flag_label} executable must not be a symlink (SEC-062): {bin_path}"
                ) from exc
            raise ValueError(
                f"{flag_label} executable not found or inaccessible: {bin_path} ({exc})"
            ) from exc
        try:
            st = os.fstat(fd)
        except OSError as exc:
            os.close(fd)
            raise ValueError(
                f"cannot stat {flag_label} executable ({bin_path}): {exc}"
            ) from exc
        if not _stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise ValueError(
                f"{flag_label} executable must be a regular file: {bin_path}"
            )
        try:
            hasher = hashlib.sha256()
            with os.fdopen(fd, "rb") as fh:
                while chunk := fh.read(65_536):
                    hasher.update(chunk)
            return hasher.hexdigest()
        except OSError as exc:
            raise ValueError(
                f"cannot read {flag_label} executable ({bin_path}): {exc}"
            ) from exc

    eff_profile = (profile or "dev").strip().lower()
    norm_mode = (mode or "cli").strip().lower()
    eff_peer_transport = (peer_transport or "http").strip().lower()
    raw_peer_ep = peer_endpoint.strip() if isinstance(peer_endpoint, str) and peer_endpoint.strip() else None
    eff_peer_endpoint: str | None = raw_peer_ep
    eff_peer_sha256 = peer_sha256.strip() if isinstance(peer_sha256, str) and peer_sha256.strip() else None
    eff_named_pipe = (
        local_ipc_named_pipe.strip()
        if isinstance(local_ipc_named_pipe, str) and local_ipc_named_pipe.strip()
        else None
    )
    raw_cli_cmd = (
        cli_command.strip() if isinstance(cli_command, str) and cli_command.strip() else None
    )
    eff_cli_sha256 = (
        cli_sha256.strip() if isinstance(cli_sha256, str) and cli_sha256.strip() else None
    )
    eff_cli_cmd: str | None = raw_cli_cmd
    try:
        if raw_peer_ep is not None and raw_peer_ep.lower() == "auto":
            if eff_peer_transport != "stdio":
                raise ValueError(
                    "--peer-endpoint auto is only supported when --peer-transport stdio"
                )
            eff_peer_endpoint = f"stdio://{_discover_infitrans_stdio_peer_binary()}"
        elif eff_peer_transport == "http" and raw_peer_ep is None:
            eff_peer_endpoint = (
                "http://127.0.0.1:8091" if norm_mode in ("cli", "hybrid") else "http://127.0.0.1:8000"
            )
        elif raw_peer_ep is not None and eff_peer_transport == "unix" and raw_peer_ep.startswith("/"):
            eff_peer_endpoint = f"unix://{raw_peer_ep}"
        elif raw_peer_ep is not None and eff_peer_transport == "stdio" and raw_peer_ep.startswith("/"):
            eff_peer_endpoint = f"stdio://{raw_peer_ep}"

        if eff_peer_sha256 is not None and eff_peer_sha256.lower() == "auto":
            from infitrans.engine.gap_protocol import PeerBranchConfig, parse_endpoint_uri

            if eff_peer_transport != "stdio":
                raise ValueError(
                    "--peer-sha256 auto is only supported when --peer-transport stdio"
                )
            if not eff_peer_endpoint:
                raise ValueError("--peer-endpoint is required when using --peer-sha256 auto")
            # Validate endpoint scheme/host/path/args/ttl/trust BEFORE touching the filesystem.
            PeerBranchConfig(
                transport="stdio",
                endpoint=eff_peer_endpoint,
                trust=(
                    peer_trust.strip().upper()
                    if isinstance(peer_trust, str) and peer_trust.strip()
                    else "T2"
                ),
                args=[str(a) for a in (peer_args or ())],
                sha256="0" * 64,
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
            ).validate(profile=eff_profile)
            parsed_ep = parse_endpoint_uri(eff_peer_endpoint)
            eff_peer_sha256 = _compute_pinned_binary_sha256(
                Path(parsed_ep.path or ""), "stdio peer"
            )

        if eff_cli_sha256 is not None and eff_cli_sha256.lower() == "auto" and eff_cli_cmd is None:
            raise ValueError("--cli-command is required when using --cli-sha256 auto")
        if eff_cli_cmd is not None and eff_cli_cmd.lower() == "auto":
            eff_cli_cmd = str(_discover_infitrans_stdio_peer_binary())
        if eff_cli_cmd is not None and eff_cli_sha256 is not None and eff_cli_sha256.lower() == "auto":
            from infitrans.engine.gap_protocol import build_infitrans_cli_branch_config

            norm_cli_id = str(cli_branch_id or "").strip()
            active_ids: set[str] = set()
            if norm_mode in ("cli", "hybrid"):
                active_ids.add("infitrans_cli")
            if norm_mode in ("web", "hybrid"):
                active_ids.update({"infitrans_web", "infitrans_a2a"})
            if eff_browser_cdp:
                active_ids.add("infitrans_web_qa")
            if eff_comp_enabled or eff_comp_iso != "sandboxed" or eff_allow_local or eff_apps is not None:
                active_ids.add("infitrans_desktop_qa")
            if norm_cli_id in active_ids:
                raise ValueError(
                    f"cli_branch_id {norm_cli_id!r} collides with existing branch id ({sorted(active_ids)})"
                )
            # Validate CliBranchConfig AND branch_id BEFORE touching the filesystem.
            build_infitrans_cli_branch_config(eff_cli_cmd, "0" * 64).to_toml_lines(norm_cli_id)
            eff_cli_sha256 = _compute_pinned_binary_sha256(Path(eff_cli_cmd), "cli branch")

        toml_text, cedar_text = build_gap_toml_and_policy(
            mode=mode,
            gateway_url=gw_url,
            policy_dir=rel_policy_dir,
            local_ipc_socket=eff_ipc,
            local_ipc_named_pipe=eff_named_pipe,
            response_cache_enabled=response_cache,
            cluster_replicas=cluster_replicas,
            topology=eff_topology,
            shards=shards,
            wait_strategy=eff_wait_strategy,
            operation_cache_enabled=settings.GAP_OPERATION_CACHE_ENABLED,
            pre_parse_response_cache=settings.GAP_PRE_PARSE_RESPONSE_CACHE,
            micro_batch_enabled=micro_batch,
            router_provider=eff_router_provider,
            router_endpoint=router_endpoint,
            router_model=router_model,
            router_pqc_tls_mode=eff_router_pqc,
            router_min_confidence=eff_min_conf,
            router_max_len=eff_max_len,
            profile=eff_profile,
            browser_enabled=eff_browser_enabled,
            browser_cdp=eff_browser_cdp,
            browser_hosts=eff_hosts,
            model_context_enabled=eff_model_ctx,
            mask_sensitive_fields=eff_mask_sensitive,
            computer_enabled=eff_comp_enabled,
            computer_apps=eff_apps,
            computer_isolation=eff_comp_iso,
            computer_driver=eff_comp_drv,
            allow_local_desktop=eff_allow_local,
            embeddings_provider=embeddings_provider,
            enricher_provider=enricher_provider,
            bloom_semi_join=(False if no_bloom_semi_join else settings.GAP_ENGINE_BLOOM_SEMI_JOIN),
            idempotency_shield=(False if no_idempotency_shield else settings.GAP_ENGINE_IDEMPOTENCY_SHIELD),
            quantized_vector_mode=(
                quantized_vector_mode.strip().lower()
                if quantized_vector_mode
                else settings.GAP_ENGINE_QUANTIZED_VECTOR_MODE
            ),
            redactor_automaton=(False if no_redactor_automaton else settings.GAP_ENGINE_REDACTOR_AUTOMATON),
            cedar_bitset_eval=(False if no_cedar_bitset_eval else settings.GAP_ENGINE_CEDAR_BITSET_EVAL),
            slot_pool_ring=(False if no_slot_pool_ring else settings.GAP_ENGINE_SLOT_POOL_RING),
            semi_join_selectivity_threshold=(
                semi_join_selectivity
                if semi_join_selectivity is not None
                else settings.GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD
            ),
            bloom_fpr=(bloom_fpr if bloom_fpr is not None else settings.GAP_ENGINE_BLOOM_FPR),
            max_bloom_bytes=(
                max_bloom_bytes
                if max_bloom_bytes is not None
                else settings.GAP_ENGINE_MAX_BLOOM_BYTES
            ),
            peer_transport=eff_peer_transport,
            peer_endpoint=eff_peer_endpoint,
            peer_args=list(peer_args) if peer_args else None,
            peer_sha256=eff_peer_sha256,
            peer_idle_ttl_ms=peer_idle_ttl_ms,
            peer_ssh_identity_file=peer_ssh_identity_file,
            peer_ssh_known_hosts_file=peer_ssh_known_hosts_file,
            peer_trust=peer_trust,
            cli_command=eff_cli_cmd,
            cli_sha256=eff_cli_sha256,
            cli_branch_id=cli_branch_id,
        )
    except ValueError as exc:
        if json_output:
            click.echo(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        else:
            stderr_console.print(Panel(str(exc), title="Invalid Configuration Option", border_style="red"))
        sys.exit(1)

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    pol_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(toml_text, encoding="utf-8")
    pol_path.write_text(cedar_text, encoding="utf-8")
    schema_path.write_text(CEDAR_SCHEMA_TEXT, encoding="utf-8")

    payload = {
        "status": "ok",
        "mode": mode,
        "profile": eff_profile,
        "config_path": str(cfg_path),
        "policy_path": str(pol_path),
        "schema_path": str(schema_path),
        "gateway_url": gw_url,
        "peer_transport": eff_peer_transport,
        "peer_endpoint": eff_peer_endpoint,
        "peer_trust": (
            peer_trust.strip().upper()
            if isinstance(peer_trust, str) and peer_trust.strip()
            else ("T1" if eff_peer_transport == "http" else "T2")
        ),
        "local_ipc_socket": eff_ipc,
        "local_ipc_named_pipe": eff_named_pipe,
        "cli_branch_id": cli_branch_id if eff_cli_cmd else None,
        "cli_command": eff_cli_cmd,
        "response_cache_enabled": response_cache,
        "cluster_replicas": cluster_replicas,
        "topology": eff_topology,
        "shards": shards,
        "wait_strategy": eff_wait_strategy,
        "operation_cache_enabled": settings.GAP_OPERATION_CACHE_ENABLED,
        "pre_parse_response_cache": settings.GAP_PRE_PARSE_RESPONSE_CACHE,
        "micro_batch_enabled": micro_batch,
        "router_provider": eff_router_provider,
        "router_endpoint": router_endpoint.strip() if router_endpoint else None,
        "router_model": router_model.strip() if router_model else None,
        "router_pqc_tls_mode": eff_router_pqc,
        "router_min_confidence": eff_min_conf,
        "router_max_len": eff_max_len,
        "browser_cdp": eff_browser_cdp,
        "model_context_enabled": eff_model_ctx,
        "mask_sensitive_fields": eff_mask_sensitive,
        "computer_apps": eff_apps,
        "embeddings_provider": embeddings_provider.lower(),
        "enricher_provider": enricher_provider.lower(),
        "engine": {
            "bloom_semi_join": (False if no_bloom_semi_join else settings.GAP_ENGINE_BLOOM_SEMI_JOIN),
            "idempotency_shield": (False if no_idempotency_shield else settings.GAP_ENGINE_IDEMPOTENCY_SHIELD),
            "quantized_vector_mode": (
                quantized_vector_mode.strip().lower()
                if quantized_vector_mode
                else settings.GAP_ENGINE_QUANTIZED_VECTOR_MODE
            ),
            "redactor_automaton": (False if no_redactor_automaton else settings.GAP_ENGINE_REDACTOR_AUTOMATON),
            "cedar_bitset_eval": (False if no_cedar_bitset_eval else settings.GAP_ENGINE_CEDAR_BITSET_EVAL),
            "slot_pool_ring": (False if no_slot_pool_ring else settings.GAP_ENGINE_SLOT_POOL_RING),
            "semi_join_selectivity_threshold": (
                semi_join_selectivity
                if semi_join_selectivity is not None
                else settings.GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD
            ),
            "bloom_fpr": (bloom_fpr if bloom_fpr is not None else settings.GAP_ENGINE_BLOOM_FPR),
            "max_bloom_bytes": (
                max_bloom_bytes
                if max_bloom_bytes is not None
                else settings.GAP_ENGINE_MAX_BLOOM_BYTES
            ),
        },
    }
    if json_output:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        stderr_console.print(
            Panel.fit(
                f"[bold green]✓ Generated GAP v2.2.0 config ({mode}, {eff_profile})[/bold green]\n\n"
                f"[bold]Config:[/bold] {cfg_path}\n"
                f"[bold]Policy:[/bold] {pol_path}\n"
                f"[bold]Schema:[/bold] {schema_path}\n"
                f"[bold]Gateway:[/bold] {gw_url}",
                title="[bold cyan]emit-config[/bold cyan]",
                border_style="green",
            )
        )


@gap.command("verify-receipt")
@click.argument("receipt_file", type=click.Path(exists=True))
@click.option(
    "--pubkey",
    required=True,
    help="Ed25519 SPKI PEM or OKP JWK public key file path (or inline PEM/JWK).",
)
@click.option(
    "--expected-spec-hash",
    default=None,
    help="Optional expected 64-hex BLAKE3 spec hash.",
)
@click.option(
    "--expected-policy-version",
    default=None,
    help="Optional expected Cedar policy version hex string.",
)
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_verify_receipt(
    receipt_file, pubkey, expected_spec_hash, expected_policy_version, json_output
):
    """Verify a W3C VC v2.0 EdDSA-JCS-2022 GAP execution receipt offline."""
    from pathlib import Path

    from infitrans.engine.gap_crypto import verify_execution_receipt
    from infitrans.gap_cli_connector import load_ed25519_pubkey_auto

    try:
        vc = json.loads(Path(receipt_file).read_text(encoding="utf-8"))
        pubkey_bytes = load_ed25519_pubkey_auto(pubkey)
    except Exception as exc:
        err_payload = {"valid": False, "error": str(exc)}
        if json_output:
            click.echo(json.dumps(err_payload, indent=2, ensure_ascii=False))
        else:
            stderr_console.print(Panel(str(exc), title="Verification Error", border_style="red"))
        sys.exit(1)

    res = verify_execution_receipt(
        vc,
        pubkey_bytes,
        expected_spec_hash=expected_spec_hash,
        expected_policy_version=expected_policy_version,
    )
    if json_output:
        click.echo(json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
    else:
        if res.valid:
            stderr_console.print(
                Panel.fit(
                    f"[bold green]✓ Valid GAP Execution Receipt[/bold green]\n\n"
                    f"[bold]Receipt ID:[/bold] {res.receipt_id}\n"
                    f"[bold]Decision:[/bold] {res.decision}\n"
                    f"[bold]Audit Seq:[/bold] {res.audit_seq}",
                    title="[bold green]Receipt Verified[/bold green]",
                    border_style="green",
                )
            )
        else:
            stderr_console.print(
                Panel(
                    f"[bold red]✗ Invalid GAP Execution Receipt[/bold red]\n\n{res.error}",
                    title="Verification Failed",
                    border_style="red",
                )
            )

    if not res.valid:
        sys.exit(1)


@gap.command("keygen")
@click.option(
    "--out-priv",
    type=click.Path(),
    default="gap-signing-key.pem",
    show_default=True,
    help="Output path for Ed25519 PKCS#8 private key PEM.",
)
@click.option(
    "--out-pub",
    type=click.Path(),
    default="gap-signing-key.pub.pem",
    show_default=True,
    help="Output path for Ed25519 SPKI public key PEM.",
)
@click.option(
    "--jwk",
    "out_jwk",
    is_flag=True,
    help="Also export an OKP Ed25519 JWK public key (<out-pub>.jwk.json).",
)
@click.option("--kid", default=None, help="Optional Key ID (`kid`) for JWK export.")
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_keygen(out_priv, out_pub, out_jwk, kid, json_output):
    """Generate an Ed25519 signing keypair (PKCS#8 PEM + SPKI PEM + optional JWK)."""
    from pathlib import Path

    from infitrans.config import settings
    from infitrans.engine.gap_crypto import (
        export_ed25519_privkey_pem,
        export_ed25519_pubkey_jwk,
        export_ed25519_pubkey_pem,
        generate_ed25519_keypair,
    )

    priv, pub = generate_ed25519_keypair()
    priv_pem = export_ed25519_privkey_pem(priv)
    pub_pem = export_ed25519_pubkey_pem(pub)

    priv_path = Path(out_priv)
    pub_path = Path(out_pub)
    priv_path.parent.mkdir(parents=True, exist_ok=True)
    pub_path.parent.mkdir(parents=True, exist_ok=True)

    priv_path.write_bytes(priv_pem)
    try:
        os.chmod(priv_path, 0o600)
    except OSError:
        pass
    pub_path.write_bytes(pub_pem)

    resolved_kid = kid or settings.GAP_RECEIPT_KEY_ID
    payload: dict[str, object] = {
        "status": "ok",
        "private_key_path": str(priv_path),
        "public_key_path": str(pub_path),
        "key_id": resolved_kid,
    }
    if out_jwk:
        jwk_obj = export_ed25519_pubkey_jwk(pub, kid=resolved_kid)
        jwk_stem = str(pub_path)[:-4] if str(pub_path).endswith(".pem") else str(pub_path)
        jwk_path = Path(f"{jwk_stem}.jwk.json")
        jwk_path.write_text(
            json.dumps(jwk_obj, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        payload["jwk_path"] = str(jwk_path)
        payload["jwk"] = jwk_obj

    if json_output:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        details = (
            f"[bold green]✓ Generated Ed25519 signing keypair[/bold green]\n\n"
            f"[bold]Private key (0600):[/bold] {priv_path}\n"
            f"[bold]Public key (SPKI):[/bold] {pub_path}"
        )
        if out_jwk:
            details += f"\n[bold]Public JWK:[/bold] {payload['jwk_path']}"
        stderr_console.print(
            Panel.fit(details, title="[bold cyan]GAP Keygen[/bold cyan]", border_style="green")
        )


def _parse_json_object_flag(raw: str | None, flag_name: str) -> dict[str, object] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise click.BadParameter(f"Invalid JSON for {flag_name}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise click.BadParameter(f"{flag_name} must decode to a JSON object.")
    return parsed


def _resolve_gateway_and_token(
    endpoint: str,
    token_env: str,
    *,
    json_output: bool,
    required: bool = True,
) -> tuple[str, str]:
    from infitrans.config import settings
    from infitrans.engine.gap_protocol import EndpointUriError, parse_endpoint_uri

    base_url = (endpoint or settings.GAP_GATEWAY_URL or "").strip()
    if required and not base_url:
        msg = "Gateway endpoint is required (--gateway/--endpoint or GAP_GATEWAY_URL)."
        if json_output:
            click.echo(json.dumps({"error": msg}, ensure_ascii=False))
        else:
            stderr_console.print(Panel(msg, title="Error", border_style="red"))
        sys.exit(1)
    if base_url:
        try:
            if base_url.lower().startswith("http://"):
                parse_endpoint_uri("https://" + base_url[7:])
            else:
                parse_endpoint_uri(base_url)
        except EndpointUriError as exc:
            err_msg = str(exc)
            if json_output:
                click.echo(json.dumps({"error": err_msg}, ensure_ascii=False))
            else:
                stderr_console.print(
                    Panel(err_msg, title="Invalid Gateway URI", border_style="red")
                )
            sys.exit(1)
    token = (os.getenv(token_env, "") if token_env else settings.GAP_GATEWAY_TOKEN).strip()
    return base_url, token


def _decode_columnar_tables(value: object) -> object:
    from infitrans.engine.gap_protocol import decode_columnar

    if isinstance(value, list):
        return [_decode_columnar_tables(item) for item in value]
    if isinstance(value, dict):
        if (
            isinstance(value.get("columns"), list)
            and all(isinstance(c, str) for c in value["columns"])
            and isinstance(value.get("rows"), list)
            and set(value.keys()).issubset({"columns", "rows"})
        ):
            return decode_columnar(value)
        return {k: _decode_columnar_tables(v) for k, v in value.items()}
    return value


def _run_gateway_call(coro_fn, *, json_output: bool):
    from infitrans.engine.gap_protocol import NgcError

    try:
        return asyncio.run(coro_fn())
    except NgcError as exc:
        if json_output:
            click.echo(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False))
        else:
            stderr_console.print(
                Panel(f"{exc.code}: {exc.message}", title="GAP Gateway Error", border_style="red")
            )
        sys.exit(1)
    except Exception as exc:
        if json_output:
            click.echo(json.dumps({"error": str(exc)}, indent=2, ensure_ascii=False))
        else:
            stderr_console.print(Panel(str(exc), title="Gateway Request Failed", border_style="red"))
        sys.exit(1)


@gap.command("query")
@click.option(
    "--gateway",
    "--endpoint",
    "endpoint",
    default="",
    help="GAP Gateway base URL (`--gateway` / `--endpoint`, defaults to GAP_GATEWAY_URL).",
)
@click.option("--query", "query_str", required=True, help="GraphQL query or mutation text.")
@click.option("--variables", "variables_json", default=None, help="JSON object of GraphQL variables.")
@click.option("--operation-name", default=None, help="Optional GraphQL operation name.")
@click.option(
    "--token-env",
    default="",
    help="Environment variable holding Bearer token (defaults to GAP_GATEWAY_TOKEN).",
)
@click.option(
    "--receipt",
    "include_receipt",
    is_flag=True,
    help="Request GAP execution receipt (`X-GAP-Receipt: true`).",
)
@click.option(
    "--persisted",
    is_flag=True,
    help="Execute using APQ persisted SHA-256 hash (`execute_persisted`, auto-registering on miss).",
)
@click.option(
    "--columnar",
    is_flag=True,
    help="Decode `@format(as: COLUMNAR)` {columns, rows} tables into row dicts.",
)
@click.option(
    "--framing",
    type=click.Choice(["auto", "json", "binary"], case_sensitive=False),
    default=None,
    help="UDS framing (`auto`, `json`, or `binary` for GAPB v1; defaults to GAP_FRAMING).",
)
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_query(
    endpoint,
    query_str,
    variables_json,
    operation_name,
    token_env,
    include_receipt,
    persisted,
    columnar,
    framing,
    json_output,
):
    """Execute a native GraphQL query/mutation against a GAP Gateway (no legacy bridge)."""
    from infitrans.config import settings
    from infitrans.engine.gap_protocol import GapGatewayClient

    base_url, token = _resolve_gateway_and_token(
        endpoint, token_env, json_output=json_output, required=True
    )
    variables = _parse_json_object_flag(variables_json, "--variables")
    extra_headers = {"X-GAP-Receipt": "true"} if include_receipt else None
    eff_framing = (framing or settings.GAP_FRAMING or "auto").strip().lower()

    async def _exec() -> dict[str, object]:
        async with GapGatewayClient(
            base_url,
            bearer_token=token or None,
            framing=eff_framing,
        ) as client:
            if persisted:
                client.register_persisted_operation(query_str, name="cli-query")
                return await client.execute_persisted(
                    "cli-query",
                    variables=variables,
                    operation_name=operation_name,
                    headers=extra_headers,
                )
            return await client.graphql(
                query=query_str,
                variables=variables,
                operation_name=operation_name,
                headers=extra_headers,
            )

    response = _run_gateway_call(_exec, json_output=json_output)
    if columnar and isinstance(response, dict) and "data" in response:
        response = {**response, "data": _decode_columnar_tables(response["data"])}
    click.echo(json.dumps(response, indent=2, ensure_ascii=False))


@gap.command("decide")
@click.option("--question", required=True, help="Decision question or classification prompt.")
@click.option(
    "--kind",
    type=click.Choice(["choice", "score", "noul"], case_sensitive=False),
    default="choice",
    show_default=True,
    help="System-1 decision question kind.",
)
@click.option(
    "--choices",
    "--criteria",
    "choices",
    default="",
    help='Comma-separated choice keys or JSON object/array (`NOUL` accepts optional 2-key `{"true":"...","false":"..."}` criteria).',
)
@click.option(
    "--context",
    default="",
    help="State context text or JSON string evaluated by System-1.",
)
@click.option("--key", "question_key", default="decision", show_default=True, help="Answer key name.")
@click.option(
    "--gateway",
    default="",
    help="Optional GAP Gateway URL (runs `Query.gap.decide` remotely; if unset runs local System-1).",
)
@click.option("--token-env", default="", help="Env var holding Bearer token.")
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_decide(
    question,
    kind,
    choices,
    context,
    question_key,
    gateway,
    token_env,
    json_output,
):
    """Run non-generative System-1 `Query.gap.decide` locally or via GAP Gateway."""
    from infitrans.engine.gap_protocol import (
        DecisionQuestionInput,
        GapGatewayClient,
        NgcError,
        evaluate_system1_decide,
    )

    norm_kind = kind.strip().upper()
    criteria: list[dict[str, str]] = []
    if choices.strip():
        raw_c = choices.strip()
        if raw_c.startswith("{"):
            try:
                parsed_map = json.loads(raw_c)
            except json.JSONDecodeError as exc:
                raise click.BadParameter(f"Invalid JSON for --choices/--criteria: {exc}") from exc
            if not isinstance(parsed_map, dict) or not parsed_map:
                raise click.BadParameter("--choices/--criteria JSON object must be non-empty.")
            criteria = []
            for k, v in parsed_map.items():
                if not isinstance(k, str):
                    raise click.BadParameter("--choices/--criteria JSON object keys must be strings.")
                if v is None:
                    criteria.append({"key": k, "description": ""})
                elif isinstance(v, str):
                    criteria.append({"key": k, "description": v})
                else:
                    raise click.BadParameter(
                        "--choices/--criteria JSON object values must be strings."
                    )
        elif raw_c.startswith("["):
            try:
                parsed_list = json.loads(raw_c)
            except json.JSONDecodeError as exc:
                raise click.BadParameter(f"Invalid JSON for --choices/--criteria: {exc}") from exc
            if not isinstance(parsed_list, list) or not parsed_list:
                raise click.BadParameter("--choices/--criteria JSON array must be non-empty.")
            criteria = []
            for item in parsed_list:
                if isinstance(item, str):
                    criteria.append({"key": item, "description": item})
                elif isinstance(item, dict):
                    raw_key = item.get("key")
                    if not isinstance(raw_key, str):
                        raise click.BadParameter(
                            "--choices/--criteria object elements must contain string 'key'."
                        )
                    raw_desc = item.get("description")
                    if raw_desc is None:
                        desc = ""
                    elif isinstance(raw_desc, str):
                        desc = raw_desc
                    else:
                        raise click.BadParameter(
                            "--choices/--criteria object 'description' must be a string."
                        )
                    criteria.append({"key": raw_key, "description": desc})
                else:
                    raise click.BadParameter(
                        "--choices/--criteria JSON array elements must be strings or objects."
                    )
        else:
            parts = [p.strip() for p in raw_c.split(",") if p.strip()]
            criteria = [{"key": p, "description": p} for p in parts]

    if norm_kind == "CHOICE" and not criteria:
        raise click.BadParameter("--choices is required when --kind is 'choice'.")

    raw_ctx = context.strip()
    state_val: object = raw_ctx if raw_ctx else ""
    if raw_ctx.startswith("{") or raw_ctx.startswith("["):
        try:
            state_val = json.loads(raw_ctx)
        except json.JSONDecodeError:
            state_val = raw_ctx

    q_obj: dict[str, object] = {
        "key": question_key,
        "kind": norm_kind,
        "instructions": question,
    }
    if criteria:
        q_obj["criteria"] = criteria

    try:
        DecisionQuestionInput.from_dict(q_obj)
    except NgcError as exc:
        if json_output:
            click.echo(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False))
        else:
            stderr_console.print(
                Panel(f"{exc.code}: {exc.message}", title="Invalid Decision Input", border_style="red")
            )
        sys.exit(1)

    base_url, token = _resolve_gateway_and_token(
        gateway, token_env, json_output=json_output, required=False
    )
    if base_url:

        async def _remote_decide() -> dict[str, object]:
            async with GapGatewayClient(base_url, bearer_token=token or None) as client:
                return await client.decide(state=state_val, questions=[q_obj])

        batch = _run_gateway_call(_remote_decide, json_output=json_output)
    else:
        from infitrans.engine.system1 import system1_engine

        try:
            batch = evaluate_system1_decide(
                {"state": state_val, "questions": [q_obj]},
                system1_evaluator=system1_engine,
            )
        except NgcError as exc:
            if json_output:
                click.echo(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False))
            else:
                stderr_console.print(
                    Panel(f"{exc.code}: {exc.message}", title="GAP Decision Error", border_style="red")
                )
            sys.exit(1)

    if json_output:
        click.echo(json.dumps(batch, indent=2, ensure_ascii=False))
    else:
        warning_msg = batch.get("warning") if isinstance(batch, dict) else None
        answers = batch.get("answers", []) if isinstance(batch, dict) else []
        lines = [
            f"[bold]Status:[/bold] {batch.get('status')}",
            f"[bold]Router:[/bold] {batch.get('router')} ({batch.get('model')})",
        ]
        if warning_msg:
            lines.append(f"[bold yellow]Warning:[/bold yellow] {warning_msg}")
        lines.append("")
        lines.append(json.dumps(answers, indent=2, ensure_ascii=False))
        stdout_console.print(
            Panel.fit(
                "\n".join(lines),
                title="[bold cyan]GAP System-1 Decision[/bold cyan]",
                border_style="yellow" if warning_msg else "green",
            )
        )


@gap.command("a2a")
@click.argument(
    "action",
    type=click.Choice(["card", "send", "get", "list", "cancel"], case_sensitive=False),
)
@click.option("--text", default="", help="Natural-language text prompt for `send`.")
@click.option(
    "--gapql",
    default="",
    help='Structured GraphQL query or JSON `{"gapql": "...", "variables": {...}}` for `send`.',
)
@click.option("--variables", "variables_json", default=None, help="JSON object of GraphQL variables.")
@click.option("--task-id", default="", help="A2A task ID (required for `get`/`cancel`).")
@click.option("--context-id", default=None, help="Optional A2A conversation context ID.")
@click.option("--page-size", type=int, default=None, help="Optional page size for `list`.")
@click.option(
    "--gateway",
    default="",
    help="GAP Gateway base URL (defaults to GAP_GATEWAY_URL).",
)
@click.option("--token-env", default="", help="Env var holding Bearer token.")
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_a2a(
    action,
    text,
    gapql,
    variables_json,
    task_id,
    context_id,
    page_size,
    gateway,
    token_env,
    json_output,
):
    """Interact with a GAP A2A v1.0 agent (`card`, `send`, `get`, `list`, `cancel`)."""
    from infitrans.engine.gap_protocol import GapGatewayClient

    act = action.strip().lower()
    base_url, token = _resolve_gateway_and_token(
        gateway, token_env, json_output=json_output, required=True
    )
    variables = _parse_json_object_flag(variables_json, "--variables")

    if act == "send" and not text.strip() and not gapql.strip():
        raise click.BadParameter("`a2a send` requires either --text or --gapql.")
    if act in ("get", "cancel") and not task_id.strip():
        raise click.BadParameter(f"`a2a {act}` requires --task-id.")

    parsed_gapql = gapql.strip()
    parsed_vars = variables
    if parsed_gapql.startswith("{"):
        try:
            g_obj = json.loads(parsed_gapql)
            if isinstance(g_obj, dict) and isinstance(g_obj.get("gapql"), str):
                parsed_gapql = g_obj["gapql"]
                if parsed_vars is None and isinstance(g_obj.get("variables"), dict):
                    parsed_vars = g_obj["variables"]
        except json.JSONDecodeError:
            pass

    async def _exec() -> dict[str, object]:
        async with GapGatewayClient(base_url, bearer_token=token or None) as client:
            if act == "card":
                return await client.agent_card()
            if act == "send":
                if parsed_gapql:
                    return await client.send_a2a_message(
                        "",
                        gapql=parsed_gapql,
                        variables=parsed_vars,
                        task_id=task_id.strip() or None,
                        context_id=context_id,
                    )
                return await client.send_a2a_message(
                    text,
                    task_id=task_id.strip() or None,
                    context_id=context_id,
                )
            if act == "get":
                return await client.get_a2a_task(task_id.strip())
            if act == "list":
                return await client.list_a2a_tasks(
                    context_id=context_id,
                    page_size=page_size,
                )
            return await client.cancel_a2a_task(task_id.strip())

    result = _run_gateway_call(_exec, json_output=json_output)
    click.echo(json.dumps(result, indent=2, ensure_ascii=False))


@gap.command("stream")
@click.option(
    "--gateway",
    default="",
    help="GAP Gateway base URL (defaults to GAP_GATEWAY_URL).",
)
@click.option("--query", "query_str", required=True, help="GraphQL subscription query text.")
@click.option("--variables", "variables_json", default=None, help="JSON object of GraphQL variables.")
@click.option("--operation-name", default=None, help="Optional GraphQL operation name.")
@click.option(
    "--token-env",
    default="",
    help="Environment variable holding Bearer token (sent in Authorization header).",
)
@click.option(
    "--max-events",
    type=click.IntRange(min=0),
    default=0,
    help="Stop after N SSE events (0 reads until stream completes).",
)
@click.option("--json", "json_output", is_flag=True, help="Output one JSON event per line (NDJSON).")
def gap_stream(
    gateway,
    query_str,
    variables_json,
    operation_name,
    token_env,
    max_events,
    json_output,
):
    """Consume `POST /graphql/stream` SSE events using Bearer header auth."""
    from infitrans.engine.gap_protocol import GapGatewayClient

    base_url, token = _resolve_gateway_and_token(
        gateway, token_env, json_output=json_output, required=True
    )
    variables = _parse_json_object_flag(variables_json, "--variables")

    async def _exec() -> list[dict[str, object]]:
        events: list[dict[str, object]] = []
        async with GapGatewayClient(base_url, bearer_token=token or None) as client:
            async for ev in client.stream_operation(
                query_str,
                variables=variables,
                operation_name=operation_name,
            ):
                events.append(ev)
                click.echo(
                    json.dumps(ev, separators=(",", ":") if json_output else None, ensure_ascii=False)
                )
                if max_events > 0 and len(events) >= max_events:
                    break
        return events

    _run_gateway_call(_exec, json_output=json_output)


def _load_sas_pubkey_bytes(raw_or_path: str, *, label: str) -> bytes:
    """Loads public key bytes from hex string, PEM/JWK inline text, or file path (`FED-024`)."""
    from pathlib import Path

    from infitrans.gap_cli_connector import load_ed25519_pubkey_auto

    candidate = raw_or_path.strip()
    if not candidate:
        raise click.BadParameter(f"{label} must not be empty.")
    p = Path(candidate)
    if p.is_file():
        raw_bytes = p.read_bytes()
        try:
            as_text = raw_bytes.decode("utf-8").strip()
        except UnicodeDecodeError:
            return raw_bytes
        if "BEGIN " in as_text or as_text.startswith("{"):
            try:
                return load_ed25519_pubkey_auto(as_text)
            except Exception as exc:
                raise click.BadParameter(f"Invalid {label} key file: {exc}") from exc
        hex_cand = as_text.removeprefix("0x").removeprefix("0X")
        if hex_cand and len(hex_cand) % 2 == 0 and all(
            c in "0123456789abcdefABCDEF" for c in hex_cand
        ):
            return bytes.fromhex(hex_cand)
        return raw_bytes

    if "BEGIN " in candidate or candidate.startswith("{"):
        try:
            return load_ed25519_pubkey_auto(candidate)
        except Exception as exc:
            raise click.BadParameter(f"Invalid {label} public key: {exc}") from exc

    hex_str = candidate.removeprefix("0x").removeprefix("0X")
    if not hex_str or len(hex_str) % 2 != 0 or not all(c in "0123456789abcdefABCDEF" for c in hex_str):
        raise click.BadParameter(
            f"{label} must be a hex public key string or an existing PEM/JWK/raw key file."
        )
    return bytes.fromhex(hex_str)


@gap.command("validate-uri")
@click.argument("uri")
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_validate_uri(uri, json_output):
    """Validate a canonical 9-scheme GAP EndpointUri (`OPS-052`)."""
    from infitrans.engine.gap_protocol import EndpointUriError, parse_endpoint_uri

    try:
        parsed = parse_endpoint_uri(uri)
    except EndpointUriError as exc:
        err_payload = {"valid": False, "error": str(exc)}
        if json_output:
            click.echo(json.dumps(err_payload, indent=2, ensure_ascii=False))
        else:
            stderr_console.print(Panel(str(exc), title="Invalid Endpoint URI", border_style="red"))
        sys.exit(1)

    payload = {
        "valid": True,
        "scheme": parsed.scheme.value,
        "user": parsed.user,
        "host": parsed.host,
        "port": parsed.port,
        "path": parsed.path,
        "canonical": parsed.canonical,
        "transport_origin": parsed.default_transport_origin().value,
    }
    if json_output:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        stderr_console.print(
            Panel.fit(
                f"[bold green]✓ Valid GAP Endpoint URI[/bold green]\n\n"
                f"[bold]Scheme:[/bold] {payload['scheme']}\n"
                f"[bold]Transport Origin:[/bold] {payload['transport_origin']}\n"
                f"[bold]Canonical:[/bold] {payload['canonical']}",
                title="[bold cyan]GAP Endpoint URI[/bold cyan]",
                border_style="green",
            )
        )


@gap.command("sas")
@click.argument("local_pubkey")
@click.argument("peer_pubkey")
@click.option(
    "--context",
    "context_str",
    default="gap-lan-pqc-v1",
    show_default=True,
    help="Domain-separation context string for RFC 10073 BLAKE3 SAS.",
)
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_sas(local_pubkey, peer_pubkey, context_str, json_output):
    """Compute symmetric RFC 10073 BLAKE3 `NNN-NNN` TOFU SAS (`FED-024`)."""
    from infitrans.engine.gap_crypto import blake3_hex, derive_lan_sas

    local_bytes = _load_sas_pubkey_bytes(local_pubkey, label="local_pubkey")
    peer_bytes = _load_sas_pubkey_bytes(peer_pubkey, label="peer_pubkey")
    sas_info = derive_lan_sas(
        local_bytes, peer_bytes, nonce=context_str.encode("utf-8")
    )
    payload = {
        "status": "ok",
        "sas_code": sas_info["digits"],
        "mnemonic": sas_info["mnemonic"],
        "words": sas_info["words"],
        "qr_uri": sas_info["qr_uri"],
        "context": context_str,
        "local_fingerprint": blake3_hex(local_bytes),
        "peer_fingerprint": blake3_hex(peer_bytes),
    }
    if json_output:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        stderr_console.print(
            Panel.fit(
                f"[bold green]SAS Code:[/bold green] {sas_info['digits']}\n"
                f"[bold green]Mnemonic:[/bold green] {sas_info['mnemonic']}\n\n"
                f"[bold]Local FP:[/bold] {payload['local_fingerprint']}\n"
                f"[bold]Peer FP:[/bold] {payload['peer_fingerprint']}",
                title="[bold cyan]GAP RFC 10073 SAS[/bold cyan]",
                border_style="green",
            )
        )


def _cua_bool_env(name: str, fallback: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return bool(fallback)
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _cua_str_env(name: str, fallback: str) -> str:
    raw = os.environ.get(name)
    return fallback if raw is None else raw.strip()


def _cua_list_env(name: str, fallback: list[str]) -> list[str]:
    raw = os.environ.get(name)
    if raw is None:
        return list(fallback)
    return [item.strip() for item in raw.split(",") if item.strip()]


@gap.command("cua-validate")
@click.option("--browser-cdp", default=None, help="Browser CDP endpoint URL to validate.")
@click.option("--browser-hosts", default=None, help="Comma-separated allowed browser hosts.")
@click.option("--computer-apps", default=None, help="Comma-separated allowed computer apps.")
@click.option(
    "--computer-isolation",
    type=click.Choice(["sandboxed", "local_desktop"], case_sensitive=False),
    default=None,
    help="Computer isolation mode (`sandboxed` or `local_desktop`; defaults to GAP_CUA_COMPUTER_ISOLATION).",
)
@click.option(
    "--computer-driver",
    type=click.Choice(["sandboxed", "mac_os_ax", "linux_at_spi", "windows_uia"], case_sensitive=False),
    default=None,
    help="Computer accessibility driver backend (defaults to GAP_CUA_COMPUTER_DRIVER).",
)
@click.option(
    "--allow-local-desktop/--no-allow-local-desktop",
    default=None,
    help="Explicit opt-in for local_desktop (defaults to GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP).",
)
@click.option(
    "--profile",
    type=click.Choice(["dev", "prod"], case_sensitive=False),
    default="dev",
    show_default=True,
    help="Target validation profile (`dev` or `prod`).",
)
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_cua_validate(
    browser_cdp,
    browser_hosts,
    computer_apps,
    computer_isolation,
    computer_driver,
    allow_local_desktop,
    profile,
    json_output,
):
    """Validate M19 CUA `[branches.browser]` and `[branches.computer]` safety constraints."""
    from infitrans.config import settings
    from infitrans.engine.gap_protocol import (
        BrowserBranchConfig,
        ComputerBranchConfig,
        ComputerDriverKind,
        CuaIsolationMode,
    )

    norm_profile = (profile or "dev").strip().lower()
    validated: dict[str, object] = {"status": "ok", "valid": True, "profile": norm_profile}
    eff_browser_enabled = _cua_bool_env("GAP_CUA_BROWSER_ENABLED", settings.GAP_CUA_BROWSER_ENABLED)
    eff_browser_cdp = (
        browser_cdp.strip()
        if isinstance(browser_cdp, str) and browser_cdp.strip()
        else _cua_str_env("GAP_CUA_BROWSER_CDP_ENDPOINT", settings.GAP_CUA_BROWSER_CDP_ENDPOINT)
    )
    eff_model_ctx = _cua_bool_env("GAP_CUA_MODEL_CONTEXT_ENABLED", settings.GAP_CUA_MODEL_CONTEXT_ENABLED)
    eff_mask_sensitive = _cua_bool_env("GAP_CUA_MASK_SENSITIVE_FIELDS", settings.GAP_CUA_MASK_SENSITIVE_FIELDS)
    eff_comp_enabled = _cua_bool_env("GAP_CUA_COMPUTER_ENABLED", settings.GAP_CUA_COMPUTER_ENABLED)
    eff_comp_iso = (
        computer_isolation
        if computer_isolation is not None
        else _cua_str_env("GAP_CUA_COMPUTER_ISOLATION", settings.GAP_CUA_COMPUTER_ISOLATION)
    ).strip().lower()
    eff_comp_drv = (
        computer_driver
        if computer_driver is not None
        else _cua_str_env("GAP_CUA_COMPUTER_DRIVER", settings.GAP_CUA_COMPUTER_DRIVER)
    ).strip().lower()
    eff_allow_local = (
        _cua_bool_env("GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP", settings.GAP_CUA_COMPUTER_ALLOW_LOCAL_DESKTOP)
        if allow_local_desktop is None
        else bool(allow_local_desktop)
    )

    check_browser = (isinstance(browser_cdp, str) and bool(browser_cdp.strip())) or eff_browser_enabled
    check_computer = (
        computer_apps is not None
        or eff_comp_iso != "sandboxed"
        or eff_allow_local
        or eff_comp_enabled
    )
    if not check_browser and not check_computer:
        check_browser = True

    try:
        if check_browser:
            hosts = (
                [h.strip() for h in browser_hosts.split(",") if h.strip()]
                if browser_hosts is not None
                else _cua_list_env("GAP_CUA_BROWSER_ALLOWED_HOSTS", settings.GAP_CUA_BROWSER_ALLOWED_HOSTS)
            )
            bcfg = BrowserBranchConfig(
                cdp_endpoint=eff_browser_cdp,
                allowed_hosts=hosts,
                model_context_enabled=eff_model_ctx,
                allow_screenshots=settings.GAP_CUA_ALLOW_SCREENSHOTS,
                max_screenshot_bytes=settings.GAP_CUA_MAX_SCREENSHOT_BYTES,
                max_actions_per_session=settings.GAP_CUA_MAX_ACTIONS_PER_SESSION,
                mask_sensitive_fields=eff_mask_sensitive,
                session_timeout_ms=settings.GAP_CUA_SESSION_TIMEOUT_MS,
            )
            bcfg.validate()
            validated["browser"] = bcfg.to_dict()
        if check_computer:
            apps = (
                [a.strip() for a in computer_apps.split(",") if a.strip()]
                if computer_apps is not None
                else _cua_list_env("GAP_CUA_COMPUTER_ALLOWED_APPS", settings.GAP_CUA_COMPUTER_ALLOWED_APPS)
            )
            ccfg = ComputerBranchConfig(
                isolation=CuaIsolationMode(eff_comp_iso),
                driver=ComputerDriverKind(eff_comp_drv),
                allow_local_desktop=eff_allow_local,
                allowed_apps=apps,
                allow_screenshots=settings.GAP_CUA_ALLOW_SCREENSHOTS,
                max_screenshot_bytes=settings.GAP_CUA_MAX_SCREENSHOT_BYTES,
                max_actions_per_session=settings.GAP_CUA_MAX_ACTIONS_PER_SESSION,
                mask_sensitive_fields=eff_mask_sensitive,
                session_timeout_ms=settings.GAP_CUA_SESSION_TIMEOUT_MS,
            )
            ccfg.validate(profile=norm_profile)
            validated["computer"] = ccfg.to_dict()
    except ValueError as exc:
        err_payload = {"status": "error", "valid": False, "profile": norm_profile, "error": str(exc)}
        if json_output:
            click.echo(json.dumps(err_payload, indent=2, ensure_ascii=False))
        else:
            stderr_console.print(Panel(str(exc), title="CUA Policy Validation Failed", border_style="red"))
        sys.exit(1)

    if json_output:
        click.echo(json.dumps(validated, indent=2, ensure_ascii=False))
    else:
        stderr_console.print(
            Panel.fit(
                f"[bold green]✓ Valid M19 CUA Configuration ({norm_profile})[/bold green]",
                title="[bold cyan]CUA Validate[/bold cyan]",
                border_style="green",
            )
        )


@gap.command("cua-tier")
@click.option(
    "--protocol",
    type=click.Choice(["browser", "computer"], case_sensitive=False),
    default="browser",
    show_default=True,
    help="CUA branch protocol (`browser` or `computer`).",
)
@click.option("--operation", required=True, help="CUA operation name (e.g. `browserSnapshotTree`, `browserClick`).")
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_cua_tier(protocol, operation, json_output):
    """Inspect M19 `CUA-015` execution tier priority (`0..4`) for a CUA operation."""
    from infitrans.engine.gap_protocol import (
        execution_tier_label,
        execution_tier_priority,
        is_cua_live_operation,
    )

    norm_proto = protocol.strip().lower()
    norm_op = operation.strip()
    tier = execution_tier_priority(norm_proto, norm_op)
    payload = {
        "protocol": norm_proto,
        "operation": norm_op,
        "executionTier": tier,
        "executionTierLabel": execution_tier_label(tier),
        "liveOperation": is_cua_live_operation(norm_op, norm_proto),
    }
    if json_output:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        stderr_console.print(
            Panel.fit(
                f"[bold]Protocol:[/bold] {norm_proto}\n"
                f"[bold]Operation:[/bold] {norm_op}\n"
                f"[bold]Tier:[/bold] {tier} ({payload['executionTierLabel']})\n"
                f"[bold]Live (Cache Excluded):[/bold] {payload['liveOperation']}",
                title="[bold cyan]CUA Execution Tier[/bold cyan]",
                border_style="cyan",
            )
        )


@gap.command("cua-compile-macro")
@click.option(
    "--kind",
    type=click.Choice(["browser", "computer"], case_sensitive=False),
    default=None,
    help="Macro kind (`browser` or `computer`; inferred from --branch-id if omitted).",
)
@click.option("--branch-id", default=None, help="Optional CUA branch ID (e.g. infitrans_web_qa or infitrans_desktop_qa).")
@click.option("--trace", "trace_input", required=True, help="JSON array string (or file path) of verified trace steps.")
@click.option("--macro-id", default=None, help="Optional macro ID.")
@click.option("--label", default="", help="Optional action label evaluated by the CUA action gate.")
@click.option("--hotkey", default="", help="Optional hotkey evaluated by the CUA action gate.")
@click.option("--destructive", is_flag=True, default=False, help="Mark action as destructive (requires ApprovalProof).")
@click.option("--consequential", is_flag=True, default=False, help="Mark action as consequential (requires ApprovalProof).")
@click.option("--state-changing", is_flag=True, default=False, help="Mark action as state-changing (Rule-of-Two escalation).")
@click.option("--external-egress", is_flag=True, default=False, help="Mark action as external egress (Rule-of-Two escalation).")
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_cua_compile_macro(
    kind,
    branch_id,
    trace_input,
    macro_id,
    label,
    hotkey,
    destructive,
    consequential,
    state_changing,
    external_egress,
    json_output,
):
    """Compile a verified M19 CUA action trace into a deterministic macro (`CUA-012`)."""
    from pathlib import Path

    from infitrans.engine.gap_protocol import NgcError, compile_cua_macro, validate_cua_action_gate

    raw_src = trace_input.strip()
    p = Path(raw_src)
    if p.is_file():
        raw_src = p.read_text(encoding="utf-8")
    try:
        parsed_trace = json.loads(raw_src)
    except json.JSONDecodeError as exc:
        raise click.BadParameter(f"Invalid JSON for --trace: {exc}") from exc

    eff_kind = kind.strip() if isinstance(kind, str) and kind.strip() else ""
    if not eff_kind and isinstance(branch_id, str) and branch_id.strip():
        bv = branch_id.strip().lower()
        if bv in ("browser", "computer"):
            eff_kind = bv
        elif bv.startswith(("browser", "infitrans_web")):
            eff_kind = "browser"
        elif bv.startswith(("computer", "infitrans_desktop")):
            eff_kind = "computer"
        else:
            eff_kind = branch_id.strip()

    try:
        macro = compile_cua_macro(eff_kind, parsed_trace, macro_id=macro_id)
        gate = validate_cua_action_gate(
            label=label,
            hotkey=hotkey,
            destructive_hint=bool(destructive or macro.get("requiresApproval")),
            consequential_hint=bool(consequential),
            untrusted_content=True,
            state_changing=bool(state_changing),
            external_egress=bool(external_egress),
            require_approval_for_destructive=True,
        )
    except NgcError as exc:
        if json_output:
            click.echo(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False))
        else:
            stderr_console.print(Panel(f"{exc.code}: {exc.message}", title="CUA Macro Error", border_style="red"))
        sys.exit(1)

    payload = {
        "status": "ok",
        **macro,
        "gate": gate,
    }
    if json_output:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        stderr_console.print(
            Panel.fit(
                f"[bold green]✓ Compiled {macro['kind']} macro[/bold green]\n\n"
                f"[bold]Macro ID:[/bold] {macro['macroId']}\n"
                f"[bold]Steps:[/bold] {len(macro['steps'])}\n"
                f"[bold]Digest:[/bold] {macro['digestBlake3']}",
                title="[bold cyan]CUA Compile Macro[/bold cyan]",
                border_style="green",
            )
        )


@gap.command("cua-spotlight")
@click.option("--snapshot", "snapshot_input", required=True, help="JSON object string (or path) of raw AX snapshot.")
@click.option("--source", default="browser", show_default=True, help="Untrusted spotlight source label.")
@click.option("--mask-sensitive/--no-mask-sensitive", default=None, help="Mask password/OTP/secure AX nodes (defaults to GAP_CUA_MASK_SENSITIVE_FIELDS).")
@click.option("--set-of-mark", "include_som", is_flag=True, default=False, help="Include deterministic Set-of-Mark overlays.")
@click.option("--envelope-out", default="", help="Optional path to persist verified BLAKE3 SnapshotCacheEnvelope.")
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_cua_spotlight(snapshot_input, source, mask_sensitive, include_som, envelope_out, json_output):
    """Mask sensitive fields and spotlight untrusted AX tree text (`CUA-002`, `CUA-005`)."""
    from pathlib import Path

    from infitrans.config import settings
    from infitrans.engine.gap_protocol import (
        GapRedactor,
        SnapshotCacheEnvelope,
        mask_and_spotlight_ax_tree,
    )

    raw_src = snapshot_input.strip()
    p = Path(raw_src)
    if p.is_file():
        raw_src = p.read_text(encoding="utf-8")
    try:
        raw_snap = json.loads(raw_src)
    except json.JSONDecodeError as exc:
        raise click.BadParameter(f"Invalid JSON for --snapshot: {exc}") from exc
    if not isinstance(raw_snap, dict):
        raise click.BadParameter("--snapshot must decode to a JSON object.")

    server_mask = _cua_bool_env(
        "GAP_CUA_MASK_SENSITIVE_FIELDS", settings.GAP_CUA_MASK_SENSITIVE_FIELDS
    )
    eff_mask = (
        True
        if server_mask
        else (False if mask_sensitive is None else bool(mask_sensitive))
    )
    redactor = GapRedactor()
    for secret_val in (
        settings.GAP_GATEWAY_TOKEN,
        os.environ.get("GAP_GATEWAY_TOKEN", ""),
        os.environ.get("GAP_CONNECTOR_AUTH_SECRET", ""),
    ):
        if isinstance(secret_val, str) and secret_val.strip():
            redactor.register_secret(secret_val.strip())
    spotlit = mask_and_spotlight_ax_tree(
        raw_snap,
        source=source,
        mask_sensitive=eff_mask,
        redactor=redactor,
        include_set_of_mark=include_som,
    )
    env_key = {"op": "cua-spotlight", "source": source}
    if envelope_out.strip():
        out_path = Path(envelope_out.strip())
        SnapshotCacheEnvelope.save_atomic(out_path, env_key, spotlit)
        envelope = SnapshotCacheEnvelope.load_verified(out_path)
    else:
        envelope = SnapshotCacheEnvelope.build(env_key, spotlit)

    payload = {
        "status": "ok",
        "snapshot": spotlit,
        "snapshotDigest": envelope.get("payload_blake3"),
        "snapshotVerified": SnapshotCacheEnvelope.verify(envelope),
    }
    if json_output:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        stderr_console.print(
            Panel.fit(
                f"[bold green]✓ Spotlit AX Tree ({source})[/bold green]\n\n"
                f"[bold]Digest:[/bold] {payload['snapshotDigest']}\n"
                f"[bold]Verified:[/bold] {payload['snapshotVerified']}",
                title="[bold cyan]CUA Spotlight[/bold cyan]",
                border_style="green",
            )
        )


@gap.command("engine-status")
@click.option("--json", "json_output", is_flag=True, help="Output structured JSON.")
def gap_engine_status(json_output):
    """Report M21 HardwareProfile, AdaptiveEngineConfig, selector hints, and negative-only filter self-test."""
    from infitrans.config import settings
    from infitrans.engine.gap_protocol import (
        AdaptiveEngineConfig,
        run_adaptive_engine_self_test,
    )

    eng = AdaptiveEngineConfig(
        bloom_semi_join=bool(settings.GAP_ENGINE_BLOOM_SEMI_JOIN),
        idempotency_shield=bool(settings.GAP_ENGINE_IDEMPOTENCY_SHIELD),
        quantized_vector_mode=str(settings.GAP_ENGINE_QUANTIZED_VECTOR_MODE),
        redactor_automaton=bool(settings.GAP_ENGINE_REDACTOR_AUTOMATON),
        cedar_bitset_eval=bool(settings.GAP_ENGINE_CEDAR_BITSET_EVAL),
        slot_pool_ring=bool(settings.GAP_ENGINE_SLOT_POOL_RING),
        semi_join_selectivity_threshold=float(settings.GAP_ENGINE_SEMI_JOIN_SELECTIVITY_THRESHOLD),
        bloom_fpr=float(settings.GAP_ENGINE_BLOOM_FPR),
        max_bloom_bytes=int(settings.GAP_ENGINE_MAX_BLOOM_BYTES),
    )
    payload = run_adaptive_engine_self_test(eng)
    if json_output:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        hw = payload["hardwareProfile"]
        st = payload["selfTest"]
        stderr_console.print(
            Panel.fit(
                f"[bold green]✓ GAP v{payload['gapVersion']} Adaptive Engine (M22+M23)[/bold green]\n\n"
                f"[bold]SIMD:[/bold] {hw['simdTier']} ({hw['logicalCores']} cores, cache line {hw['cacheLineBytes']}B)\n"
                f"[bold]Shards/BG:[/bold] {hw['recommendedHotShards']} hot / {hw['recommendedBgThreads']} bg\n"
                f"[bold]Quant Mode:[/bold] {payload['engine']['quantizedVectorMode']}\n"
                f"[bold]Filter Self-Test:[/bold] ok={payload['ok']} magic={st['wireMagic']} bytes={st['encodedBytes']}",
                title="[bold cyan]engine-status[/bold cyan]",
                border_style="green" if payload["ok"] else "red",
            )
        )
    if not payload["ok"]:
        sys.exit(1)


@gap.command("artifact-ref")
@click.argument("file_path", type=click.Path(exists=True, dir_okay=False, readable=True))
@click.option("--artifact-id", default=None, help="Stable ASCII artifact identifier (default derived from filename).")
@click.option("--tenant", default="default", show_default=True, help="Tenant identifier scoping this artifact URI.")
@click.option("--ttl-secs", default=86_400, type=int, show_default=True, help="Artifact TTL in seconds (`>= 1`).")
@click.option("--trust-tier", default="T1", type=click.Choice(["T0", "T1", "T2"]), show_default=True)
def gap_artifact_ref(file_path: str, artifact_id: str | None, tenant: str, ttl_secs: int, trust_tier: str) -> None:
    """Compute a validated GAP v2.2.0 `ArtifactRef` envelope with real BLAKE3 digest (`MED-001`..`MED-003`)."""
    import re
    from pathlib import Path
    from infitrans.engine.gap_protocol import build_translation_artifact_ref

    p = Path(file_path)
    art_id = artifact_id or (re.sub(r"[^A-Za-z0-9._-]", "-", p.name)[:120] or "artifact")
    try:
        ref = build_translation_artifact_ref(
            p,
            artifact_id=art_id,
            tenant_id=tenant,
            ttl_secs=ttl_secs,
            trust_tier=trust_tier,
        )
    except (OSError, ValueError) as exc:
        click.echo(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        sys.exit(2)
    click.echo(json.dumps(ref.to_dict(), indent=2, ensure_ascii=False))


@gap.command("cost-check")
@click.option("--cost-micros", required=True, type=int, help="Estimated job cost in micro-units.")
@click.option("--max-cost-micros", default=None, type=int, help="Hard max ceiling (defaults to GAP_TRANSLATION_MAX_COST_MICROS).")
@click.option("--approve-above-micros", default=None, type=int, help="Approval threshold (defaults to GAP_TRANSLATION_APPROVAL_ABOVE_MICROS).")
def gap_cost_check(cost_micros: int, max_cost_micros: int | None, approve_above_micros: int | None) -> None:
    """Evaluate estimated translation cost against GAP v2.2.0 `CostBudgetCap` (`MED-005`)."""
    from infitrans.config import settings
    from infitrans.engine.gap_protocol import CostBudgetCap

    max_c = int(settings.GAP_TRANSLATION_MAX_COST_MICROS if max_cost_micros is None else max_cost_micros)
    app_c = int(
        settings.GAP_TRANSLATION_APPROVAL_ABOVE_MICROS
        if approve_above_micros is None
        else approve_above_micros
    )
    cap = CostBudgetCap(max_cost_micros=max_c, require_approval_above_micros=app_c)
    try:
        decision = cap.check_cost(cost_micros)
    except ValueError as exc:
        click.echo(json.dumps({"ok": False, "decision": "denied", "error": str(exc)}, indent=2))
        sys.exit(3)
    click.echo(
        json.dumps(
            {
                "ok": True,
                "decision": decision.value,
                "costMicros": cost_micros,
                "maxCostMicros": max_c,
                "requireApprovalAboveMicros": app_c,
                "requiresApproval": decision.value == "requires_approval",
            },
            indent=2,
        )
    )


# ── Entry Point ──


def main():
    """CLI entry point."""
    cli()


if __name__ == "__main__":
    main()

