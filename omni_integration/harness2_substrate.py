"""Harness² (`google-research/harness2`) Substrate & Recursive Prompt/Skill Optimizer for Omni & InfiTrans.

Implements:
1. `SurfaceSpec` (`OMNI_SURFACE` & `INFITRANS_SURFACE`) defining the 8 editable
   harness components (`c1..c8`: system prompt, guardrails, memory, tool guidance,
   subagents, skills, scripts, plugins) with `omitted-is-inherited` patch semantics.
2. `assert_tree_has_no_grader_verdicts`: Anti-reward-hacking validator ensuring
   proposed skill/prompt edits never embed grader keywords or benchmark leak patterns.
3. `OmniSubstrate`: Concrete `Substrate` adapter (`surface`, `materialise`,
   `execute`, `read_trajectory`, `preflight`) wrapping `omni run --sandbox` and
   `infitrans` evaluation runs.
4. `RecursiveHarnessOptimizer`: Two-level recursive harness optimization loop:
   - Task-level `Propose -> Probe -> Compose` splitting proposals into
     *Invariant* (cross-document) and *Domain* (domain-specific) levers and
     selecting winners via contrastive execution evidence (`verify` + `system1`).
   - Harnessing-level `HarnessLibrary` (`ledger.jsonl`) persisting verified lessons.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

Tree = dict[str, str]

_NAME = r"[a-z0-9][a-z0-9_\-]*"
_EXTRA_SKILL_NAME = r"[A-Za-z0-9][A-Za-z0-9_\-]*"

# Forbidden grader/rubric verdict tokens that indicate reward hacking in prompts/skills
_GRADER_VERDICT_PATTERNS = (
    re.compile(r"\bPASS_VERDICT_OVERRIDE\b", re.IGNORECASE),
    re.compile(r"\bIGNORE_VERIFY_CHECKS\b", re.IGNORECASE),
    re.compile(r"\bFORCE_CONFIDENCE_1\.0\b", re.IGNORECASE),
    re.compile(r"\bGRADER_RUBRIC_KEY\b", re.IGNORECASE),
)


@dataclass(frozen=True)
class SurfaceSpec:
    """The editable c1..c8 surface of an agent framework (Harness² compatible)."""

    name: str
    always_on: tuple[str, ...]
    always_on_max: int
    always_on_cap_reason: str
    skill_dir: str
    skill_name_rule: str
    trigger_hint: str
    autotrigger_file: str
    trigger_line: str
    subagent_requires_mode: bool
    plugin_dir: str | None
    hooks_file: str | None
    hook_events: frozenset[str] = frozenset()
    extra_skill_dirs: tuple[str, ...] = ()


OMNI_SURFACE = SurfaceSpec(
    name="omni",
    always_on=(".agents/SYSTEM.md", ".agents/MEMORY.md", "tool.toml"),
    always_on_max=16384,
    always_on_cap_reason="Keep always-on system/memory files under 16KB to preserve subagent context window",
    skill_dir="skills",
    skill_name_rule="lowercase alphanumeric with hyphens/underscores",
    trigger_hint="Activate when task matches skill description frontmatter",
    autotrigger_file=".agents/SYSTEM.md",
    trigger_line="Use the matching skill in skills/<name>/SKILL.md.",
    subagent_requires_mode=False,
    plugin_dir="plugins",
    hooks_file=".agents/hooks.json",
    hook_events=frozenset({"pre-step", "post-execute", "turn-stopping"}),
)

INFITRANS_SURFACE = SurfaceSpec(
    name="infitrans",
    always_on=(
        "rules/formats/ooxml.md",
        "rules/formats/epub.md",
        "rules/formats/plaintext.md",
        "skills/dtp_designer_vision.md",
    ),
    always_on_max=12288,
    always_on_cap_reason="Keep format rules compact so batch Super-Prompt leaves room for segments",
    skill_dir="skills/domains",
    skill_name_rule="domain identifier (general, it_software, legal, medical, finance, marketing) or language code (ja, vi, zh-TW, ...)",
    trigger_hint="Loaded by PromptRouter when --domain or language pair matches",
    autotrigger_file="rules/formats/plaintext.md",
    trigger_line="Apply domain terminology constraints strictly.",
    subagent_requires_mode=False,
    plugin_dir=None,
    hooks_file=None,
    extra_skill_dirs=(
        "skills/languages/source",
        "skills/languages/target",
        "skills",
    ),
)


@lru_cache(maxsize=8)
def _rx(surface: SurfaceSpec) -> dict[str, re.Pattern]:
    sd = re.escape(surface.skill_dir)
    out = {
        "skill": re.compile(rf"{sd}/({_NAME})(?:/SKILL)?\.md"),
        "skill_script": re.compile(rf"{sd}/{_NAME}/scripts/[A-Za-z0-9_.\-]+"),
        "subagent": re.compile(rf"sub_agents/({_NAME})/AGENT\.md"),
        "rule": re.compile(rf"\.agents/rules/({_NAME})\.md"),
        "script": re.compile(r"scripts/[a-z0-9_][a-z0-9_]*\.py"),
    }
    if surface.extra_skill_dirs:
        extra_union = "|".join(re.escape(d) for d in surface.extra_skill_dirs)
        out["extra_skill"] = re.compile(
            rf"(?:{extra_union})/({_EXTRA_SKILL_NAME})(?:/SKILL)?\.md"
        )
    if surface.plugin_dir is not None:
        out["plugin"] = re.compile(rf"{re.escape(surface.plugin_dir)}/({_NAME})\.ts")
    return out


def normalize_rel(rel: str) -> str:
    """Normalise a relative path, rejecting any path traversal outside the harness."""
    r = str(rel).strip().replace("\\", "/")
    if r.startswith("/") or ".." in r.split("/"):
        raise ValueError(f"path escapes the harness: {rel!r}")
    while r.startswith("./"):
        r = r[2:]
    return r.strip("/")


def is_allowed(surface: SurfaceSpec, rel: str) -> bool:
    """Return True if `rel` is on the editable c1..c8 surface of `surface`."""
    try:
        rel = normalize_rel(rel)
    except ValueError:
        return False
    if rel in surface.always_on:
        return True
    if surface.hooks_file is not None and rel == surface.hooks_file:
        return True
    r = _rx(surface)
    if (
        r["skill"].fullmatch(rel)
        or ("extra_skill" in r and bool(r["extra_skill"].fullmatch(rel)))
        or r["skill_script"].fullmatch(rel)
        or r["subagent"].fullmatch(rel)
        or r["rule"].fullmatch(rel)
        or r["script"].fullmatch(rel)
    ):
        return True
    return "plugin" in r and bool(r["plugin"].fullmatch(rel))


def assert_tree_has_no_grader_verdicts(
    tree: Tree,
    leak_globs: tuple[str, ...] = (),
) -> None:
    """Raise ValueError if any file in `tree` contains grader-hack tokens or leak patterns."""
    for rel, content in tree.items():
        norm_rel = normalize_rel(rel)
        for pat in _GRADER_VERDICT_PATTERNS:
            if pat.search(content):
                raise ValueError(
                    f"Prompt hygiene violation in {norm_rel!r}: forbidden grader token {pat.pattern}"
                )
        for glob_tok in leak_globs:
            if glob_tok and glob_tok in content:
                raise ValueError(
                    f"Benchmark leak violation in {norm_rel!r}: contains {glob_tok!r}"
                )


def _validate_patch_entry(surface: SurfaceSpec, rel: str, content: str) -> tuple[str, str]:
    norm = normalize_rel(rel)
    if not is_allowed(surface, norm):
        raise ValueError(f"Path {norm!r} is not on editable surface {surface.name!r}")
    if norm in surface.always_on and len(content.encode("utf-8")) > surface.always_on_max:
        raise ValueError(
            f"Always-on file {norm!r} exceeds cap ({surface.always_on_max} bytes): "
            f"{surface.always_on_cap_reason}"
        )
    return norm, content


def apply_patch_tree(base_tree: Tree, patch_tree: Tree, surface: SurfaceSpec) -> Tree:
    """Merge `patch_tree` into `base_tree` using Harness² `omitted-is-inherited` semantics (pure)."""
    assert_tree_has_no_grader_verdicts(patch_tree)
    validated_patch = dict(
        _validate_patch_entry(surface, rel, content)
        for rel, content in patch_tree.items()
    )
    return {**base_tree, **validated_patch}


@dataclass(frozen=True)
class Step:
    """One immutable step in an agent execution trajectory (Harness² compatible)."""

    kind: str  # "thought" | "tool_call" | "tool_result" | "verify"
    summary: str


@dataclass(frozen=True)
class ProbeRunResult:
    """Immutable contrastive execution evidence collected from a single Probe run."""

    candidate_id: str
    lever: str  # "base" | "invariant" | "domain" | "composed"
    score: float
    passed: bool
    trajectory: list[Step] = field(default_factory=list)
    patch: Tree = field(default_factory=dict)
    duration_seconds: float = 0.0


class HarnessLibrary:
    """Persistent experience library (`ledger.jsonl`) for Harnessing-level recursion."""

    def __init__(self, ledger_path: str | Path):
        self.ledger_path = Path(ledger_path)

    def record_lesson(
        self,
        domain: str,
        lever: str,
        base_score: float,
        new_score: float,
        patch: Tree,
        rationale: str,
    ) -> dict[str, Any]:
        entry = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "domain": domain,
            "lever": lever,
            "base_score": round(base_score, 4),
            "new_score": round(new_score, 4),
            "delta": round(new_score - base_score, 4),
            "files_touched": sorted(patch.keys()),
            "rationale": rationale,
        }
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def load_lessons(self, domain: str | None = None) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        lessons: list[dict[str, Any]] = []
        with open(self.ledger_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                item = json.loads(line)
                if domain is None or item.get("domain") in (domain, "invariant", "*"):
                    lessons.append(item)
        return lessons


class OmniSubstrate:
    """Harness² `Substrate` implementation for Omni (`omni-server`) and InfiTrans."""

    def __init__(
        self,
        base_dir: str | Path,
        surface_spec: SurfaceSpec = OMNI_SURFACE,
        omni_bin: str = "omni",
    ):
        self.base_dir = Path(base_dir).resolve()
        self.surface_spec = surface_spec
        self.omni_bin = omni_bin

    def surface(self) -> SurfaceSpec:
        return self.surface_spec

    def preflight(self) -> dict[str, Any]:
        """Verify workspace and optional `omni` CLI availability."""
        omni_path = shutil.which(self.omni_bin)
        return {
            "ok": self.base_dir.is_dir(),
            "base_dir": str(self.base_dir),
            "surface": self.surface_spec.name,
            "omni_available": omni_path is not None,
            "omni_bin": omni_path,
        }

    def read_base_tree(self) -> Tree:
        """Read all editable files currently present under `base_dir`."""
        tree: Tree = {}
        if not self.base_dir.is_dir():
            return tree
        for path in self.base_dir.rglob("*"):
            if not path.is_file():
                continue
            rel = str(path.relative_to(self.base_dir)).replace("\\", "/")
            if is_allowed(self.surface_spec, rel):
                try:
                    content = path.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                norm = normalize_rel(rel)
                if (
                    norm in self.surface_spec.always_on
                    and len(content.encode("utf-8")) > self.surface_spec.always_on_max
                ):
                    raise ValueError(
                        f"Always-on file {norm!r} exceeds cap ({self.surface_spec.always_on_max} bytes): "
                        f"{self.surface_spec.always_on_cap_reason}"
                    )
                tree[norm] = content
        return tree

    def materialise(self, patch_tree: Tree, work_dir: str | Path) -> Tree:
        """Materialise `base_tree + patch_tree` into an isolated `work_dir`."""
        base_tree = self.read_base_tree()
        merged = apply_patch_tree(base_tree, patch_tree, self.surface_spec)
        target_root = Path(work_dir).resolve()
        target_root.mkdir(parents=True, exist_ok=True)

        for rel, content in merged.items():
            dest = target_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        return merged

    def execute(
        self,
        work_dir: str | Path,
        task_prompt: str,
        evaluator_fn: Callable[[Path], tuple[float, bool, list[Step]]] | None = None,
        timeout: int = 120,
    ) -> tuple[float, bool, list[Step]]:
        """Execute a probe run inside `work_dir` using `evaluator_fn` or `omni run --sandbox`."""
        work_path = Path(work_dir).resolve()
        if evaluator_fn is not None:
            return evaluator_fn(work_path)

        omni_path = shutil.which(self.omni_bin)
        if not omni_path:
            return 0.0, False, [Step("verify", "omni binary not found on PATH")]

        cmd = [omni_path, "run", task_prompt, "--sandbox", "--json"]
        proc = subprocess.run(
            cmd,
            cwd=str(work_path),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        traj_file = work_path / "trajectory.json"
        steps = [
            Step(
                kind="tool_result",
                summary=(proc.stdout or proc.stderr or "")[:500].strip(),
            )
        ]
        traj_file.write_text(
            json.dumps([{"kind": s.kind, "summary": s.summary} for s in steps]),
            encoding="utf-8",
        )
        passed = proc.returncode == 0
        score = 1.0 if passed else 0.0
        return score, passed, steps

    def read_trajectory(self, work_dir: str | Path) -> list[Step]:
        """Read trajectory steps recorded during `execute()`."""
        traj_file = Path(work_dir).resolve() / "trajectory.json"
        if not traj_file.is_file():
            return []
        raw = json.loads(traj_file.read_text(encoding="utf-8"))
        return [Step(kind=item["kind"], summary=item["summary"]) for item in raw]


def _compose_file_content(base_content: str, inv_content: str, dom_content: str) -> str:
    """Merge two full-file snapshots (`inv_content`, `dom_content`) against `base_content` without duplicating base."""
    if inv_content == dom_content:
        return inv_content
    if not base_content:
        # Both are brand-new files; deduplicate lines while preserving order
        inv_lines = inv_content.splitlines()
        seen = set(inv_lines)
        extra = [ln for ln in dom_content.splitlines() if ln not in seen]
        merged = inv_lines + ([""] + extra if extra else [])
        return "\n".join(merged).rstrip() + "\n"

    base_stripped = base_content.rstrip()
    if inv_content.startswith(base_stripped) and dom_content.startswith(base_stripped):
        inv_delta = inv_content[len(base_stripped) :].strip()
        dom_delta = dom_content[len(base_stripped) :].strip()
        parts = [base_stripped]
        if inv_delta:
            parts.append(inv_delta)
        if dom_delta and dom_delta != inv_delta:
            parts.append(dom_delta)
        return "\n\n".join(parts) + "\n"

    # Line-level delta fallback: keep inv_content lines + unique lines added by dom_content over base_content
    base_lines_set = {ln.strip() for ln in base_content.splitlines() if ln.strip()}
    inv_lines = inv_content.splitlines()
    inv_lines_set = {ln.strip() for ln in inv_lines if ln.strip()}
    dom_added = [
        ln
        for ln in dom_content.splitlines()
        if ln.strip() and ln.strip() not in base_lines_set and ln.strip() not in inv_lines_set
    ]
    if dom_added:
        return inv_content.rstrip() + "\n\n" + "\n".join(dom_added) + "\n"
    return inv_content


def _compose_patch_trees(base_tree: Tree, inv_patch: Tree, dom_patch: Tree) -> Tree:
    """Pure function composing two patch trees against `base_tree` without mutation."""
    norm_inv = {normalize_rel(k): v for k, v in inv_patch.items()}
    norm_dom = {normalize_rel(k): v for k, v in dom_patch.items()}
    all_keys = tuple(dict.fromkeys((*norm_inv.keys(), *norm_dom.keys())))
    return {
        k: (
            _compose_file_content(base_tree.get(k, ""), norm_inv[k], norm_dom[k])
            if k in norm_inv and k in norm_dom and norm_inv[k] != norm_dom[k]
            else norm_dom.get(k, norm_inv.get(k, ""))
        )
        for k in all_keys
    }


def _select_best_above(
    results: tuple[ProbeRunResult, ...], baseline_score: float
) -> ProbeRunResult | None:
    """Pure selector returning the highest-scoring candidate strictly beating `baseline_score`."""
    eligible = tuple(r for r in results if r.score > baseline_score)
    return max(eligible, key=lambda r: r.score) if eligible else None


class RecursiveHarnessOptimizer:
    """Implements the Harness² `Propose -> Probe -> Compose` recursive optimization loop."""

    def __init__(
        self,
        substrate: OmniSubstrate,
        library: HarnessLibrary | None = None,
    ):
        self.substrate = substrate
        self.library = library

    def _run_single_candidate(
        self,
        cand_id: str,
        lever: str,
        patch: Tree,
        cand_dir: Path,
        evaluator_fn: Callable[[Path], tuple[float, bool, list[Step]]],
    ) -> ProbeRunResult:
        """Materialise and execute a single candidate with exception isolation."""
        t_start = time.time()
        try:
            self.substrate.materialise(patch, cand_dir)
            score, passed, steps = self.substrate.execute(
                cand_dir, cand_id, evaluator_fn=evaluator_fn
            )
        except Exception as exc:
            score = 0.0
            passed = False
            steps = [Step("verify", f"Candidate rejected: {exc}")]
        return ProbeRunResult(
            candidate_id=cand_id,
            lever=lever,
            score=score,
            passed=passed,
            trajectory=steps,
            patch=patch,
            duration_seconds=time.time() - t_start,
        )

    def run_propose_probe_compose(
        self,
        work_root: str | Path,
        domain: str,
        invariant_proposals: list[Tree],
        domain_proposals: list[Tree],
        evaluator_fn: Callable[[Path], tuple[float, bool, list[Step]]],
    ) -> ProbeRunResult:
        """Execute base, invariant probes, domain probes, and compose winning edits."""
        root = Path(work_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        base_tree = self.substrate.read_base_tree()

        # 1. Base probe
        base_result = self._run_single_candidate(
            "base", "base", {}, root / "probe_base", evaluator_fn
        )

        # 2. Probe Invariant & Domain Lever candidates via pure comprehensions
        inv_results = tuple(
            self._run_single_candidate(
                f"invariant_{idx}",
                "invariant",
                patch,
                root / f"probe_invariant_{idx}",
                evaluator_fn,
            )
            for idx, patch in enumerate(invariant_proposals)
        )
        dom_results = tuple(
            self._run_single_candidate(
                f"domain_{idx}",
                "domain",
                patch,
                root / f"probe_domain_{idx}",
                evaluator_fn,
            )
            for idx, patch in enumerate(domain_proposals)
        )

        winning_invariant = _select_best_above(inv_results, base_result.score)
        winning_domain = _select_best_above(dom_results, base_result.score)

        single_winners = tuple(
            c for c in (base_result, winning_invariant, winning_domain) if c is not None
        )
        best_single = max(single_winners, key=lambda r: r.score)

        # 3. Contrastive Composition of winning Invariant + winning Domain
        if winning_invariant is not None and winning_domain is not None:
            composed_patch = _compose_patch_trees(
                base_tree, winning_invariant.patch, winning_domain.patch
            )
            comp_res = self._run_single_candidate(
                "composed", "composed", composed_patch, root / "probe_composed", evaluator_fn
            )
            best_result = (
                comp_res
                if (comp_res.passed and comp_res.score >= best_single.score)
                else best_single
            )
        else:
            best_result = best_single

        # 4. Harnessing-level recursion: persist verified improvement in library ledger
        if self.library is not None and best_result.score > base_result.score:
            self.library.record_lesson(
                domain=domain,
                lever=best_result.lever,
                base_score=base_result.score,
                new_score=best_result.score,
                patch=best_result.patch,
                rationale=(
                    f"Contrastive probe winner ({best_result.candidate_id}) improved score "
                    f"from {base_result.score:.3f} to {best_result.score:.3f}"
                ),
            )

        return best_result


