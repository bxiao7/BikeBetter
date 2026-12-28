"""Wording rules for the map page."""
import re
from pathlib import Path


def test_page_copy_for_the_new_model_avoids_the_word_safe():
    # The user's rule for scoring-v4 copy: say "fewer recorded collisions", never "safer" or
    # "safe". (The pre-existing "Safety score" label and the API field `safer` are not copy.)
    html = (Path(__file__).resolve().parents[1] / "index.html").read_text()
    assert not re.search(r"safest|safer (route|street|way|path|than|one)|\bsafe\b", html, re.IGNORECASE)
    assert "fewer recorded collisions per rider" in html
