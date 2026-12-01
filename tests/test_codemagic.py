"""Tests for the read-only CodeMagic diagnostics client."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

SKILL_ROOT = Path(__file__).resolve().parents[1] / "skills" / "deploy-mobile-apps"
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from codemagic import (  # noqa: E402
    CodemagicClient,
    CodemagicError,
    build_reference,
    failed_steps,
    resolve_token,
)


APPLICATIONS = [
    {
        "_id": app_id,
        "appName": repository,
        "repository": {
            "htmlUrl": f"https://github.com/MarketplaceSoftware/{repository}"
        },
    }
    for app_id, repository in [
        ("6279a0f0460c338024f89175", "pocketmanage"),
        ("646e7f2bc6cf72605af3f3f7", "pocketmanage_installers"),
        ("64c1c2d96a020c876c67c949", "pocketmanage_partner"),
    ]
]


class FakeTransport:
    """Record requests and replay canned responses keyed by path."""

    def __init__(self, responses: dict[str, object], status: int = 200) -> None:
        self.responses = responses
        self.status = status
        self.requests: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, headers: dict[str, str]) -> tuple[int, str]:
        self.requests.append((url, headers))
        for path, payload in self.responses.items():
            if url.endswith(path):
                body = payload if isinstance(payload, str) else json.dumps(payload)
                return self.status, body
        return 404, '{"error":"not found"}'


class BuildReferenceTests(unittest.TestCase):
    def test_reads_the_app_and_build_id_out_of_a_check_run_url(self) -> None:
        reference = build_reference(
            "https://codemagic.io/app/646e7f2bc6cf72605af3f3f7/build/6aa48690688764aa17ba2705"
        )
        self.assertEqual(reference.app_id, "646e7f2bc6cf72605af3f3f7")
        self.assertEqual(reference.build_id, "6aa48690688764aa17ba2705")

    def test_ignores_a_url_that_is_not_a_codemagic_build(self) -> None:
        self.assertIsNone(build_reference("https://github.com/owner/repo/runs/1"))
        self.assertIsNone(build_reference("https://codemagic.io/app/abc"))
        self.assertIsNone(build_reference(""))


class FailedStepTests(unittest.TestCase):
    def test_names_only_the_steps_that_failed(self) -> None:
        build = {
            "buildActions": [
                {"name": "Get Flutter packages", "status": "success", "_id": "1"},
                {"name": "Flutter analyze", "status": "failed", "_id": "2"},
                {"name": "Publishing", "status": "failed", "_id": "3"},
            ]
        }
        self.assertEqual(
            [step["name"] for step in failed_steps(build)],
            ["Flutter analyze", "Publishing"],
        )

    def test_is_empty_when_the_build_succeeded(self) -> None:
        build = {"buildActions": [{"name": "Publishing", "status": "success"}]}
        self.assertEqual(failed_steps(build), [])

    def test_tolerates_a_build_with_no_actions(self) -> None:
        self.assertEqual(failed_steps({}), [])


class ClientTests(unittest.TestCase):
    def test_build_unwraps_the_build_envelope(self) -> None:
        transport = FakeTransport(
            {
                "/builds/abc": {
                    "application": {},
                    "build": {"_id": "abc", "status": "failed"},
                }
            }
        )
        client = CodemagicClient("secret-token", transport=transport)

        build = client.build("abc")

        self.assertEqual(build["status"], "failed")
        _, headers = transport.requests[0]
        self.assertEqual(headers["x-auth-token"], "secret-token")

    def test_build_raises_on_an_error_status(self) -> None:
        client = CodemagicClient("t", transport=FakeTransport({}, status=500))
        with self.assertRaises(CodemagicError):
            client.build("missing")

    def test_step_log_returns_the_raw_text(self) -> None:
        transport = FakeTransport({"/builds/abc/step/2": "Publishing failed :|"})
        client = CodemagicClient("t", transport=transport)

        self.assertEqual(client.build_log("abc", "step", "2"), "Publishing failed :|")

    def test_builds_for_branch_filters_by_repository_branch(self) -> None:
        transport = FakeTransport(
            {
                "/builds?appId=app-a&branch=staging": {
                    "builds": [
                        {"_id": "1", "appId": "app-a", "branch": "staging"},
                        {"_id": "2", "appId": "app-b", "branch": "staging"},
                        {"_id": "3", "appId": "app-a", "branch": "release"},
                    ]
                }
            }
        )
        client = CodemagicClient("t", transport=transport)

        found = list(client.builds_for_ref("app-a", "staging"))

        self.assertEqual([build["_id"] for build in found], ["1"])

    def test_builds_for_branch_encodes_the_query(self) -> None:
        transport = FakeTransport(
            {"/builds?appId=app-a&branch=staging%2Fnext": {"builds": []}}
        )
        client = CodemagicClient("t", transport=transport)

        self.assertEqual(list(client.builds_for_ref("app-a", "staging/next")), [])


class ApplicationLookupTests(unittest.TestCase):
    def test_matches_each_release_repository_without_registered_checks(self) -> None:
        transport = FakeTransport({"/apps": {"applications": APPLICATIONS}})
        client = CodemagicClient("t", transport=transport)

        for application in APPLICATIONS:
            with self.subTest(repository=application["appName"]):
                app = SimpleNamespace(
                    repository=f"MarketplaceSoftware/{application['appName']}"
                )
                self.assertEqual(
                    client.application_for_repository(app.repository), application["_id"]
                )

    def test_normalizes_git_suffix_case_and_ssh_without_prefix_matching(self) -> None:
        urls = [
            "https://github.com/MARKETPLACESOFTWARE/POCKETMANAGE_INSTALLERS.git/",
            "git@github.com:MarketplaceSoftware/pocketmanage_installers.git",
            "ssh://git@github.com/MarketplaceSoftware/pocketmanage_installers.git",
        ]
        for url in urls:
            with self.subTest(url=url):
                applications = [
                    APPLICATIONS[0],
                    {
                        "_id": APPLICATIONS[1]["_id"],
                        "appName": "pocketmanage",
                        "repository": {"htmlUrl": url},
                    },
                ]
                client = CodemagicClient(
                    "t",
                    transport=FakeTransport({"/apps": {"applications": applications}}),
                )
                self.assertEqual(
                    client.application_for_repository(
                        "marketplacesoftware/pocketmanage_installers"
                    ),
                    APPLICATIONS[1]["_id"],
                )

    def test_uses_repository_url_when_html_url_is_absent(self) -> None:
        client = CodemagicClient(
            "t",
            transport=FakeTransport(
                {
                    "/apps": {
                        "applications": [
                            {
                                "_id": "app",
                                "repositoryUrl": "git@github.com:MarketplaceSoftware/pocketmanage_partner.git",
                            }
                        ]
                    }
                }
            ),
        )
        self.assertEqual(
            client.application_for_repository(
                "MarketplaceSoftware/pocketmanage_partner"
            ),
            "app",
        )

    def test_does_not_match_a_name_prefix_or_another_host(self) -> None:
        client = CodemagicClient(
            "t",
            transport=FakeTransport(
                {
                    "/apps": {
                        "applications": APPLICATIONS
                        + [
                            {
                                "_id": "other-host",
                                "appName": "pocketmanage_extra",
                                "repository": {
                                    "htmlUrl": "https://gitlab.com/MarketplaceSoftware/pocketmanage_extra"
                                },
                            }
                        ]
                    }
                }
            ),
        )
        self.assertIsNone(
            client.application_for_repository("MarketplaceSoftware/pocketmanage_extra")
        )

    def test_reports_ambiguous_repositories(self) -> None:
        client = CodemagicClient(
            "t",
            transport=FakeTransport(
                {
                    "/apps": {
                        "applications": [
                            APPLICATIONS[0],
                            {**APPLICATIONS[0], "_id": "another-app"},
                        ]
                    }
                }
            ),
        )
        with self.assertRaisesRegex(CodemagicError, "multiple CodeMagic applications"):
            client.application_for_repository("MarketplaceSoftware/pocketmanage")

    def test_reports_a_malformed_application_list(self) -> None:
        client = CodemagicClient("t", transport=FakeTransport({"/apps": {}}))
        with self.assertRaisesRegex(CodemagicError, "listing applications"):
            client.application_for_repository("MarketplaceSoftware/pocketmanage")

    def test_build_listing_follows_pages_and_filters_tag(self):
        transport = FakeTransport({
            "/builds?appId=app-a&tag=v2.7.0": {
                "builds": [{"_id": "unrelated", "appId": "app-a", "tag": "v2.6.0"}],
                "nextPageUrl": "/builds?appId=app-a&tag=v2.7.0&skip=1",
            },
            "/builds?appId=app-a&tag=v2.7.0&skip=1": {
                "builds": [{"_id": "expected", "appId": "app-a", "tag": "v2.7.0"}],
            },
        })
        client = CodemagicClient("t", transport)
        builds = client.builds_for_ref("app-a", "release", tag="v2.7.0")
        self.assertEqual([build["_id"] for build in builds], ["expected"])


class TokenTests(unittest.TestCase):
    def test_prefers_the_environment_variable(self) -> None:
        token = resolve_token(
            environ={"CODEMAGIC_API_TOKEN": "from-env"},
            keychain=lambda: "from-keychain",
        )
        self.assertEqual(token, "from-env")

    def test_falls_back_to_the_keychain(self) -> None:
        token = resolve_token(environ={}, keychain=lambda: "from-keychain")
        self.assertEqual(token, "from-keychain")

    def test_is_none_when_neither_is_configured(self) -> None:
        self.assertIsNone(resolve_token(environ={}, keychain=lambda: None))

    def test_ignores_a_blank_environment_variable(self) -> None:
        token = resolve_token(
            environ={"CODEMAGIC_API_TOKEN": "  "}, keychain=lambda: "from-keychain"
        )
        self.assertEqual(token, "from-keychain")


if __name__ == "__main__":
    unittest.main()
