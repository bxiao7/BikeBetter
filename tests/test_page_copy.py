"""Wording rules for the map page."""
import re
from pathlib import Path


def test_page_copy_for_the_new_model_avoids_the_word_safe():
    # The user's rule for scoring-v4 copy: say "fewer recorded collisions", never "safer" or
    # "safe". (The pre-existing "Safety score" label and the API field `safer` are not copy.)
    html = (Path(__file__).resolve().parents[1] / "index.html").read_text()
    assert not re.search(r"safest|safer (route|street|way|path|than|one)|\bsafe\b", html, re.IGNORECASE)
    assert "fewer recorded collisions per rider" in html


def test_your_route_comes_first_and_the_direct_route_is_the_compact_card():
    # The user's layout: the suggested route on top and prominent, the direct route below
    # it as a smaller reference card.
    html = (Path(__file__).resolve().parents[1] / "index.html").read_text()
    yours, direct = html.index('class="route-card your-route"'), html.index('class="route-card direct-route"')
    assert yours < direct < html.index('id="delta"')
    assert html.index('id="safer-eta"') < html.index('id="direct-eta"')
    big = float(re.search(r"\n      \.big-number \{\s*font-size: (\d+)px", html).group(1))
    small = float(re.search(r"\n      \.direct-route \.big-number \{\s*font-size: (\d+)px", html).group(1))
    assert small <= big / 2
    legend = html[html.index('class="panel legend"'):]
    assert legend.index("Your route") < legend.index("Direct route")
