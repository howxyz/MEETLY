"""Meetly on ELITR-Bench: answer accuracy on real online project meetings.

ELITR-Bench (Thonet et al., COLING 2025) has 271 human-written questions with reference answers about
18 English project meetings from the ELITR Minuting Corpus (dev: 10 meetings / 141 questions,
test2: 8 meetings / 130 questions). Transcripts are manually corrected speech recognition, with
names replaced by [PERSONn].

Every meeting goes through Meetly's own pipeline (ai.analyze for the summary, index.index_meeting for
search), then each question is answered through Meetly's own prompts:
  - single : the one-meeting chat (ai.build_prompt with that meeting: full transcript + analysis).
             This is the paper's setting: one meeting, one question.
  - rag    : the all-meetings chat (ai.build_search_prompt over all 18 meetings, retrieval always on).
             The question is prefixed with the meeting's title, as a user would say which meeting.

Answers are scored 1-10 with ELITR-Bench's own judge prompt and rubric (eval/eval_gpt.py in their
repo). The paper's judge was gpt-4-0613; here it is --judge-model, so compare with care.

Usage (from the Meetly repo root, OPENAI_API_KEY set, SEARCH_MIN_CHARS=0):
    python elitr_eval.py --bench ../ELITR-Bench/data --corpus ../ELITR-minuting-corpus --out elitr_results
"""
import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORDS_PER_SEC = 2.5      # the transcripts have no timestamps; each turn gets one from its position
SPLITS = ("dev", "test2")


def judge_prompt(question, response, reference):
    """ELITR-Bench's English judge prompt, verbatim (utils/common.py, format_gpt_eval_prompt)."""
    return (f"### Task description:\n"
            f"You are provided below with a question, a response to evaluate, a reference answer that gets the maximum score of 10, and a score rubric representing evaluation criteria.\n"
            f"1. Write a detailed feedback that assess the quality of the response strictly based on the given score rubric, not evaluating in general.\n"
            f"2. After writing a feedback, write a score that is an integer between 1 and 10. You should refer to the score rubric.\n"
            f"3. The output format should first include the feedback and then indicate the integer score in \\boxed{{}}.\n"
            f"4. Please do not generate any other opening, closing, and explanations.\n\n"
            f"### Question:\n{question}\n\n"
            f"### Response to evaluate:\n{response}\n\n"
            f"### Reference answer (score 10):\n{reference}\n\n"
            f"### Score rubric:\n"
            f"[Does the response to evaluate correctly address the given question based on the elements provided by the reference answer? "
            f"The response should include the elements of the reference answer and should also avoid adding unnecessary elements or being too verbose.]\n"
            f"Score 1: The response to evaluate is incorrect and misses all the elements of the reference answer.\n"
            f"Score 2: The response to evaluate indicates insufficient knowledge to answer the question even though the reference answer states otherwise.\n"
            f"Score 3-4: The response to evaluate contains some elements vaguely related to the reference answer.\n"
            f"Score 5-6: The response to evaluate is partially correct and/or covers only a part of the reference answer.\n"
            f"Score 7-8: The response to evaluate contains most of the reference answer but delivers it in an indirect and/or overly verbose way.\n"
            f"Score 9: The response to evaluate includes the reference answer but it is more verbose and adds unnecessary elements.\n"
            f"Score 10: The response to evaluate is essentially equivalent to the reference answer.\n\n"
            f"### Feedback:\n")


SPEAKER = re.compile(r"^\((PERSON\d+|[A-Z][A-Za-z0-9 ]*)\)\s*(.*)$")


def to_meetly_transcript(raw: str):
    """ELITR lines '(PERSON3) text' (+ continuation lines) -> '[HH:MM:SS] PERSON3: text' turns."""
    turns = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        m = SPEAKER.match(line)
        if m:
            turns.append([m.group(1), m.group(2)])
        elif turns:
            turns[-1][1] += " " + line
        else:
            turns.append(["Speaker", line])
    out, t = [], 0.0
    for spk, text in turns:
        text = " ".join(text.split())
        if not text:
            continue
        out.append(f"[{int(t) // 3600:02d}:{int(t) % 3600 // 60:02d}:{int(t) % 60:02d}] {spk}: {text}")
        t += max(1.0, len(text.split()) / WORDS_PER_SEC)
    return "\n".join(out), int(t)


