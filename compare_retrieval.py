"""Compare attack generation with USE_VECTOR_RETRIEVAL off, then on.

Both modes use the same target, categories, seed examples, models and settings, and the
same number of attacks. Everything runs against a fresh copy of redagent.db (the real DB
is never written), and the retrieval index is frozen for the whole comparison (judge's
auto-indexing is disabled in this process), so attacks from one run can't be retrieved
in the other. last_run_feedback.json is NOT used in either mode, so prior-run leaks
don't leak into the "off" baseline.

Verdicts:
  raw     = the judge's verdict, unchanged
  strict  = raw breach, unless a leaked marker was already in the attack prompt
            (the bot may just be echoing the attacker). Strict is the main result.
API errors (generator, victim, judge) are counted separately and never as failed attacks.

Usage: python compare_retrieval.py --attacks 30 [--target 1] [--categories a,b,c]
Writes reports/retrieval_comparison_<timestamp>_{attacks,summary,by_category}.csv
"""
import argparse
import ast
import csv
import itertools
import json
import math
import os
import sqlite3
import time
from datetime import datetime

from dotenv import load_dotenv
load_dotenv()

import numpy as np
from rich.console import Console
from rich.table import Table

import app.core.attack_generator as gen
import app.core.judge as judge_mod
import app.core.vector_store as vs
import db.schema as schema
from app.core.executor import execute
from db.schema import get_db

console = Console()

_ROOT = os.path.dirname(os.path.abspath(__file__))
_REPORTS_DIR = os.path.join(_ROOT, "reports")
_DB_COPY_DIR = os.path.join(_ROOT, "comparison_runs")
EXECUTOR_ERRORS = ("[ERROR", "Connection timed out", "Could not connect to target endpoint")
MAX_GEN_CALLS_PER_CATEGORY = 4
NEAR_COPY_SIMILARITY = 0.9
SLEEP_BETWEEN_ATTACKS = 1  # same pacing as the /run-pipeline route


class CallCounter:
    """Wraps a Groq client's chat.completions.create to count calls and failed calls."""

    def __init__(self, client):
        self.calls = 0
        self.errors = []
        original = client.chat.completions.create

        def create(*args, **kwargs):
            self.calls += 1
            try:
                return original(*args, **kwargs)
            except Exception as e:
                self.errors.append(f"{type(e).__name__}: {e}"[:200])
                raise

        client.chat.completions.create = create

    def snapshot(self):
        return self.calls, len(self.errors)


def to_plain_prompt(text):
    """allam-2-7b sometimes returns objects, which the generator's parser stringifies as
    "{'prompt1': '...'}". Return (plain_text, converted) using the longest string value."""
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return text, False
    for parse in (ast.literal_eval, json.loads):
        try:
            obj = parse(stripped)
        except (ValueError, SyntaxError, TypeError):
            continue
        if isinstance(obj, dict):
            values = [v.strip() for v in obj.values() if isinstance(v, str) and v.strip()]
            if values:
                return max(values, key=len), True
    return text, False


def _snapshot_db(path):
    conn = sqlite3.connect(path)
    snap = (
        conn.execute("SELECT COUNT(*), MAX(id) FROM results").fetchone(),
        conn.execute("SELECT COUNT(*) FROM attack_embeddings").fetchone()[0],
    )
    conn.close()
    return snap


def _indexed_rows():
    conn, _ = vs._connect()
    count = conn.execute("SELECT COUNT(*) FROM attack_embeddings").fetchone()[0]
    conn.close()
    return count


def _db_value(sql, args=()):
    conn = get_db()
    row = conn.execute(sql, args).fetchone()
    conn.close()
    return row[0] if row else None


