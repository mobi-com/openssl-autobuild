from contextlib import redirect_stderr
from io import StringIO
import unittest
from unittest.mock import call, MagicMock, patch
from urllib.error import HTTPError

from releases import (
    BEGIN_BUILDS, END_BUILDS, archive_is_current, build_links, discover_releases,
    plan_builds, published_links, render_readme,
)


def tarball(version):
    tag = f"openssl-{version}"
    return f"https://github.com/openssl/openssl/releases/download/{tag}/{tag}.tar.gz"


def table(*links, headings=("Series", "Filename")):
    header = "".join(f"<th>{heading}</th>" for heading in headings)
    rows = "".join(f'<tr><td><a href="{url}">Download</a></td></tr>' for url in links)
    return f"<table><thead><tr>{header}</tr></thead><tbody>{rows}</tbody></table>"


class ReleaseDiscoveryTests(unittest.TestCase):
    def test_select_latest_stable_patch_per_branch(self):
        page = (
            f'<a href="{tarball("1.2.3")}">Outside the release table</a>'
            + table(
                tarball("4.9.9"),
                tarball("4.10.1"),
                tarball("4.9.10"),
                tarball("4.9.10"),
                tarball("4.11.0-alpha1"),
                tarball("3.5.10") + ".sha256",
                tarball("3.4.0").replace("github.com", "other.example"),
                tarball("3.3.0").replace("openssl-3.3.0.tar.gz", "openssl-3.3.1.tar.gz"),
            )
            + table(tarball("3.5.9"), headings=("Version", "Certificate"))
        )
        self.assertEqual(discover_releases(page), [
            {"branch": "4.10", "url": tarball("4.10.1")},
            {"branch": "4.9", "url": tarball("4.9.10")},
        ])

    def test_missing_table_fails(self):
        with self.assertRaisesRegex(ValueError, "Could not find the release table"):
            discover_releases(table(tarball("4.1.1"), headings=("Old releases",)))

    def test_no_stable_releases_fails(self):
        with self.assertRaisesRegex(ValueError, "No stable release tarballs"):
            discover_releases(table(tarball("4.2.0-beta1")))


class BuildPlanTests(unittest.TestCase):
    def test_only_missing_variants_are_scheduled(self):
        releases = discover_releases(table(tarball("4.1.1")))
        with patch("releases.archive_is_current", side_effect=[True, False, True, False]) as check:
            plan = plan_builds(releases, 123)
        self.assertEqual(check.call_args_list, [
            call("openssl-4.1.1-x86-dll.zip", 123),
            call("openssl-4.1.1-x86-static.zip", 123),
            call("openssl-4.1.1-x64-dll.zip", 123),
            call("openssl-4.1.1-x64-static.zip", 123),
        ])
        self.assertEqual(plan, {
            "releases": releases,
            "builds": [
                {**releases[0], "arch": "x86", "options": "static"},
                {**releases[0], "arch": "x64", "options": "static"},
            ],
            "has_builds": True,
        })

    def test_all_current_variants_leave_release_list_intact(self):
        releases = discover_releases(table(tarball("4.1.1")))
        with patch("releases.archive_is_current", return_value=True):
            plan = plan_builds(releases, 123)
        self.assertEqual(plan, {"releases": releases, "builds": [], "has_builds": False})


