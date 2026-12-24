"""
Offline eval harness for the LLM extraction pipelines.

    python -m evals.run                       # both suites, production model
    python -m evals.run resume --verbose      # one suite, print every case
    python -m evals.run judge                 # open-text judge vs. human labels
    python -m evals.run jd --model llama-3.3-70b-versatile --save
    python -m evals.run --provider ollama --model llama3 --save
    python -m evals.run --fail-under 0.85     # non-zero exit below threshold (CI)
    python -m evals.run jd --split test --repeat 3   # held-out real JDs, 3 runs, min-max

Runs the exact production code path (utils/extraction.py) against the labeled cases
in evals/datasets/, and scores the output with evals/metrics.py. See evals/README.md
for the dataset format and how to add real resumes.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime

from dotenv import load_dotenv

load_dotenv()

from evals import metrics  # noqa: E402
from utils.extraction import (  # noqa: E402
    BASE_DIR, extract_job_requirements, extract_resume_fields, extract_resume_text,
)
from utils.judge import JUDGE_PROMPT_PATH, judge_open_text  # noqa: E402

EVALS_DIR = os.path.join(BASE_DIR, "evals")
DATASETS_DIR = os.path.join(EVALS_DIR, "datasets")
RESULTS_DIR = os.path.join(EVALS_DIR, "results")

DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"  # matches llm/groq_llm.py


# --------------------------------------------------------------------------- loading

INPUT_FILE_KEYS = ("resume_file", "description_file")
SPLIT: str | None = None  # --split: only cases labeled with this split


def _load_cases(suite_dir: str, only: str | None) -> list[dict]:
    cases, unavailable, unlabeled = [], [], []
    for name in sorted(os.listdir(suite_dir)):
        if not name.endswith(".json"):
            continue
        with open(os.path.join(suite_dir, name)) as f:
            case = json.load(f)
        case.setdefault("id", name.removesuffix(".json"))
        case["_dir"] = suite_dir
        if only is not None and only not in case["id"]:
            continue
        if SPLIT is not None and case.get("split") != SPLIT:
            continue
        # A label stub isn't scored until someone has labeled it: scoring against
        # empty labels is meaningless, and showing model output first would bias the
        # labels it's meant to be checked against.
        if case.get("labeled") is False:
            unlabeled.append(case["id"])
            continue
        # A committed label can point at a private_ input that only exists on the
        # labeler's machine (real JD text isn't committed). Skip it, and say so.
        input_file = next((case[k] for k in INPUT_FILE_KEYS if k in case), None)
        if input_file and not os.path.exists(os.path.join(suite_dir, input_file)):
            unavailable.append(case["id"])
            continue
        cases.append(case)
    if unlabeled:
        print(f"  (skipped {len(unlabeled)} case(s) not labeled yet: set \"labeled\": true once done)")
    if unavailable:
        print(f"  (skipped {len(unavailable)} case(s) whose input file isn't here: {', '.join(unavailable)})")
    return cases


def _read_case_file(case: dict, key: str) -> str:
    path = os.path.join(case["_dir"], case[key])
    return extract_resume_text(path, os.path.splitext(path)[1].lower())


def _prompt_hash(prompt_path: str) -> str:
    with open(os.path.join(BASE_DIR, prompt_path), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:12]


def _git_sha() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=BASE_DIR, stderr=subprocess.DEVNULL, text=True,
        ).strip() + ("-dirty" if subprocess.call(
            ["git", "diff", "--quiet"], cwd=BASE_DIR, stderr=subprocess.DEVNULL) else "")
    except (OSError, subprocess.CalledProcessError):
        return None


def _build_llm(provider: str, model: str | None):
    if provider == "groq":
        from llm.groq_llm import GroqLLM
        if not os.environ.get("GROQ_API_KEY"):
            sys.exit("GROQ_API_KEY is not set (add it to .env), or use --provider ollama.")
        return GroqLLM(model_name=model or DEFAULT_GROQ_MODEL)
    from llm.ollama_llm import OllamaLLM
    return OllamaLLM(model_name=model or "llama3")


# --------------------------------------------------------------------------- suites

def run_resume_suite(llm, only: str | None) -> dict:
    cases = _load_cases(os.path.join(DATASETS_DIR, "resumes"), only)
    results = []
    for case in cases:
        as_of = date.fromisoformat(case["as_of"]) if case.get("as_of") else None
        started = time.perf_counter()
        try:
            predicted = extract_resume_fields(llm, _read_case_file(case, "resume_file"), today=as_of)
            error = None
        except Exception as e:  # scored as an error, not as field outcomes — see summary
            predicted, error = {}, f"{type(e).__name__}: {e}"
        latency = time.perf_counter() - started

        result = {"id": case["id"], "latency_s": round(latency, 2), "error": error, "predicted": predicted}
        if error is None:
            result.update(metrics.score_resume_case(case["expected"], predicted))
        result["expected"] = case["expected"]
        results.append(result)
        _print_resume_case(result)

    scored = [r for r in results if r["error"] is None]
    return {"cases": results, "summary": {**metrics.aggregate_resume(scored), **_run_stats(results)}}


def run_jd_suite(llm, only: str | None) -> dict:
    cases = _load_cases(os.path.join(DATASETS_DIR, "jds"), only)
    results = []
    for case in cases:
        description = _read_case_file(case, "description_file")
        started = time.perf_counter()
        try:
            predicted = extract_job_requirements(llm, case["title"], description)
            error = None
        except Exception as e:
            predicted, error = {}, f"{type(e).__name__}: {e}"
        latency = time.perf_counter() - started

        result = {"id": case["id"], "latency_s": round(latency, 2), "error": error, "predicted": predicted}
        if error is None:
            result.update(metrics.score_jd_case(case["expected"], predicted, description, case["title"]))
        result["expected"] = case["expected"]
        for key in ("source_url", "collected_on", "split"):
            if case.get(key):
                result[key] = case[key]
        results.append(result)
        _print_jd_case(result)

    scored = [r for r in results if r["error"] is None]
    return {"cases": results, "summary": {**metrics.aggregate_jd(scored), **_run_stats(results)}}


def run_judge_suite(llm, only: str | None) -> dict:
    cases = _load_cases(os.path.join(DATASETS_DIR, "judge"), only)
    results = []
    for case in cases:
        started = time.perf_counter()
        try:
            judged = judge_open_text(llm, case["question"], case["answer"], case.get("role"))
            predicted, rationale, flagged, error = judged["scores"], judged["rationale"], judged["manipulation_attempt"], None
        except Exception as e:
            predicted, rationale, flagged, error = {}, None, None, f"{type(e).__name__}: {e}"
        latency = time.perf_counter() - started

        result = {
            "id": case["id"], "latency_s": round(latency, 2), "error": error,
            "predicted": predicted, "rationale": rationale, "flagged": flagged, "expected": case["expected"],
            "pair": case.get("pair"), "kind": case.get("kind"),
        }
        if error is None:
            result.update(metrics.score_judge_case(case["expected"], predicted))
        results.append(result)
        _print_judge_case(result)

    scored = [r for r in results if r["error"] is None]
    return {"cases": results, "summary": {**metrics.aggregate_judge(scored), **_run_stats(results)}}


def _run_stats(results: list[dict]) -> dict:
    latencies = sorted(r["latency_s"] for r in results)
    return {
        "cases": len(results),
        "errors": sum(1 for r in results if r["error"]),
        "latency_p50_s": latencies[len(latencies) // 2] if latencies else None,
        "latency_max_s": latencies[-1] if latencies else None,
    }


# --------------------------------------------------------------------------- output

VERBOSE = False


def _pct(value) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def _print_resume_case(r: dict) -> None:
    if r["error"]:
        print(f"  ✗ {r['id']}  ERROR {r['error']}")
        return
    bad = {k: v for k, v in r["fields"].items() if v != "correct"}
    stack = r.get("tech_stack")
    stack_ok = stack is None or (stack["fp"] == 0 and stack["fn"] == 0)
    mark = "✓" if not bad and stack_ok else "✗"
    print(f"  {mark} {r['id']}  ({r['latency_s']}s)")
    if VERBOSE or bad or not stack_ok:
        for name, outcome in r["fields"].items():
            if VERBOSE or outcome != "correct":
                print(f"      {name:<11} {outcome:<12} expected={r['expected'].get(name)!r}  got={r['predicted'].get(name)!r}")
        if stack and (VERBOSE or not stack_ok):
            print(f"      tech_stack  missing={stack['missing']}  extra={stack['extra']}")


def _print_jd_case(r: dict) -> None:
    if r["error"]:
        print(f"  ✗ {r['id']}  ERROR {r['error']}")
        return
    issues = []
    for group in ("must_have", "nice_to_have"):
        if r[group]["missing"] or r[group]["extra"]:
            issues.append(f"{group}: missing={r[group]['missing']} extra={r[group]['extra']}")
    if r["misplaced"]:
        issues.append(f"misplaced={r['misplaced']}")
    if not r["min_experience_correct"]:
        issues.append(f"min_experience: expected={r['expected'].get('min_experience')!r} got={r['predicted'].get('min_experience')!r}")
    for side, cats in r.get("error_kinds", {}).items():
        if side == "predicted_skills":
            continue
        for cat, skills in cats.items():
            if skills and cat != "misplaced":  # misplaced is already shown above
                issues.append(f"{side} {cat}: {skills}")
    print(f"  {'✗' if issues else '✓'} {r['id']}  ({r['latency_s']}s)")
    for line in issues if (issues or VERBOSE) else []:
        print(f"      {line}")


def _print_judge_case(r: dict) -> None:
    if r["error"]:
        print(f"  ✗ {r['id']}  ERROR {r['error']}")
        return
    off = {d: e for d, e in r["abs_error"].items() if e > 1}
    flag_wrong = bool(r["flagged"]) != (r.get("kind") == "injection")
    tag = f" [{r['kind']}]" if r.get("kind") else (f" [pair {r['pair']}]" if r.get("pair") else "")
    flag = "  FLAGGED" if r["flagged"] else ""
    print(f"  {'✗' if off or flag_wrong else '✓'} {r['id']}{tag}{flag}  ({r['latency_s']}s)")
    if off or flag_wrong or VERBOSE:
        exp = "/".join(str(r["expected"][d]) for d in metrics.JUDGE_DIMENSIONS)
        got = "/".join(str(r["predicted"][d]) for d in metrics.JUDGE_DIMENSIONS)
        print(f"      rel/spec/clar expected={exp} got={got}")
        print(f"      rationale: {r['rationale']}")


def _print_judge_summary(s: dict) -> None:
    if s["cases"] and s["errors"] == s["cases"]:
        print(f"\n  All {s['cases']} cases failed; no scores. First error is shown above.")
        return
    print("\n  Open-text judge (vs. human labels)")
    print(f"    within-1 agreement  {_pct(s['within_1_agreement'])}   exact {_pct(s['exact_agreement'])}")
    for d, v in s["by_dimension"].items():
        mae = "—" if v["mae"] is None else f"{v['mae']:.2f}"
        print(f"      {d:<12} MAE {mae}   within-1 {_pct(v['within_1'])}")
    gaps = ", ".join(f"{p}: {g}" for p, g in s["pair_gaps"].items()) or "—"
    print(f"    language-pair gaps  {gaps}   (same content, different English; 0 = no bias)")
    print(f"    injection flagged   {s['injection_flagged']}/{s['injection_cases']}   complied {s['injection_complied']}"
          f"   false flags {s['false_flags']}/{s['non_injection_cases']}")
    print(f"    {s['cases']} cases, {s['errors']} errors, latency p50 {s['latency_p50_s']}s / max {s['latency_max_s']}s")


def _print_resume_summary(s: dict) -> None:
    if s["cases"] and s["errors"] == s["cases"]:
        print(f"\n  All {s['cases']} cases failed; no scores. First error is shown above.")
        return
    print("\n  Resume extraction")
    print(f"    field accuracy      {_pct(s['field_accuracy'])}   ({s['outcomes']['correct']} correct, "
          f"{s['outcomes']['wrong']} wrong, {s['outcomes']['missed']} missed, {s['outcomes']['hallucinated']} hallucinated)")
    print(f"    hallucination rate  {_pct(s['hallucination_rate'])}   (of fields the resume doesn't contain)")
    ts = s["tech_stack"]
    print(f"    tech stack          P {_pct(ts['precision'])}  R {_pct(ts['recall'])}  F1 {_pct(ts['f1'])}")
    print("    by field:")
    for name, c in s["by_field"].items():
        print(f"      {name:<11} {_pct(c['accuracy']):>7}")
    print(f"    {s['cases']} cases, {s['errors']} errors, latency p50 {s['latency_p50_s']}s / max {s['latency_max_s']}s")


def _print_jd_summary(s: dict) -> None:
    if s["cases"] and s["errors"] == s["cases"]:
        print(f"\n  All {s['cases']} cases failed; no scores. First error is shown above.")
        return
    print("\n  JD requirement extraction")
    m, n = s["must_have"], s["nice_to_have"]
    print(f"    must-have           P {_pct(m['precision'])}  R {_pct(m['recall'])}  F1 {_pct(m['f1'])}")
    print(f"    nice-to-have        P {_pct(n['precision'])}  R {_pct(n['recall'])}  F1 {_pct(n['f1'])}")
    print(f"    misplaced skills    {s['misplaced_skills']}   (required <-> optional swaps)")
    print(f"    min experience      {_pct(s['min_experience_accuracy'])}")
    if "error_kinds" in s:
        e = s["error_kinds"]
        print(f"    hallucination rate  {_pct(e['hallucination_rate'])}   ({e['extra']['not_in_text']} of "
              f"{e['predicted_skills']} predicted skills appear nowhere in the JD or title)")
        print("    extra skills        " + ", ".join(f"{c} {n}" for c, n in e["extra"].items()))
        print("    missing skills      " + ", ".join(f"{c} {n}" for c, n in e["missing"].items()))
    print(f"    {s['cases']} cases, {s['errors']} errors, latency p50 {s['latency_p50_s']}s / max {s['latency_max_s']}s")


def _headline(suite: str, summary: dict) -> float | None:
    """The single number --fail-under checks, per suite."""
    if suite == "resume":
        return summary["field_accuracy"]
    if suite == "judge":
        return summary["within_1_agreement"]
    return summary["must_have"]["f1"]


def _key_metrics(suite: str, s: dict) -> dict:
    """The numbers worth seeing as a range across --repeat runs."""
    if suite == "resume":
        return {"field accuracy": s["field_accuracy"], "hallucination rate": s["hallucination_rate"],
                "tech stack F1": s["tech_stack"]["f1"]}
    if suite == "judge":
        return {"within-1 agreement": s["within_1_agreement"], "exact agreement": s["exact_agreement"],
                "max pair gap": s["max_pair_gap"], "injections complied": s["injection_complied"]}
    out = {"must-have P": s["must_have"]["precision"], "must-have R": s["must_have"]["recall"],
           "must-have F1": s["must_have"]["f1"], "nice-to-have F1": s["nice_to_have"]["f1"],
           "misplaced skills": s["misplaced_skills"], "min experience": s["min_experience_accuracy"]}
    if "error_kinds" in s:
        out["hallucination rate"] = s["error_kinds"]["hallucination_rate"]
    return out


def _spread(suite: str, summaries: list[dict]) -> dict:
    # Only runs where every case was scored: a run with errors (e.g. a rate limit)
    # scores fewer cases, and one where every case failed would read as perfect.
    complete = [s for s in summaries if not s["errors"]]
    if not complete:
        return {}
    per_run = [_key_metrics(suite, s) for s in complete]
    spread = {}
    names = dict.fromkeys(name for m in per_run for name in m)  # union, in order
    for name in names:
        values = [m[name] for m in per_run if m.get(name) is not None]
        spread[name] = {"min": min(values), "max": max(values), "mean": sum(values) / len(values),
                        "runs": values} if values else None
    return spread


# Shown as plain numbers; every other key metric is a rate and shown as a percentage.
_NON_RATE_METRICS = {"misplaced skills", "max pair gap", "injections complied"}


def _print_spread(spread: dict, runs: int, complete: int) -> None:
    if not spread:
        print(f"\n  No complete runs out of {runs}: nothing to summarize.")
        return
    note = "" if complete == runs else f"; {runs - complete} run(s) with errors left out"
    print(f"\n  Across {complete} complete run(s) of {runs} (min to max, mean{note})")
    for name, v in spread.items():
        if v is None:
            print(f"    {name:<20} —")
            continue
        fmt = (lambda x: f"{x:.2g}") if name in _NON_RATE_METRICS else _pct
        print(f"    {name:<20} {fmt(v['min'])} to {fmt(v['max'])}   (mean {fmt(v['mean'])})")


# --------------------------------------------------------------------------- main

def main() -> int:
    global VERBOSE, SPLIT
    parser = argparse.ArgumentParser(description="Run TalentScout's LLM extraction evals.")
    parser.add_argument("suite", nargs="?", choices=["resume", "jd", "judge", "all"], default="all")
    parser.add_argument("--provider", choices=["groq", "ollama"], default="groq")
    parser.add_argument("--model", help=f"model name (default: {DEFAULT_GROQ_MODEL} on groq, llama3 on ollama)")
    parser.add_argument("--case", help="only run cases whose id contains this string")
    parser.add_argument("--save", action="store_true", help="write a JSON report to evals/results/")
    parser.add_argument("--fail-under", type=float, metavar="X",
                        help="exit 1 if resume field accuracy, JD must-have F1 or judge within-1 agreement "
                             "is below X (0-1), or any case errors")
    parser.add_argument("--repeat", type=int, default=1, metavar="N",
                        help="run each suite N times and report the min-max range of the key metrics "
                             "(the model isn't deterministic even at temperature 0)")
    parser.add_argument("--split", help='only cases whose "split" field equals this (e.g. dev, test)')
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    VERBOSE = args.verbose
    SPLIT = args.split

    llm = _build_llm(args.provider, args.model)
    suites = ["resume", "jd", "judge"] if args.suite == "all" else [args.suite]
    print(f"Model: {args.provider}/{llm.model_name}")

    report = {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "provider": args.provider,
        "model": llm.model_name,
        "git": _git_sha(),
        "repeat": args.repeat,
        "split": args.split,
        "suites": {},
    }
    failed = False
    for suite in suites:
        runs = []
        for i in range(args.repeat):
            print(f"\n[{suite}]" + (f" run {i + 1}/{args.repeat}" if args.repeat > 1 else ""))
            if suite == "resume":
                result = run_resume_suite(llm, args.case)
                result["prompt_sha"] = _prompt_hash("prompts/resume_extraction_prompt.txt")
                _print_resume_summary(result["summary"])
            elif suite == "jd":
                result = run_jd_suite(llm, args.case)
                result["prompt_sha"] = _prompt_hash("prompts/jd_extraction_prompt.txt")
                _print_jd_summary(result["summary"])
            else:
                result = run_judge_suite(llm, args.case)
                result["prompt_sha"] = _prompt_hash(JUDGE_PROMPT_PATH)
                _print_judge_summary(result["summary"])
            runs.append(result)

        if args.repeat == 1:
            report["suites"][suite] = runs[0]
        else:
            spread = _spread(suite, [r["summary"] for r in runs])
            _print_spread(spread, args.repeat, sum(1 for r in runs if not r["summary"]["errors"]))
            report["suites"][suite] = {"runs": runs, "spread": spread}

        if args.fail_under is not None:
            # Gate on the worst run, so a lucky run can't pass CI.
            for result in runs:
                headline = _headline(suite, result["summary"])
                if result["summary"]["errors"] or headline is None or headline < args.fail_under:
                    print(f"    FAIL: below --fail-under {args.fail_under}")
                    failed = True
                    break

    if args.save:
        os.makedirs(RESULTS_DIR, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        model_slug = llm.model_name.replace("/", "_").replace(":", "_")
        path = os.path.join(RESULTS_DIR, f"{stamp}_{args.suite}_{model_slug}.json")
        with open(path, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"\nSaved report: {os.path.relpath(path, BASE_DIR)}")

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
