"""Beta scope: the running app is routing only.

Google sign-in, rentals, Stripe payments, rewards, and missing-bike reporting are
kept in the codebase but unhooked from the app unless accounts are enabled
(`app.ACCOUNTS_ENABLED` / `create_app(accounts=True)` / BIKEBETTER_ENABLE_ACCOUNTS=1).
These tests pin that boundary so the beta can't quietly regrow the account surface,
and so the preserved code still wires back in on demand.
"""
from pathlib import Path

import pytest

from app import create_app
from traffic import TrafficCache

ACCOUNT_ROUTES = ("/rentals", "/missing")
ACCOUNT_BLUEPRINT_ROUTES = ("/api/payments/checkout", "/api/rewards/checkout")


def client(tmp_path, accounts):
    # Router is unavailable (no cache), which is fine: these routes and /api/config
    # do not need routing data, and the routing API isn't under test here.
    return create_app(cache_path=tmp_path / "missing.pkl", traffic=TrafficCache(None),
                      accounts=accounts).test_client()


def test_routing_only_beta_hides_the_account_surface(tmp_path):
    beta = client(tmp_path, accounts=False)
    for route in ACCOUNT_ROUTES + ACCOUNT_BLUEPRINT_ROUTES:
        assert beta.get(route).status_code == 404, f"{route} must be absent in the routing-only beta"
    config = beta.get("/api/config").get_json()
    assert "carto_key" in config
    assert "firebase" not in config and "payments" not in config


def test_the_map_page_still_serves(tmp_path):
    assert client(tmp_path, accounts=False).get("/").status_code == 200


def test_accounts_can_be_re_enabled(tmp_path):
    full = client(tmp_path, accounts=True)
    assert full.get("/rentals").status_code == 200
    assert full.get("/missing").status_code == 200
    config = full.get("/api/config").get_json()
    assert "firebase" in config and "payments" in config
    # The payments blueprint is wired, so the route exists (not 404). Its exact auth
    # behaviour with default dependencies is covered by test_payments.py.
    assert full.post("/api/payments/checkout", json={"requestId": "x"}).status_code != 404
