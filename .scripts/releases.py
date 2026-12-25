"""Discover supported OpenSSL releases and update the generated README section."""

import argparse
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen


SOURCE_URL = "https://openssl-library.org/source/index.html"
TARBALL_URL = re.compile(
    r"https://github\.com/openssl/openssl/releases/download/"
    r"(?P<tag>openssl-(?P<major>[0-9]+)\.(?P<minor>[0-9]+)\.(?P<patch>[0-9]+))"
    r"/(?P=tag)\.tar\.gz"
)
BEGIN_BUILDS = "<!-- BEGIN OPENSSL BUILDS -->"
END_BUILDS = "<!-- END OPENSSL BUILDS -->"
WINDOWS_URL = "https://www.stunnel.org/openssl/windows"
BUILD_TYPES = ("dll", "static")


class DownloadTables(HTMLParser):
    """Collect table headings and links, excluding links elsewhere on the page."""

    def __init__(self):
        super().__init__()
        self.tables = []
        self.table = None
        self.heading = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.table = ([], [])
        elif self.table is not None:
            if tag == "th":
                self.heading = []
            elif tag == "a":
                href = dict(attrs).get("href")
                if href:
                    self.table[1].append(href)

    def handle_data(self, data):
        if self.heading is not None:
            self.heading.append(data)

    def handle_endtag(self, tag):
        if tag == "th" and self.heading is not None:
            self.table[0].append("".join(self.heading).strip())
            self.heading = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = self.heading = None


def discover_releases(html):
    page = DownloadTables()
    page.feed(html)
    page.close()
    for headings, links in page.tables:
        if {"Series", "Filename"}.issubset(headings):
            break
    else:
        raise ValueError(f"Could not find the release table on {SOURCE_URL}")

    latest = {}
    for url in links:
        match = TARBALL_URL.fullmatch(url)
        if match:
            major, minor, patch = (int(match[key]) for key in ("major", "minor", "patch"))
            branch = (major, minor)
            if branch not in latest or patch > latest[branch][0]:
                latest[branch] = (patch, url)
    if not latest:
        raise ValueError(f"No stable release tarballs found on {SOURCE_URL}")

    return [
        {"branch": f"{major}.{minor}", "url": latest[major, minor][1]}
        for major, minor in sorted(latest, reverse=True)
    ]


def head(url):
    headers = {"User-Agent": "openssl-autobuild (https://github.com/mobi-com/openssl-autobuild)"}
    return urlopen(Request(url, headers=headers, method="HEAD"), timeout=10)


def archive_is_current(filename, scripts_time):
    url = f"{WINDOWS_URL}/archive/{filename}"
    try:
        with head(url) as response:
            modified = response.headers.get("Last-Modified")
            if response.status == 200 and modified:
                modified_at = parsedate_to_datetime(modified)
                if modified_at.tzinfo is not None and modified_at.timestamp() > scripts_time:
                    print(f"Skip {filename}: archive is up to date", file=sys.stderr)
                    return True
    except (OSError, ValueError, OverflowError) as error:
        print(f"Archive check for {filename}: {error}", file=sys.stderr)
    print(f"Queue {filename}: no up-to-date archive", file=sys.stderr)
    return False


def plan_builds(releases, scripts_time):
    builds = []
    for release in releases:
        basename = release["url"].rsplit("/", 1)[-1].removesuffix(".tar.gz")
        for arch in ("x86", "x64"):
            for options in BUILD_TYPES:
                if not archive_is_current(f"{basename}-{arch}-{options}.zip", scripts_time):
                    builds.append({**release, "arch": arch, "options": options})
    return {"releases": releases, "builds": builds, "has_builds": bool(builds)}


def build_links(branch, arch):
    stem = f"{WINDOWS_URL}/openssl-{branch}-{arch}"
    return {kind: f"{stem}-{kind}.zip" for kind in BUILD_TYPES}


def is_published(url, previously_listed):
    try:
        with head(url) as response:
            if response.status == 200:
                return True
    except OSError as error:
        if isinstance(error, HTTPError) and error.code in (404, 410):
            return False
        print(f"Download check for {url}: {error}", file=sys.stderr)
    # Don't remove a supported download link based on a transient server error.
    return previously_listed


def published_links(readme, releases):
    return {
        url for release in releases for arch in ("x64", "x86")
        for url in build_links(release["branch"], arch).values()
        if is_published(url, f"]({url})" in readme)
    }


def render_readme(readme, releases, published):
    if not releases:
        raise ValueError("Cannot update README.md without releases")
    if readme.count(BEGIN_BUILDS) != 1 or readme.count(END_BUILDS) != 1:
        raise ValueError("Expected one pair of OpenSSL build markers in README.md")
    before, _, section = readme.partition(BEGIN_BUILDS)
    _, end, after = section.partition(END_BUILDS)
    if not end:
        raise ValueError("OpenSSL build markers are out of order in README.md")

    lines = [BEGIN_BUILDS, ""]
    for arch, bits in (("x64", 64), ("x86", 32)):
        lines.extend([f"## {bits}-bit Builds", ""])
        for release in releases:
            branch = release["branch"]
            links = [
                f"[{kind}]({url})" for kind, url in build_links(branch, arch).items()
                if url in published
            ]
            if links:
                lines.extend([f"* OpenSSL {branch}", "  " + " and\n  ".join(links)])
            else:
                lines.append(f"* OpenSSL {branch} — no ZIPs published yet")
        lines.append("")
    return before + "\n".join([*lines, END_BUILDS]) + after


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("discover", "readme"))
    args = parser.parse_args()
    try:
        if args.command == "discover":
            with urlopen(SOURCE_URL, timeout=30) as response:
                releases = discover_releases(response.read().decode("utf-8"))
            scripts_time = int(subprocess.check_output([
                "git", "log", "-1", "--format=%ct", "--",
                ".github/workflows/autobuild.yml", ".scripts/autobuild.ps1",
            ], text=True).strip())
            print(json.dumps(plan_builds(releases, scripts_time), separators=(",", ":")))
        else:
            readme = Path("README.md")
            original = readme.read_text(encoding="utf-8")
            releases = json.loads(os.environ["RELEASES"])
            updated = render_readme(original, releases, published_links(original, releases))
            if updated != original:
                readme.write_text(updated, encoding="utf-8")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{args.command}: {error}\n")


if __name__ == "__main__":
    main()
