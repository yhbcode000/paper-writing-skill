"""verify_paper.py - closed-loop verification for conference-favorable papers.

Part of the global `paper-writing-skill` (managed skill). Run from the paper
directory (the directory containing main.tex):

    python verify_paper.py [--review] [--strict] [--gate-oa 6]

Deterministic checks (always run, these gate the exit code):
  * latexmk build + log scan (errors / undefined refs FAIL; overfull WARN)
  * required sections present (Introduction, Method, Experiments, Conclusion)
  * placeholder text scan (TODO/TBD/FIXME/XXX/PLACEHOLDER/lorem ipsum, \\ph, \\phfig)
  * abstract environment present with word count in [--abstract-min, --abstract-max]
  * label/citation resolution against main.aux + minimum citation count
  * float counts + unreferenced labels (WARN)
  * numeric claims without backing \\cite/\\ref in abstract + Introduction (WARN)

Optional (--review): AI-review simulation against any OpenAI-compatible
/chat/completions endpoint. Config via --api-base/--api-key/--model or env
PAPER_REVIEW_API_BASE / PAPER_REVIEW_API_KEY / PAPER_REVIEW_MODEL. Without
config the AI review is skipped gracefully and deterministic checks still gate.
--strict uses the strict review protocol prompt; --gate-oa N fails if OA < N.

Exit codes: 0 = no FAIL, 1 = >=1 FAIL, 2 = usage/internal error.

Windows: if `python` is not on PATH, run with the full interpreter path or
`uv run --no-project python`. All file reads use UTF-8 with errors="replace".
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Prompts (protocols from arXiv 2608.08975: standard = conventional conference
# rubric; strict additionally requires concrete evidence and forbids rewarding
# presentation unless it changes the scientific assessment).
# ---------------------------------------------------------------------------

STANDARD_SYSTEM_PROMPT = (
    "You are an expert peer reviewer for a top-tier AI conference. Evaluate the "
    "manuscript against the conference review rubric. Provide a structured "
    "review with numeric ratings aligned with ICLR guidelines: Overall "
    "Assessment (OA, 1-10; OA >= 6 is weak-accept-level), Soundness, "
    "Presentation, Contribution (1-10 each), and Reviewer Confidence (1-5). "
    "Also rate six rhetorical dimensions 1-10: evidence_framing, "
    "novelty_stance, scope_framing, contribution_salience, technical_register, "
    "linguistic_complexity. Respond with JSON only: "
    '{"oa": int, "soundness": int, "presentation": int, "contribution": int, '
    '"confidence": int, "summary": str, "strengths": [str], "weaknesses": [str], '
    '"questions": [str], "rhetoric": {"evidence_framing": int, '
    '"novelty_stance": int, "scope_framing": int, '
    '"contribution_salience": int, "technical_register": int, '
    '"linguistic_complexity": int}}'
)

STRICT_SYSTEM_PROMPT = STANDARD_SYSTEM_PROMPT + (
    " Require concrete evidence for any high rating. Do not reward "
    "presentation unless it changes the scientific assessment."
)

MAX_DIGEST_CHARS = 60_000

REQUIRED_SECTIONS = [
    ("Introduction", r"\\section\{[^}]*[Ii]ntroduction"),
    ("Method", r"\\section\{[^}]*(?:Method|Approach|Model|Framework)[^}]*\}"),
    ("Experiments", r"\\section\{[^}]*(?:Experiment|Evaluation|Result|Empirical)[^}]*\}"),
    ("Conclusion", r"\\section\{[^}]*[Cc]onclusion"),
]

RECOMMENDED_SECTIONS = [
    ("Related Work", r"\\section\{[^}]*(?:Related|Background)[^}]*\}"),
    ("Limitations", r"\\section\{[^}]*(?:Limitation|Discussion)[^}]*\}"),
    ("Acknowledgments", r"\\section\*?\{[^}]*(?:Acknowledg)[^}]*\}"),
]

PLACEHOLDER_RE = re.compile(
    r"\b(?:TODO|TBD|FIXME|XXX|PLACEHOLDER|lorem ipsum)\b|\\ph\{|\\phfig",
    re.IGNORECASE,
)

REF_CMD_RE = re.compile(r"\\(?:ref|cref|Cref|autoref|eqref|pageref)\{([^}]+)\}")
CITE_CMD_RE = re.compile(r"\\cite\w*\{([^}]+)\}")

INLINE_CMD_RE = re.compile(r"\\[a-zA-Z@]+\*?(?:\[[^\]]*\])?\{[^{}]*\}")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def log(msg: str) -> None:
    print(msg, flush=True)


def strip_inline_commands(text: str) -> str:
    """Remove inline LaTeX commands; keep the argument text (\\textbf{x} -> x)."""
    for _ in range(4):  # a few passes for nesting
        text = INLINE_CMD_RE.sub(lambda m: m.group(0).split("{", 1)[1][:-1], text)
    text = re.sub(r"\\[a-zA-Z@]+\*?", " ", text)
    return text


def collect_tex_files(paper_dir: Path, main_name: str) -> list[Path]:
    """main.tex plus one level of \\input/\\include files, resolved relative to paper_dir."""
    main = paper_dir / main_name
    if not main.is_file():
        return []
    files: list[Path] = [main]
    text = main.read_text(encoding="utf-8", errors="replace")
    for m in re.finditer(r"\\(?:input|include)\{([^}]+)\}", text):
        target = m.group(1)
        if not target.endswith(".tex"):
            target += ".tex"
        p = (paper_dir / target).resolve()
        if p.is_file() and p not in files:
            files.append(p)
    return files


def joined_tex(files: list[Path]) -> str:
    return "\n".join(
        p.read_text(encoding="utf-8", errors="replace") for p in files
    )


def check_abstract(tex: str, lo: int, hi: int) -> tuple[bool, dict]:
    m = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", tex, re.S)
    if m is None:
        return False, {"words": 0, "detail": "abstract environment not found"}
    words = len(strip_inline_commands(m.group(1)).split())
    ok = lo <= words <= hi
    return ok, {"words": words, "detail": f"{words} words (range {lo}-{hi})"}


def check_references(
    paper_dir: Path, tex: str, min_refs: int
) -> tuple[bool, dict]:
    aux = paper_dir / "main.aux"
    if not aux.is_file():
        return True, {
            "citations": 0,
            "unresolved": [],
            "detail": "main.aux missing (run the build first); resolution skipped",
            "skipped": True,
        }
    aux_text = aux.read_text(encoding="utf-8", errors="replace")
    labels = set(re.findall(r"\\newlabel\{([^}]+)\}", aux_text))
    bibcite = set(re.findall(r"\\bibcite\{([^}]+)\}", aux_text))

    unresolved: list[str] = []
    for m in REF_CMD_RE.finditer(tex):
        for key in (k.strip() for k in m.group(1).split(",")):
            if key and key not in labels and key not in unresolved:
                unresolved.append(f"ref:{key}")
    for m in CITE_CMD_RE.finditer(tex):
        for key in (k.strip() for k in m.group(1).split(",")):
            if key and key not in bibcite and f"cite:{key}" not in unresolved:
                unresolved.append(f"cite:{key}")

    citations = len(bibcite)
    ok = not unresolved and citations >= min_refs
    detail = (
        f"{citations} citations (min {min_refs}); "
        f"unresolved: {unresolved if unresolved else 'none'}"
    )
    return ok, {"citations": citations, "unresolved": unresolved, "detail": detail}


def check_floats(tex: str) -> dict:
    tables = len(re.findall(r"\\begin\{table\*?\}", tex))
    figures = len(re.findall(r"\\begin\{figure\*?\}", tex))
    unreferenced: list[str] = []
    for env in ("figure", "table"):
        for block in re.findall(rf"\\begin{{{env}\*?}}(.*?)\\end{{{env}\*?}}", tex, re.S):
            for label in re.findall(r"\\label\{([^}]+)\}", block):
                if not re.search(rf"\\(?:ref|cref|Cref|autoref|eqref|pageref)\{{{re.escape(label)}\}}", tex):
                    unreferenced.append(label)
    return {
        "tables": tables,
        "figures": figures,
        "unreferenced_labels": unreferenced,
        "detail": f"{tables} tables, {figures} figures; "
                  f"unreferenced: {unreferenced if unreferenced else 'none'}",
    }


def check_numeric_claims(tex: str) -> dict:
    """Sentences in abstract + Introduction containing digits/% with no cite/ref token."""
    abstract = ""
    m = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", tex, re.S)
    if m:
        abstract = m.group(1)
    intro = ""
    m = re.search(
        r"\\section\{[^}]*[Ii]ntroduction\}(.*?)(?=\\section\{|\\bibliography|\\end\{document\})",
        tex,
        re.S,
    )
    if m:
        intro = m.group(1)
    combined = abstract + "\n" + intro
    sentences = re.split(r"(?<=[.!?])\s+", combined)
    unsupported: list[str] = []
    for s in sentences:
        if not re.search(r"\d|%", s):
            continue
        if re.search(r"\\cite|\\ref|\\cref|\\autoref", s):
            continue
        cleaned = " ".join(strip_inline_commands(s).split())
        if cleaned:
            unsupported.append(cleaned)
    return {
        "count": len(unsupported),
        "unsupported": unsupported[:5],
        "detail": f"{len(unsupported)} numeric sentences without a backing cite/ref "
                  f"(showing up to 5): {unsupported[:5] if unsupported else 'none'}",
    }


def build_paper(paper_dir: Path, main_name: str) -> tuple[bool, dict]:
    """Run latexmk; FAIL on errors / undefined refs; WARN on overfull counts."""
    try:
        proc = subprocess.run(
            ["latexmk", "-xelatex", "-interaction=nonstopmode", "-halt-on-error", main_name],
            cwd=str(paper_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
        )
    except FileNotFoundError:
        return False, {
            "ok": False,
            "detail": "latexmk not found on PATH (TeX Live required)",
        }
    except subprocess.TimeoutExpired:
        return False, {"ok": False, "detail": "latexmk timed out after 900s"}

    log_path = paper_dir / "main.log"
    log_text = ""
    if log_path.is_file():
        log_text = log_path.read_text(encoding="utf-8", errors="replace")

    errors = len(re.findall(r"^!", log_text, re.M))
    undefined_refs = len(
        re.findall(r"LaTeX Warning: Reference .*undefined", log_text)
    )
    undefined_cites = len(
        re.findall(r"LaTeX Warning: Citation .*undefined", log_text)
    )
    overfull_h = len(re.findall(r"Overfull \\hbox", log_text))
    overfull_v = len(re.findall(r"Overfull \\vbox", log_text))

    problems = []
    if errors:
        problems.append(f"{errors} LaTeX error(s) in main.log")
    if undefined_refs:
        problems.append(f"{undefined_refs} undefined reference(s)")
    if undefined_cites:
        problems.append(f"{undefined_cites} undefined citation(s)")

    ok = proc.returncode == 0 and not problems
    return ok, {
        "ok": ok,
        "returncode": proc.returncode,
        "errors": errors,
        "undefined_refs": undefined_refs,
        "undefined_citations": undefined_cites,
        "overfull_hbox": overfull_h,
        "overfull_vbox": overfull_v,
        "detail": "; ".join(problems) if problems else "build clean",
    }


# ---------------------------------------------------------------------------
# AI-review simulation
# ---------------------------------------------------------------------------


def strip_latex_for_digest(tex: str) -> str:
    text = re.sub(r"(?m)^%.*$", "", tex)  # comment lines
    text = re.sub(r"\\begin\{[^}]*\}", " ", text)
    text = re.sub(r"\\end\{[^}]*\}", " ", text)
    text = re.sub(r"\$[^$]*\$", " ", text)
    text = re.sub(r"\\\(.*?\\\)", " ", text, flags=re.S)
    text = re.sub(r"\\\[.*?\\\]", " ", text, flags=re.S)
    text = strip_inline_commands(text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def run_ai_review(
    api_base: str, api_key: str, model: str, digest: str, strict: bool
) -> dict | None:
    system = STRICT_SYSTEM_PROMPT if strict else STANDARD_SYSTEM_PROMPT
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": "Review the following manuscript digest:\n\n" + digest},
        ],
        "temperature": 0.2,
    }
    url = api_base.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, json.JSONDecodeError) as exc:
        log(f"  AI review request failed: {exc}")
        return None

    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        log("  AI review response missing choices[0].message.content")
        return None
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())
    try:
        review = json.loads(content)
    except json.JSONDecodeError as exc:
        log(f"  AI review returned unparsable JSON ({exc}); treating review as skipped")
        return None

    required = {"oa", "soundness", "presentation", "contribution", "confidence"}
    if not required.issubset(review):
        log(f"  AI review JSON missing required keys: {required - review.keys()}")
        return None
    return review


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Closed-loop verification for conference-favorable papers."
    )
    parser.add_argument("--tex", default="main.tex", help="main tex file (default: main.tex)")
    parser.add_argument("--no-build", action="store_true", help="skip the latexmk build")
    parser.add_argument("--review", action="store_true", help="run AI-review simulation")
    parser.add_argument("--strict", action="store_true", help="strict review protocol")
    parser.add_argument("--api-base", default=None, help="OpenAI-compatible base URL")
    parser.add_argument("--api-key", default=None, help="API key")
    parser.add_argument("--model", default=None, help="model name")
    parser.add_argument("--abstract-min", type=int, default=150)
    parser.add_argument("--abstract-max", type=int, default=250)
    parser.add_argument("--min-refs", type=int, default=12)
    parser.add_argument("--gate-oa", type=float, default=None, help="FAIL if AI OA < N (with --review)")
    parser.add_argument("--json", default="verify_report.json", help="report path (default: verify_report.json)")
    args = parser.parse_args()

    paper_dir = Path.cwd()
    main_path = paper_dir / args.tex
    if not main_path.is_file():
        log(f"ERROR: {main_path} not found (run from the paper directory)")
        return 2

    files = collect_tex_files(paper_dir, args.tex)
    tex = joined_tex(files)

    checks: list[dict] = []

    # --- build -----------------------------------------------------------
    build = {"engine": "latexmk", "ok": True, "errors": 0, "undefined_refs": 0,
             "undefined_citations": 0, "overfull_hbox": 0, "overfull_vbox": 0}
    if args.no_build:
        build["detail"] = "build skipped (--no-build)"
        checks.append({"name": "build", "status": "info", "detail": build["detail"]})
    else:
        ok, info = build_paper(paper_dir, args.tex)
        build.update({k: v for k, v in info.items() if k != "detail"})
        status = "pass" if ok else "fail"
        checks.append({"name": "build", "status": status, "detail": info["detail"]})
        if ok:
            log(f"  overfull: hbox {build['overfull_hbox']}, vbox {build['overfull_vbox']} (warn only)")

    # --- structure ---------------------------------------------------------
    structure = {"required": {}, "recommended": {}}
    for name, pattern in REQUIRED_SECTIONS:
        found = re.search(pattern, tex, re.M) is not None
        structure["required"][name] = found
        checks.append({
            "name": f"structure:{name}",
            "status": "pass" if found else "fail",
            "detail": f"section {name} {'found' if found else 'MISSING'}",
        })
    for name, pattern in RECOMMENDED_SECTIONS:
        found = re.search(pattern, tex, re.M) is not None
        structure["recommended"][name] = found
        checks.append({
            "name": f"structure:{name}",
            "status": "warn" if not found else "pass",
            "detail": f"recommended section {name} {'found' if found else 'MISSING (recommended)'}",
        })

    # --- placeholders -------------------------------------------------------
    matches = PLACEHOLDER_RE.findall(tex)
    placeholders = list(dict.fromkeys(m for m in matches))
    checks.append({
        "name": "placeholders",
        "status": "fail" if placeholders else "pass",
        "detail": f"placeholder tokens found: {placeholders}" if placeholders else "no placeholders",
    })

    # --- abstract -----------------------------------------------------------
    abs_ok, abs_info = check_abstract(tex, args.abstract_min, args.abstract_max)
    abstract = {"words": abs_info["words"], "ok": abs_ok}
    checks.append({
        "name": "abstract",
        "status": "pass" if abs_ok else "fail",
        "detail": abs_info["detail"],
    })

    # --- references ---------------------------------------------------------
    ref_ok, ref_info = check_references(paper_dir, tex, args.min_refs)
    references = {k: ref_info[k] for k in ("citations", "unresolved") if k in ref_info}
    if ref_info.get("skipped"):
        checks.append({"name": "references", "status": "warn", "detail": ref_info["detail"]})
    else:
        checks.append({
            "name": "references",
            "status": "pass" if ref_ok else "fail",
            "detail": ref_info["detail"],
        })

    # --- floats -------------------------------------------------------------
    floats = check_floats(tex)
    float_warn = bool(floats["unreferenced_labels"])
    checks.append({
        "name": "floats",
        "status": "warn" if float_warn else "pass",
        "detail": floats["detail"],
    })

    # --- numeric claims -----------------------------------------------------
    claims = check_numeric_claims(tex)
    checks.append({
        "name": "numeric-claims",
        "status": "warn" if claims["unsupported"] else "pass",
        "detail": claims["detail"],
    })

    # --- AI review ----------------------------------------------------------
    review = None
    if args.review:
        api_base = args.api_base or os.environ.get("PAPER_REVIEW_API_BASE")
        api_key = args.api_key or os.environ.get("PAPER_REVIEW_API_KEY")
        model = args.model or os.environ.get("PAPER_REVIEW_MODEL")
        if not (api_base and api_key and model):
            log("AI review skipped (no API configured; use --api-base/--api-key/--model or PAPER_REVIEW_* env)")
            checks.append({"name": "review", "status": "info", "detail": "skipped: no API configured"})
        else:
            digest = strip_latex_for_digest(tex)[:MAX_DIGEST_CHARS]
            log(f"Running AI review ({model}, {'strict' if args.strict else 'standard'})...")
            review = run_ai_review(api_base, api_key, model, digest, args.strict)
            if review is None:
                checks.append({"name": "review", "status": "warn", "detail": "AI review failed/unparsable; treated as skipped"})
            else:
                gate = args.gate_oa is not None and float(review.get("oa", 0)) < args.gate_oa
                status = "fail" if gate else "pass"
                detail = (
                    f"OA={review.get('oa')} (gate >= {args.gate_oa})" if args.gate_oa is not None
                    else f"OA={review.get('oa')}"
                )
                checks.append({"name": "review", "status": status, "detail": detail})

    # --- report ---------------------------------------------------------------
    report = {
        "paper": str(main_path),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "build": build,
        "structure": structure,
        "placeholders": placeholders,
        "abstract": abstract,
        "references": references,
        "floats": {
            "tables": floats["tables"],
            "figures": floats["figures"],
            "unreferenced_labels": floats["unreferenced_labels"],
        },
        "numeric_claims": {"count": claims["count"], "unsupported": claims["unsupported"]},
        "review": review,
        "checks": checks,
    }

    exit_code = 0 if not any(c["status"] == "fail" for c in checks) else 1
    report["exit_code"] = exit_code

    report_path = paper_dir / args.json
    report_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    log(f"\nverify_report.json written to {report_path}")
    log(f"exit_code={exit_code}")
    for c in checks:
        log(f"  [{c['status'].upper():4}] {c['name']}: {c['detail']}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
