"""Evaluate Meetly's cross-meeting retrieval on QMSum, one improvement at a time.

What it measures
----------------
QMSum (Zhong et al., NAACL 2021) has real meeting transcripts and human-written questions, and for
each "specific" question it marks which turns of the transcript hold the answer. Those turns give a
gold set: the passages a good retriever should return.

Everything runs through Meetly's OWN code (app/index.py, app/ai.py): chunking, the meeting analysis
(titles, sections, summary), embeddings, keyword search, fusion, reranking and neighbour widening.
Questions are searched across ALL meetings of the split at once, which is how the "all meetings"
chat uses retrieval (a single meeting's chat gets the whole transcript and does not search).

Variants (each adds one change to the one before):
  original      : the code before these changes (old keyword query, embeddings + BM25 + RRF)
  + bm25 fix    : speaker names searched as whole phrases, stopwords dropped
  + routing     : a third RRF vote from how close each meeting's summary is to the question
  + reranker    : a cross-encoder re-scores the top fused passages (only with --reranker)

Metrics: Hit@1/5/10 (a gold passage is in the top k), MRR@10, and "deployed": the share of questions
where a gold passage is among what the chat model actually receives (top RETRIEVE_K + neighbours).

Usage (from the Meetly repo root, OPENAI_API_KEY set):
    python retrieval_eval.py --qmsum ../QMSum --split val  --meeting-weights 0.5,1,2 --reranker local
    python retrieval_eval.py --qmsum ../QMSum --split test --meeting-weights 1        --reranker local
Tune on val, then run test ONCE with the chosen settings.
"""
import argparse
import bisect
import csv
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TAG = re.compile(r"\{[a-z_]+\}")          # QMSum noise markers: {disfmarker}, {vocalsound}, ...
WORDS_PER_SEC = 2.5                       # ~150 words/min, only used to give each turn a timestamp
STAMP = re.compile(r"^\[~?(\d{2}):(\d{2}):(\d{2})\]", re.M)


def load_meetings(qmsum_dir: Path, split: str):
    meetings, questions = {}, []
    for path in sorted((qmsum_dir / "data" / "ALL" / split).glob("*.json")):
        d = json.loads(path.read_text(encoding="utf-8"))
        mid = path.stem
        lines, starts, t = [], [], 0.0
        for turn in d["meeting_transcripts"]:
            text = " ".join(TAG.sub(" ", turn["content"]).split())
            starts.append(int(t))
            if text:
                lines.append(f"[{int(t) // 3600:02d}:{int(t) % 3600 // 60:02d}:{int(t) % 60:02d}] "
                             f"{turn['speaker']}: {text}")
            t += max(1.0, len(text.split()) / WORDS_PER_SEC)   # strictly increasing start times
        meetings[mid] = {"id": mid, "title": f"Meeting {mid}", "date": "", "transcript": "\n".join(lines),
                         "duration_sec": int(t), "analysis": None, "summary_md": "", "turn_starts": starts}
        for i, q in enumerate(d["specific_query_list"]):
            turns = set()
            for a, b in q["relevant_text_span"]:
                turns.update(range(int(a), int(b) + 1))
            questions.append({"id": f"{mid}#{i}", "meeting": mid, "query": q["query"], "gold_turns": turns})
    return meetings, questions


