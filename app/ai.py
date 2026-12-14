"""AI steps: Gemini turns video into text, GPT-6 Luna analyzes it and answers questions."""
import math
import re
import subprocess
import time
from typing import Callable, Dict, Iterator, List, Optional

import httpx

from . import config
from .schema import ANALYSIS_PROMPT, TRANSCRIBE_PROMPT, MeetingAnalysis

Log = Callable[[str], None]
CHUNK = 15 * 60
_TS = re.compile(r"\[\s*(\d{1,2}):(\d{2}):(\d{2})\s*\]")


def hms(s: float) -> str:
    s = int(s)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


# ============================================================
# Never stop on temporary problems
# ============================================================

def keep_trying(fn, what: str, log: Log, max_wait: int = 120):
    """Runs fn(); if the server is busy (5xx), rate-limited (429) or the connection drops,
    waits and tries again until it works. Real mistakes (bad key, broken file) are raised."""
    from google.genai import errors as gerr
    wait = 10
    while True:
        try:
            return fn()
        except gerr.ServerError as e:
            reason = f"server busy ({e.code})"
        except gerr.ClientError as e:
            if e.code != 429:
                raise
            reason = "rate limit (429)"
        except (httpx.TransportError, ConnectionError, TimeoutError) as e:
            reason = f"connection problem ({type(e).__name__})"
        log(f"⏳ {what}: {reason}. Waiting {wait}s...")
        time.sleep(wait)
        wait = min(wait * 2, max_wait)


# ============================================================
# Transcription (Gemini)
# ============================================================

def media_duration(path) -> Optional[float]:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=120,
        ).stdout.strip()
        return float(out) if out else None
    except Exception:
        return None


def has_video(path) -> bool:
    """True when the file has a video stream. An audio file (wav, mp3, m4a...) has none."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=120,
        ).stdout.strip()
        return bool(out)
    except Exception:
        return True   # cannot tell: keep the original (video) path


def cut_audio(path, start: float, length: float, out_path) -> None:
    """One part of an audio recording as a small mono mp3 (speech needs no more)."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-ss", str(int(start)), "-t", str(int(math.ceil(length))),
         "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "64k", str(out_path)],
        check=True, capture_output=True, timeout=600,
    )


def _fix_times(text: str, offset: float, length: float) -> str:
    found = [int(h) * 3600 + int(m) * 60 + int(s) for h, m, s in _TS.findall(text)]
    shift = offset if (offset > 0 and found and max(found) < offset and max(found) <= length + 60) else 0
    return _TS.sub(lambda m: f"[{hms(int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) + shift)}]", text)


_TS_SHORT = re.compile(r"\[\s*(\d{1,2}):(\d{2})\s*\]")   # [MM:SS], which Gemini sometimes writes instead of [HH:MM:SS]


def _normalize(text: str) -> str:
    return _TS_SHORT.sub(lambda m: f"[{hms(int(m[1]) * 60 + int(m[2]))}]", text)


def _looks_broken(text: str, length: float) -> bool:
    """Gemini lost track of time: (nearly) every line carries the SAME timestamp, e.g. all [00:00:00]."""
    stamps = _TS.findall(text)
    if length <= 90 or len(stamps) < 4:
        return False
    top = max(stamps.count(s) for s in set(stamps))
    return len(set(stamps)) == 1 or top / len(stamps) >= 0.8


def _spread_times(text: str, start: float, length: float) -> str:
    """Last resort when the timestamps are broken: place each line by how far into the text it is.
    People speak at a fairly steady pace, so this lands close to the real moment (instead of 00:00:00)."""
    total = max(len(text), 1)
    return _TS.sub(lambda m: f"[{hms(start + length * m.start() / total)}]", text)


def repair_times(transcript: str, duration) -> str:
    """Used when a saved transcript is read (chat, cues): fixes meetings transcribed before this check existed."""
    text = _normalize(transcript or "")
    if duration and _looks_broken(text, float(duration)):
        return _spread_times(text, 0, float(duration))
    return text


