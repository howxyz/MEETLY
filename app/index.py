"""Cross-meeting search index: chunk transcripts, embed them, search them.

Why this exists
---------------
The "all meetings" chat used to pack every transcript into the model's context and silently stop
when it filled up, so the oldest meetings were dropped without anyone being told. This module lets
that chat retrieve only the passages a question needs, from ALL meetings, at a fraction of the cost.

Deliberately isolated
---------------------
Nothing here is needed for a meeting to be transcribed, summarized, emailed or chatted about. If
the index is missing, empty or broken, Meetly keeps working: the "all meetings" chat falls back to
packing summaries + transcripts as before (see ai.build_prompt).

Storage
-------
One SQLite file on the same data volume as the meetings (DATA_DIR/index.db):
  - chunks      : the passages plus their meeting, speaker, timestamp and section
  - chunks_fts  : FTS5 full-text index (built into SQLite) for names, numbers and exact terms
  - vectors     : the embedding of each chunk, float32, L2-normalized
  - meeting_vectors : the embedding of each meeting's "card" (title + summary), for meeting routing

Search is hybrid: semantic (embeddings) + keyword (FTS5) + meeting routing (which meetings' summaries
are closest to the question), merged with Reciprocal Rank Fusion, optionally re-scored by a reranker,
then each hit is widened with its neighbouring passages. Similarity is an exact brute-force dot product
over the candidate meetings' vectors - at this scale (tens of thousands of chunks) that is a few
milliseconds and avoids an approximate-nearest-neighbour index that would only add moving parts.
"""
import math
import re
import sqlite3
import struct
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from . import config
from .ai import repair_times

# --- chunking ---
TARGET_CHARS = 1200      # ~300 tokens: big enough to hold an exchange, small enough to be specific
MAX_CHARS = 2000         # hard ceiling for one chunk
OVERLAP_TURNS = 1        # repeat the last speaker turn in the next chunk so answers are not cut in half

# --- search ---
RRF_K = 60               # standard Reciprocal Rank Fusion constant
CANDIDATES = 40           # how many to pull from each search before fusing

_STAMP = re.compile(r"\[\s*(\d{1,2}):(\d{2}):(\d{2})\s*\]")
_SENTENCE_END = re.compile(r"(?<=[.!?؟۔])\s+|(?<=[\n])")   # split points inside one long turn
_SPEAKER = re.compile(r"([^\n:]{1,60}?)\s*:\s*(.*)", re.S)
_RANGE = re.compile(r"(\d{1,2}:\d{2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2}:\d{2})")
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _secs(stamp: str) -> int:
    h, m, s = (int(x) for x in stamp.split(":"))
    return h * 3600 + m * 60 + s


# ============================================================
# Chunking
# ============================================================

# Words that start a line followed by a colon but are not a person.
_NOT_NAMES = {
    "note", "notes", "decision", "decisions", "action", "actions", "summary", "agenda", "topic",
    "update", "warning", "important", "reminder", "question", "answer", "speaker", "attendees",
    "ملاحظة", "ملاحظات", "قرار", "قرارات", "مهمة", "مهام", "ملخص", "تنبيه", "سؤال", "جواب", "موضوع",
}


def _looks_like_speaker(name: str) -> bool:
    """Guard against turning 'Note: ...' or 'قرار: ...' into a speaker name."""
    name = name.strip()
    if not name or len(name) > 60 or any(ch.isdigit() for ch in name):
        return False
    if name[-1] in ".!?،؟":
        return False
    words = name.split()
    if not 1 <= len(words) <= 4:
        return False
    return name.lower().strip("ـ") not in _NOT_NAMES


def _turns(transcript: str) -> List[dict]:
    """Split a transcript into speaker turns using the [HH:MM:SS] stamps the transcriber writes."""
    marks = list(_STAMP.finditer(transcript))
    if not marks:
        text = transcript.strip()
        return [{"start": 0, "speaker": None, "text": text}] if text else []

    turns = []
    for i, mk in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(transcript)
        body = transcript[mk.end():end].strip()
        speaker = None
        m = _SPEAKER.match(body)
        if m and _looks_like_speaker(m[1]):
            speaker, body = m[1].strip(), m[2].strip()
        if body:
            turns.append({"start": _secs(f"{mk[1]}:{mk[2]}:{mk[3]}"), "speaker": speaker, "text": body})
    return turns


