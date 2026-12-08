"""Cache primary responses by catalog/feedback generation and exact request window."""

from datetime import timezone
from hashlib import sha256
import json

from redis import Redis

from core.config import PROJECT_ID, REDIS_URL

cache = Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=0.35, socket_timeout=0.35)


def state_generation(conn):
    """Monotone-ish generation of everything that can change a ranked board.

    Published revisions change the rule catalog; appended feedback (including
    corrections) changes the field-clue ranking. Count plus max id makes every
    append move the generation, so a late report cannot keep serving a stale
    board from the short-lived cache.
    """
    row = conn.execute(
        """SELECT (SELECT count(*) FROM drop_revisions) AS revision_count,
                  (SELECT count(*) FROM drop_feedback) AS feedback_count,
                  (SELECT coalesce(max(id), 0) FROM drop_feedback) AS feedback_max_id"""
    ).fetchone()
    return {
        "revisions": row["revision_count"],
        "feedback_rows": row["feedback_count"],
        "feedback_max_id": row["feedback_max_id"],
    }


def primary_results(conn, query, compute):
    generation = state_generation(conn)
    payload = query.model_dump(mode="json")
    payload["event_at"] = query.event_at.astimezone(timezone.utc).isoformat()
    material = json.dumps([generation, payload], sort_keys=True).encode()
    key = f"{PROJECT_ID}:drop-search:{sha256(material).hexdigest()}"
    cached = cache.get(key)
    if cached is not None:
        return json.loads(cached), "cache_hit"
    selected = compute()
    cache.set(key, json.dumps(selected, ensure_ascii=False), ex=45)
    return selected, "cache_miss"