def _transcribe_config():
    from google.genai import types
    return types.GenerateContentConfig(
        temperature=0.0,
        max_output_tokens=65536,
        media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,   # ~3x fewer tokens per second
        thinking_config=types.ThinkingConfig(thinking_budget=0),        # thinking would eat the output limit
    )


def _transcribe_audio_parts(client, upload, path, duration: float, log: Log) -> str:
    """A long AUDIO recording, in CHUNK-long parts cut locally with ffmpeg.

    Each part is a separate file starting at 0:00, so Gemini is asked for timestamps from the start of
    the part, and they are then moved to their place in the full recording.
    """
    import tempfile
    from pathlib import Path

    config_ = _transcribe_config()
    n = math.ceil(duration / CHUNK)
    parts = []
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(n):
            start, end = i * CHUNK, min((i + 1) * CHUNK, duration)
            log(f"📝 Transcribing part {i + 1}/{n} ({hms(start)}–{hms(end)})")
            piece = Path(tmp) / f"part{i + 1}.mp3"
            cut_audio(path, start, end - start, piece)
            f = upload(piece, f"upload part {i + 1}")
            prompt = TRANSCRIBE_PROMPT + (
                f"\nIMPORTANT: this audio is one part of a longer recording. Transcribe all of it, until its very "
                f"end. Give timestamps from the start of THIS audio, so the first line should be around [00:00:00], "
                f"and every speaker turn needs its OWN real timestamp."
            )
            try:
                text = ""
                for attempt in range(3):
                    r = keep_trying(lambda: client.models.generate_content(
                        model=config.TRANSCRIBE_MODEL, contents=[f, prompt], config=config_), f"part {i + 1}", log)
                    text = _normalize((r.text or "").strip())
                    if not _looks_broken(text, end - start):
                        break
                    log(f"🔁 Part {i + 1} came back with broken timestamps, retrying...")
                else:
                    text = _spread_times(text, 0, end - start)
            finally:
                try:
                    client.files.delete(name=f.name)
                except Exception:
                    pass
            # this part's timestamps start at 0:00 by construction, so always move them to the full recording
            parts.append(_TS.sub(lambda m: f"[{hms(int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) + start)}]", text))
    return "\n\n".join(p for p in parts if p)


def transcribe(video_path, log: Log) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=config.GEMINI_API_KEY())
    duration = media_duration(video_path)

    def upload(path, what="upload"):
        f = keep_trying(lambda: client.files.upload(file=str(path)), what, log)
        started = time.time()
        while f.state.name == "PROCESSING":
            time.sleep(10)
            f = keep_trying(lambda: client.files.get(name=f.name), f"{what} check", log)
            if time.time() - started > 3600:
                raise TimeoutError("Gemini took too long to prepare the recording.")
        if f.state.name != "ACTIVE":
            raise RuntimeError(f"Gemini could not read this recording ({f.state.name}).")
        return f

    long_audio = bool(duration and duration > CHUNK + 60 and not has_video(video_path))
    if long_audio:
        # Gemini can only be told "transcribe minutes X to Y" (video_metadata offsets) for VIDEO files;
        # for audio it rejects the request. So a long audio file is cut into parts here and each part
        # is sent on its own.
        return _transcribe_audio_parts(client, upload, video_path, duration, log)

    log("⬆️ Sending the video to Gemini...")
    video = upload(video_path)

    config_ = _transcribe_config()

    try:
        if not duration or duration <= CHUNK + 60:
            log("📝 Transcribing...")
            text = ""
            for attempt in range(3):   # short videos get the same timestamp check as long ones
                r = keep_trying(lambda: client.models.generate_content(
                    model=config.TRANSCRIBE_MODEL, contents=[video, TRANSCRIBE_PROMPT], config=config_), "transcribe", log)
                text = _normalize((r.text or "").strip())
                if not _looks_broken(text, duration or 0):
                    break
                log("🔁 The timestamps came back broken, retrying...")
            else:
                text = _spread_times(text, 0, duration)
            return _fix_times(text, 0, 0)

        n = math.ceil(duration / CHUNK)
        parts = []
        for i in range(n):
            start, end = i * CHUNK, min((i + 1) * CHUNK, duration)
            log(f"📝 Transcribing part {i + 1}/{n} ({hms(start)}–{hms(end)})")
            clip = types.Part(
                file_data=types.FileData(file_uri=video.uri, mime_type=video.mime_type),
                video_metadata=types.VideoMetadata(start_offset=f"{int(start)}s", end_offset=f"{int(end)}s"),
            )
            prompt = TRANSCRIBE_PROMPT + (
                f"\nIMPORTANT: this request covers ONLY the part from {hms(start)} to {hms(end)}. Transcribe only "
                f"this part, completely, until its very end. Timestamps are from the start of the FULL video, so "
                f"the first line should be around [{hms(start)}], and every speaker turn needs its OWN real timestamp."
            )
            text = ""
            for attempt in range(3):
                r = keep_trying(lambda: client.models.generate_content(
                    model=config.TRANSCRIBE_MODEL, contents=[clip, prompt], config=config_), f"part {i + 1}", log)
                text = _normalize((r.text or "").strip())
                if not _looks_broken(text, end - start):
                    break
                log(f"🔁 Part {i + 1} came back with broken timestamps, retrying...")
            else:
                text = _spread_times(text, start, end - start)
            parts.append(_fix_times(text, start, end - start))
        return "\n\n".join(p for p in parts if p)
    finally:
        try:
            client.files.delete(name=video.name)
        except Exception:
            pass


