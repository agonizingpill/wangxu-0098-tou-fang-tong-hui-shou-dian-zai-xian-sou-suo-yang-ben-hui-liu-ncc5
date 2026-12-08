-- Field-clue ranking: feedback is aggregated per reported point and the exact
-- revision it was observed against, with an observed-time recency window.
CREATE INDEX IF NOT EXISTS drop_feedback_point_revision_idx
    ON drop_feedback(point_code, revision_id);

CREATE INDEX IF NOT EXISTS drop_feedback_observed_at_idx
    ON drop_feedback(observed_at);

-- Supports the per-consultation newest-verdict scan used by search ranking.
CREATE INDEX IF NOT EXISTS drop_feedback_order_verdict_idx
    ON drop_feedback(search_id, point_code, observed_at DESC, id DESC);