class ArchiveTests(unittest.TestCase):
    def test_head_requires_newer_last_modified(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.headers = {"Last-Modified": "Thu, 01 Jan 1970 00:01:40 GMT"}
        with patch("releases.urlopen", return_value=response) as urlopen, redirect_stderr(StringIO()):
            self.assertTrue(archive_is_current("openssl-4.1.1-x64-dll.zip", 99))
            self.assertFalse(archive_is_current("openssl-4.1.1-x64-dll.zip", 100))
            self.assertFalse(archive_is_current("openssl-4.1.1-x64-dll.zip", 101))
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "HEAD")
        self.assertTrue(request.full_url.endswith("/archive/openssl-4.1.1-x64-dll.zip"))

    def test_missing_or_unusable_archive_metadata_queues_build(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        with patch("releases.urlopen", return_value=response) as urlopen, redirect_stderr(StringIO()):
            for headers in ({}, {"Last-Modified": "invalid"}):
                with self.subTest(headers=headers):
                    response.headers = headers
                    self.assertFalse(archive_is_current("build.zip", 0))
            urlopen.side_effect = HTTPError("https://example.com", 404, "Not Found", {}, None)
            self.assertFalse(archive_is_current("build.zip", 0))
            urlopen.side_effect = TimeoutError()
            self.assertFalse(archive_is_current("build.zip", 0))


class ReadmeTests(unittest.TestCase):
    def test_update_only_generated_section_and_is_idempotent(self):
        original = f"# OpenSSL\n\n{BEGIN_BUILDS}\nOpenSSL 3.6\n{END_BUILDS}\n\nMore info\n"
        releases = discover_releases(table(tarball("4.1.1"), tarball("3.5.10")))
        published = {
            url for branch in ("4.1", "3.5") for arch in ("x64", "x86")
            for url in build_links(branch, arch).values()
        }
        updated = render_readme(original, releases, published)
        self.assertTrue(updated.startswith(f"# OpenSSL\n\n{BEGIN_BUILDS}\n"))
        self.assertTrue(updated.endswith(f"\n{END_BUILDS}\n\nMore info\n"))
        self.assertNotIn("OpenSSL 3.6", updated)
        for branch in ("4.1", "3.5"):
            for arch in ("x64", "x86"):
                for build_type in ("dll", "static"):
                    self.assertIn(f"/openssl-{branch}-{arch}-{build_type}.zip", updated)
        self.assertEqual(render_readme(updated, releases, published), updated)

    def test_list_supported_branches_without_linking_unpublished_zips(self):
        releases = discover_releases(table(tarball("4.1.1"), tarball("3.5.10")))
        original = f"{BEGIN_BUILDS}\n{END_BUILDS}\n"
        dll_35 = build_links("3.5", "x64")["dll"]
        updated = render_readme(original, releases, {dll_35})
        self.assertIn("OpenSSL 4.1 — no ZIPs published yet", updated)
        self.assertNotIn("openssl-4.1-", updated)
        self.assertIn(f"[dll]({dll_35})", updated)
        self.assertNotIn("openssl-3.5-x64-static.zip", updated)

    def test_check_published_links_and_keep_known_links_on_transient_error(self):
        releases = discover_releases(table(tarball("3.5.10")))
        dll_64, static_64 = build_links("3.5", "x64").values()
        dll_86, static_86 = build_links("3.5", "x86").values()
        original = f"[static]({static_64}) [static]({static_86})"
        ok = MagicMock()
        ok.__enter__.return_value = ok
        ok.status = 200
        missing = HTTPError(static_86, 404, "Not Found", {}, None)
        with (
            patch("releases.head", side_effect=[ok, TimeoutError(), TimeoutError(), missing]) as head,
            redirect_stderr(StringIO()),
        ):
            self.assertEqual(published_links(original, releases), {dll_64, static_64})
        self.assertEqual(head.call_args_list, [call(url) for url in (dll_64, static_64, dll_86, static_86)])

    def test_refuse_to_overwrite_unmarked_readme_or_remove_all_links(self):
        releases = discover_releases(table(tarball("4.1.1")))
        with self.assertRaisesRegex(ValueError, "Expected one pair"):
            render_readme("# OpenSSL\n", releases, set())
        with self.assertRaisesRegex(ValueError, "out of order"):
            render_readme(f"{END_BUILDS}\n{BEGIN_BUILDS}\n", releases, set())
        with self.assertRaisesRegex(ValueError, "without releases"):
            render_readme(f"{BEGIN_BUILDS}\n{END_BUILDS}\n", [], set())
