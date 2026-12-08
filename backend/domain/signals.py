"""Derive soft field-rejection clues from appended exposure feedback.

A ``declined`` report is a clue about the point's current acceptance situation,
not a permanent blacklist entry:

* clues are evaluated as-of the query event instant and only the recent window
  counts (the scenario speaks of reports within the last week);
* each consultation contributes its newest feedback row in its correction chain
  (a later ``accepted`` correction replaces the earlier decline);
* clues are scoped to the exact rule revision the feedback was recorded against.
  Once the point publishes a newer acceptance-rule revision that the query reads,
  the old declines no longer describe the current rules and therefore expire;
* the result only adjusts ranking and presentation. Eligibility (active flag,
  material, open window, distance) stays governed by the published revisions.

Late feedback rows are simply committed before the next request, so they only
influence rankings computed after their insertion; persisted exposure boards
and materialized samples keep the basis recorded at their own time.
"""

from datetime import timedelta

#: Reports older than this relative to the query event instant are stale clues.
SIGNAL_LOOKBACK_DAYS = 7

#: Number of distinct consultation orders still reporting the point as
#: declined on the current revision before the clue changes ranking. A single
#: rejection stays an annotated clue (never a ban); the scenario in the brief
#: is three separate tickets reporting the same glass point within a week.
SIGNAL_DEMOTION_MIN_ORDERS = 3

#: Manhattan distance (grid units) treated as the immediate neighbourhood when
#: the caller does not supply an explicit ``near_distance``.
DEFAULT_NEAR_DISTANCE = 5

#: Sort tier for points carrying an active demotion clue: after clean points.
TIER_CLEAN = 0
TIER_CAUTION = 1

BUCKET_NEARBY = "nearby"
BUCKET_FARTHER = "farther_alternative"
BUCKET_UNAVAILABLE = "unavailable"

STATE_ACTIVE_DECLINE = "active_decline"
STATE_DECLINE_CLUE = "decline_clue"
STATE_RECENT_ACCEPTED = "recent_accepted"


def _iso(value):
    return value.isoformat() if value is not None else None


def active_signals(conn, event_at, material):
    """Return ``{(point_code, revision_id): signal_view}`` for the query.

    ``signal_view`` is JSON-native (timestamps rendered as ISO strings) so the
    search response and the 45-second Redis payload can both serialize it.
    """
    since = event_at - timedelta(days=SIGNAL_LOOKBACK_DAYS)
    rows = conn.execute(
        """
        WITH latest_verdict AS (
            SELECT DISTINCT ON (f.search_id, f.point_code)
                   f.search_id, f.point_code, f.revision_id, f.outcome,
                   f.observed_at, f.id
              FROM drop_feedback f
              JOIN drop_searches s ON s.id = f.search_id
             WHERE s.material = %s
               AND f.observed_at <= %s
               AND f.observed_at >= %s
             ORDER BY f.search_id, f.point_code, f.observed_at DESC, f.id DESC
        )
        SELECT point_code, revision_id, outcome, observed_at, id
          FROM latest_verdict
        """,
        (material, event_at, since),
    ).fetchall()

    aggregated = {}
    for row in rows:
        key = (row["point_code"], row["revision_id"])
        sig = aggregated.get(key)
        if sig is None:
            sig = {
                "point_code": row["point_code"],
                "revision_id": row["revision_id"],
                "decline_orders": 0,
                "accepted_orders": 0,
                "last_outcome": row["outcome"],
                "last_observed_at": row["observed_at"],
                "last_feedback_id": row["id"],
            }
            aggregated[key] = sig
        if row["outcome"] == "declined":
            sig["decline_orders"] += 1
        elif row["outcome"] == "accepted":
            sig["accepted_orders"] += 1
        if (row["observed_at"], row["id"]) > (sig["last_observed_at"], sig["last_feedback_id"]):
            sig["last_outcome"] = row["outcome"]
            sig["last_observed_at"] = row["observed_at"]
            sig["last_feedback_id"] = row["id"]

    views = {}
    for key, sig in aggregated.items():
        latest_is_decline = sig["last_outcome"] == "declined"
        demoted = latest_is_decline and sig["decline_orders"] >= SIGNAL_DEMOTION_MIN_ORDERS
        if demoted:
            state = STATE_ACTIVE_DECLINE
            reason = "recent_field_decline_quorum"
        elif sig["last_outcome"] == "accepted":
            state = STATE_RECENT_ACCEPTED
            reason = "later_accepted"
        else:
            state = STATE_DECLINE_CLUE
            reason = "below_report_quorum"
        views[key] = {
            "point_code": sig["point_code"],
            "revision_id": sig["revision_id"],
            "state": state,
            # ``active`` is the ranking/bucket action switch: only a quorum of
            # un-recovered decline reports demotes the point.
            "active": demoted,
            "decline_clue": sig["decline_orders"] > 0,
            "required_decline_orders": SIGNAL_DEMOTION_MIN_ORDERS,
            "decline_orders": sig["decline_orders"],
            "accepted_orders": sig["accepted_orders"],
            "last_outcome": sig["last_outcome"],
            "last_observed_at": _iso(sig["last_observed_at"]),
            "last_feedback_id": sig["last_feedback_id"],
            "lookback_days": SIGNAL_LOOKBACK_DAYS,
            "reason": reason,
        }
    return views


def annotate(candidate, signal, near_radius):
    """Attach signal and proximity/bucket metadata to one eligible candidate."""
    view = dict(candidate)
    caution = bool(signal and signal["active"])
    band = "near" if candidate["distance"] <= near_radius else "far"
    if caution:
        bucket = BUCKET_UNAVAILABLE
    elif band == "near":
        bucket = BUCKET_NEARBY
    else:
        bucket = BUCKET_FARTHER
    view["signal"] = signal
    view["caution"] = caution
    view["distance_band"] = band
    view["bucket"] = bucket
    return view


def board_sort_key(point):
    """Signal-aware ordering: clean picks first, then distance/score/code."""
    return (
        TIER_CAUTION if point["caution"] else TIER_CLEAN,
        point["distance"],
        -point["intake_score"],
        point["point_code"],
    )


def sort_unavailable(points):
    """Order the 暂缺/caution bucket: strongest, newest clues first."""
    ordered = sorted(points, key=lambda p: (p["distance"], p["point_code"]))
    ordered.sort(
        key=lambda p: (
            int((p.get("signal") or {}).get("decline_orders", 0)),
            (p.get("signal") or {}).get("last_observed_at") or "",
        ),
        reverse=True,
    )
    return ordered
