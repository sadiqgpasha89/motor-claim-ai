"""Guards the public static site's honesty: the demo disclaimer must stay, and static code must not call a backend."""
from __future__ import annotations

import re
from pathlib import Path

SITE = Path(__file__).resolve().parents[2] / "site"
ROOT = SITE.parent


def test_index_keeps_the_demo_disclaimer():
    html = (SITE / "index.html").read_text(encoding="utf-8")
    assert 'id="demo-disclaimer"' in html
    assert "Simulated / Synthetic" in html
    assert "does not call the backend" in html
    assert "status.html" in html


def test_status_page_keeps_the_disclaimer_and_its_paths_exist():
    html = (SITE / "status.html").read_text(encoding="utf-8")
    assert 'id="demo-disclaimer"' in html
    for path in re.findall(r"<code>([\w./-]+)</code>", html):
        if "/" in path:
            assert (ROOT / path).exists(), f"status.html references missing path {path}"


def test_only_live_status_script_may_call_the_network():
    for js in SITE.glob("*.js"):
        if js.name in {"live-status.js"}:
            continue
        text = js.read_text(encoding="utf-8")
        assert not re.search(r"\bfetch\(|XMLHttpRequest|new WebSocket", text), f"{js.name} must stay static"


def test_public_build_has_no_live_api_configured():
    assert re.search(r'apiBase:\s*""', (SITE / "live-config.js").read_text(encoding="utf-8"))


def test_autonomous_labels_are_qualified_as_simulated():
    app = (SITE / "app.js").read_text(encoding="utf-8")
    assert '"Autonomous OK"' not in app
    assert "Simulated: Autonomous OK" in app


def test_documented_defaults_match_config():
    from packages.config import Settings

    s = Settings(_env_file=None)
    assert s.ai_provider_mode == "stub" and s.integration_mode == "mock"
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "AI_PROVIDER_MODE=stub" in readme and "INTEGRATION_MODE=mock" in readme
