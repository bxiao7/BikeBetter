"""Route score: a transparent 0-100 index for comparing routes, not a prediction.

    score = 100 - collision penalty - lane penalty - traffic penalty, clamped to 0..100

* Collision penalty: the route's recorded-collision rate relative to ridership, per km,
  as a multiple of what a rider typically meets on this map (`risk_ratio`, from
  routing.Router.describe). A typical route loses RISK_POINTS; one with half the typical
  rate loses half that. Routes under 1 km are divided by 1 km so a very short trip is
  not blown up.
* Lane penalty: the share of the route with no bike lane, times NO_LANE_PENALTY. A
  painted lane counts as half a protected one.
* Traffic penalty: only when live traffic data is available. The share of the route
  that runs along HERE-reported congested roads, times MAX_TRAFFIC_PENALTY.

All three rest on incomplete data. Ridership is estimated on most streets, a low rate is
not proof that a street is free of danger, lanes are matched approximately, and
congested car traffic is not the same thing as danger to a cyclist. The score is not
calibrated to injury outcomes.
"""
from __future__ import annotations

RISK_POINTS = 30.0               # points lost at the map's typical collision rate per km
MAX_COLLISION_PENALTY = 60.0
NO_LANE_PENALTY = 15.0           # points lost by a route with no bike lane at all
PAINTED_LANE_CREDIT = 0.5        # a painted lane counts as this much of a protected one
MIN_DISTANCE_KM = 1.0            # shorter paths are divided by 1 km, not their own length
MAX_TRAFFIC_PENALTY = 30.0

CONGESTED_JAM_FACTOR = 4.0       # HERE jamFactor at or above this counts as congested
TRAFFIC_MATCH_M = 15.0           # a route point this close to a congested road is on it
MIN_OVERLAP_M = 40.0             # shorter overlaps are crossings, not riding along the road


def _clamp(value, low, high):
    return max(low, min(high, value))


def collision_penalty(risk_ratio):
    """Points lost to recorded collisions: the rate relative to typical, scaled and capped."""
    return _clamp(RISK_POINTS * float(risk_ratio), 0.0, MAX_COLLISION_PENALTY)


def lane_penalty(protected_share, painted_share=0.0):
    """Points lost to riding without a bike lane. Shares are of route length, 0 to 1."""
    covered = _clamp(float(protected_share) + PAINTED_LANE_CREDIT * float(painted_share), 0.0, 1.0)
    return NO_LANE_PENALTY * (1.0 - covered)


def traffic_penalty(congested_share):
    """Points lost to congestion: the congested share of the route (0 to 1) times the maximum."""
    return MAX_TRAFFIC_PENALTY * _clamp(float(congested_share), 0.0, 1.0)


def safety_score(risk_ratio, protected_share=0.0, painted_share=0.0, congested_share=None):
    """Score one route. Pass congested_share=None when live traffic is unavailable."""
    collisions = collision_penalty(risk_ratio)
    lanes = lane_penalty(protected_share, painted_share)
    inputs = ["collisions", "lanes"]
    traffic = share = None
    if congested_share is not None:
        share = _clamp(float(congested_share), 0.0, 1.0)
        traffic = traffic_penalty(share)
        inputs.append("traffic")
    score = _clamp(100.0 - collisions - lanes - (traffic or 0.0), 0.0, 100.0)
    return {
        "score": int(round(score)),
        "inputs": inputs,
        "collision_penalty": round(collisions, 1),
        "lane_penalty": round(lanes, 1),
        "traffic_penalty": None if traffic is None else round(traffic, 1),
        "congested_share": None if share is None else round(share, 3),
    }