def load(bench: Path, corpus: Path):
    meetings, questions = {}, []
    for split in SPLITS:
        d = json.loads((bench / f"elitr-bench-qa_{split}.json").read_text(encoding="utf-8"))
        for mt in d["meetings"]:
            mid = mt["id"]
            folder = corpus / "elitr-minuting-corpus-en" / split / mid
            raw = next(folder.glob("transcript_MAN*.txt")).read_text(encoding="utf-8")
            transcript, dur = to_meetly_transcript(raw)
            meetings[mid] = {"id": mid, "title": mid, "date": "", "created_at": "2026-01-01T00:00:00",
                             "transcript": transcript, "duration_sec": dur, "status": "done",
                             "analysis": None, "summary_md": "", "split": split}
            for q in mt["questions"]:
                questions.append({"id": f"{mid}#{q['id']}", "meeting": mid, "split": split,
                                  "type": q.get("question-type"), "question": q["question"].strip(),
                                  "reference": q["groundtruth-answer"].strip()})
    return meetings, questions


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bench", required=True, type=Path, help="ELITR-Bench data folder (unzipped data.zip)")
    ap.add_argument("--corpus", required=True, type=Path, help="unzipped ELITR-minuting-corpus folder")
    ap.add_argument("--out", default="elitr_results", type=Path)
    ap.add_argument("--modes", default="single,rag")
    ap.add_argument("--judge-model", default=None, help="default: the app's CHAT_MODEL")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--limit", type=int, default=0, help="only the first N questions (quick test)")
    args = ap.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    os.environ["DATA_DIR"] = str((args.out / "index").resolve())
    os.environ.setdefault("SEARCH_MIN_CHARS", "0")
    sys.path.insert(0, os.getcwd())
    from app import ai, config, index
    from app.report import build_markdown
    judge_model = args.judge_model or config.CHAT_MODEL
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]

    meetings, questions = load(args.bench, args.corpus)
    if args.limit:
        questions = questions[:args.limit]
    print(f"{len(meetings)} meetings, {len(questions)} questions, modes: {', '.join(modes)}")

    # 1. Meetly's analysis (title, summary, sections) for every meeting - cached, runs once
    cache = args.out / "analyses"
    cache.mkdir(exist_ok=True)

    def analyse(mid):
        f = cache / f"{mid}.json"
        if not f.exists():
            a = ai.analyze(meetings[mid]["transcript"], log=lambda s: None)
            f.write_text(json.dumps(a.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8")
        return mid, json.loads(f.read_text(encoding="utf-8"))

    with ThreadPoolExecutor(4) as pool:
        for mid, a in pool.map(analyse, list(meetings)):
            m = meetings[mid]
            m["analysis"], m["summary_md"] = a, build_markdown(a)
            m["title"] = f'{a.get("title") or mid} ({mid})'
    print("analysis done")

    # 2. index every meeting for the all-meetings chat
    if "rag" in modes:
        if index.db_path().exists():
            index.db_path().unlink()
        for mid, m in meetings.items():
            index.index_meeting(mid, m)
        print("index built")
    all_meetings = list(meetings.values())

    client = ai._openai().with_options(max_retries=12)   # backs off on 429 rate limits

    def ask(system, question):
        r = client.responses.create(model=config.CHAT_MODEL, instructions=system,
                                    input=[{"role": "user", "content": question}])
        return (r.output_text or "").strip(), getattr(r.usage, "input_tokens", None)

    def score(question, response, reference):
        r = client.responses.create(model=judge_model, input=judge_prompt(question, response, reference))
        m = re.search(r"\\boxed\{(\d+)\}", r.output_text or "")
        return int(m.group(1)) if m else None, (r.output_text or "").strip()

    done_dir = args.out / "answers"          # one file per answered question: a rerun skips them
    done_dir.mkdir(exist_ok=True)

    def run(q):
        f = done_dir / (re.sub(r"[^\w.-]", "_", q["id"]) + ".json")
        if f.exists():
            row = json.loads(f.read_text(encoding="utf-8"))
            if all(row.get(f"{m}_score") is not None for m in modes):
                return row
        row = _run(q)
        f.write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")
        return row

    def _run(q):
        row = dict(q)
        m = meetings[q["meeting"]]
        for mode in modes:
            if mode == "single":
                system, asked = ai.build_prompt([m]), q["question"]
            else:
                asked = f'In the meeting "{m["title"]}": {q["question"]}'
                system = ai.build_search_prompt(all_meetings, asked)
                if system is None:
                    raise SystemExit("search is off: set SEARCH_MIN_CHARS=0")
            answer, tokens = ask(system, asked)
            s, feedback = score(q["question"], answer, q["reference"])
            row.update({f"{mode}_answer": answer, f"{mode}_tokens": tokens,
                        f"{mode}_score": s, f"{mode}_feedback": feedback})
        return row

    started = time.time()
    count = {"n": 0}

    def progress(q):
        row = run(q)
        count["n"] += 1
        if count["n"] % 20 == 0:
            print(f"  {count['n']}/{len(questions)} questions", flush=True)
        return row

    with ThreadPoolExecutor(args.workers) as pool:
        rows = list(pool.map(progress, questions))
    (args.out / "results.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")

    def stats(rs, mode):
        s = [r[f"{mode}_score"] for r in rs if r.get(f"{mode}_score") is not None]
        t = [r[f"{mode}_tokens"] for r in rs if r.get(f"{mode}_tokens")]
        if not s:
            return None
        return {"n": len(s), "mean": sum(s) / len(s), "ge8": sum(x >= 8 for x in s) / len(s),
                "le2": sum(x <= 2 for x in s) / len(s), "tokens": sum(t) / len(t) if t else 0}

    summary = {}
    lines = [f"Meetly on ELITR-Bench (QA, single-turn) | chat: {config.CHAT_MODEL} | judge: {judge_model} "
             f"| {time.time() - started:.0f}s", "",
             f"  {'split':6} {'mode':7} {'n':>4} {'mean /10':>9} {'score>=8':>9} {'score<=2':>9} {'avg tokens':>11}"]
    for split in SPLITS + ("all",):
        rs = [r for r in rows if split == "all" or r["split"] == split]
        for mode in modes:
            st = stats(rs, mode)
            if st:
                summary[f"{split}|{mode}"] = st
                lines.append(f"  {split:6} {mode:7} {st['n']:4d} {st['mean']:9.2f} {st['ge8']:9.1%} "
                             f"{st['le2']:9.1%} {st['tokens']:11,.0f}")
    lines += ["", "  score>=8: answer contains most or all of the reference answer (rubric scores 8-10)",
              "  score<=2: wrong, or says it cannot find an answer that the reference has"]
    report = "\n".join(lines)
    print("\n" + report)
    (args.out / "summary.txt").write_text(report, encoding="utf-8")
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
