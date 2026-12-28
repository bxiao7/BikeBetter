"""The fixed top navbar.

Beta scope note: the running app is routing only (`app.ACCOUNTS_ENABLED` off by
default), so the MAP page navbar is now just the brand and a "Routing beta" badge
— no Rentals / Missing-bikes links and no Google sign-in. The rentals page and its
sign-in code are kept in the repo for later reintroduction, so the tests here still
guard that dormant UI, but they no longer require the two pages to share one navbar
(they intentionally differ now). Nothing here touches the network.

Changed from the pre-beta version:
* Dropped `test_both_pages_use_the_same_navbar_markup` — the map and rentals navbars
  are deliberately different in the beta, so one-navbar parity is no longer true.
* Replaced the three-link / account-controls assertions on the map page with
  `test_map_navbar_is_routing_only`, which asserts the account links and sign-in are
  gone and the beta badge is present.
* Kept the rentals-page and sign-in-wording checks (now in
  `test_rentals_navbar_is_preserved_for_later`) so the preserved code can't rot.
"""
import re
from pathlib import Path

import pytest

from app import create_app
from traffic import TrafficCache

ROOT = Path(__file__).resolve().parent.parent
PAGES = {"map": "index.html", "rentals": "rentals.html"}


def read(*parts):
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


def navbar(html):
    match = re.search(r'<header class="site-nav">.*?</header>', html, re.S)
    assert match, "the page has no shared navbar"
    return match.group(0)


@pytest.fixture(scope="module")
def pages():
    return {name: read(file) for name, file in PAGES.items()}


def test_map_navbar_is_routing_only(pages):
    bar = navbar(pages["map"])
    assert re.search(r'site-brand-name">\s*BikeBetter\s*<', bar)
    assert re.search(r'site-city">\s*Toronto\s*<', bar)
    assert re.search(r'site-beta">\s*Routing beta\s*<', bar), "beta badge missing"
    # The account/rental surface must be gone from the beta map page.
    for gone in ('href="/rentals"', 'href="/missing"', 'id="auth-button"',
                 'id="account-name"', 'aria-label="Main"'):
        assert gone not in bar, f"{gone!r} should not be on the routing-only map navbar"
    assert "nav-auth.js" not in pages["map"], "the map page must not wire Google sign-in in the beta"


def test_rentals_navbar_is_preserved_for_later(pages):
    """The dormant rentals page keeps its full navbar so the feature can return."""
    bar = navbar(pages["rentals"])
    assert re.search(r'site-brand-name">\s*BikeBetter\s*<', bar)
    assert re.search(r'site-city">\s*Toronto\s*<', bar)
    links = re.findall(r'<a href="(/[a-z]*)"(\s+aria-current="page")?\s*>\s*([^<]+?)\s*</a\s*>', bar)
    assert [(href, label) for href, _, label in links] == [
        ("/", "Map"), ("/rentals", "Rentals"), ("/missing", "Missing bikes")]
    assert [label for _, mark, label in links if mark] == ["Rentals"], "rentals link marks itself current"
    assert 'id="account-name"' in bar and 'id="auth-button"' in bar
    assert "nav-auth.js" not in pages["rentals"]          # rentals.js wires the same button itself


def test_the_navbar_is_fixed_to_the_top_of_the_window():
    css = read("static", "navbar.css")
    block = re.search(r"\.site-nav\s*\{([^}]*)\}", css).group(1)
    assert re.search(r"position:\s*fixed", block) and re.search(r"top:\s*0", block)
    assert re.search(r"--nav-h:\s*\d+px", css)


def test_both_pages_load_the_shared_stylesheet(pages):
    for html in pages.values():
        assert 'href="/static/navbar.css"' in html


def test_the_map_page_sits_below_the_fixed_bar(pages):
    html = pages["map"]
    assert "var(--nav-h)" in re.search(r"#map\s*\{([^}]*)\}", html).group(1)
    for selector in (r"\.controls", r"\.comparison"):
        assert "var(--nav-h)" in re.search(selector + r"\s*\{([^}]*)\}", html).group(1)
    assert "page-nav" not in html, "the old floating nav must be gone"


def test_both_sign_in_scripts_use_the_same_wording():
    """Preserved sign-in code (used when accounts are re-enabled) stays consistent."""
    for name in ("nav-auth.js", "rentals.js"):
        js = read("static", name)
        for text in ("Sign in with Google", "Sign out", "Unavailable"):
            assert text in js, f"{name} is missing {text!r}"
    assert 'getElementById("auth-button")' in read("static", "nav-auth.js")


def test_the_old_rentals_header_styles_are_gone():
    css = read("static", "rentals.css")
    for leftover in (r"^\s*(header|nav)\s*[,{]", r"^\s*\.(brand|account)\b", r"^\s*#account-name\b"):
        assert not re.search(leftover, css, re.M), f"leftover rule would fight the shared navbar: {leftover}"
    assert "var(--nav-h" in css, "rentals content must clear the fixed bar"


def test_shared_assets_are_served(tmp_path):
    client = create_app(cache_path=tmp_path / "missing.pkl", traffic=TrafficCache(None)).test_client()
    for path, kind in (("/static/navbar.css", "css"), ("/static/nav-auth.js", "javascript")):
        response = client.get(path)
        assert response.status_code == 200 and kind in response.content_type
