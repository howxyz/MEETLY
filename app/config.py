"""All settings come from environment variables (or a .env file when running locally/Colab)."""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _get(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value:
        return value
    try:  # Colab Secrets, if running on Colab
        from google.colab import userdata
        return userdata.get(name) or default
    except Exception:
        return default


# --- AI ---
GEMINI_API_KEY = lambda: _get("GEMINI_API_KEY")
OPENAI_API_KEY = lambda: _get("OPENAI_API_KEY")
TRANSCRIBE_MODEL = _get("TRANSCRIBE_MODEL", "gemini-2.5-flash")
ANALYSIS_MODEL = _get("ANALYSIS_MODEL", "gpt-6-luna")
CHAT_MODEL = _get("CHAT_MODEL", "gpt-6-luna")

# --- Cross-meeting search (app/index.py) ---
# Used only by the "all meetings" chat. Change EMBED_MODEL and the whole index must be rebuilt
# (python -m app.backfill --rebuild), because vectors from two models are not comparable.
EMBED_MODEL = _get("EMBED_MODEL", "text-embedding-3-small")
EMBED_BATCH = int(_get("EMBED_BATCH", "64"))        # chunks per embeddings request
RETRIEVE_K = int(_get("RETRIEVE_K", "14"))          # passages sent to the model per question
SEARCH_ENABLED = _get("SEARCH_ENABLED", "1") != "0"  # "0" falls back to packing full transcripts
# Below this much transcript, packing everything is both affordable and strictly more accurate,
# so search stays out of the way. ~500k chars is roughly 10 one-hour meetings.
SEARCH_MIN_CHARS = int(_get("SEARCH_MIN_CHARS", "500000"))
# Meeting routing: each meeting's summary is embedded too, and passages from the meetings closest to
# the question get a third vote in the fusion. OFF by default: on QMSum (val) it did not help -
# alone it lowered Hit@1 (36.3% -> 30.8-33.8%), and with the reranker it changed nothing (MRR
# 0.508 vs 0.510). Summaries of similar meetings look alike, so they do not tell them apart.
# Meeting cards are still stored at indexing time, so it can be re-tested without re-indexing.
MEETING_ROUTING = _get("MEETING_ROUTING", "0") != "0"
MEETING_WEIGHT = float(_get("MEETING_WEIGHT", "1.0"))  # weight of that vote in Reciprocal Rank Fusion
# Reranker: re-scores the best fused passages by reading question + passage together.
#   none   - off (default)
#   local  - a cross-encoder on this machine (pip install -r requirements-rerank.txt; a GPU helps)
#   cohere - Cohere's hosted Rerank API (needs COHERE_API_KEY)
RERANKER = _get("RERANKER", "none").lower()
RERANK_MODEL = _get("RERANK_MODEL", "BAAI/bge-reranker-v2-m3" if RERANKER != "cohere" else "rerank-v3.5")
RERANK_CANDIDATES = int(_get("RERANK_CANDIDATES", "40"))   # fused passages handed to the reranker
COHERE_API_KEY = lambda: _get("COHERE_API_KEY")
# Follow-up questions ("and what did he decide about it?") are rewritten into a standalone question
# before searching, using the conversation so far.
CONDENSE_QUERY = _get("CONDENSE_QUERY", "1") != "0"
CONDENSE_MODEL = _get("CONDENSE_MODEL", CHAT_MODEL)
# All-meetings chat: "matched" (default) sends the full summary only for meetings the search
# matched and a one-line overview for the rest; "all" sends every meeting's full summary (the old
# behaviour, ~4x the tokens with many meetings).
SEARCH_SUMMARIES = _get("SEARCH_SUMMARIES", "matched").lower()

# --- Website ---
APP_URL = _get("APP_URL", "http://localhost:8000").rstrip("/")   # public address of the site
SESSION_SECRET = _get("SESSION_SECRET", "dev-only-change-me")
DEV_LOGIN = _get("DEV_LOGIN", "0") == "1"   # local/Colab testing: log in by typing an email (never in production)

# --- Google sign-in (OAuth "Web application" client) ---
GOOGLE_CLIENT_ID = _get("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = _get("GOOGLE_CLIENT_SECRET")

# --- Email (a dedicated Gmail account + App Password) ---
SMTP_HOST = _get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(_get("SMTP_PORT", "587"))
SMTP_USER = _get("SMTP_USER").strip()
SMTP_PASSWORD = _get("SMTP_PASSWORD").replace(" ", "")   # App Passwords are shown with spaces; Gmail wants them without
MAIL_FROM_NAME = _get("MAIL_FROM_NAME", "Meetly")

# --- Google Cloud (leave empty to run locally with files on disk) ---
GCP_PROJECT = _get("GCP_PROJECT")
GCS_BUCKET = _get("GCS_BUCKET")                  # where uploaded videos are stored temporarily
CLOUD_RUN_JOB = _get("CLOUD_RUN_JOB")            # name of the Cloud Run Job that processes meetings
CLOUD_RUN_REGION = _get("CLOUD_RUN_REGION", "europe-west1")

# --- Local storage (used when GCP is not configured) ---
DATA_DIR = Path(_get("DATA_DIR", "data"))

# --- Limits (protect your API budget) ---
MAX_VIDEO_MINUTES = int(_get("MAX_VIDEO_MINUTES", "150"))
MAX_MEETINGS_PER_DAY = int(_get("MAX_MEETINGS_PER_DAY", "5"))
MAX_ATTENDEES = int(_get("MAX_ATTENDEES", "30"))

USE_GCP = bool(GCP_PROJECT and GCS_BUCKET)