def add_analyses(meetings, cache_dir: Path, workers: int = 4):
    """Run Meetly's own analysis (title, sections, summary) once per meeting; cached on disk."""
    from app import ai
    cache_dir.mkdir(parents=True, exist_ok=True)

    def one(mid):
        f = cache_dir / f"{mid}.json"
        if not f.exists():
            a = ai.analyze(meetings[mid]["transcript"], log=lambda s: None)
            f.write_text(json.dumps(a.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8")
        return mid, json.loads(f.read_text(encoding="utf-8"))

    todo = [m for m in meetings if not (cache_dir / f"{m}.json").exists()]
    if todo:
        print(f"analysing {len(todo)} meeting(s) with {os.environ.get('ANALYSIS_MODEL') or 'the default model'}"
              " (cached, runs once)...")
    with ThreadPoolExecutor(workers) as pool:
        for mid, a in pool.map(one, list(meetings)):
            meetings[mid]["analysis"] = a
            meetings[mid]["title"] = a.get("title") or meetings[mid]["title"]


def chunk_turns(chunk_text: str, turn_starts):
    """Which QMSum turns a passage contains, read back from the timestamps it carries."""
    out = set()
    for h, m, s in STAMP.findall(chunk_text):
        sec = int(h) * 3600 + int(m) * 60 + int(s)
        out.add(bisect.bisect_right(turn_starts, sec) - 1)
    return out


def first_gold(ranked_ids, gold_ids):
    for i, cid in enumerate(ranked_ids):
        if cid in gold_ids:
            return i + 1
    return None


def metrics(ranks, deployed):
    n = len(ranks)
    res = {f"hit@{k}": sum(1 for r in ranks if r and r <= k) / n for k in (1, 5, 10)}
    res["mrr@10"] = sum(1.0 / r for r in ranks if r and r <= 10) / n
    res["deployed"] = sum(deployed) / n
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--qmsum", required=True, type=Path)
    ap.add_argument("--split", default="val", choices=["train", "val", "test"])
    ap.add_argument("--out", default="eval_results", type=Path)
    ap.add_argument("--no-analysis", action="store_true",
                    help="skip Meetly's analysis step (no titles/sections/summaries; routing is then off)")
    ap.add_argument("--meeting-weights", default="1", help="comma-separated MEETING_WEIGHT values to try")
    ap.add_argument("--reranker", default="none", choices=["none", "local", "cohere"])
    ap.add_argument("--skip-routing", action="store_true", help="leave out the meeting-routing variants")
    ap.add_argument("--limit", type=int, default=0, help="only the first N meetings (quick test)")
    args = ap.parse_args()

    out = args.out / args.split
    out.mkdir(parents=True, exist_ok=True)
    os.environ["DATA_DIR"] = str(out.resolve())          # keep the eval index away from real data
    sys.path.insert(0, os.getcwd())
    from app import config, index

    _embed, cache = index.embed, {}                       # each question is embedded once, not per variant
    def cached_embed(texts):
        if len(texts) == 1:
            if texts[0] not in cache:
                cache[texts[0]] = _embed(texts)[0]
            return [cache[texts[0]]]
        return _embed(texts)
    index.embed = cached_embed

    meetings, questions = load_meetings(args.qmsum, args.split)
    if args.limit:
        keep = set(sorted(meetings)[:args.limit])
        meetings = {k: v for k, v in meetings.items() if k in keep}
        questions = [q for q in questions if q["meeting"] in keep]
    if not args.no_analysis:
        add_analyses(meetings, args.out / "analyses")
    print(f"{args.split}: {len(meetings)} meetings, {len(questions)} questions")

    if index.db_path().exists():
        index.db_path().unlink()
    for mid, m in meetings.items():
        index.index_meeting(mid, m)
    con = index.connect()

    rows = con.execute("SELECT id, meeting_id, text FROM chunks").fetchall()
    turns_of = {r["id"]: (r["meeting_id"], chunk_turns(r["text"], meetings[r["meeting_id"]]["turn_starts"]))
                for r in rows}
    print(f"{len(rows)} passages indexed")

    weights = [float(w) for w in args.meeting_weights.split(",")]
    variants = [("original", dict(legacy_keywords=True, routing=False, reranker="none"), None),
                ("+ bm25 fix", dict(legacy_keywords=False, routing=False, reranker="none"), None)]
    if not args.no_analysis and not args.skip_routing:
        for w in weights:
            variants.append((f"+ routing (w={w:g})", dict(legacy_keywords=False, routing=True, reranker="none"), w))
    if args.reranker != "none":
        variants.append(("+ reranker, no routing", dict(legacy_keywords=False, routing=False, reranker=args.reranker), None))
        for w in (weights if not args.no_analysis and not args.skip_routing else []):
            variants.append((f"+ reranker (w={w:g})", dict(legacy_keywords=False, routing=True, reranker=args.reranker), w))

    all_ids, K = list(meetings), config.RETRIEVE_K
    gold_of = {}
    for q in questions:
        gold = {cid for cid, (mid, ts) in turns_of.items() if mid == q["meeting"] and ts & q["gold_turns"]}
        if gold:
            gold_of[q["id"]] = gold
    qs = [q for q in questions if q["id"] in gold_of]

    # QMSum keeps a copy of each meeting under its domain folder: Product (AMI design meetings, many
    # about the same product), Academic (ICSI research meetings), Committee (parliament committees)
    def domain_of(mid):
        for dom in ("Product", "Academic", "Committee"):
            if (args.qmsum / "data" / dom / args.split / f"{mid}.json").exists():
                return dom
        return "Other"
    domain = {mid: domain_of(mid) for mid in meetings}
    summary, per_q = {}, {q["id"]: {"id": q["id"], "meeting": q["meeting"], "domain": domain[q["meeting"]],
                                    "query": q["query"]} for q in qs}
    by_domain = {}
    for name, kw, w in variants:
        if w is not None:
            config.MEETING_WEIGHT = w
        ranks, deployed = [], []
        for q in qs:
            ranked = index.ranked_ids(con, q["query"], all_ids, **kw)
            r = first_gold(ranked, gold_of[q["id"]])
            ranks.append(r)
            widened = {row["id"] for row in index._widen(con, ranked[:K])}
            deployed.append(1 if widened & gold_of[q["id"]] else 0)
            per_q[q["id"]][name] = r
            # which meeting the top passage came from: tells "wrong meeting" apart from "wrong passage"
            if ranked:
                per_q[q["id"]][f"{name} | top meeting"] = turns_of[ranked[0]][0]
        summary[name] = metrics(ranks, deployed)
        for dom in sorted(set(domain.values())):
            idx = [i for i, q in enumerate(qs) if domain[q["meeting"]] == dom]
            if idx:
                by_domain.setdefault(dom, {})[name] = metrics([ranks[i] for i in idx], [deployed[i] for i in idx])
        print(f"  done: {name}")

    lines = [f"QMSum {args.split}: {len(meetings)} meetings, {len(rows)} passages, {len(qs)} questions, "
             f"searched across all meetings | embeddings {config.EMBED_MODEL}"
             + ("" if args.no_analysis else " | with Meetly analysis")
             + (f" | reranker {config.RERANK_MODEL if args.reranker == 'local' else args.reranker}"
                if args.reranker != "none" else ""), "",
             f"  {'variant':24} {'Hit@1':>7} {'Hit@5':>7} {'Hit@10':>7} {'MRR@10':>7} {'deployed':>9}"]
    for name, m in summary.items():
        lines.append(f"  {name:24} {m['hit@1']:7.1%} {m['hit@5']:7.1%} {m['hit@10']:7.1%} "
                     f"{m['mrr@10']:7.3f} {m['deployed']:9.1%}")
    lines.append(f"\n  deployed = a gold passage is among the top {K} passages + neighbours sent to the chat model")

    base = summary["original"]
    wrong_meeting = sum(1 for q in qs if per_q[q["id"]].get("original | top meeting") not in (None, q["meeting"]))
    lines.append(f"  original: top passage came from the WRONG meeting for {wrong_meeting / len(qs):.1%} of questions")
    lines.append("\n  By meeting type (questions still searched across ALL meetings):")
    for dom, res in by_domain.items():
        nq = sum(1 for q in qs if domain[q["meeting"]] == dom)
        nm = sum(1 for d in domain.values() if d == dom)
        wrong = sum(1 for q in qs if domain[q["meeting"]] == dom
                    and per_q[q["id"]].get("original | top meeting") not in (None, q["meeting"]))
        lines.append(f"\n  {dom}: {nm} meetings, {nq} questions | original: wrong meeting on top for {wrong / nq:.1%}")
        for name, m in res.items():
            lines.append(f"    {name:24} Hit@1 {m['hit@1']:6.1%}  Hit@5 {m['hit@5']:6.1%}  MRR {m['mrr@10']:.3f}"
                         f"  deployed {m['deployed']:6.1%}")
    report = "\n".join(lines)
    print("\n" + report)

    (out / "summary.txt").write_text(report, encoding="utf-8")
    (out / "summary.json").write_text(json.dumps({"overall": summary, "by_domain": by_domain}, indent=2),
                                      encoding="utf-8")
    fields = list(next(iter(per_q.values())).keys())
    for row in per_q.values():
        fields += [k for k in row if k not in fields]
    with open(out / "per_question.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(per_q.values())


if __name__ == "__main__":
    main()
