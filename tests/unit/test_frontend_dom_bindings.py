"""Keep JavaScript click bindings aligned with the rendered dashboard DOM."""

from html.parser import HTMLParser
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]


class _IdParser(HTMLParser):
  def __init__(self):
    super().__init__()
    self.ids: set[str] = set()

  def handle_starttag(self, tag, attrs):
    for key, value in attrs:
      if key == "id" and value:
        self.ids.add(value)


def test_every_bind_click_target_exists_in_dashboard_html():
  parser = _IdParser()
  parser.feed((ROOT / "frontend" / "index.html").read_text(encoding="utf-8"))
  source = (ROOT / "frontend" / "assets" / "app.js").read_text(encoding="utf-8")
  targets = re.findall(r"_bindClick\(\s*['\"]#([^'\"]+)['\"]", source)

  assert targets, "expected to find at least one _bindClick selector"
  missing = sorted(set(targets) - parser.ids)
  assert not missing, f"_bindClick selectors with no matching HTML id: {missing}"


def test_runner_buttons_and_onboarding_signin_are_bound_to_their_dom_ids():
  source = (ROOT / "frontend" / "assets" / "app.js").read_text(encoding="utf-8")
  for target in ("btn-toggle-poller", "btn-run-tick-sync", "onboarding-signin-cta"):
    assert f"_bindClick('#{target}'" in source


def test_live_selectors_use_universe_metadata_and_backtest_labels_history():
  source = (ROOT / "frontend" / "assets" / "app.js").read_text(encoding="utf-8")
  assert "filter(s => s.is_live_universe)" in source
  assert "(hist · ${s.latest_session_date" in source
