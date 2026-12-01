"""Exercise direct Codemagic feedback through saved batch commands."""

import io
import json
import unittest
from unittest import mock

from test_codemagic import APPLICATIONS, FakeTransport
from test_mobile_release import awaiting_approval_operator, prepared_operator
from codemagic import CodemagicClient
import mobile_release


APP = APPLICATIONS[0]["_id"]
SHA = "d" * 40


def build(name, build_id, status, **fields):
    return {
        "appId": APP,
        "_id": build_id,
        "status": status,
        "config": {"name": name},
        "commit": {"hash": SHA},
        **fields,
    }


class BuildVisibilityTests(unittest.TestCase):
    def install_client(self, operator, query, builds, **responses):
        transport = FakeTransport({
            "/apps": {"applications": APPLICATIONS},
            f"/builds?appId={APP}&{query}": {"builds": builds},
            **responses,
        })
        operator._codemagic_cached = CodemagicClient("fixture-token", transport)
        self.addCleanup(operator._test_temporary_directory.cleanup)
        return transport

    def test_status_reports_queued_staging_build_before_github_registers_it(self):
        operator, batch = prepared_operator(submodule_changed=False)
        name = operator.inventory.staging_checks[0]
        batch["apps"]["pocket-manage"]["staging_sha"] = SHA
        operator.store.save(batch)
        self.install_client(operator, "branch=staging", [
            build(name, "wrong-sha", "finished", branch="staging", commit={"hash": "e" * 40}),
            build(name, "wrong-branch", "finished", branch="dev"),
            build(name, "queued", "queued", branch="staging"),
        ])

        with mock.patch.object(operator, "_github_codemagic_checks", return_value={}):
            result = operator.status(batch["batch_id"])["apps"]["pocket-manage"]

        self.assertEqual(result["staging_checks"][name]["status"], "queued")
        self.assertTrue(result["staging_checks"][name]["details_url"].endswith("/build/queued"))
        self.assertEqual(result["staging_missing_checks"], list(operator.inventory.staging_checks[1:]))
        self.assertEqual(operator.clock.sleeps, [])
        self.assertEqual(operator.store.load(batch["batch_id"]), batch)

    def test_status_refreshes_a_released_batch_and_reports_store_task_failure(self):
        operator, batch = awaiting_approval_operator(codemagic_checks="timeout")
        batch["state"] = "released"
        batch["apps"]["pocket-manage"].update(tag="v2.7.0", tag_commit_sha=SHA)
        operator.store.save(batch)
        android, ios, web = operator.inventory.codemagic_checks
        self.install_client(operator, "tag=v2.7.0", [
            build(android, "new-android", "building", tag="v2.7.0", buildActions=[
                {"name": "Build AAB", "status": "running"},
            ]),
            build(android, "old-android", "finished", tag="v2.7.0"),
            build(ios, "ios", "finished", tag="v2.7.0", appStoreConnectTasks=[
                {"_id": "distribution", "name": "App Store Connect distribution", "status": "failed"},
            ]),
            build(web, "web", "failed", tag="v2.7.0", buildActions=[
                {"_id": "publish", "name": "Publishing", "status": "failed"},
            ]),
            build(web, "wrong-tag", "finished", tag="v2.6.0"),
        ], **{
            "/builds/web/step/publish": "Firebase rejected the deployment",
            "/builds/ios/task/distribution": "Missing review information",
        })

        result = operator.status(batch["batch_id"])["apps"]["pocket-manage"]
        checks = result["codemagic_checks"]
        self.assertEqual(checks[android]["active_step"], "Build AAB")
        self.assertTrue(checks[android]["details_url"].endswith("/build/new-android"))
        self.assertEqual(checks[ios]["status"], "completed")
        self.assertEqual(checks[ios]["build_status"], "finished")
        publishing = result["codemagic_diagnosis"][ios]["publishing"][0]
        self.assertEqual(publishing["status"], "failed")
        self.assertEqual(publishing["log_tail"], ["Missing review information"])
        self.assertEqual(result["codemagic_diagnosis"][web]["failed_steps"], ["Publishing"])
        self.assertEqual(result["codemagic_diagnosis"][web]["log_tail"], ["Firebase rejected the deployment"])
        self.assertFalse(operator.runner.calls)
        self.assertEqual(operator.store.load(batch["batch_id"]), batch)

    def test_github_fallback_checks_the_linked_build_ref_when_available(self):
        operator, batch = awaiting_approval_operator(codemagic_checks="timeout")
        batch["state"] = "released"
        batch["apps"]["pocket-manage"].update(tag="v2.7.0", tag_commit_sha=SHA)
        operator.store.save(batch)
        android, ios, _ = operator.inventory.codemagic_checks
        wrong_ref, exact_ref = "a" * 24, "b" * 24
        self.install_client(operator, "tag=v2.7.0", [], **{
            f"/builds/{wrong_ref}": {"build": build(android, wrong_ref, "finished", tag="v2.6.0")},
            f"/builds/{exact_ref}": {"build": build(ios, exact_ref, "finished", tag="v2.7.0",
                appStoreConnectTasks=[{"name": "App Store Connect distribution", "status": "pending"}],
            )},
        })
        github = {
            name: {"status": "completed", "conclusion": "success", "source": "github",
                   "details_url": f"https://codemagic.io/app/{APP}/build/{build_id}"}
            for name, build_id in [(android, wrong_ref), (ios, exact_ref)]
        }

        with mock.patch.object(operator, "_github_codemagic_checks", return_value=github):
            result = operator.status(batch["batch_id"])["apps"]["pocket-manage"]

        self.assertNotIn(android, result["codemagic_checks"])
        self.assertEqual(result["codemagic_checks"][ios]["source"], "codemagic")
        self.assertEqual(result["codemagic_diagnosis"][ios]["publishing"][0]["status"], "pending")

    def test_complete_github_checks_still_report_api_visibility_gap(self):
        operator, batch = awaiting_approval_operator(codemagic_checks="queued")
        self.addCleanup(operator._test_temporary_directory.cleanup)
        batch["state"] = "released"
        batch["apps"]["pocket-manage"].update(tag="v2.7.0", tag_commit_sha=SHA)
        operator.store.save(batch)

        result = operator.status(batch["batch_id"])["apps"]["pocket-manage"]

        self.assertFalse(result["codemagic_missing_checks"])
        self.assertTrue(all(check["source"] == "github" for check in result["codemagic_checks"].values()))
        self.assertIn("no Codemagic API token", result["codemagic_diagnosis"]["unavailable"])

    def test_watch_prints_first_snapshot_and_changes_only_until_terminal(self):
        operator, batch = awaiting_approval_operator(codemagic_checks="timeout")
        self.addCleanup(operator._test_temporary_directory.cleanup)
        batch["state"] = "released"
        batch["apps"]["pocket-manage"].update(tag="v2.7.0", tag_commit_sha=SHA)
        operator.store.save(batch)
        names = operator.inventory.codemagic_checks
        builds = [build(name, str(i), "queued", tag="v2.7.0") for i, name in enumerate(names)]
        transport = self.install_client(operator, "tag=v2.7.0", builds)
        output = io.StringIO()
        task = {"name": "App Store Connect distribution", "status": "pending"}
        builds[1]["appStoreConnectTasks"] = [task]

        def advance(_):
            self.assertTrue(output.getvalue(), "first snapshot must print before sleeping")
            if len(operator.clock.sleep.call_args_list) == 2:
                for record in builds:
                    record["status"] = "finished"
            if len(operator.clock.sleep.call_args_list) == 3:
                task["status"] = "failed"

        with mock.patch.object(operator.clock, "sleep", side_effect=advance), \
                mock.patch.object(mobile_release, "build_operator", return_value=operator), \
                mock.patch("sys.stdout", output):
            code = mobile_release.main(["status", "--batch", batch["batch_id"], "--watch", "--json"])

        self.assertEqual(code, 0)
        self.assertEqual(len(output.getvalue().splitlines()), 3)
        self.assertEqual(sum(url.endswith("/apps") for url, _ in transport.requests), 1)
        self.assertEqual(operator.store.load(batch["batch_id"]), batch)