# ============================================================
# Analysis + chat (GPT-6 Luna)
# ============================================================

def _openai():
    from openai import OpenAI
    return OpenAI(api_key=config.OPENAI_API_KEY(), max_retries=8)


def analyze(transcript: str, log: Log) -> MeetingAnalysis:
    log("🔍 Writing the summary...")
    r = _openai().responses.parse(
        model=config.ANALYSIS_MODEL,
        instructions=ANALYSIS_PROMPT + (
            "\nSPEAKER NAMES\n- The transcript may spell the same person in different ways "
            "(e.g. 'Mohamad' / 'Mohaned'). Use ONE consistent full name per person.\n"
        ),
        input=f"Meeting transcript:\n\n{transcript}",
        text_format=MeetingAnalysis,
    )
    if r.output_parsed is None:
        raise RuntimeError("The model did not return a summary.")
    return r.output_parsed


ONE_MEETING_PROMPT = """You are a meeting assistant. Users ask you about the meeting "{title}" ({date}).

RULES
- Answer ONLY from the meeting analysis and transcript below. Never guess or use outside knowledge.
- Support every factual claim with the transcript timestamp(s), e.g. [00:14:32].
- The transcript may spell one person's name in different ways; treat them as the same person.
- If the answer is not in the recording, say clearly that it was not mentioned in this meeting.
- Reply in the same language the user writes in (Arabic or English). Be concise.

MEETING ANALYSIS (JSON):
{analysis}

FULL TRANSCRIPT:
{transcript}
"""

ALL_MEETINGS_PROMPT = """You are a meeting assistant with access to several of the user's meetings below.

RULES
- Answer ONLY from these meetings. Never guess or use outside knowledge.
- Always say WHICH meeting (title + date) each fact comes from, plus the timestamp, e.g. [00:14:32].
- If several meetings discuss a topic, compare them and point out what changed over time.
- Every meeting below carries its SUMMARY. Only some carry the FULL TRANSCRIPT; the rest are
  marked "TRANSCRIPT NOT LOADED".
- Cite timestamps ONLY for meetings whose transcript is loaded. For the others, cite the meeting
  title and date alone, and make clear the detail comes from that meeting's summary.
- If the answer is in none of the summaries, say so - and if any meeting is marked
  "TRANSCRIPT NOT LOADED", add that the detail may still be in one of those recordings, and that
  opening that meeting's own chat will search it in full.
- NEVER state that a topic was never discussed when any transcript is missing. Say instead that you
  cannot see it in what you were given here.
- Reply in the same language the user writes in (Arabic or English). Be concise.

{meetings}
"""

