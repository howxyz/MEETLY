"""Build the cross-meeting search index for meetings that were processed before it existed.

    python -m app.backfill                 # index every finished meeting that is not indexed yet
    python -m app.backfill --rebuild        # re-index everything (needed after changing EMBED_MODEL)
    python -m app.backfill --dry-run        # just report what would happen
    python -m app.backfill <id> [<id>...]   # only these meetings

Run it inside the container, where DATA_DIR and the API key are already set:

    docker compose exec app python -m app.backfill
"""
import sys

from . import config, index
from .store import get_store


def _all_meetings():
    """Every meeting in the store, whoever owns it (this is an admin script, not a request)."""
    store = get_store()
    if hasattr(store, "_all"):                      # LocalStore: JSON files on disk
        return store._all()
    return [s.to_dict() for s in store.col.stream()]   # FirestoreStore


def main(argv):
    rebuild = "--rebuild" in argv
    dry = "--dry-run" in argv
    only = [a for a in argv if not a.startswith("-")]

    if not config.SEARCH_ENABLED:
        print("SEARCH_ENABLED=0, so the index is switched off. Nothing to do.")
        return 0

    meetings = [m for m in _all_meetings() if m.get("status") == "done" and m.get("transcript")]
    if only:
        meetings = [m for m in meetings if m["id"] in set(only)]
        missing = set(only) - {m["id"] for m in meetings}
        for mid in sorted(missing):
            print(f"⚠️  {mid}: not found, not finished, or has no transcript")

    # meetings indexed before meeting routing existed have no summary vector yet: index them again
    done = set() if rebuild else index.indexed_ids() - index.ids_without_card()
    todo = [m for m in meetings if m["id"] not in done]
    skipped = len(meetings) - len(todo)

    print(f"{len(meetings)} finished meeting(s); {len(todo)} to index"
          + (f", {skipped} already indexed" if skipped else "")
          + (" [REBUILD]" if rebuild else ""))
    if dry:
        for m in todo:
            chunks = index.chunk_transcript(m.get("transcript", ""), m.get("duration_sec"), m.get("analysis"))
            print(f"  would index {m['id']}  {m.get('title', '')!r}  -> {len(chunks)} passages")
        return 0

    total, failed = 0, []
    for i, m in enumerate(todo, start=1):
        label = f"[{i}/{len(todo)}] {m['id']} {m.get('title', '')!r}"
        try:
            n = index.index_meeting(m["id"], m, log=lambda s: None)
            total += n
            print(f"  ✅ {label} -> {n} passages")
        except Exception as e:
            failed.append(m["id"])
            print(f"  ❌ {label} -> {type(e).__name__}: {e}")

    print(f"\nIndexed {total} passages from {len(todo) - len(failed)} meeting(s) into {index.db_path()}")
    if failed:
        print(f"Failed: {', '.join(failed)}  (re-run to try them again)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
