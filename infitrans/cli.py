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
import csv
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


def _load_glossary(path: str) -> list[dict]:
    """Load glossary from CSV or JSON file.

    CSV format: source,target (with optional header row)
    JSON format: [{"source": "...", "target": "..."}, ...]
    """
    ext = os.path.splitext(path)[1].lower()

    if ext == ".json":
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise click.BadParameter(f"JSON glossary must be an array of objects: {path}")
        for item in data:
            if "source" not in item or "target" not in item:
                raise click.BadParameter(
                    f"Each glossary entry must have 'source' and 'target' keys: {path}"
                )
        return data

    # Default: CSV
    entries = []
    with open(path, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        for i, row in enumerate(reader):
            if len(row) < 2:
                continue
            src, tgt = row[0].strip(), row[1].strip()
            # Skip header row
            if i == 0 and src.lower() in ("source", "src", "original"):
                continue
            if src and tgt:
                entries.append({"source": src, "target": tgt})
    return entries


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
    json_output: bool,
) -> dict:
    """Run the translation pipeline asynchronously."""
    from infitrans.config import settings
    from infitrans.llm.factory import create_llm_client
    from infitrans.ollama.model_manager import ModelManager
    from infitrans.engine.translator import Translator
    from infitrans.engine.orchestrator import Orchestrator

    # Apply CLI params to settings
    settings.SOURCE_LANG = source_lang
    settings.TARGET_LANG = target_lang

    # Create pipeline components
    client = create_llm_client()
    model_manager = ModelManager(client)
    translator = Translator(
        client=client,
        model=settings.MODEL,
        max_concurrent=settings.MAX_CONCURRENT_BATCHES,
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
        model=settings.MODEL,
        on_progress=on_progress,
    )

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
            source_lang=source_lang,
            target_lang=target_lang,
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

    Translate documents (docx, xlsx, pptx, pdf, md, txt, csv) using
    local Ollama or cloud LLMs (OpenRouter, OpenAI, Google, Anthropic).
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
              help="Translation domain (general, it, legal, medical, finance, marketing).")
@click.option("-o", "--output", "output_dir", type=click.Path(),
              help="Output directory (default: ./output).")
@click.option("--export-xliff", is_flag=True, help="Also export bilingual XLIFF file.")
@click.option("--xliff-version", default="1.2", type=click.Choice(["1.2", "2.1"]),
              help="XLIFF version for export.")
@click.option("--no-translate", is_flag=True,
              help="Export blank XLIFF only (skip LLM translation).")
@click.option("--glossary", type=click.Path(exists=True),
              help="Path to glossary file (CSV or JSON).")
@click.option("--json", "json_output", is_flag=True,
              help="Output structured JSON to stdout.")
def translate(file_path, source_lang, target_lang, domain, output_dir,
              export_xliff, xliff_version, no_translate, glossary, json_output):
    """Translate a document file."""
    from infitrans.config import settings
    from infitrans.utils.file_detect import detect_file_type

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

    # Resolve output path
    if not output_dir:
        output_dir = settings.OUTPUT_DIR
    os.makedirs(output_dir, exist_ok=True)

    basename = os.path.splitext(os.path.basename(file_path))[0]
    ext = os.path.splitext(file_path)[1]
    output_path = os.path.join(output_dir, f"{basename}_{target_lang}{ext}")

    # Load glossary
    glossary_entries = None
    if glossary:
        try:
            glossary_entries = _load_glossary(glossary)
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
    if not json_output:
        stderr_console.print()
        stderr_console.print(Panel.fit(
            f"[bold]File:[/bold] {os.path.basename(file_path)}\n"
            f"[bold]Type:[/bold] {file_type}\n"
            f"[bold]Direction:[/bold] {source_lang} → {target_lang}\n"
            f"[bold]Domain:[/bold] {domain}\n"
            f"[bold]Model:[/bold] {settings.MODEL}\n"
            f"[bold]Backend:[/bold] {settings.LLM_BACKEND}",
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
            json_output=json_output,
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

    # Output result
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
                + (f"\n[bold]XLIFF:[/bold] {result.get('xliff_path')}" if result.get("xliff_path") else ""),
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

    if json_output:
        data = [{"code": code, "name": d.name, "style": d.style_rules}
                for code, d in sorted(SUPPORTED_DOMAINS.items())]
        click.echo(json.dumps(data, ensure_ascii=False))
        return

    table = Table(title="Supported Domains", show_header=True, header_style="bold cyan")
    table.add_column("Code", style="bold", width=14)
    table.add_column("Name", width=18)
    table.add_column("Style", width=50)

    for code, d in sorted(SUPPORTED_DOMAINS.items()):
        table.add_row(code, d.name, d.style_rules[:60] + "..." if len(d.style_rules) > 60 else d.style_rules)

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
    from infitrans.config import settings

    # Find .env file
    search = os.path.dirname(os.path.abspath(__file__))
    env_path = None
    for _ in range(5):
        candidate = os.path.join(search, ".env")
        if os.path.isfile(candidate):
            env_path = candidate
            break
        search = os.path.dirname(search)

    if env_path is None:
        # Create .env next to this package
        env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env")
        env_path = os.path.abspath(env_path)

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


# ── Entry Point ──


def main():
    """CLI entry point."""
    cli()


if __name__ == "__main__":
    main()