MAX_CONTEXT_CHARS = 2_500_000   # stays well inside Luna's ~1M-token context
SUMMARY_BUDGET = 400_000        # every meeting's summary goes in first; transcripts fill what is left


def _meeting_header(i: int, m: dict) -> str:
    date = m.get("date") or m["created_at"][:10]
    return f'==================== MEETING {i}: "{m["title"]}" ({date}) ===================='


def _overview(m: dict) -> str:
    """One line standing in for a meeting the search did not match: its purpose and its topics."""
    a = m.get("analysis") or {}
    purpose = (a.get("meeting_purpose") or "").strip()
    if not purpose:
        purpose = (a.get("executive_summary") or m.get("summary_md") or "").strip().split("\n")[0][:300]
    topics = "; ".join(t.strip() for t in (a.get("agenda") or [])[:8] if t and t.strip())
    line = purpose or "(no summary available)"
    return f"{line} Topics: {topics}." if topics else line


def build_prompt(meetings: List[dict]) -> str:
    import json
    if len(meetings) == 1:
        m = meetings[0]
        return ONE_MEETING_PROMPT.format(
            title=m["title"], date=m.get("date") or m["created_at"][:10],
            analysis=json.dumps(m.get("analysis") or {}, ensure_ascii=False),
            transcript=repair_times(m.get("transcript", ""), m.get("duration_sec")),
        )

    # FIX: the old version packed transcripts (newest first) and silently stopped when the context
    # filled up, so the model never learned that older meetings existed - and answered "not
    # mentioned" about meetings it had never been shown. Now EVERY meeting contributes its summary,
    # transcripts fill whatever room is left, and anything missing is labelled so the model can say
    # what it cannot see instead of denying it.
    summaries, used = [], 0
    for m in meetings:
        s = (m.get("summary_md") or "").strip() or "(no summary available for this meeting)"
        if used + len(s) > SUMMARY_BUDGET:
            s = s[:2000].rstrip() + "\n[... summary shortened to fit the context ...]"
        summaries.append(s)
        used += len(s)

    transcripts: Dict[int, str] = {}
    for i, m in enumerate(meetings, start=1):   # newest first; a big one that does not fit is skipped,
        t = repair_times(m.get("transcript", ""), m.get("duration_sec"))   # not an end to the loop
        if not t or used + len(t) > MAX_CONTEXT_CHARS:
            continue
        transcripts[i] = t
        used += len(t)

    blocks = []
    for i, m in enumerate(meetings, start=1):
        body = f"SUMMARY:\n{summaries[i - 1]}\n\n" + (
            f"FULL TRANSCRIPT:\n{transcripts[i]}\n" if i in transcripts else
            "TRANSCRIPT NOT LOADED - only the summary above is available for this meeting, so its\n"
            "timestamps cannot be cited and details spoken in it may be missing.\n")
        blocks.append(f"{_meeting_header(i, m)}\n{body}")

    missing = [m for i, m in enumerate(meetings, start=1) if i not in transcripts]
    if missing:
        names = "; ".join(f'"{m["title"]}" ({m.get("date") or m["created_at"][:10]})' for m in missing)
        blocks.append(
            "==================== NOTE TO THE ASSISTANT ====================\n"
            f"{len(missing)} of the {len(meetings)} meetings above are summary-only, with no transcript: "
            f"{names}.\nWhat was said in those meetings is largely absent from this context. If the user "
            "asks about something you cannot find, say you cannot see it in what is loaded and name "
            "those meetings - never conclude it was not discussed.\n")
    return ALL_MEETINGS_PROMPT.format(meetings="\n".join(blocks))


