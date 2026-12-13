# Retrieval evaluation results

How well Meetly's cross-meeting chat finds the right passage, measured on a public benchmark and on
real recordings. All runs use the app's own code (`app/index.py`, `app/ai.py`), not a re-implementation.

Only the **"all meetings"** chat uses retrieval. A single meeting's chat sends the whole transcript to the
model, so it is not part of these numbers.

---

## 1. QMSum benchmark

**Data:** [QMSum](https://github.com/Yale-LILY/QMSum) (Zhong et al., NAACL 2021): real meeting transcripts
(AMI product-design meetings, ICSI research meetings, parliamentary committees) with human-written
questions. For each "specific" question the annotators marked the transcript turns that hold the answer;
every passage containing one of those turns counts as a gold passage.

**Setup:** every question is searched across **all meetings of the split at once**, as the all-meetings
chat does. Embeddings: `text-embedding-3-small`.

**Metrics**
- **Hit@k**: share of questions with a gold passage in the top k results.
- **MRR@10**: mean reciprocal rank of the first gold passage (0 if it is not in the top 10).
- **Deployed**: share of questions where a gold passage is among what the chat model actually receives
  (top `RETRIEVE_K` = 14 passages plus their neighbours).

### 1a. Embeddings vs keyword search vs hybrid (test split)

35 meetings, 1,801 passages, 244 questions. Meetings indexed from their transcripts only (no analysis).

| Method | Hit@1 | Hit@5 | Hit@10 | MRR@10 |
|---|---|---|---|---|
| Embeddings only | 34.4% | 57.8% | 68.9% | 0.448 |
| BM25 only | 34.8% | 55.7% | 65.6% | 0.438 |
| **Hybrid (RRF)** | **40.6%** | **62.7%** | **70.9%** | **0.500** |

Deployed (hybrid, top 14 + neighbours): **78.3%**.

Hybrid retrieval beats either method alone on every metric.

### 1b. Improvements, one at a time

Meetings indexed with Meetly's own analysis step (title, sections, summary), as in the app.
**Settings were chosen on the val split; the test split was run once with them.**

**Val split** (35 meetings, 1,793 passages, 237 questions)

| Variant | Hit@1 | Hit@5 | Hit@10 | MRR@10 | Deployed |
|---|---|---|---|---|---|
| original | 35.4% | 56.1% | 69.6% | 0.449 | 76.8% |
| + BM25 query fix | 36.3% | 57.4% | 69.2% | 0.458 | 76.8% |
| + meeting routing (w=0.5) | 33.8% | 56.1% | 69.2% | 0.441 | 75.1% |
| + meeting routing (w=1) | 32.5% | 55.7% | 66.7% | 0.422 | 74.7% |
| + meeting routing (w=2) | 30.8% | 52.3% | 64.1% | 0.397 | 73.4% |
| + reranker, no routing | 41.8% | 61.6% | 72.2% | 0.508 | 78.1% |
| + reranker (w=0.5) | 41.8% | 62.4% | 72.2% | 0.509 | 78.1% |
| + reranker (w=1) | 41.8% | 63.7% | 71.3% | 0.510 | 76.4% |
| + reranker (w=2) | 41.4% | 64.1% | 71.7% | 0.508 | 75.9% |

Chosen from val: **BM25 fix + reranker, no routing**. Routing hurt on its own, and with the reranker
it changed MRR by 0.002, which is noise.

**Test split** (35 meetings, 1,801 passages, 244 questions)

| Variant | Hit@1 | Hit@5 | Hit@10 | MRR@10 | Deployed |
|---|---|---|---|---|---|
| original | 41.8% | 65.2% | 73.0% | 0.515 | 79.9% |
| + BM25 query fix | 41.4% | 65.2% | 73.0% | 0.519 | 79.1% |
| + meeting routing (w=1) | 38.1% | 62.3% | 71.3% | 0.480 | 76.6% |
| **+ reranker, no routing** | **48.0%** | **73.0%** | **81.1%** | **0.578** | **84.4%** |
| + reranker (w=1) | 47.5% | 71.7% | 78.7% | 0.574 | 82.0% |

Reranker: `BAAI/bge-reranker-v2-m3` (multilingual cross-encoder), re-scoring the top 40 fused passages.

### What the numbers say

- **Reranker: clear gain.** +6.2 points Hit@1 on test (+6.4 on val), MRR 0.515 → 0.578, and the answer
  passage reaches the model for 84.4% of questions instead of 79.9%.
- **BM25 query fix: neutral.** Small gain on val, none on test.
- **Meeting routing (summary-based): rejected.** Lower on every split. Summaries of similar meetings
  look alike, so they do not tell those meetings apart.
- **The main remaining error is choosing the wrong meeting.** With the original pipeline the top passage
  came from a different meeting than the question's for 46.8% (val) and 41.0% (test) of questions.
  More than half of the test meetings are AMI design meetings about the same product, with the same
  speaker roles, so many questions are ambiguous across meetings.

### Method notes and limits

- QMSum transcripts have no timestamps. Each turn gets one from its position (about 2.5 words per
  second) so that Meetly's chunker can run unchanged; gold passages are found from those timestamps.
- Some gold spans are long (over 100 turns), which makes Hit@k easier than a single-fact lookup.
- QMSum questions were written for query-focused summarisation, so many ask "what did the group discuss
  about X" rather than for a single fact.
- English only, human-written transcripts (no speech-recognition errors).

---

## 2. End-to-end test on real recordings

**Data:** 3 real public recordings processed by Meetly (a European Parliament voting session, a press
conference in Vilnius, a monetary dialogue with the ECB president), 23 passages in total. The speech is in
**English, French, Lithuanian, Polish and Italian**.

**Setup:** the deployed app's "all meetings" chat, with retrieval forced on and limited to the **top 3
passages** (`RETRIEVE_K=3`, about 4 of 23 passages reach the model), so that retrieval has to choose.
20 questions, each in a new chat, graded by hand against the transcripts.

| Type | Questions | Fully correct | Partial | Hallucinated |
|---|---|---|---|---|
| Single-meeting facts | 9 | 9 | 0 | 0 |
| Answer spoken in another language (FR, LT, PL) or asked in Arabic | 5 | 4 | 1 | 0 |
| Across meetings | 2 | 0 | 2 | 0 |
| Trick questions (not in the recordings, false premise) | 3 | 3 | 0 | 0 |
| Follow-up in the same chat | 1 | 1 | 0 | 0 |
| **Total** | **20** | **17** | **3** | **0** |

- **No hallucinations**, including a false-premise question that the chat corrected.
- **Misses:** a passage spoken in Polish was not retrieved (twice), and with only 3 passages the
  across-meeting questions lost minor mentions in a third meeting.
- This is a small, hand-graded test on a tiny corpus. It complements the QMSum numbers; it does not
  replace them.

---

## 3. What runs in production

| Setting | Value | Why |
|---|---|---|
| `SEARCH_MIN_CHARS` | `0` on the live server (code default `500000`) | retrieval always on in the all-meetings chat |
| `RETRIEVE_K` | `14` | favours not missing the answer; about 12K tokens per question |
| `RERANKER` | `none` | built and measured (+6 Hit@1), but per-account data is still small: retrieval already sends nearly every passage, and a cross-encoder adds 1-3 s per question on a CPU-only server. Turn on (`local` on a GPU, or `cohere`) when accounts grow |
| `MEETING_ROUTING` | `0` | lowered accuracy on QMSum |
| `CONDENSE_QUERY` | `1` | follow-ups ("and when is she leaving?") are rewritten into a standalone question before searching. Not measurable on QMSum (single-turn questions); checked directly: "and when is she leaving?" → "When is Christine Lagarde leaving her role as president of the European Central Bank?" |

## Reproduce

```bash
git clone https://github.com/Yale-LILY/QMSum ../QMSum
pip install -r requirements.txt -r requirements-rerank.txt
export OPENAI_API_KEY=...
python retrieval_eval.py --qmsum ../QMSum --split val  --meeting-weights 0.5,1,2 --reranker local
python retrieval_eval.py --qmsum ../QMSum --split test --meeting-weights 1        --reranker local
```
