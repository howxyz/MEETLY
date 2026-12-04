# Meetly

Meeting recordings in, written minutes out.

Anyone signs in with Google, uploads a recording (from their device or a Google Drive link), and
Meetly transcribes it, writes the minutes, emails every attendee a branded PDF, and lets them ask
questions about the meeting — one meeting at a time, or across all of them.

Live at **[meetly.cyou](https://meetly.cyou)** · [النسخة العربية من هذا الملف](README.ar.md)

---

## How it works

```
Browser (web/ → Next.js)  ←→  FastAPI backend (app/main.py)  ←→  Store (Firestore, or JSON in data/)
                                │
                                └→ Background worker (app/worker.py):
                                   video → Gemini (transcript) → GPT-6 Luna (minutes)
                                         → branded PDF emailed to attendees (app/pdf.py)
                                         → search index (app/index.py)
```

| Path | What it does |
|---|---|
| `web/` | Front end, "Studio / On Air" design: Next.js + GSAP + Lenis |
| `web/app/page.js` | Landing page, six scenes |
| `web/app/login`, `meetings`, `new`, `chat`, `privacy` | Sign-in, archive and minutes, new meeting, Ask Meetly, privacy |
| `web/lib/i18n.js` | Every string, Arabic and English |
| `web/app/globals.css`, `landing.css`, `app.css` | Colors, fonts, texture |
| `web/out/` | The **built** site. This is what FastAPI serves |
| `app/main.py` | Backend: auth, the whole API, and serving `web/out` |
| `app/worker.py` | Processes one meeting end to end |
| `app/ai.py` | Gemini for transcription, Luna for minutes and answers |
| `app/index.py` | Cross-meeting search index (chunking + embeddings + hybrid search) |
| `app/backfill.py` | Indexes meetings processed before the index existed |
| `app/schema.py` | Analysis output schema + the pipeline's prompts |
| `app/report.py` | Builds the Markdown/HTML minutes from the analysis |
| `app/store.py` | Meeting records (Firestore on GCP, JSON files otherwise) |
| `app/blobs.py` | Temporary storage for uploaded recordings |
| `app/mailer.py` | Sends the minutes from the site's Gmail account |
| `app/pdf.py` + `app/fonts/` | The branded PDF of the minutes (Arabic and English, RTL aware) |
| `aws/setup.sh` + `aws/docker-compose.yml` | Deploy on a single EC2 server (Caddy + HTTPS) |
| `deploy.sh` + `Dockerfile` | Alternative deploy on Google Cloud Run |
| `colab_run.py` | Run the whole thing from a Colab notebook |

The front end is committed pre-built in `web/out`, so **no Node is needed to run the project**.
Only rebuild it if you change anything under `web/`:

```bash
cd web
npm install      # first time only
npm run build    # writes the new site into web/out
```

---

## Cross-meeting search

The chat has two modes, and they work differently **on purpose**.

| Mode | How the answer is built |
|---|---|
| One meeting | The whole transcript goes into the context. Nothing beats seeing all of it. |
| All meetings | **Every** meeting's minutes + the passages search returned for this question. |

### Why not retrieval for a single meeting too?

Because it would make it worse. An hour of speech is roughly 13k tokens and fits in the context
whole. Retrieval returns a handful of passages and discards the rest, so questions like
"summarize this meeting" or "list every decision" come back incomplete — and nobody can tell.
Retrieval earns its place when the data is genuinely larger than the context window, which here
only happens once you put all the meetings together.

That rule is enforced in code, not left to judgement: before searching, the chat adds up every
transcript, and while the total is under `SEARCH_MIN_CHARS` (~12 one-hour meetings) it packs them
all and skips retrieval entirely. Search switches itself on when the meetings outgrow the context,
and not before — so a new account never pays accuracy for a feature it does not need yet.

### Why every meeting's minutes still go in whole

This is the part plain RAG gets wrong. A sweeping question ("what changed over time?") has an
answer spread across all the meetings, and top-k retrieval cannot assemble it. So the minutes
(small) are always all present and give the model the complete picture, while the passages (large)
arrive through search and give it the speakers' verbatim words with timestamps.

A meeting that search did not match is labelled as such, and so is any meeting not yet indexed, so
the model says what it cannot see instead of concluding a topic was never discussed.

### Inside the index

One SQLite file at `DATA_DIR/index.db`, next to the meetings, so it is backed up with them.

- **Chunking on speaker boundaries.** The transcriber already emits `[HH:MM:SS] Name:`, so every
  passage knows its timestamp, who spoke in it, and which section of `analysis.sections` it falls
  in. Nothing is cut mid-sentence.
- **Monologues too.** A demo, a presentation or a training session can be one speaker for an hour,
  with no boundary to cut on. Those turns are split on sentence boundaries instead, with their
  times interpolated across the turn and marked approximate, so the chatbot says "around 00:12:00"
  rather than citing a time it does not actually know.
- **Hybrid search.** Embeddings for meaning, plus FTS5 (built into SQLite) for names, numbers and
  exact terms, merged with Reciprocal Rank Fusion. Embeddings alone are weak at proper nouns and
  figures — which is most of what people ask about a meeting.
- **Context widening.** Each hit is returned with its neighbouring passages; the answer is often in
  the next turn.
- **Exact similarity, no ANN index.** A brute-force dot product in numpy over the candidate
  meetings' vectors: 50k passages (~110 hours of meetings) searches in **25 ms**. An approximate
  index at this scale would add moving parts and lose precision for nothing. Past roughly a million
  passages, reach for `sqlite-vec` or pgvector.

Measured on 12 one-hour meetings, for the same question: packing every transcript was ~130k tokens
per message; minutes + retrieved passages is ~20k. The gap widens with every meeting added,
because the old path grows with transcript size and this one grows only with the minutes.

### Running it

New meetings are indexed automatically at the end of processing. For meetings that predate the
feature, on the AWS server:

```bash
cd ~/meetly
C="sudo docker compose -f $PWD/aws/docker-compose.yml"

$C exec app python -m app.backfill --dry-run   # report what would happen, spend nothing
$C exec app python -m app.backfill             # index them
$C exec app python -m app.backfill --rebuild   # after changing EMBED_MODEL
```

Locally or on Colab, without Docker: `python -m app.backfill`

| Variable | Default | What it does |
|---|---|---|
| `EMBED_MODEL` | `text-embedding-3-small` | Change it and you must `--rebuild`: vectors from two models are not comparable |
| `RETRIEVE_K` | `14` | Passages sent to the model per question |
| `SEARCH_ENABLED` | `1` | `0` reverts the chat to packing transcripts |
| `SEARCH_MIN_CHARS` | `500000` | Total transcript below which search stays off and everything is packed |

### If the index breaks

Indexing is the last step of processing and sits in a `try/except` of its own. A meeting that was
transcribed, summarized and emailed is a finished meeting, even if indexing failed. The
"all meetings" chat falls back to the old packing by itself, and a later retry or
`python -m app.backfill` picks the meeting up.

---

## Deploy on AWS (one EC2 server)

This is how [meetly.cyou](https://meetly.cyou) runs: one small Ubuntu 24.04 instance, Docker
Compose, and Caddy terminating HTTPS automatically.

```bash
git clone https://github.com/howxyz/MEETLY.git meetly
cd meetly
bash aws/setup.sh
```

`aws/setup.sh` installs Docker, adds swap, asks once for the keys below and saves them to
`aws/.env` (mode 600, git-ignored), then builds and starts everything. It is safe to re-run: it
keeps your keys and data and just rebuilds.

It asks for: `GEMINI_API_KEY`, `OPENAI_API_KEY`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`,
`SMTP_USER`, `SMTP_PASSWORD`.

Then add the printed callback URL in Google Cloud → Credentials → your OAuth client →
**Authorized redirect URIs**: `https://your-host/auth/callback`

To use your own domain, point its DNS at the instance and set `SITE_HOST=your-domain` in
`aws/.env` before re-running the script.

Meetings live in `/opt/meetly/data` on the host, mounted into the container at `/data`.

**Updating:**

```bash
cd ~/meetly
git pull
bash aws/setup.sh
```

Use `setup.sh` rather than `docker compose up` directly — it is what sets `SITE_HOST` and
`MEETLY_DATA`.

```bash
# logs
sudo docker compose -f ~/meetly/aws/docker-compose.yml logs -f app
```

---

## Try it on Colab first

```python
from google.colab import drive
drive.mount('/content/drive')
%cd /content/drive/MyDrive/meeting-web
!pip install -q -r requirements.txt
%run colab_run.py
```

It asks for the keys and prints a URL. Open it and sign in with any email — that is dev-login mode.

- To see it as an invited attendee, open the URL in a private window and sign in as one of them.
- Uploads from the device are capped around 100 MB on Colab (a tunnel limit). Use a Drive link for
  large recordings. No such cap on AWS or Cloud Run.
- Meetings are saved in `data/` inside the project. Delete that folder to start clean.

### Real Google sign-in from Colab

Google needs a stable redirect URL, and the Cloudflare tunnel changes every run, so use a free
ngrok domain:

1. Sign up at [ngrok.com](https://ngrok.com). Copy your token from **Your Authtoken** and claim the
   free domain from **Domains** (e.g. `abc-xyz.ngrok-free.app`).
2. In [console.cloud.google.com](https://console.cloud.google.com) → **Google Auth Platform**:
   - **Branding**: app name and your email.
   - **Audience**: **External** → **Publish app**.
   - **Clients** → **Create client** → **Web application** → **Authorized redirect URIs**:
     `https://your-domain.ngrok-free.app/auth/callback`
3. In Colab, under the 🔑 Secrets icon, add four secrets with **Notebook access** on:
   `NGROK_AUTHTOKEN`, `NGROK_DOMAIN`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`
4. Run `%run colab_run.py`. The URL is now stable and anyone can sign in with Google.

The site stays up only while the Colab cell is running.

---

## The site's email account (once)

1. Create a Gmail account for the site, e.g. `meetingminutes.app@gmail.com`.
2. Turn on **2-Step Verification**: myaccount.google.com → Security.
3. Create an App Password at myaccount.google.com/apppasswords — 16 letters.
4. Those two are `SMTP_USER` and `SMTP_PASSWORD`.

Attendees receive the minutes from **Meetly**, with the organizer's name and address in the body,
and replies go to the organizer. Gmail allows roughly 500 emails a day; past that, move to an email
service on a dedicated domain.

### The PDF of the minutes

Meetly builds the PDF itself, in its own brand (black and red with the logo) — no Google Docs and
no extra integration. It is attached to the email and downloadable from the meeting page. Arabic
meetings produce a right-to-left document.

### Chatbot questions in the email

The email carries ready-made questions about that meeting. Clicking one signs the attendee in
(Google suggests the same address the minutes were sent to) and lands them in the chat with the
question already asked.

---

## Deploy on Google Cloud Run (alternative)

Requires a project with billing enabled on [console.cloud.google.com](https://console.cloud.google.com).

1. Open [Cloud Shell](https://shell.cloud.google.com) — a terminal in the browser, nothing to install.
2. Upload the project (⋮ → Upload), then:
   ```bash
   unzip meetly.zip && cd meeting-web
   gcloud config set project YOUR_PROJECT
   cp deploy.env.example deploy.env
   nano deploy.env        # fill in the keys, then Ctrl+O, Enter, Ctrl+X
   bash deploy.sh
   ```
3. It prints the site URL.

Then set up the OAuth client as described above, copy **Client ID** and **Client secret** into
`deploy.env`, and run `bash deploy.sh` again. Long recordings run as a Cloud Run Job so they are
never cut off by a request timeout.

To update: change the code or `deploy.env` and run `bash deploy.sh` again.

---

## Limits and safety

- Per user: `MAX_MEETINGS_PER_DAY` meetings a day, each recording up to `MAX_VIDEO_MINUTES` minutes.
- People see only their own meetings and the ones they were invited to.
- Recordings are deleted once processed (and after 3 days at most if processing failed).
- Transcription retries on rate limits and server errors instead of giving up, and re-runs any part
  whose timestamps came back broken.
- `aws/.env` and `deploy.env` hold your secrets. Both are git-ignored. Never upload them anywhere.