def chat_stream(system_prompt: str, messages: List[Dict[str, str]]) -> Iterator[str]:
    stream = _openai().responses.create(
        model=config.CHAT_MODEL, instructions=system_prompt,
        input=[{"role": m["role"], "content": m["content"]} for m in messages], stream=True,
    )
    for event in stream:
        if event.type == "response.output_text.delta":
            yield event.delta
        elif event.type in ("response.failed", "error"):
            raise RuntimeError(getattr(event, "message", None) or "The model returned an error.")


# ============================================================
# "All meetings" chat backed by search (app/index.py)
# ============================================================

SEARCH_PROMPT = """You are a meeting assistant with access to all of the user's meetings.

You are given THREE kinds of material:
1. SUMMARY - the full minutes of each meeting the search matched for the current question.
2. OVERVIEW - for every other meeting, a short line with its purpose and the topics it covered.
   Together, summaries and overviews are your complete list of the user's meetings.
3. RELEVANT PASSAGES - the parts of the actual recordings that a search returned for the current
   question. These are verbatim and carry timestamps, but they are only excerpts: a meeting with no
   passage below was simply not matched by this question, NOT a meeting where nothing happened.

RULES
- Answer ONLY from the material below. Never guess or use outside knowledge.
- Always say WHICH meeting (title + date) each fact comes from.
- Cite a timestamp, e.g. [00:14:32], ONLY when you take the fact from a passage. When you take it
  from a summary or overview, say so instead of inventing a time.
- A timestamp written with a leading ~ is approximate: it falls inside one long uninterrupted
  stretch of speech where only the start time is known. Present it as approximate, e.g.
  "around 00:14:30", never as an exact citation.
- For questions about one detail, prefer the passages: they are the speakers' own words.
- For sweeping questions ("summarize everything", "all the decisions", "what changed over time"),
  work from the summaries and overviews of all meetings, and use the passages for supporting
  detail. Overviews are brief: when a meeting is only an overview, say that more detail is in
  that meeting's own chat rather than concluding it contained nothing else.
- If several meetings touch the topic, compare them and point out what changed over time.
- If you cannot find the answer, say so plainly, and add that the user can open a single meeting's
  own chat, where the full recording is searched word by word.
- Reply in the same language the user writes in (Arabic or English). Be concise.

{meetings}
"""


CONDENSE_PROMPT = """You rewrite the user's LAST message into ONE standalone search question.
Use the earlier conversation only to fill in what the last message leaves implicit: who "he"/"she"
is, what "it"/"that" refers to, which meeting or topic is meant. Keep names, numbers and dates
exactly. Do not answer the question and do not add anything the user did not ask about.
Write it in the same language as the last message. Reply with the question only."""


def condense_question(messages: List[Dict[str, str]]) -> str:
    """The text to SEARCH with. A follow-up like "and what did he decide about it?" finds nothing on
    its own, so it is rewritten from the conversation into a standalone question first.

    Only the search uses this; the chat model still sees the user's own words. A first question is
    returned as is (no model call), and any failure falls back to the raw last message.
    """
    users = [m for m in messages if m.get("role") == "user"]
    last = users[-1]["content"] if users else ""
    if not config.CONDENSE_QUERY or len(users) < 2 or not last.strip():
        return last
    history = []
    for m in messages[-7:-1]:                       # the last few turns are enough context
        history.append(f"{m['role'].upper()}: {m['content'][:1500]}")
    try:
        r = _openai().responses.create(
            model=config.CONDENSE_MODEL, instructions=CONDENSE_PROMPT,
            input="CONVERSATION:\n" + "\n\n".join(history) + f"\n\nLAST MESSAGE:\n{last}",
        )
        q = (r.output_text or "").strip()
        return q if 0 < len(q) <= 1000 else last
    except Exception as e:
        print(f"⚠️ could not rewrite the follow-up question, searching with it as is: {e}", flush=True)
        return last


def _passage_block(row) -> str:
    approx = "~" if (row["approx"] if "approx" in row.keys() else 0) else ""
    head = f"[{approx}{row['start_ts']}-{approx}{row['end_ts']}]"
    if row["section_title"]:
        head += f" section: {row['section_title']}"
    if row["speakers"]:
        head += f" | speakers: {row['speakers']}"
    return f"{head}\n{row['text']}"


