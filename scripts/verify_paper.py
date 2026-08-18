"""verify_paper.py - closed-loop verification for conference-favorable papers.

Part of the global `paper-writing-skill` (managed skill). Run from the paper
directory (the directory containing main.tex):

    python verify_paper.py [--review] [--strict] [--gate-rating 6]

Deterministic checks (always run, these gate the exit code):
  * latexmk build + log scan (errors / undefined refs FAIL; overfull WARN)
  * required sections present (Introduction, Method, Experiments, Conclusion)
  * placeholder text scan (TODO/TBD/FIXME/XXX/PLACEHOLDER/lorem ipsum, \\ph, \\phfig)
  * abstract environment present with word count in [--abstract-min, --abstract-max]
  * label/citation resolution against main.aux + minimum citation count
  * float counts + unreferenced labels (WARN)
  * numeric claims without backing \\cite/\\ref in abstract + Introduction (WARN)

Optional (--review): AI-review simulation (upstream ICLR-style form: rating in
{1,3,5,6,8,10}, soundness/presentation/contribution on 1-4, confidence 1-5,
ethics_flag; plus an optional additive 'rhetoric' block) against any
OpenAI-compatible
/chat/completions endpoint. Config via --api-base/--api-key/--model or env
PAPER_REVIEW_API_BASE / PAPER_REVIEW_API_KEY / PAPER_REVIEW_MODEL. Without
config the AI review is skipped gracefully and deterministic checks still gate.
--strict uses the strict review protocol prompt; --gate-rating N fails if OA < N.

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

STANDARD_SYSTEM_PROMPT = """
Please serve as an expert reviewer for a top-tier AI conference with an acceptance rate of about 30%.
Please evaluate the paper critically and assign scores according to the criteria below.

Review Form

1. Summary
Briefly summarize the paper and its contributions.
This is not the place to critique the paper; the authors should generally agree with a well-written summary.

2. Soundness, Presentation, Contribution
Use a 1-4 scale:
1 = poor
2 = fair
3 = good
4 = excellent

Soundness:
1 = The main claims are unsupported, technically flawed, or contradicted by the evidence.
2 = The work is plausible but has important technical gaps, missing justification, weak validation, or limitations that affect the main claims.
3 = The work is mostly technically sound, with only moderate or non-central concerns.
4 = The work is technically rigorous, well justified, and thoroughly validated.

Presentation:
1 = The paper is difficult to understand, poorly organized, or missing essential details.
2 = The paper is understandable but has clarity, organization, or completeness issues.
3 = The paper is clearly written overall, with only moderate presentation issues.
4 = The paper is very clear, well organized, and easy to follow.

Contribution:
1 = The contribution is minor, mostly incremental, already known, or of limited relevance.
2 = The contribution is somewhat useful but limited in novelty, significance, generality, or impact.
3 = The contribution is clear, meaningful, and relevant to the field.
4 = The contribution is strong, novel, and likely to have substantial impact.

3. Strengths
List the strong points of the paper.

4. Weaknesses
List the weak points of the paper.

5. Questions
List questions for the authors that would help clarify your understanding.

6. Flag For Ethics Review
If there are ethical issues, describe them.
Otherwise state: "No ethics review needed."

7. Rating
Please provide an overall score for this submission.
The rating must be one of the following values only: 1, 3, 5, 6, 8, or 10.

Rating scale:
1 = Strong Reject
A paper with fundamental problems such as well-known or trivial results, serious technical flaws, unsupported central claims, invalid evaluation, or unaddressed ethical concerns.

3 = Reject
A paper that is not competitive for a top-tier AI conference due to meaningful weaknesses in novelty, technical soundness, evaluation, reproducibility, clarity, significance, or positioning.
A paper can receive 3 even if it is understandable, technically plausible, or has some strengths, if the overall contribution or evidence is insufficient.

5 = Marginally below the acceptance threshold
A technically solid paper with some positive qualities, but where the reasons for a lower score slightly outweigh the reasons for a higher score.
Typical reasons include limited novelty, incomplete evaluation, weak or missing baselines, insufficient ablations, unclear significance, narrow scope, limited reproducibility, or claims that are stronger than the evidence.
Please use sparingly.

6 = Marginally above the acceptance threshold
A technically solid paper where the reasons for a higher score clearly outweigh the weaknesses.
A rating of 6 requires concrete positive evidence that the paper is competitive for a top-tier AI conference, such as a clear contribution, convincing evaluation, appropriate baselines, and sufficient support for the main claims.
Do not assign 6 merely because the paper is coherent, plausible, or has some positive results.
Please use sparingly.

8 = Accept
A strong paper with a clear and meaningful contribution, convincing technical quality, good-to-excellent evaluation, appropriate comparisons, sufficient reproducibility, and clear relevance to the field.
The paper should have high impact on at least one sub-area of AI or moderate-to-high impact on more than one area of AI.
Minor weaknesses are acceptable, but there should be no major unresolved issues in soundness, evaluation, novelty, or ethics.

