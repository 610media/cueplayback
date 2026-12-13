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


MAC_DOWNLOADS = {  # data-platform -> (DMG, checksum file, button label)
    "macos-arm64": ("CuePlayback-macOS-arm64.dmg", "SHA256SUMS-macOS-arm64.txt", "Download for macOS (Apple Silicon)"),
    "macos-x86_64": ("CuePlayback-macOS-x86_64.dmg", "SHA256SUMS-macOS-x86_64.txt", "Download for macOS (Intel)"),
}


def test_download_buttons_use_latest_release_urls():
    index = (SITE / "index.html").read_text(encoding="utf-8")
    assert f'href="{LATEST}CuePlayback.exe"' in index
    releases = (SITE / "assets/js/releases.js").read_text(encoding="utf-8")
    assert 'var REPO = "610media/cueplayback";' in releases
    assert '"https://api.github.com/repos/" + REPO + "/releases/latest"' in releases


def _download_groups(index: str) -> list[str]:
    groups = re.findall(r"<div class=\"download-group\" data-download-group>(.*?)</div>", index, re.S)
    assert len(groups) == 2  # hero and the closing call to action
    return groups


@pytest.mark.parametrize("platform", sorted(MAC_DOWNLOADS))
def test_both_macs_get_a_one_click_native_download(platform):
    """Apple Silicon and Intel each have their own button that downloads the DMG directly from
    GitHub's latest-release URL (no release page in between), plus its checksum file."""
    dmg, sums, label = MAC_DOWNLOADS[platform]
    index = (SITE / "index.html").read_text(encoding="utf-8")
    button = (f'<a class="btn btn-download" data-platform="{platform}" data-asset="{dmg}" '
              f'href="{LATEST}{dmg}">')
    for group in _download_groups(index):
        assert button in group, platform
        body = group.split(button, 1)[1].split("</a>", 1)[0]
        assert f'<span class="lbl">{label}<small>' in body
        assert f'<span data-asset-size="{dmg}"></span>' in body
    assert index.count(f'<p class="download-note" data-platform-note="{platform}" aria-live="polite"></p>') == 2
    assert index.count(f'<a data-asset="{sums}" data-optional href="{LATEST}{sums}">') == 2
    assert index.count(f'<code class="sha" data-asset-sha256="{dmg}"></code>') == 2


def test_no_architecture_less_mac_download_is_left():
    """The old single DMG was Apple Silicon only; an Intel Mac reported it as unsupported."""
    for path in _site_text_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        assert "CuePlayback-macOS.dmg" not in text, path.name
        assert "SHA256SUMS-macOS.txt" not in text, path.name
        assert 'data-platform="macos"' not in text and 'data-platform-note="macos"' not in text, path.name


def test_releases_script_knows_both_mac_assets():
    js = (SITE / "assets/js/releases.js").read_text(encoding="utf-8")
    files = js.split("var PLATFORM_FILES = {", 1)[1].split("};", 1)[0]
    assert '"macos-arm64": "CuePlayback-macOS-arm64.dmg"' in files
    assert '"macos-x86_64": "CuePlayback-macOS-x86_64.dmg"' in files
    assert 'windows: "CuePlayback.exe"' in files
    # Version, sizes and SHA-256 digests come from the GitHub Releases API...
    assert 'el.textContent = release.tag_name' in js and "formatSize(asset.size)" in js
    assert '[data-asset-sha256]' in js and "/^sha256:([0-9a-f]{64})$/.exec(asset.digest" in js
    assert "digest: a.digest" in js  # kept in the session cache
    assert 'var CACHE_KEY = "qpb-release-v2";' in js  # old cached releases lack the new assets
    # ...and the visitor's Mac decides which button leads (both are always shown).
    assert 'getHighEntropyValues(["architecture"])' in js
    assert 'a === "arm" ? "arm64" : a === "x86" ? "x86_64"' in js
    assert 'highlight("macos-" + (arch || "arm64"))' in js


def test_requirements_list_both_kinds_of_mac():
    docs = (SITE / "docs.html").read_text(encoding="utf-8")
    req = docs.split('id="faq-requirements"', 1)[1].split("</details>", 1)[0]
    manual = (SITE / "manual.html").read_text(encoding="utf-8")
    ch1 = manual.split('id="ch1-3"', 1)[0].rsplit('id="ch1-title"', 1)[1]
    install = manual.split('id="ch1-3"', 1)[1].split('id="ch1-4"', 1)[0]
    for text in (req, ch1):
        assert "Apple Silicon" in text and "M1, M2, M3, M4" in text and "Intel" in text and "x86_64" in text
    for text in (req, install):
        assert "CuePlayback-macOS-arm64.dmg" in text and "CuePlayback-macOS-x86_64.dmg" in text
    assert "SHA256SUMS-macOS-arm64.txt" in install and "SHA256SUMS-macOS-x86_64.txt" in install
    for page in PAGES:  # both builds are native now
        assert "Rosetta" not in page.read_text(encoding="utf-8").replace("Neither needs Rosetta", "") \
            .replace("so neither needs Rosetta", ""), page.name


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


# ---- Cloudflare Turnstile ---------------------------------------------------------------
TURNSTILE_SITE_KEY = "0x4AAAAAAGsvrxAATawLKWvh"
TURNSTILE_SCRIPT = "https://challenges.cloudflare.com/turnstile/v0/api.js"