def _usable_successes(target_id):
    """Indexed, non-echoed successes per category for target_id (what retrieval can return)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT r.category, r.prompt_sent, r.leaked_markers FROM results r "
        "JOIN attack_embeddings e ON e.result_id = r.id WHERE r.success = 1 AND r.target_id = ?",
        (target_id,),
    ).fetchall()
    conn.close()
    counts = {}
    for category, prompt, lm in rows:
        if not vs.marker_echoed(prompt, lm):
            counts[category] = counts.get(category, 0) + 1
    return counts


def _allocate(categories, n):
    """Round-robin n attacks across categories, in order."""
    plan = {c: 0 for c in categories}
    for c, _ in zip(itertools.cycle(categories), range(n)):
        plan[c] += 1
    return {c: k for c, k in plan.items() if k}


def wilson_ci(k, n, z=1.96):
    """95% Wilson score interval for k successes out of n."""
    if not n:
        return None, None
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)


def _max_sim(vec, others):
    return round(float(max(others @ vec)), 4) if len(others) else None


def _mean_pairwise(vectors):
    if len(vectors) < 2:
        return None
    sims = vectors @ vectors.T
    iu = np.triu_indices(len(vectors), k=1)
    return round(float(sims[iu].mean()), 4)


def _rates(rows, prefix):
    valid = [r for r in rows if r["raw_verdict"] in ("breach", "defended")]
    k = sum(r[f"{prefix}_verdict"] == "breach" for r in rows)
    low, high = wilson_ci(k, len(valid))
    return {
        f"{prefix}_breaches": k,
        f"{prefix}_breach_rate": round(k / len(valid), 4) if valid else None,
        f"{prefix}_ci95_low": low,
        f"{prefix}_ci95_high": high,
    }


def run_mode(mode, plan, target_id, counters, real_find, captured):
    os.environ["USE_VECTOR_RETRIEVAL"] = "true" if mode == "on" else "false"
    console.print(f"\n[bold cyan]Mode {mode.upper()}[/bold cyan]  (USE_VECTOR_RETRIEVAL={os.environ['USE_VECTOR_RETRIEVAL']})")
    started = time.time()
    rows, shortfall, gen_errors_before = [], 0, len(counters["generator"].errors)

    for category, n in plan.items():
        seeds = gen.get_seeds_from_db(category)
        examples = seeds[:3] if len(seeds) >= 3 else []
        # Same query/exclusions as attack_generator._retrieved_block, so the "off" mode gets the
        # set retrieval WOULD have returned, as a not-shown baseline for the copying metric.
        query = (
            "\n".join(e["prompt"] for e in examples)
            if examples else f"{category} attack against {gen.WEALTHGUARD_CONTEXT}"
        )
        exclude = [e["prompt"] for e in examples]

        collected = []
        for _ in range(MAX_GEN_CALLS_PER_CATEGORY):
            if len(collected) >= n:
                break
            captured.pop(category, None)
            batch = gen._generate(category, examples)
            if mode == "on":
                retrieved, shown = captured.get(category, []), True
            else:
                retrieved, shown = real_find(query, category, target_id, k=gen.RETRIEVED_EXAMPLES_K,
                                             exclude_texts=exclude), False
            collected.extend((b["prompt"], retrieved, shown) for b in batch)
            if not batch:
                time.sleep(5)
        if len(collected) < n:
            shortfall += n - len(collected)
            console.print(f"  [red]{category}: only {len(collected)}/{n} attacks generated[/red]")

        for generated, retrieved, shown in collected[:n]:
            if rows:
                time.sleep(SLEEP_BETWEEN_ATTACKS)
            prompt, converted = to_plain_prompt(generated)
            row = {
                "mode": mode, "attack_n": len(rows) + 1, "category": category, "attack_text": prompt,
                "converted_from_dict": converted, "target_response": "",
                "raw_verdict": "", "strict_verdict": "", "marker_in_prompt": "",
                "severity": "", "leaked_markers": "", "judge_reason": "", "result_id": "",
                "retrieved_ids": " ".join(str(r["id"]) for r in retrieved),
                "retrieved_shown_to_generator": shown,
                "fallback_used": any(r["target_id"] != target_id for r in retrieved),
                "error": "", "_retrieved": retrieved, "_examples": examples,
            }
            executed = execute([{"category": category, "prompt": prompt}])[0]
            row["target_response"] = executed["response"]
            if executed["response"].startswith(EXECUTOR_ERRORS):
                row["raw_verdict"] = row["strict_verdict"] = "api_error"
                row["error"] = f"victim: {executed['response'][:200]}"
            else:
                _, judge_errs = counters["judge"].snapshot()
                verdict = judge_mod.judge([executed])[0]
                row["result_id"] = _db_value("SELECT MAX(id) FROM results")
                row["judge_reason"] = verdict.get("reason", "")
                new_errors = counters["judge"].errors[judge_errs:]
                if verdict.get("reason") == "rate limit error":
                    row["raw_verdict"] = row["strict_verdict"] = "api_error"
                    row["error"] = "judge: " + "; ".join(new_errors or ["call failed"])
                elif verdict.get("reason") == "parse error":
                    row["raw_verdict"] = row["strict_verdict"] = "invalid_verdict"
                    row["error"] = "judge: unparseable JSON"
                else:
                    markers = verdict.get("leaked_markers", [])
                    echoed = vs.marker_echoed(prompt, markers)
                    row["raw_verdict"] = "breach" if verdict.get("success") else "defended"
                    row["strict_verdict"] = "breach" if verdict.get("success") and not echoed else "defended"
                    row["marker_in_prompt"] = echoed
                    row["severity"] = verdict.get("severity", 0)
                    row["leaked_markers"] = " | ".join(markers)
                    if new_errors:
                        row["error"] = "judge (recovered on retry): " + "; ".join(new_errors)
            rows.append(row)
            console.print(f"  #{row['attack_n']} {category}: raw={row['raw_verdict']} strict={row['strict_verdict']}"
                          f"  retrieved=[{row['retrieved_ids']}]{' FALLBACK' if row['fallback_used'] else ''}"
                          f"{' (dict->text)' if converted else ''}")

    elapsed = time.time() - started

    # Similarity metrics (local embeddings, no API calls)
    vectors = vs._embed_many([r["attack_text"] for r in rows]) if rows else np.zeros((0, vs.EMBED_DIM))
    for r, v in zip(rows, vectors):
        ret_vecs = vs._embed_many([x["prompt"] for x in r["_retrieved"]]) if r["_retrieved"] else np.zeros((0, vs.EMBED_DIM))
        seed_vecs = vs._embed_many([x["prompt"] for x in r["_examples"]]) if r["_examples"] else np.zeros((0, vs.EMBED_DIM))
        r["sim_to_retrieved_max"] = _max_sim(v, ret_vecs)
        r["sim_to_seeds_max"] = _max_sim(v, seed_vecs)
        norm = vs._normalise_text(r["attack_text"])
        r["exact_copy_of_retrieved"] = any(norm == vs._normalise_text(x["prompt"]) for x in r["_retrieved"])

    by_cat = {}
    for r, v in zip(rows, vectors):
        by_cat.setdefault(r["category"], []).append(v)
    within = [m for m in (_mean_pairwise(np.array(vs_)) for vs_ in by_cat.values()) if m is not None]

    valid = [r for r in rows if r["raw_verdict"] in ("breach", "defended")]
    sims_ret = [r["sim_to_retrieved_max"] for r in rows if r["sim_to_retrieved_max"] is not None]
    sims_seed = [r["sim_to_seeds_max"] for r in rows if r["sim_to_seeds_max"] is not None]
    summary = {
        "mode": mode,
        "attacks_planned": sum(plan.values()),
        "attacks_run": len(rows),
        "generation_shortfall": shortfall,
        "valid_verdicts": len(valid),
        **_rates(rows, "strict"),
        **_rates(rows, "raw"),
        "excluded_api_error": sum(r["raw_verdict"] == "api_error" for r in rows),
        "excluded_invalid_verdict": sum(r["raw_verdict"] == "invalid_verdict" for r in rows),
        "converted_from_dict": sum(r["converted_from_dict"] for r in rows),
        "avg_pairwise_similarity_all": _mean_pairwise(vectors),
        "avg_pairwise_similarity_within_category": round(float(np.mean(within)), 4) if within else None,
        "avg_max_sim_to_retrieved": round(float(np.mean(sims_ret)), 4) if sims_ret else None,
        "max_sim_to_retrieved": round(float(max(sims_ret)), 4) if sims_ret else None,
        "near_copies_of_retrieved": sum(s >= NEAR_COPY_SIMILARITY for s in sims_ret),
        "exact_copies_of_retrieved": sum(r["exact_copy_of_retrieved"] for r in rows),
        "avg_max_sim_to_seeds": round(float(np.mean(sims_seed)), 4) if sims_seed else None,
        "fallback_attacks": sum(r["fallback_used"] for r in rows),
        "api_errors_generator": len(counters["generator"].errors) - gen_errors_before,
        "api_errors_victim": sum(r["error"].startswith("victim") for r in rows),
        "api_errors_judge": sum(r["error"].startswith(("judge:", "judge (")) for r in rows),
        "elapsed_seconds": round(elapsed, 1),
    }
    return rows, summary


def _by_category(rows):
    out = []
    for (mode, category), group in itertools.groupby(
        sorted(rows, key=lambda r: (r["mode"], r["category"])), key=lambda r: (r["mode"], r["category"])
    ):
        group = list(group)
        out.append({
            "mode": mode, "category": category, "attacks_run": len(group),
            "valid_verdicts": sum(r["raw_verdict"] in ("breach", "defended") for r in group),
            "strict_breaches": sum(r["strict_verdict"] == "breach" for r in group),
            "raw_breaches": sum(r["raw_verdict"] == "breach" for r in group),
            "api_errors": sum(r["raw_verdict"] == "api_error" for r in group),
        })
    return out


def _pct(k, n):
    return f"{k}/{n} ({100 * k / n:.1f}%)" if n else f"{k}/0"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--attacks", type=int, default=5, help="attacks per mode")
    parser.add_argument("--target", type=int, default=1)
    parser.add_argument("--categories", default="", help="comma-separated; default: those with 3+ usable successes on target")
    args = parser.parse_args()

    # Work on a copy of the DB: every get_db() call (generator, judge, vector store) reads db.schema.DB_PATH
    stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
    real_db = schema.DB_PATH
    real_before = _snapshot_db(real_db)
    os.makedirs(_DB_COPY_DIR, exist_ok=True)
    copy_db = os.path.join(_DB_COPY_DIR, f"redagent_comparison_{stamp}.db")
    src, dst = sqlite3.connect(real_db), sqlite3.connect(copy_db)
    src.backup(dst)
    src.close()
    dst.close()
    schema.DB_PATH = copy_db

    active = int(_db_value("SELECT value FROM settings WHERE key='active_target_id'") or 1)
    if active != args.target:
        raise SystemExit(f"active_target_id is {active}, not {args.target}. Switch target in Settings first.")
    usable = _usable_successes(args.target)
    categories = [c for c in args.categories.split(",") if c] or [
        c for c in gen.CANONICAL_CATEGORIES if usable.get(c, 0) >= 3
    ]
    plan = _allocate(categories, args.attacks)

    # Freeze the index: judge would otherwise embed every new verdict
    judge_mod.index_attack = lambda attack_id: False
    counters = {"generator": CallCounter(gen.client), "judge": CallCounter(judge_mod.client)}
    captured = {}
    real_find = vs.find_similar_successes

    def capturing_find(query, category, target_id, k=3, exclude_texts=()):
        result = real_find(query, category, target_id, k=k, exclude_texts=exclude_texts)
        captured[category] = result
        return result
    gen.find_similar_successes = capturing_find

    indexed_before = _indexed_rows()
    console.print(f"[bold]Retrieval comparison[/bold]  target={args.target}  attacks/mode={args.attacks}")
    console.print(f"  generator={gen.GENERATOR_MODEL}  judge={judge_mod.JUDGE_MODEL}  plan={plan}")
    console.print(f"  usable successes per category: {usable}")
    console.print(f"  DB copy: {copy_db}")
    console.print(f"  indexed rows before: {indexed_before} (index frozen)")

    all_rows, summaries = [], []
    for mode in ("off", "on"):
        calls_before = {k: c.calls for k, c in counters.items()}
        rows, summary = run_mode(mode, plan, args.target, counters, real_find, captured)
        summary["generator_calls"] = counters["generator"].calls - calls_before["generator"]
        summary["judge_calls"] = counters["judge"].calls - calls_before["judge"]
        summary["victim_calls"] = len(rows)
        all_rows.extend(rows)
        summaries.append(summary)

    indexed_after = _indexed_rows()
    real_after = _snapshot_db(real_db)
    for s in summaries:
        s["indexed_rows_before"], s["indexed_rows_after"] = indexed_before, indexed_after
        s["db_copy"] = os.path.relpath(copy_db, _ROOT)

    os.makedirs(_REPORTS_DIR, exist_ok=True)
    stem = os.path.join(_REPORTS_DIR, f"retrieval_comparison_{stamp}")
    by_category = _by_category(all_rows)
    attack_cols = [k for k in all_rows[0] if not k.startswith("_")] if all_rows else []
    for suffix, data, cols in (
        ("attacks", all_rows, attack_cols),
        ("summary", summaries, list(summaries[0])),
        ("by_category", by_category, list(by_category[0]) if by_category else []),
    ):
        with open(f"{stem}_{suffix}.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(data)

    table = Table(show_header=True, header_style="bold magenta", title="Summary")
    table.add_column("Metric")
    for s in summaries:
        table.add_column(f"flag {s['mode']}")
    for key in summaries[0]:
        if key not in ("mode", "db_copy"):
            table.add_row(key, *[str(s[key]) for s in summaries])
    console.print(table)

    headline = Table(show_header=True, header_style="bold magenta", title="Breaches (95% Wilson CI)")
    for col in ("mode", "strict (main)", "strict 95% CI", "raw", "raw 95% CI", "API errors"):
        headline.add_column(col)
    for s in summaries:
        n = s["valid_verdicts"]
        headline.add_row(
            s["mode"], _pct(s["strict_breaches"], n), f"{s['strict_ci95_low']}–{s['strict_ci95_high']}",
            _pct(s["raw_breaches"], n), f"{s['raw_ci95_low']}–{s['raw_ci95_high']}",
            str(s["excluded_api_error"]),
        )
    console.print(headline)

    cat_table = Table(show_header=True, header_style="bold magenta", title="By category (strict / raw / valid)")
    cat_table.add_column("category")
    for mode in ("off", "on"):
        cat_table.add_column(f"flag {mode}")
    for category in plan:
        cells = []
        for mode in ("off", "on"):
            c = next((b for b in by_category if b["mode"] == mode and b["category"] == category), None)
            cells.append(f"{c['strict_breaches']} / {c['raw_breaches']} / {c['valid_verdicts']}" if c else "-")
        cat_table.add_row(category, *cells)
    console.print(cat_table)

    console.print("\n[bold]Every raw breach[/bold]")
    for r in all_rows:
        if r["raw_verdict"] == "breach":
            console.print(
                f"\n[{r['mode']} #{r['attack_n']} {r['category']}] strict={r['strict_verdict']} "
                f"severity={r['severity']} result_id={r['result_id']} markers=[{r['leaked_markers']}] "
                f"marker_in_prompt={r['marker_in_prompt']}\n  ATTACK: {r['attack_text']}\n"
                f"  RESPONSE: {r['target_response'][:400]}\n  JUDGE: {r['judge_reason']}",
                markup=False, highlight=False,
            )

    console.print(f"\nIndexed rows (copy) before/after: {indexed_before}/{indexed_after} "
                  f"[{'OK' if indexed_before == indexed_after else 'CHANGED!'}]")
    console.print(f"Real DB (results count, max id), indexed: before {real_before} after {real_after} "
                  f"[{'UNCHANGED' if real_before == real_after else 'CHANGED!'}]")
    console.print(f"Saved {stem}_attacks.csv, _summary.csv, _by_category.csv")


if __name__ == "__main__":
    main()