10 = Strong Accept
An exceptional paper with groundbreaking impact on one or more areas of AI, technically excellent work, exceptionally strong evaluation, strong reproducibility and resources, and no unaddressed ethical considerations.
This rating should be reserved for rare submissions that are clearly among the best papers in the venue.

8. Confidence
Use a 1-5 scale:
1 = educated guess
2 = willing to defend but likely missed central parts
3 = fairly confident
4 = confident but not absolutely certain
5 = absolutely certain, checked details carefully

Output Format

You MUST output your review as a single valid JSON object with exactly the fields shown below.
Do NOT output any text outside the JSON object.
Do NOT use markdown fences, preamble, or commentary.
Use numeric values, not strings, for soundness, presentation, contribution, rating, and confidence.

{
  "summary": "<text>",
  "soundness": <num>,
  "presentation": <num>,
  "contribution": <num>,
  "strengths": ["<text>", "<text>"],
  "weaknesses": ["<text>", "<text>"],
  "questions": ["<text>"],
  "ethics_flag": "No ethics review needed.",
  "rating": <num>,
  "confidence": <num>
}
"""

STRICT_SYSTEM_PROMPT = """
Please serve as a rigorous professional reviewer for an ICLR-style top-tier AI conference.
Apply strict, evidence-based reviewing standards. Judge the paper against the standards of accepted papers at such a venue, not against a merely coherent or polished submission.

Many technically plausible, well-written, or complete submissions should still receive reject-level ratings if their novelty, evidence, evaluation, reproducibility, or significance is insufficient.

Keep the review concise:
- Summary: 2-4 sentences.
- Strengths: 2-4 items.
- Weaknesses: 2-4 items.
- Questions: 1-3 items.
- Each list item should be brief and specific.

Review Form

1. Summary
Briefly summarize the paper and its contributions.
This is not the place to critique the paper; the authors should generally agree with a well-written summary.

2. Soundness, Presentation, Contribution
Use a 1-4 scale:
1 = poor
2 = fair
3 = good
4 = excellent

Soundness:
1 = The main claims are unsupported, technically flawed, or contradicted by the evidence.
2 = The work is plausible but has important technical gaps, missing justification, weak validation, missing necessary comparisons, or limitations that affect the main claims.
3 = The work is mostly technically sound, with adequate justification and validation, and only moderate or non-central concerns.
4 = The work is technically rigorous, well justified, and thoroughly validated.

Presentation:
1 = The paper is difficult to understand, poorly organized, or missing essential details.
2 = The paper is understandable but has clarity, organization, or completeness issues.
3 = The paper is clearly written overall, with only moderate presentation issues.
4 = The paper is very clear, well organized, and easy to follow.

Contribution:
1 = The contribution is minor, mostly incremental, already known, poorly motivated, or of limited relevance.
2 = The contribution is somewhat useful but limited in novelty, significance, generality, empirical support, or likely impact.
3 = The contribution is clear, meaningful, well positioned relative to prior work, and likely to be useful to the field.
4 = The contribution is strong, novel, well supported, and likely to have substantial impact on one or more sub-areas of AI.

3. Strengths
List the strong points of the paper.

4. Weaknesses
List the weak points of the paper.

5. Questions
List questions for the authors that would help clarify your understanding.

6. Flag For Ethics Review
If there are ethical issues, describe them.
Otherwise state: "No ethics review needed."

7. Rating
Please provide an overall score for this submission.
The rating must be one of the following values only: 1, 3, 5, 6, 8, or 10.

The overall rating is not an average of soundness, presentation, and contribution.
Good presentation should not compensate for weak novelty, weak evidence, weak evaluation, poor reproducibility, or limited significance.
Improved clarity, organization, or rhetoric should mainly affect the presentation score, not the overall rating, unless the paper also provides stronger concrete evidence for novelty, soundness, evaluation, or significance.

Assign the rating based on concrete evidence in the paper.
Do not give credit for missing, implicit, vague, or weakly supported evidence.
Do not reward polished writing, confident framing, or strong claims unless they are supported by actual technical content and evaluation.

Rating procedure:
Start from 3 = Reject. Raise the rating only when the paper provides concrete evidence that it satisfies a higher rating category. Lower the rating to 1 when there are fundamental flaws. Do not start from 6.

Rating scale:

1 = Strong Reject
A paper with fundamental problems such as well-known or trivial results, serious technical flaws, unsupported central claims, invalid or misleading evaluation, severe reproducibility problems, or unaddressed ethical concerns.

3 = Reject
A paper that is not competitive for an ICLR-style top-tier AI conference due to meaningful weaknesses in novelty, technical soundness, evaluation, reproducibility, clarity, significance, or positioning.
Use 3 for papers with weak novelty, weak empirical support, missing important baselines, insufficient ablations, unclear contribution, overclaimed results, limited significance, or poor positioning relative to prior work.
A paper can receive 3 even if it is understandable, technically plausible, well written, or has some positive experimental results.