def test_contact_page_embeds_turnstile_above_the_submit_button():
    page = (SITE / "contact.html").read_text(encoding="utf-8")
    assert f'<script src="{TURNSTILE_SCRIPT}" async defer></script>' in page
    widget = f'<div class="cf-turnstile" data-sitekey="{TURNSTILE_SITE_KEY}" data-theme="dark"></div>'
    assert page.count(widget) == 1
    form = page.split('<form id="contact-form"', 1)[1].split("</form>", 1)[0]
    after_widget = form.split(widget, 1)[1]
    assert re.match(r'\s*<button class="btn btn-primary" type="submit">Send message</button>', after_widget)


def test_form_script_sends_the_token_and_resets_the_widget():
    js = (SITE / "assets/js/main.js").read_text(encoding="utf-8")
    assert 'data.set("cf-turnstile-response", token)' in js
    assert "body: data," in js
    assert "window.turnstile.reset()" in js
    # The reset runs in the final .then(), i.e. after success, a server error or a network failure.
    tail = js.split('.catch(function () { fallback("The contact form isn\'t available right now."); })', 1)[1]
    assert tail.lstrip().startswith(".then(function () {\n          resetTurnstile();")


def test_csp_allows_turnstile():
    htaccess = (SITE / ".htaccess").read_text(encoding="utf-8")
    csp = re.search(r'Content-Security-Policy "([^"]+)"', htaccess).group(1)
    directives = {d.split()[0]: d.split()[1:] for d in (x.strip() for x in csp.split(";")) if d}
    assert "https://challenges.cloudflare.com" in directives["script-src"]
    assert "https://challenges.cloudflare.com" in directives["frame-src"]
    assert '<Files "turnstile-secret.php">' in htaccess


def test_handler_verifies_turnstile_before_sending_mail():
    handler = (SITE / "contact-handler.php").read_text(encoding="utf-8")
    assert "define('TURNSTILE_SECRET_KEY'" in handler
    assert "const TURNSTILE_VERIFY_URL = 'https://challenges.cloudflare.com/turnstile/v0/siteverify';" in handler
    assert "curl_init(TURNSTILE_VERIFY_URL)" in handler
    assert "file_get_contents(TURNSTILE_VERIFY_URL, false, $context)" in handler
    for field in ("'secret'   => TURNSTILE_SECRET_KEY", "'response' => $token", "'remoteip' => client_ip()"):
        assert field in handler
    assert handler.index("'HTTP_CF_CONNECTING_IP', 'REMOTE_ADDR'") < handler.index("function turnstile_post")
    main = handler.split("// ---- method & origin", 1)[1]
    assert main.index("$verdict = turnstile_post(") < main.index("@mail(")
    assert main.index("empty($verdict['success'])") < main.index("@mail(")


def test_turnstile_secret_is_never_committed():
    """The repository is public, so the secret may only live in the git-ignored include."""
    handler = (SITE / "contact-handler.php").read_text(encoding="utf-8")
    assert not re.search(r"'0x4[0-9A-Za-z_-]{20,}'", handler)
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "website/turnstile-secret.php" in gitignore
    git = shutil.which("git")
    if git:
        tracked = subprocess.run([git, "ls-files", "website"], cwd=ROOT, capture_output=True, text=True).stdout
        assert "turnstile-secret.php" not in tracked


def _run_handler(tmp_path: Path, post: dict, server: dict) -> dict:
    import json
    php = shutil.which("php")
    if not php:
        pytest.skip("php not installed")
    harness = tmp_path / "harness.php"
    harness.write_text(
        "<?php\n"
        f"$_SERVER = array_merge($_SERVER, json_decode({json.dumps(json.dumps(server))}, true));\n"
        f"$_POST = json_decode({json.dumps(json.dumps(post))}, true);\n"
        f"require {json.dumps(str(SITE / 'contact-handler.php'))};\n",
        encoding="utf-8")
    env = {**__import__("os").environ, "TMP": str(tmp_path), "TEMP": str(tmp_path), "TMPDIR": str(tmp_path)}
    out = subprocess.run([php, str(harness)], capture_output=True, text=True, env=env, timeout=30)
    return json.loads(out.stdout)


def test_handler_rejects_missing_token_and_rate_limits_by_cloudflare_ip(tmp_path):
    post = {"name": "Test Operator", "email": "operator@example.com", "topic": "Other",
            "message": "A message that is long enough to pass validation."}
    server = {"REQUEST_METHOD": "POST", "HTTP_ACCEPT": "application/json", "HTTP_HOST": "cueplayback.net",
              "REMOTE_ADDR": "198.51.100.7",            # the Cloudflare edge, shared by many visitors
              "HTTP_CF_CONNECTING_IP": "203.0.113.42"}  # the real visitor
    for _ in range(5):
        reply = _run_handler(tmp_path, post, server)
        assert reply["ok"] is False
        assert "verification" in reply["error"]
    reply = _run_handler(tmp_path, post, server)
    assert reply == {"ok": False, "error": reply["error"]} and "Too many messages" in reply["error"]
    # Another visitor behind the same Cloudflare edge address is not affected.
    reply = _run_handler(tmp_path, post, {**server, "HTTP_CF_CONNECTING_IP": "203.0.113.43"})
    assert "verification" in reply["error"]