def _sections(analysis: Optional[dict]) -> List[Tuple[int, int, str]]:
    """(start, end, title) for each analysed section that carries a real time range."""
    out = []
    for s in (analysis or {}).get("sections") or []:
        m = _RANGE.search(s.get("time_range") or "")
        if m:
            out.append((_secs(m[1]), _secs(m[2]), s.get("section_title") or ""))
    return sorted(out)


def _section_at(sections: Sequence[Tuple[int, int, str]], when: int) -> Optional[str]:
    for start, end, title in sections:
        if start <= when <= end:
            return title
    return None


def _split_long_turn(turn: dict, next_start: Optional[int]) -> List[dict]:
    """One speaker talking without a break has no boundary to cut on, so cut on sentences.

    A monologue - a demo, a presentation, a training session - can run for an hour as a single
    turn. Left whole it would become one enormous passage and retrieval over it would be
    meaningless. The pieces get their time interpolated across the turn (people speak at a fairly
    steady pace, the same assumption _spread_times already makes) and are marked approximate, so
    the chatbot can say "around 00:12:00" instead of citing a time it does not really know.
    """
    text = turn["text"]
    if len(text) <= MAX_CHARS:
        return [turn]

    pieces, buf = [], ""
    for part in _SENTENCE_END.split(text):
        if not part:
            continue
        if buf and len(buf) + len(part) > TARGET_CHARS:
            pieces.append(buf.strip())
            buf = ""
        buf += part if buf else part.lstrip()
        while len(buf) > MAX_CHARS:          # one sentence longer than the ceiling: hard cut
            pieces.append(buf[:MAX_CHARS].strip())
            buf = buf[MAX_CHARS:]
    if buf.strip():
        pieces.append(buf.strip())
    if len(pieces) <= 1:
        return [turn]

    span = max((next_start if next_start is not None else turn["start"] + len(text) // 15)
               - turn["start"], len(pieces))
    out = []
    for i, piece in enumerate(pieces):
        out.append({"start": turn["start"] + span * i // len(pieces),
                    "speaker": turn["speaker"], "text": piece, "approx": i > 0})
    return out


def chunk_transcript(transcript: str, duration: Optional[float] = None,
                     analysis: Optional[dict] = None) -> List[dict]:
    """Cut a transcript into passages, on speaker boundaries where there are any.

    Each passage knows its start time, who spoke in it, and which analysed section it falls in -
    all of which the retrieval step cites back to the user. A turn too long to be a passage on its
    own is cut on sentence boundaries; never mid-sentence unless a single sentence is enormous.
    """
    raw = _turns(repair_times(transcript or "", duration))
    if not raw:
        return []

    turns: List[dict] = []
    for i, t in enumerate(raw):
        nxt = raw[i + 1]["start"] if i + 1 < len(raw) else (int(duration) if duration else None)
        turns.extend(_split_long_turn(t, nxt))
    sections = _sections(analysis)

    chunks: List[dict] = []
    buf: List[dict] = []

    def flush():
        if not buf:
            return
        start = buf[0]["start"]
        speakers = list(dict.fromkeys(t["speaker"] for t in buf if t["speaker"]))
        def line(t):
            stamp = ("~" if t.get("approx") else "") + hms(t["start"])
            return f"[{stamp}] {t['speaker']}: {t['text']}" if t["speaker"] else f"[{stamp}] {t['text']}"

        body = "\n".join(line(t) for t in buf)
        chunks.append({
            "chunk_index": len(chunks),
            "start_sec": start,
            "start_ts": hms(start),
            "end_ts": hms(buf[-1]["start"]),
            "speakers": ", ".join(speakers),
            "section_title": _section_at(sections, start) or "",
            "approx": int(any(t.get("approx") for t in buf)),
            "text": body,
        })

    def weight(items):
        return sum(len(t["text"]) + 20 for t in items)

    size = 0
    for turn in turns:
        piece = len(turn["text"]) + 20
        if buf and (size + piece > MAX_CHARS or size >= TARGET_CHARS):
            flush()
            keep = buf[-OVERLAP_TURNS:] if OVERLAP_TURNS else []
            # carry the overlap only when it still leaves room: with long turns it would push the
            # next chunk straight past the ceiling, and widening already restores the continuity
            if weight(keep) + piece > MAX_CHARS:
                keep = []
            buf, size = keep, weight(keep)
        buf.append(turn)
        size += piece
    flush()
    return chunks


def embed_text(meeting: dict, chunk: dict) -> str:
    """What actually gets embedded: the passage plus the context that makes it findable.

    Putting the meeting title, date and section into the embedded string is what lets a question
    like "what changed about the budget in November" rank the right meeting's passages first.
    """
    bits = [f'Meeting: "{meeting.get("title", "")}" ({meeting.get("date") or (meeting.get("created_at") or "")[:10]})']
    if chunk.get("section_title"):
        bits.append(f"Section: {chunk['section_title']}")
    if chunk.get("speakers"):
        bits.append(f"Speakers: {chunk['speakers']}")
    bits.append(f"At {chunk['start_ts']}")
    return "\n".join(bits) + "\n\n" + chunk["text"]


CARD_MAX_CHARS = 6000     # a meeting's card: enough for the summary, well inside the embedding limit


def meeting_card(meeting: dict) -> str:
    """What a whole meeting is about, for meeting routing: title, date, summary, agenda, sections.

    Built from the structured analysis when there is one (it is cleaner than the rendered markdown),
    otherwise from summary_md. Empty when the meeting has neither, and then it simply gets no vote.
    """
    a = meeting.get("analysis") or {}
    title = meeting.get("title") or a.get("title") or ""
    date = meeting.get("date") or (meeting.get("created_at") or "")[:10]
    parts = [f'Meeting: "{title}" ({date})']
    if a:
        if a.get("meeting_purpose"):
            parts.append(f"Purpose: {a['meeting_purpose']}")
        if a.get("executive_summary"):
            parts.append(f"Summary: {a['executive_summary']}")
        if a.get("agenda"):
            parts.append("Topics: " + "; ".join(a["agenda"]))
        titles = [s.get("section_title") for s in a.get("sections") or [] if s.get("section_title")]
        if titles:
            parts.append("Sections: " + "; ".join(titles))
        names = [p.get("name") for p in a.get("participants") or [] if isinstance(p, dict) and p.get("name")]
        if names:
            parts.append("Participants: " + ", ".join(names))
    elif (meeting.get("summary_md") or "").strip():
        parts.append(meeting["summary_md"].strip())
    else:
        return ""
    return "\n".join(parts)[:CARD_MAX_CHARS]


# ============================================================
# Embeddings
# ============================================================

def _pack(vec: Sequence[float]) -> bytes:
    """float32 bytes, L2-normalized so cosine similarity is a plain dot product."""
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return struct.pack(f"{len(vec)}f", *(v / norm for v in vec))


def embed(texts: List[str]) -> List[bytes]:
    from openai import OpenAI
    client = OpenAI(api_key=config.OPENAI_API_KEY(), max_retries=8)
    out: List[bytes] = []
    for i in range(0, len(texts), config.EMBED_BATCH):
        batch = texts[i:i + config.EMBED_BATCH]
        r = client.embeddings.create(model=config.EMBED_MODEL, input=batch)
        out.extend(_pack(d.embedding) for d in sorted(r.data, key=lambda d: d.index))
    return out


# ============================================================
# The SQLite index
# ============================================================

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
    id            INTEGER PRIMARY KEY,
    meeting_id    TEXT NOT NULL,
    title         TEXT,
    date          TEXT,
    chunk_index   INTEGER,
    start_sec     INTEGER,
    start_ts      TEXT,
    end_ts        TEXT,
    speakers      TEXT,
    section_title TEXT,
    approx        INTEGER DEFAULT 0,   -- 1 = start_ts is interpolated inside a long monologue
    text          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_by_meeting ON chunks(meeting_id, chunk_index);

CREATE TABLE IF NOT EXISTS vectors (
    chunk_id  INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
    embedding BLOB NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
    USING fts5(text, speakers, section_title, tokenize='unicode61 remove_diacritics 2');

CREATE TABLE IF NOT EXISTS meeting_vectors (
    meeting_id TEXT PRIMARY KEY,
    embedding  BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS indexed_meetings (
    meeting_id TEXT PRIMARY KEY,
    chunks     INTEGER,
    model      TEXT,
    updated_at TEXT
);
"""


# Columns added after an index may already exist on disk. CREATE TABLE IF NOT EXISTS will not add
# them to a table that is already there, so they are applied once, on open. Keep appending here
# rather than editing SCHEMA alone, or a running install breaks on the next insert.
ADDED_COLUMNS = {"approx": "INTEGER DEFAULT 0"}


def _migrate(con: sqlite3.Connection):
    have = {r[1] for r in con.execute("PRAGMA table_info(chunks)")}
    for name, ddl in ADDED_COLUMNS.items():
        if name not in have:
            con.execute(f"ALTER TABLE chunks ADD COLUMN {name} {ddl}")
    con.commit()


def db_path():
    return config.DATA_DIR / "index.db"


def connect() -> sqlite3.Connection:
    db_path().parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path(), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


def remove_meeting(meeting_id: str, con: Optional[sqlite3.Connection] = None):
    own = con is None
    con = con or connect()
    try:
        ids = [r[0] for r in con.execute("SELECT id FROM chunks WHERE meeting_id=?", (meeting_id,))]
        if ids:
            marks = ",".join("?" * len(ids))
            con.execute(f"DELETE FROM chunks_fts WHERE rowid IN ({marks})", ids)
            con.execute(f"DELETE FROM vectors WHERE chunk_id IN ({marks})", ids)
            con.execute("DELETE FROM chunks WHERE meeting_id=?", (meeting_id,))
        con.execute("DELETE FROM meeting_vectors WHERE meeting_id=?", (meeting_id,))
        con.execute("DELETE FROM indexed_meetings WHERE meeting_id=?", (meeting_id,))
        con.commit()
    finally:
        if own:
            con.close()


def index_meeting(meeting_id: str, meeting: Optional[dict] = None, log=lambda s: None) -> int:
    """Chunk + embed + store one finished meeting. Safe to call again: it replaces what was there."""
    from .store import get_store

    m = meeting or get_store().get(meeting_id)
    if not m:
        return 0
    chunks = chunk_transcript(m.get("transcript", ""), m.get("duration_sec"), m.get("analysis"))
    if not chunks:
        log("🔎 Nothing to index (no transcript).")
        return 0

    log(f"🔎 Indexing {len(chunks)} passages for search...")
    card = meeting_card(m)
    vectors = embed([embed_text(m, c) for c in chunks] + ([card] if card else []))
    card_vec = vectors.pop() if card else None

    con = connect()
    try:
        remove_meeting(meeting_id, con)
        title = m.get("title") or ""
        date = m.get("date") or (m.get("created_at") or "")[:10]
        for c, vec in zip(chunks, vectors):
            cur = con.execute(
                "INSERT INTO chunks (meeting_id, title, date, chunk_index, start_sec, start_ts, end_ts,"
                " speakers, section_title, approx, text) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (meeting_id, title, date, c["chunk_index"], c["start_sec"], c["start_ts"], c["end_ts"],
                 c["speakers"], c["section_title"], c.get("approx", 0), c["text"]))
            rid = cur.lastrowid
            con.execute("INSERT INTO vectors (chunk_id, embedding) VALUES (?,?)", (rid, vec))
            con.execute("INSERT INTO chunks_fts (rowid, text, speakers, section_title) VALUES (?,?,?,?)",
                        (rid, c["text"], c["speakers"], c["section_title"]))
        if card_vec is not None:
            con.execute("INSERT OR REPLACE INTO meeting_vectors (meeting_id, embedding) VALUES (?,?)",
                        (meeting_id, card_vec))
        con.execute("INSERT OR REPLACE INTO indexed_meetings (meeting_id, chunks, model, updated_at)"
                    " VALUES (?,?,?,datetime('now'))", (meeting_id, len(chunks), config.EMBED_MODEL))
        con.commit()
    finally:
        con.close()
    log(f"🔎 Indexed {len(chunks)} passages.")
    return len(chunks)


def indexed_ids() -> set:
    try:
        con = connect()
    except Exception:
        return set()
    try:
        return {r[0] for r in con.execute("SELECT meeting_id FROM indexed_meetings")}
    finally:
        con.close()


def ids_without_card() -> set:
    """Meetings indexed before meeting routing existed: they need one `python -m app.backfill`."""
    try:
        con = connect()
    except Exception:
        return set()
    try:
        return {r[0] for r in con.execute(
            "SELECT meeting_id FROM indexed_meetings WHERE meeting_id NOT IN (SELECT meeting_id FROM meeting_vectors)")}
    finally:
        con.close()


# ============================================================
# Hybrid search
# ============================================================

# Words that carry no meaning for keyword search. Questions about meetings are full of them ("what did
# ... say about ..."), and every one of them matches thousands of passages. Kept short and generic on
# purpose: this is a list of function words, not something tuned to a benchmark.
_STOPWORDS = set("""
a an the and or but if of to in on at by for with from about into over after before as is are was were
be been being do does did done have has had what which who whom whose when where why how this that these
those it its they them their there here than then so not no yes can could would should will shall may
might must any some all each other such only own same very just also too i you he she we me him her us
my your our his said say says tell told talk talked discuss discussed mention mentioned think thought
anything something meeting meetings
في من على عن الى إلى مع هل ما ماذا متى أين اين كيف لماذا ليش شو وش هو هي هم انا أنا انت أنت نحن هذا هذه
ذلك تلك التي الذي الذين كان كانت يكون قال قالت حكى حكت عن بخصوص اجتماع الاجتماع
""".split())


def _speaker_names(con, meeting_ids: Sequence[str]) -> List[str]:
    """Every speaker name in these meetings, longest first (so "Grad B" wins over "Grad")."""
    marks = ",".join("?" * len(meeting_ids))
    names = set()
    for (row,) in con.execute(f"SELECT DISTINCT speakers FROM chunks WHERE meeting_id IN ({marks})",
                              list(meeting_ids)):
        names.update(n.strip() for n in (row or "").split(",") if n.strip())
    return sorted(names, key=len, reverse=True)


def _fts_query(question: str, speakers: Sequence[str] = ()) -> str:
    """FTS5 query: quoted words, minus stopwords, plus each speaker named in the question as a phrase.

    The old version dropped every one-letter word, so "What did Grad B say" searched for "Grad" alone
    and matched every Grad in every meeting. A speaker named in the question is now searched as the
    whole name ("Grad B"), and stopwords are dropped so they stop matching everything.
    """
    terms, rest = [], question
    low = question.lower()
    for name in speakers:
        if len(name) >= 3 and re.search(rf"(?<!\w){re.escape(name.lower())}(?!\w)", low):
            words = _WORD.findall(name)
            if words:
                terms.append('"' + " ".join(words) + '"')
                rest = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", " ", rest, flags=re.I)
    for w in _WORD.findall(rest):
        lw = w.lower()
        if lw in _STOPWORDS or (len(w) == 1 and not w.isdigit()):
            continue
        terms.append(f'"{w}"')
    if not terms:                      # a question made only of stopwords: fall back to the old query
        return _fts_query_legacy(question)
    return " OR ".join(list(dict.fromkeys(terms))[:24])


def _fts_query_legacy(question: str) -> str:
    """The original query builder, kept so the evaluation can compare against it."""
    words = [w for w in _WORD.findall(question) if len(w) > 1][:24]
    return " OR ".join(f'"{w}"' for w in words)


def _rrf(ranked_lists: Iterable[List[int]], weights: Optional[Sequence[float]] = None) -> Dict[int, float]:
    scores: Dict[int, float] = {}
    for i, ranked in enumerate(ranked_lists):
        w = weights[i] if weights else 1.0
        for rank, cid in enumerate(ranked):
            scores[cid] = scores.get(cid, 0.0) + w / (RRF_K + rank + 1)
    return scores


def _question_vector(question: str):
    import numpy as np
    return np.frombuffer(embed([question])[0], dtype=np.float32)


def _vector_ranking(con, question: str, meeting_ids: Sequence[str], qvec=None) -> List[int]:
    import numpy as np

    marks = ",".join("?" * len(meeting_ids))
    rows = con.execute(
        f"SELECT v.chunk_id, v.embedding FROM vectors v JOIN chunks c ON c.id = v.chunk_id"
        f" WHERE c.meeting_id IN ({marks})", list(meeting_ids)).fetchall()
    if not rows:
        return []

    q = qvec if qvec is not None else _question_vector(question)
    ids = np.array([r[0] for r in rows])
    mat = np.frombuffer(b"".join(r[1] for r in rows), dtype=np.float32).reshape(len(rows), -1)
    if mat.shape[1] != q.shape[0]:      # the index was built with a different embedding model
        raise RuntimeError(f"index has {mat.shape[1]}-dim vectors but {config.EMBED_MODEL} returns "
                           f"{q.shape[0]}; re-run the backfill script")
    sims = mat @ q                       # vectors are normalized, so this is cosine similarity
    top = np.argsort(-sims)[:CANDIDATES]
    return [int(ids[i]) for i in top]


def _keyword_ranking(con, question: str, meeting_ids: Sequence[str], legacy: bool = False) -> List[int]:
    match = _fts_query_legacy(question) if legacy else _fts_query(question, _speaker_names(con, meeting_ids))
    if not match:
        return []
    marks = ",".join("?" * len(meeting_ids))
    rows = con.execute(
        f"SELECT f.rowid FROM chunks_fts f JOIN chunks c ON c.id = f.rowid"
        f" WHERE chunks_fts MATCH ? AND c.meeting_id IN ({marks})"
        f" ORDER BY bm25(chunks_fts) LIMIT ?", [match, *meeting_ids, CANDIDATES]).fetchall()
    return [int(r[0]) for r in rows]


def _meeting_ranking(con, qvec, meeting_ids: Sequence[str], candidates: Sequence[int]) -> List[int]:
    """The candidate passages, ordered by how close THEIR MEETING's summary is to the question.

    Passages inside one meeting keep the order they already had. This is the vote that tells two
    meetings about the same subject apart: the passage text may look alike, the meetings' summaries
    usually do not.
    """
    import numpy as np

    if len(meeting_ids) < 2 or not candidates:
        return []
    marks = ",".join("?" * len(meeting_ids))
    rows = con.execute(f"SELECT meeting_id, embedding FROM meeting_vectors WHERE meeting_id IN ({marks})",
                       list(meeting_ids)).fetchall()
    if len(rows) < 2:
        return []
    mat = np.frombuffer(b"".join(r[1] for r in rows), dtype=np.float32).reshape(len(rows), -1)
    if mat.shape[1] != qvec.shape[0]:
        return []
    score = dict(zip((r[0] for r in rows), (mat @ qvec).tolist()))
    cmarks = ",".join("?" * len(candidates))
    owner = dict(con.execute(f"SELECT id, meeting_id FROM chunks WHERE id IN ({cmarks})", list(candidates)))
    pos = {cid: i for i, cid in enumerate(candidates)}
    ranked = [cid for cid in candidates if owner.get(cid) in score]
    return sorted(ranked, key=lambda cid: (-score[owner[cid]], pos[cid]))


# ---------------- reranker ----------------

_cross_encoder = None


def _rerank_text(row) -> str:
    head = f'Meeting: "{row["title"] or ""}"'
    if row["section_title"]:
        head += f" | Section: {row['section_title']}"
    return head + "\n" + row["text"]


def _rerank(question: str, rows: List[sqlite3.Row], kind: Optional[str] = None) -> List[int]:
    """Re-order passages by reading the question and each passage together (a cross-encoder).

    Embeddings and BM25 score the question and the passage separately; a reranker sees both at once,
    so it can tell "mentions the budget" from "answers what was decided about the budget".
    """
    global _cross_encoder
    kind = kind or config.RERANKER
    if not rows:
        return []
    docs = [_rerank_text(r) for r in rows]
    if kind == "local":
        if _cross_encoder is None:
            from sentence_transformers import CrossEncoder
            _cross_encoder = CrossEncoder(config.RERANK_MODEL, max_length=512)
        scores = _cross_encoder.predict([(question, d) for d in docs], batch_size=16)
        order = sorted(range(len(rows)), key=lambda i: -float(scores[i]))
    elif kind == "cohere":
        import httpx
        r = httpx.post("https://api.cohere.com/v2/rerank", timeout=30,
                       headers={"Authorization": f"Bearer {config.COHERE_API_KEY()}"},
                       json={"model": config.RERANK_MODEL, "query": question, "documents": docs})
        r.raise_for_status()
        order = [item["index"] for item in r.json()["results"]]
    else:
        return [r["id"] for r in rows]
    return [rows[i]["id"] for i in order]


# ---------------- putting it together ----------------

def ranked_ids(con, question: str, meeting_ids: Sequence[str], *, legacy_keywords: bool = False,
               routing: Optional[bool] = None, reranker: Optional[str] = None) -> List[int]:
    """Passage ids best-first: hybrid fusion, then (optionally) the reranker on the top candidates.

    The keyword arguments exist for the evaluation script; the app uses the config defaults.
    """
    routing = config.MEETING_ROUTING if routing is None else routing
    reranker = config.RERANKER if reranker is None else reranker

    qvec = _question_vector(question)
    vector = _vector_ranking(con, question, meeting_ids, qvec)
    keyword = _keyword_ranking(con, question, meeting_ids, legacy=legacy_keywords)
    if not vector and not keyword:
        return []
    lists, weights = [vector, keyword], [1.0, 1.0]
    if routing:
        meeting = _meeting_ranking(con, qvec, meeting_ids, list(dict.fromkeys(vector + keyword)))
        if meeting:
            lists.append(meeting)
            weights.append(config.MEETING_WEIGHT)
    scores = _rrf(lists, weights)
    fused = sorted(scores, key=lambda cid: -scores[cid])

    if reranker in ("local", "cohere"):
        top = fused[:config.RERANK_CANDIDATES]
        marks = ",".join("?" * len(top))
        rows = {r["id"]: r for r in con.execute(f"SELECT * FROM chunks WHERE id IN ({marks})", top)}
        fused = _rerank(question, [rows[c] for c in top if c in rows], reranker) + fused[config.RERANK_CANDIDATES:]
    return fused


def _widen(con, chunk_ids: Sequence[int]) -> List[sqlite3.Row]:
    """Pull each hit together with its neighbouring passages - the answer is often in the next turn."""
    if not chunk_ids:
        return []
    marks = ",".join("?" * len(chunk_ids))
    picked = con.execute(f"SELECT meeting_id, chunk_index FROM chunks WHERE id IN ({marks})",
                         list(chunk_ids)).fetchall()
    wanted = set()
    for r in picked:
        for d in (-1, 0, 1):
            wanted.add((r["meeting_id"], r["chunk_index"] + d))
    clauses = " OR ".join("(meeting_id=? AND chunk_index=?)" for _ in wanted)
    params = [v for pair in wanted for v in pair]
    rows = con.execute(f"SELECT * FROM chunks WHERE {clauses}", params).fetchall()
    return sorted(rows, key=lambda r: (r["date"] or "", r["meeting_id"], r["chunk_index"]))


def search(question: str, meeting_ids: Sequence[str], k: int = None) -> List[sqlite3.Row]:
    """Hybrid retrieval over the given meetings, returned in chronological order.

    meeting_ids is the caller's responsibility: pass only meetings this user may read.
    """
    k = k or config.RETRIEVE_K
    meeting_ids = list(dict.fromkeys(meeting_ids))
    if not meeting_ids or not question.strip():
        return []

    con = connect()
    try:
        best = ranked_ids(con, question, meeting_ids)[:k]
        return _widen(con, best)
    finally:
        con.close()