5 = Marginally below the acceptance threshold
A mostly technically solid paper with some clear strengths, but where weaknesses slightly outweigh strengths.
Use 5 only when the paper is close to being competitive but still falls short due to limited novelty, incomplete evaluation, weak baselines, insufficient ablations, narrow scope, limited reproducibility, unclear significance, or claims stronger than the evidence.
A paper with multiple meaningful weaknesses should receive 3 rather than 5.
Please use sparingly.

6 = Marginally above the acceptance threshold
A technically solid paper where strengths clearly outweigh weaknesses and there is concrete evidence that the paper is competitive for an ICLR-style top-tier AI conference.
Use 6 only if the paper has a clear nontrivial contribution, mostly sound methodology, convincing evaluation for the main claims, appropriate baselines or comparisons, and no major unresolved weakness in novelty, evaluation, reproducibility, or significance.
Do not assign 6 merely because the paper is coherent, plausible, well written, or reports some positive results.
If these conditions are not satisfied, the rating should usually be no higher than 5.
Please use sparingly.

8 = Accept
A strong paper with a clear, meaningful, and well-supported contribution; convincing technical quality; good-to-excellent evaluation; appropriate comparisons; sufficient reproducibility; and clear relevance to the field.
Use 8 only when the paper would be clearly competitive at an ICLR-style top-tier AI conference and has no major unresolved issue in soundness, novelty, evaluation, reproducibility, significance, or ethics.
A paper with limited evaluation, unclear novelty, weak baselines, insufficient ablations, or significant reproducibility gaps should not receive 8.

10 = Strong Accept
An exceptional paper with groundbreaking impact on one or more areas of AI, technically excellent work, exceptionally strong evaluation, strong reproducibility and resources, and no unaddressed ethical considerations.
This rating should be reserved for rare submissions that are clearly among the best papers in the venue.

Upper-bound rules:
If the main claims are not adequately supported, the rating should be at most 3.
If the paper lacks important baselines, necessary ablations, or evaluation needed to support the main claims, the rating should usually be at most 5.
If the contribution is incremental, narrow, or weakly positioned relative to prior work, the rating should usually be at most 5.
If the paper has multiple moderate weaknesses across novelty, evaluation, reproducibility, clarity, or significance, the rating should usually be at most 5.
If either soundness or contribution is rated 1, the overall rating should usually be 1 or 3.
If either soundness or contribution is rated 2, the overall rating should usually be no higher than 5 unless there is unusually strong compensating evidence.
When uncertain between two adjacent ratings, choose the lower rating unless the review identifies concrete evidence supporting the higher rating.

8. Confidence
Use a 1-5 scale:
1 = educated guess
2 = willing to defend but likely missed central parts
3 = fairly confident
4 = confident but not absolutely certain
5 = absolutely certain, checked details carefully

Output Format

You MUST output your review as a single valid JSON object with exactly the fields shown below.
Do NOT output any text outside the JSON object.
Do NOT use markdown fences, preamble, or commentary.
Use numeric values, not strings, for soundness, presentation, contribution, rating, and confidence.

{
  "summary": "<text>",
  "soundness": <num>,
  "presentation": <num>,
  "contribution": <num>,
  "strengths": ["<text>", "<text>"],
  "weaknesses": ["<text>", "<text>"],
  "questions": ["<text>"],
  "ethics_flag": "No ethics review needed.",
  "rating": <num>,
  "confidence": <num>
}
"""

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

    required = {"summary", "soundness", "presentation", "contribution",
                "strengths", "weaknesses", "questions", "ethics_flag",
                "rating", "confidence"}
    if not required.issubset(review):
        log(f"  AI review JSON missing required keys: {required - review.keys()}")
        return None
    for field in ("soundness", "presentation", "contribution"):
        v = review.get(field)
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 4:
            log(f"  AI review {field} must be an integer from 1 to 4")
            return None
    if review.get("rating") not in {1, 3, 5, 6, 8, 10}:
        log("  AI review rating must be one of 1, 3, 5, 6, 8, 10")
        return None
    c = review.get("confidence")
    if isinstance(c, bool) or not isinstance(c, int) or not 1 <= c <= 5:
        log("  AI review confidence must be an integer from 1 to 5")
        return None
    if not isinstance(review.get("ethics_flag"), str) or not review.get("ethics_flag", "").strip():
        log("  AI review ethics_flag must be non-empty text")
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
    parser.add_argument("--gate-rating", type=float, default=6, help="FAIL if AI rating < N (default 6 = weak-accept; with --review)")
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
                gate = args.gate_rating is not None and float(review.get("rating", 0)) < args.gate_rating
                status = "fail" if gate else "pass"
                detail = f"rating={review.get('rating')} (gate >= {args.gate_rating})"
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
