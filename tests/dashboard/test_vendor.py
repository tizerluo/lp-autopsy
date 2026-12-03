"""Vendored third-party files (UI-T5): route table, checksums, licences, no external loads, unchanged CSP."""

import hashlib
import re

from lpbot.dashboard.server import ASSETS, CSP, STATIC

VENDOR = STATIC / "vendor"
README = VENDOR / "README.md"
PACKAGES = {"lucide-1.61.0": "ISC License", "inter-5.3.0": "SIL Open Font License"}
TYPES = {".mjs": "text/javascript; charset=utf-8", ".woff2": "font/woff2", ".md": "text/plain; charset=utf-8", "": "text/plain; charset=utf-8"}


def recorded_hashes():
    return dict(re.findall(r"^\| `([^`]+)` \| `([0-9a-f]{64})` \|$", README.read_text(), re.M))


def test_every_vendor_file_has_its_own_route_with_the_right_type():
    routes = {path: (route, content_type) for route, (path, content_type) in ASSETS.items()}
    files = [path for path in VENDOR.rglob("*") if path.is_file()]
    assert files
    for path in files:
        route, content_type = routes[path]
        assert route == "/static/" + path.relative_to(STATIC).as_posix()
        assert content_type == TYPES[path.suffix], path


def test_sha256_of_every_vendor_file_matches_the_readme():
    recorded = recorded_hashes()
    on_disk = {path.relative_to(VENDOR).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
               for path in VENDOR.rglob("*") if path.is_file() and path != README}
    assert recorded == on_disk


def test_readme_records_source_and_tarball_integrity():
    text = README.read_text()
    for name in PACKAGES:
        row = next(line for line in text.splitlines() if line.startswith(f"| `{name}/`"))
        assert "https://registry.npmjs.org/" in row and re.search(r"`sha512-[A-Za-z0-9+/]+=*`", row) and re.search(r"`[0-9a-f]{64}`", row), row


def test_each_package_ships_its_licence():
    for name, marker in PACKAGES.items():
        licence = VENDOR / name / "LICENSE"
        assert licence.is_file() and marker in licence.read_text(), name
        assert f"/static/vendor/{name}/LICENSE" in ASSETS
    research = (STATIC / "js/pages/research.js").read_text()
    for name in PACKAGES:
        assert f"/static/vendor/{name}/LICENSE" in research, "研究页「开源许可」must link every licence"


def test_lucide_modules_are_plain_data_without_imports():
    icons = sorted((VENDOR / "lucide-1.61.0/icons").glob("*.mjs"))
    assert icons
    for path in icons:
        text = path.read_text()
        assert "@license lucide v1.61.0 - ISC" in text
        assert not re.search(r"^\s*import\b", text, re.M) and re.search(r"export \{ \w+ as default \};", text), path


def test_font_is_a_woff2_binary():
    assert (VENDOR / "inter-5.3.0/inter-latin-wght-normal.woff2").read_bytes()[:4] == b"wOF2"


def test_every_load_location_resolves_to_a_fixed_route():
    # CSS url(), HTML src / href and JS imports must point at this server's own routes, never at another host.
    css = (STATIC / "style.css").read_text()
    for spec in re.findall(r"""url\(["']?([^"')]+)["']?\)""", css):
        assert "/static/" + spec in ASSETS, spec
    assert "@import" not in css
    html = (STATIC / "index.html").read_text()
    for spec in re.findall(r"""(?:src|href)="([^"]+)\"""", html):
        assert spec.startswith("#") or spec in ASSETS, spec
    for route, (path, content_type) in ASSETS.items():
        if content_type.startswith("text/javascript"):
            text = path.read_text()
            assert not re.search(r"""(?:from|import\()\s*["'](?![./])""", text), (route, "bare or absolute-URL import")
            assert not re.search(r"""fetch\(\s*[`"'](?!/api/)""", text), (route, "fetch outside /api/")


def test_csp_is_unchanged():
    assert CSP == "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'"


def test_favicon_route(http_request):
    status, headers, body = http_request("/favicon.svg")
    assert status == 200 and headers["Content-Type"] == "image/svg+xml"
    assert body.startswith(b"<svg") and b"<script" not in body and b"<style" not in body
    assert '<link rel="icon" href="/favicon.svg"' in (STATIC / "index.html").read_text()


def test_vendor_routes_are_served_with_nosniff(http_request):
    status, headers, body = http_request("/static/vendor/inter-5.3.0/inter-latin-wght-normal.woff2")
    assert status == 200 and headers["Content-Type"] == "font/woff2" and body[:4] == b"wOF2"
    assert headers["X-Content-Type-Options"] == "nosniff"
    status, headers, _ = http_request("/static/vendor/lucide-1.61.0/LICENSE")
    assert status == 200 and headers["Content-Type"] == "text/plain; charset=utf-8"
    # Still no directory serving: an unlisted path under vendor/ is a 404.
    assert http_request("/static/vendor/")[0] == 404 and http_request("/static/vendor/lucide-1.61.0/icons/")[0] == 404
