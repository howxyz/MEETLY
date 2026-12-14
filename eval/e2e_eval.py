"""End-to-end test of Meetly's "all meetings" chat on real recordings (AMI ES2004a-d).

The four AMI recordings were uploaded to Meetly like any user's meetings: Gemini transcribed them,
Meetly analysed and indexed them. This script asks the chat the human-written QMSum questions for
those meetings and compares each answer with QMSum's reference answer.

Every question is answered twice, through Meetly's own prompt builders:
  - rag  : ai.build_search_prompt (retrieved passages + every meeting's summary)
  - full : ai.build_prompt       (every transcript packed in, no retrieval)
so the two can be compared on accuracy and on the tokens they send.

A judge model grades each answer against the reference: correct / partial / incorrect, and flags
claims that are neither in the reference nor plausible from the meeting (hallucinations).

Run inside the app container (OPENAI_API_KEY is already set there), from the server:
    sudo docker compose -f aws/docker-compose.yml exec -T app python - --email you@example.com < eval/e2e_eval.py
"""
import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

sys.path.insert(0, os.getcwd())          # run from the repo root, or inside the container (/srv)
from app import ai, config               # noqa: E402
from app.store import get_store          # noqa: E402

QMSUM = "https://raw.githubusercontent.com/Yale-LILY/QMSum/main/data/ALL/test/{}.json"
AMI_IDS = ["ES2004a", "ES2004b", "ES2004c", "ES2004d"]

JUDGE_PROMPT = """You grade a meeting assistant's answer against a reference answer written by a human
who read the meeting transcript.

Grade:
- "correct": covers the main points of the reference and contradicts none of them.
- "partial": gets some of the main points, or is right but clearly incomplete.
- "incorrect": misses the main points, answers something else, or contradicts the reference.

Also set "hallucination": true if the answer states specific facts (numbers, decisions, who said what)
that contradict the reference. Do NOT count extra detail that the reference simply does not mention.
Speaker names may differ (the assistant may use names or "Speaker 1" where the reference uses roles
such as Project Manager or Marketing); do not penalise that alone.

Reply with JSON only: {"verdict": "correct|partial|incorrect", "hallucination": true|false, "reason": "<one sentence>"}"""


def ask(system: str, question: str):
    r = ai._openai().responses.create(model=config.CHAT_MODEL, instructions=system,
                                      input=[{"role": "user", "content": question}])
    return (r.output_text or "").strip(), getattr(r.usage, "input_tokens", None)


def judge(question: str, reference: str, answer: str) -> dict:
    r = ai._openai().responses.create(
        model=config.CHAT_MODEL, instructions=JUDGE_PROMPT,
        input=f"QUESTION:\n{question}\n\nREFERENCE ANSWER:\n{reference}\n\nASSISTANT ANSWER:\n{answer}")
    m = re.search(r"\{.*\}", r.output_text or "", re.S)
    try:
        return json.loads(m.group(0))
    except Exception:
        return {"verdict": "error", "hallucination": False, "reason": (r.output_text or "")[:200]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", required=True, help="the account the AMI recordings were uploaded to")
    ap.add_argument("--out", default=str(config.DATA_DIR / "eval_e2e"))
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    meetings = [m for m in get_store().list_for(args.email.lower()) if m.get("status") == "done"]
    by_ami = {}
    for ami in AMI_IDS:
        hits = [m for m in meetings if ami in (m.get("title") or "")]
        if not hits:
            sys.exit(f"{ami} not found among {args.email}'s finished meetings")
        by_ami[ami] = hits[0]
    print(f"{len(meetings)} finished meetings in the account; testing {', '.join(AMI_IDS)}")

    questions = []
    for ami in AMI_IDS:
        d = httpx.get(QMSUM.format(ami), timeout=60).json()
        title = by_ami[ami].get("title")
        for i, q in enumerate(d["specific_query_list"]):
            # QMSum questions never name their meeting ("...in the last meeting?"). In the all-meetings
            # chat a real user would say which one, so the meeting is named, the same way for both modes.
            questions.append({"id": f"{ami}#{i}", "meeting": ami,
                              "question": f'In the meeting "{title}": {q["query"]}',
                              "reference": q["answer"]})
    print(f"{len(questions)} questions")

    full_prompt = ai.build_prompt(meetings)

    def run(q):
        row = dict(q)
        rag_prompt = ai.build_search_prompt(meetings, q["question"])
        if rag_prompt is None:
            raise SystemExit("search is off (build_search_prompt returned None): set SEARCH_MIN_CHARS=0")
        for mode, system in (("rag", rag_prompt), ("full", full_prompt)):
            answer, tokens = ask(system, q["question"])
            row[f"{mode}_answer"], row[f"{mode}_tokens"] = answer, tokens
            row[f"{mode}_grade"] = judge(q["question"], q["reference"], answer)
        return row

    started = time.time()
    with ThreadPoolExecutor(args.workers) as pool:
        rows = list(pool.map(run, questions))
    (out / "results.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")

    lines = [f"Meetly end-to-end test: {len(rows)} QMSum questions on AMI {', '.join(AMI_IDS)}, "
             f"searched across all {len(meetings)} meetings in the account | chat + judge: {config.CHAT_MODEL} | "
             f"{time.time() - started:.0f}s", "",
             f"  {'mode':5} {'correct':>8} {'partial':>8} {'incorrect':>10} {'halluc.':>8} {'avg input tokens':>17}"]
    for mode in ("rag", "full"):
        g = [r[f"{mode}_grade"] for r in rows]
        n = len(g)
        c = sum(x.get("verdict") == "correct" for x in g)
        p = sum(x.get("verdict") == "partial" for x in g)
        w = sum(x.get("verdict") == "incorrect" for x in g)
        h = sum(bool(x.get("hallucination")) for x in g)
        toks = [r[f"{mode}_tokens"] for r in rows if r[f"{mode}_tokens"]]
        avg = sum(toks) / len(toks) if toks else 0
        lines.append(f"  {mode:5} {c / n:8.1%} {p / n:8.1%} {w / n:10.1%} {h:8d} {avg:17,.0f}")
    report = "\n".join(lines)
    print("\n" + report)
    (out / "summary.txt").write_text(report, encoding="utf-8")
    print(f"\nsaved: {out}/results.json and summary.txt")


if __name__ == "__main__":
    main()
