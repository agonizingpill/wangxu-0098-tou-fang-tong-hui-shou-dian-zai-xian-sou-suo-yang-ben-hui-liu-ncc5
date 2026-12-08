"""Find eligible collection points, blend field clues, and persist what was shown."""

from datetime import timedelta, timezone
from json import JSONDecodeError

from redis.exceptions import RedisError

from core.errors import DomainError
from domain.catalog import effective_points
from domain.contracts import Route
from domain.policies import current, fallback_sites
from domain.route_cache import primary_results
from domain.signals import (
    BUCKET_FARTHER,
    BUCKET_NEARBY,
    BUCKET_UNAVAILABLE,
    DEFAULT_NEAR_DISTANCE,
    active_signals,
    annotate,
    board_sort_key,
    sort_unavailable,
)

LOCAL_ZONE = timezone(timedelta(hours=8))


def _base_key(point):
    return (point["distance"], -point["intake_score"], point["point_code"])


def eligible(conn, query):
    """Hard rule filter: active revision, accepted material, open window, distance cap."""
    local = query.event_at.astimezone(LOCAL_ZONE)
    minute = local.hour * 60 + local.minute
    candidates = {}
    for point in effective_points(conn, query.event_at):
        if not point["active"] or query.material.value not in point["materials"]:
            continue
        if not point["opens"] <= minute < point["closes"]:
            continue
        distance = abs(point["grid_x"] - query.grid_x) + abs(point["grid_y"] - query.grid_y)
        if distance <= query.maximum_distance:
            candidates[point["code"]] = {
                "point_code": point["code"], "name": point["name"], "district": point["district"],
                "revision_id": point["revision_id"], "distance": distance, "intake_score": point["intake_score"],
            }
    return candidates


def analyze(conn, query):
    """Return every eligible candidate annotated with its current field clue.

    The annotation carries the signal state, a proximity band (``near``/``far``)
    and the presentation bucket. Ranking never turns a clue into a hard filter:
    eligibility stays entirely driven by the published rule revisions.
    """
    candidates = eligible(conn, query)
    signals = active_signals(conn, query.event_at, query.material.value)
    near_radius = query.near_distance
    if near_radius is None:
        near_radius = min(query.maximum_distance, DEFAULT_NEAR_DISTANCE)
    rows = [
        annotate(
            candidate,
            signals.get((candidate["point_code"], candidate["revision_id"])),
            near_radius,
        )
        for candidate in candidates.values()
    ]
    return rows, near_radius


def build_sections(rows, board, near_radius, maximum_distance):
    """Split the candidate universe into 正常附近 / 暂缺 / 更远备选 sections."""
    nearby = sorted((r for r in rows if r["bucket"] == BUCKET_NEARBY), key=_base_key)
    farther = sorted((r for r in rows if r["bucket"] == BUCKET_FARTHER), key=_base_key)
    unavailable = sort_unavailable([r for r in rows if r["bucket"] == BUCKET_UNAVAILABLE])
    nearby_gaps = [r for r in unavailable if r["distance_band"] == "near"]
    recommendations = [point for point in board if not point["caution"]]

    if nearby:
        status = "available"
        message = "附近存在可正常推荐的接收点"
    elif nearby_gaps:
        status = "nearby_gap"
        message = "附近暂缺可正常推荐的点：最近的登记点存在近期拒收线索，已单列暂缺"
    elif unavailable:
        status = "caution_only"
        message = "查询半径内的登记点均带近期拒收线索，需现场复核后再前往"
    elif farther:
        status = "nearby_gap"
        message = "附近没有合适替代点，以下为查询半径内的更远备选"
    else:
        status = "no_candidate"
        message = "查询半径内没有符合开放时间与接收条件的投放点"

    availability = {
        "status": status,
        "near_radius": near_radius,
        "maximum_distance": maximum_distance,
        "nearby_count": len(nearby),
        "farther_alternative_count": len(farther),
        "unavailable_count": len(unavailable),
        "nearby_gap_codes": [point["point_code"] for point in nearby_gaps],
        "message": message,
    }
    return {
        # Canonical section lists.
        "nearby": nearby,
        "farther_alternatives": farther,
        "unavailable": unavailable,
        "nearby_gaps": nearby_gaps,
        "recommendations": recommendations,
        "availability": availability,
        "near_radius": near_radius,
        # Convenience aliases for callers that use the other vocabulary.
        "nearby_recommendations": nearby,
        "far_alternatives": farther,
        "distant_alternatives": farther,
        "gaps": unavailable,
        "groups": {
            "nearby": nearby,
            "recommendations": recommendations,
            "unavailable": unavailable,
            "nearby_gaps": nearby_gaps,
            "farther_alternatives": farther,
        },
    }


def primary_payload(conn, query):
    """Compute the signal-aware board plus the separated result sections."""
    rows, near_radius = analyze(conn, query)
    ordered = sorted(rows, key=board_sort_key)
    board = ordered[: query.max_results]
    sections = build_sections(rows, board, near_radius, query.maximum_distance)
    return {"exposures": board, "sections": sections}


def fallback_payload(conn, query):
    """Curated review checklist order, still filtered and annotated."""
    rows, near_radius = analyze(conn, query)
    by_code = {point["point_code"]: point for point in rows}
    board = [
        by_code[code]
        for code in fallback_sites(conn, query.material.value)
        if code in by_code
    ][: query.max_results]
    sections = build_sections(rows, board, near_radius, query.maximum_distance)
    return {"exposures": board, "sections": sections}


def search(conn, query, actor):
    policy = current(conn)
    if policy is None:
        raise DomainError(503, "尚未配置查询策略")
    if policy["mode"] == Route.FALLBACK:
        payload = fallback_payload(conn, query)
        selected = payload["exposures"]
        route, reason = Route.FALLBACK, "policy_override"
    else:
        try:
            payload, reason = primary_results(conn, query, lambda: primary_payload(conn, query))
            selected = payload["exposures"]
            route = Route.PRIMARY
        except (RedisError, JSONDecodeError):
            payload = fallback_payload(conn, query)
            selected = payload["exposures"]
            route, reason = Route.FALLBACK, "cache_failure"

    impression = conn.execute(
        """INSERT INTO drop_searches(event_at,material,grid_x,grid_y,max_results,maximum_distance,
                   policy_id,route,route_reason,requested_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING id,event_at,material,policy_id,route,route_reason""",
        (
            query.event_at, query.material.value, query.grid_x, query.grid_y, query.max_results,
            query.maximum_distance, policy["id"], route.value, reason, actor,
        ),
    ).fetchone()
    for rank, point in enumerate(selected, start=1):
        point["rank"] = rank
        conn.execute(
            """INSERT INTO drop_exposures(search_id,point_code,revision_id,rank,distance)
               VALUES (%s,%s,%s,%s,%s)""",
            (impression["id"], point["point_code"], point["revision_id"], rank, point["distance"]),
        )
    return {"search": impression, "exposures": selected, **payload["sections"]}
