"""Static checks for the cueplayback.net website in website/.

The site is deployed as-is to a cPanel public_html folder, so everything here is
checked from that root: internal links and assets resolve, every page carries the
shared footer and ownership notice, the download buttons use the fixed
latest-release URLs, and the manual only names UI labels that exist in the app.
"""
from __future__ import annotations

import hashlib
import html
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "website"
PAGES = sorted(SITE.glob("*.html"))
TEXT_SUFFIXES = {".html", ".css", ".js", ".php", ".svg", ".txt", ".xml", ".jsonld", ""}

PUBLIC_EMAIL = "admin@610-ventures.com"
OWNER_URL = "https://610-ventures.com"
LATEST = "https://github.com/610media/cueplayback/releases/latest/download/"

# Names that must never appear on the site, stored only as SHA-256 digests of the
# lower-cased word so the words themselves are not written into the repository.
FORBIDDEN_WORD_DIGESTS = {
    "28f2491893df270101658350d510130e6483b67de3e2f7ff1eb779ace89263eb",
    "0e0af99f1daf28ce1720a32f2a30cfdf9580daac02f94bb07fb1b45112e96c5a",
}


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[tuple[str, str]] = []
        self.ids: set[str] = set()
        self.ui_labels: list[str] = []
        self._in_ui = 0
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a:
            self.ids.add(a["id"])
        for key in ("href", "src"):
            if a.get(key):
                self.refs.append((tag, a[key]))
        if tag == "span" and a.get("class") == "ui":
            self._in_ui += 1
            self._buf = []

    def handle_endtag(self, tag):
        if tag == "span" and self._in_ui:
            self._in_ui -= 1
            self.ui_labels.append("".join(self._buf))

    def handle_data(self, data):
        if self._in_ui:
            self._buf.append(data)


def _parse(page: Path) -> _Links:
    p = _Links()
    p.feed(page.read_text(encoding="utf-8"))
    return p


def _site_text_files():
    for path in SITE.rglob("*"):
        if path.is_file() and (path.suffix.lower() in TEXT_SUFFIXES or path.name.startswith(".")):
            yield path


def test_site_has_expected_pages():
    names = {p.name for p in PAGES}
    assert {"index.html", "manual.html", "docs.html", "contact.html", "privacy.html",
            "terms.html", "eula.html", "404.html"} <= names
    for extra in ("contact-handler.php", ".htaccess", "robots.txt", "sitemap.xml", "favicon.ico",
                  "assets/css/style.css", "assets/js/main.js", "assets/js/releases.js",
                  "assets/js/console.js", "assets/img/cueplayback-logo.svg",
                  "assets/img/cueplayback-logo-on-light.svg", "assets/img/qpb-mark.svg"):
        assert (SITE / extra).is_file(), extra


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_internal_links_and_assets_resolve(page):
    parsed = _parse(page)
    ids_by_page = {p.name: _parse(p).ids for p in PAGES}
    for tag, ref in parsed.refs:
        parts = urlsplit(ref)
        if parts.scheme in ("http", "https", "mailto", "data"):
            continue
        assert not parts.scheme, f"{page.name}: unexpected scheme in {ref}"
        target_name = unquote(parts.path)
        if page.name == "404.html":
            assert ref.startswith(("/", "#")), f"404 page must use root-absolute links: {ref}"
        target = SITE / target_name.lstrip("/") if target_name else page
        assert target.is_file(), f"{page.name}: broken {tag} reference {ref}"
        if parts.fragment and target.suffix == ".html" and parts.fragment != "main":
            assert parts.fragment in ids_by_page[target.name], f"{page.name}: missing anchor {ref}"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_every_page_has_footer_and_ownership_notice(page):
    text = page.read_text(encoding="utf-8")
    hrefs = {ref for _, ref in _parse(page).refs}
    prefix = "/" if page.name == "404.html" else ""
    for target in ("index.html", "manual.html", "docs.html", "contact.html",
                   "privacy.html", "terms.html", "eula.html"):
        assert prefix + target in hrefs, f"{page.name}: footer link to {target} missing"
    assert f"mailto:{PUBLIC_EMAIL}" in hrefs
    assert OWNER_URL in hrefs
    assert "CuePlayback (QPB) is owned and operated by" in text
    assert "610 Ventures LLC" in text
    assert re.search(r'<link rel="icon" href="/?favicon\.ico"', text)
    assert 'name="viewport"' in text


def test_download_buttons_use_latest_release_urls():
    index = (SITE / "index.html").read_text(encoding="utf-8")
    assert f'href="{LATEST}CuePlayback.exe"' in index
    assert f'href="{LATEST}CuePlayback-macOS.dmg"' in index
    releases = (SITE / "assets/js/releases.js").read_text(encoding="utf-8")
    assert 'var REPO = "610media/cueplayback";' in releases
    assert '"https://api.github.com/repos/" + REPO + "/releases/latest"' in releases


def test_no_forbidden_names_anywhere_on_the_site():
    for path in _site_text_files():
        words = set(re.findall(r"[a-z0-9]+", path.read_text(encoding="utf-8", errors="ignore").lower()))
        hits = {w for w in words if hashlib.sha256(w.encode()).hexdigest() in FORBIDDEN_WORD_DIGESTS}
        assert not hits, f"{path.relative_to(SITE)} names a third-party product"


def test_only_the_public_contact_address_is_published():
    for path in _site_text_files():
        text = path.read_text(encoding="utf-8", errors="ignore").lower()
        for addr in set(re.findall(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", text)):
            assert addr in (PUBLIC_EMAIL, "no-reply@cueplayback.net"), f"{path.name}: unexpected address"


def test_pages_have_no_inline_styles_or_scripts_blocked_by_csp():
    for page in PAGES:
        text = page.read_text(encoding="utf-8")
        assert not re.search(r"\sstyle=", text), page.name
        assert not re.search(r"\son[a-z]+=", text), page.name
        for m in re.finditer(r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", text, re.S):
            attrs, body = m.group("attrs"), m.group("body").strip()
            assert "src=" in attrs or 'type="application/ld+json"' in attrs, page.name
    csp = (SITE / ".htaccess").read_text(encoding="utf-8")
    assert "script-src 'self'" in csp and "connect-src 'self' https://api.github.com" in csp


def _strip_mnemonics(text: str) -> str:
    text = re.sub(r"&(?=\w)", "", text.replace("&&", "\0")).replace("\0", "&")
    return re.sub(r"\s+", " ", text)


def test_manual_ui_labels_exist_in_the_app():
    """Every label written as <span class="ui"> must be real text from the app's source."""
    source = _strip_mnemonics("\n".join(
        p.read_text(encoding="utf-8", errors="ignore") for p in (ROOT / "src").rglob("*.py")))
    missing = set()
    for page in PAGES:
        for label in _parse(page).ui_labels:
            label = re.sub(r"\s+", " ", html.unescape(label))
            if label not in source:
                missing.add((page.name, label))
    assert not missing, sorted(missing)


def test_contact_handler_is_valid_php():
    php = shutil.which("php")
    if not php:
        pytest.skip("php not installed")
    out = subprocess.run([php, "-l", str(SITE / "contact-handler.php")], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    handler = (SITE / "contact-handler.php").read_text(encoding="utf-8")
    assert f"'{PUBLIC_EMAIL}'" in handler
    form = (SITE / "contact.html").read_text(encoding="utf-8")
    for topic in re.findall(r"'([^']+)'", handler.split("const TOPICS = [", 1)[1].split("];", 1)[0]):
        assert f'value="{html.escape(topic, quote=False)}"' in form, topic