def build_search_prompt(meetings: List[dict], question: str,
                        messages: Optional[List[Dict[str, str]]] = None) -> Optional[str]:
    """The "all meetings" prompt built from retrieval instead of whole transcripts.

    Every meeting still contributes its summary, so sweeping questions ("what changed over time",
    "all the decisions") keep working - that is the part plain RAG gets wrong. The passages add the
    speakers' exact words, with timestamps, for whatever the question actually asks.

    Returns None when retrieval cannot be used at all, so the caller can fall back to build_prompt.
    """
    from . import index   # imported here: index imports this module

    if not config.SEARCH_ENABLED or not meetings:
        return None

    # Retrieval is a trade: it buys room and cost at the price of throwing passages away. While
    # every transcript still fits comfortably, that trade is a pure loss - so don't make it.
    # Search switches itself on only once the meetings outgrow the context.
    total = sum(len(m.get("transcript") or "") for m in meetings)
    if total < config.SEARCH_MIN_CHARS:
        return None

    ids = [m["id"] for m in meetings]
    indexed = index.indexed_ids()
    if not indexed.intersection(ids):     # nothing indexed yet - let the old path handle it
        return None

    # a follow-up ("and what did he decide?") is searched as a standalone question; only now, once
    # search is really going to run, so short histories never pay for the extra model call
    query = condense_question(messages) if messages else question
    rows = index.search(query, [i for i in ids if i in indexed])
    by_meeting: Dict[str, list] = {}
    for r in rows:
        by_meeting.setdefault(r["meeting_id"], []).append(r)

    # oldest first, so "what changed over time" reads in the right direction
    ordered = sorted(meetings, key=lambda m: (m.get("date") or (m.get("created_at") or "")[:10]))

    # FIX: every meeting's full summary used to go in, matched or not - with 18 meetings that was
    # ~50K of a ~65K-token prompt, spent on meetings the question never touched. Now only meetings
    # the search matched get their full summary; the rest get a one-line overview (purpose + topics)
    # so sweeping questions still see every meeting. SEARCH_SUMMARIES=all restores the old prompt.
    all_summaries = config.SEARCH_SUMMARIES == "all"
    blocks, used = [], 0
    for i, m in enumerate(ordered, start=1):
        hits = by_meeting.get(m["id"])
        if not hits and not all_summaries and m["id"] in indexed:
            blocks.append(f"{_meeting_header(i, m)}\nOVERVIEW: {_overview(m)}\n"
                          "(no passage of this meeting matched the question)\n")
            continue
        summary = (m.get("summary_md") or "").strip() or "(no summary available for this meeting)"
        if used + len(summary) > SUMMARY_BUDGET:
            summary = summary[:2000].rstrip() + "\n[... summary shortened to fit the context ...]"
        used += len(summary)

        body = f"SUMMARY:\n{summary}\n\n"
        if hits:
            body += "RELEVANT PASSAGES FROM THE RECORDING:\n" + "\n\n".join(_passage_block(r) for r in hits) + "\n"
        elif m["id"] in indexed:
            body += "RELEVANT PASSAGES: none of this meeting's passages matched the question.\n"
        else:
            body += ("RELEVANT PASSAGES: this meeting is not in the search index yet, so only its "
                     "summary above is available.\n")
        blocks.append(f"{_meeting_header(i, m)}\n{body}")

    not_indexed = [m for m in ordered if m["id"] not in indexed]
    if not_indexed:
        names = "; ".join(f'"{m["title"]}" ({m.get("date") or m["created_at"][:10]})' for m in not_indexed)
        blocks.append(
            "==================== NOTE TO THE ASSISTANT ====================\n"
            f"{len(not_indexed)} meeting(s) are present as summary only, with no searchable passages: "
            f"{names}.\nIf the answer is not in their summaries, say you cannot see the detail for those "
            "meetings rather than concluding it was never discussed.\n")
    return SEARCH_PROMPT.format(meetings="\n".join(blocks))
