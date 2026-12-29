import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.publish_fuwu_release import GitHub, ReleaseError, asset_identity, publish_release


VERSION = "2.6.7"
TAG = f"v{VERSION}"
REVISION = "a" * 40
PACKAGE = f"bot-python-{VERSION}.tar.gz"
NAMES = ["manifest.json", "SHA256SUMS", PACKAGE]


def record(tag, *, draft):
    return {"id": 123, "tag_name": tag, "draft": draft, "prerelease": False}


class FakeGitHub:
    def __init__(self):
        self.tags = {}
        self.drafts = {}
        self.stable = []
        self.assets = []
        self.fail_after_upload = None
        self.tag_after_upload = REVISION
        self.writes = []

    def releases(self):
        return [*self.stable, *self.drafts.values()]

    def tag_revision(self, tag):
        return self.tags.get(tag)

    def create_tag(self, tag, revision):
        self.writes.append(("tag", tag, revision))
        self.tags[tag] = revision

    def create_draft(self, tag, revision):
        self.writes.append(("draft", tag, revision))
        self.drafts[tag] = record(tag, draft=True)
        return self.drafts[tag]

    def release_assets(self, release_id):
        return self.assets.copy()

    def upload(self, release_id, path):
        self.writes.append(("upload", release_id, path.name))
        size, digest = asset_identity(path)
        self.assets.append({"name": path.name, "size": size, "digest": f"sha256:{digest}", "state": "uploaded"})
        self.tags[TAG] = self.tag_after_upload
        if path.name == self.fail_after_upload:
            raise ReleaseError("upload response lost")

    def publish(self, release_id):
        self.writes.append(("publish", release_id))
        self.drafts.pop(TAG)
        published = record(TAG, draft=False)
        self.stable.append(published)
        return published


class PublishReleaseTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.directory = Path(workspace.name)
        self.github = FakeGitHub()
        package = b"test package from a checked release build"
        digest = hashlib.sha256(package).hexdigest()
        sums = f"{digest}  {PACKAGE}\n".encode()
        (self.directory / PACKAGE).write_bytes(package)
        (self.directory / "SHA256SUMS").write_bytes(sums)
        self.manifest = {
            "schemaVersion": 1,
            "project": "bot",
            "repository": "shiyi-work/bot",
            "version": VERSION,
            "tag": TAG,
            "revision": REVISION,
            "releaseId": f"bot-{TAG}",
            "channel": "stable",
            "draft": False,
            "prerelease": False,
            "assets": {"python": [{"name": PACKAGE, "path": PACKAGE, "size": len(package), "sha256": digest}]},
            "checksums": {"name": "SHA256SUMS", "sha256": hashlib.sha256(sums).hexdigest(), "entries": {PACKAGE: digest}},
        }
        self.write_manifest()

    def write_manifest(self):
        (self.directory / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def publish(self):
        return publish_release(self.github, self.directory, VERSION, REVISION)

    def test_uploads_and_verifies_all_assets_before_publishing(self):
        self.github.stable.append(record("v2.6.6", draft=False))
        self.assertIn("已正式发布", self.publish())
        self.assertEqual(self.github.writes, [
            ("tag", TAG, REVISION),
            ("draft", TAG, REVISION),
            *(("upload", 123, name) for name in NAMES),
            ("publish", 123),
        ])
        self.assertNotIn(TAG, self.github.drafts)

    def test_existing_formal_release_with_same_assets_is_a_read_only_replay(self):
        self.publish()
        self.github.writes.clear()
        self.github.stable.append(record("v2.6.8", draft=False))
        self.assertIn("已包含相同制品", self.publish())
        self.assertEqual(self.github.writes, [])

    def test_rerun_resumes_matching_draft_after_upload_response_was_lost(self):
        self.github.fail_after_upload = "SHA256SUMS"
        with self.assertRaisesRegex(ReleaseError, "response lost"):
            self.publish()
        self.assertIn(TAG, self.github.drafts)
        self.github.writes.clear()
        self.github.fail_after_upload = None
        self.publish()
        self.assertEqual(self.github.writes, [("upload", 123, PACKAGE), ("publish", 123)])

    def test_vetoes_an_existing_formal_release_without_assets(self):
        self.github.tags[TAG] = REVISION
        self.github.stable.append(record(TAG, draft=False))
        with self.assertRaisesRegex(ReleaseError, "正式发行.*缺少制品"):
            self.publish()
        self.assertEqual(self.github.writes, [])

    def test_fails_without_writing_if_a_draft_asset_differs(self):
        self.github.tags[TAG] = REVISION
        self.github.drafts[TAG] = record(TAG, draft=True)
        size, _ = asset_identity(self.directory / PACKAGE)
        self.github.assets.append({"name": PACKAGE, "size": size, "digest": "sha256:" + "0" * 64, "state": "uploaded"})
        with self.assertRaisesRegex(ReleaseError, "摘要不匹配"):
            self.publish()
        self.assertEqual(self.github.writes, [])

    def test_tag_move_leaves_the_draft_unpublished(self):
        self.github.tag_after_upload = "b" * 40
        with self.assertRaisesRegex(ReleaseError, "标签.*提交不匹配"):
            self.publish()
        self.assertIn(TAG, self.github.drafts)
        self.assertNotIn(("publish", 123), self.github.writes)

    def test_ref_points_at_another_revision(self):
        self.github.tags[TAG] = "b" * 40
        with self.assertRaisesRegex(ReleaseError, "已指向其他提交"):
            self.publish()
        self.assertEqual(self.github.writes, [])

    def test_an_older_version_cannot_become_latest(self):
        self.github.stable.append(record("v2.10.0", draft=False))
        with self.assertRaisesRegex(ReleaseError, "必须高于已正式发布的 v2.10.0"):
            self.publish()
        self.assertEqual(self.github.writes, [])

    def test_personal_versions_are_reserved_even_when_the_organization_has_no_releases(self):
        with patch.object(self.github, "releases", side_effect=AssertionError("remote call")):
            for version in ("0.7.1", "2.5.9", "2.6.6"):
                with self.subTest(version=version), self.assertRaisesRegex(ReleaseError, "必须高于 v2.6.6"):
                    publish_release(self.github, self.directory, version, REVISION)
        self.assertEqual(self.github.writes, [])

    def test_personal_repository_manifest_is_rejected_before_remote_calls(self):
        self.manifest["repository"] = "shiyi-log/bot"
        self.write_manifest()
        with patch.object(self.github, "releases", side_effect=AssertionError("remote call")):
            with self.assertRaisesRegex(ReleaseError, "版本或提交不匹配"):
                self.publish()
        self.assertEqual(self.github.writes, [])

    def test_local_package_or_revision_mismatch_fails_before_remote_calls(self):
        self.manifest["revision"] = "0" * 40
        self.write_manifest()
        with patch.object(self.github, "releases", side_effect=AssertionError("remote call")):
            with self.assertRaisesRegex(ReleaseError, "版本或提交不匹配"):
                self.publish()
            (self.directory / PACKAGE).write_bytes(b"modified local package")
            with self.assertRaisesRegex(ReleaseError, "SHA256SUMS 与 Bot 发行包不匹配"):
                self.publish()


class GitHubAdapterTests(unittest.TestCase):
    def test_tag_lookup_ignores_prefix_matches_and_peels_annotated_tag(self):
        tag_object = "b" * 40
        with patch.object(GitHub, "request", side_effect=[
            [
                {"ref": f"refs/tags/{TAG}-extra", "object": {"type": "commit", "sha": "c" * 40}},
                {"ref": f"refs/tags/{TAG}", "object": {"type": "tag", "sha": tag_object}},
            ],
            {"object": {"type": "commit", "sha": REVISION}},
        ]) as request:
            self.assertEqual(GitHub().tag_revision(TAG), REVISION)
        self.assertEqual(request.call_args.args[1], f"repos/shiyi-work/bot/git/tags/{tag_object}")

    def test_tag_draft_and_publication_target_the_organization_repository(self):
        github = GitHub()
        with patch.object(github, "request") as request:
            github.create_tag(TAG, REVISION)
            github.create_draft(TAG, REVISION)
            github.publish(123)
        self.assertEqual([call.args[1] for call in request.call_args_list], [
            "repos/shiyi-work/bot/git/refs",
            "repos/shiyi-work/bot/releases",
            "repos/shiyi-work/bot/releases/123",
        ])

    def test_upload_uses_github_binary_endpoint(self):
        with patch("scripts.publish_fuwu_release.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as run:
            GitHub().upload(123, Path(PACKAGE))
        command = run.call_args.args[0]
        self.assertIn(f"https://uploads.github.com/repos/shiyi-work/bot/releases/123/assets?name={PACKAGE}", command)
        self.assertIn("Content-Type: application/octet-stream", command)
        self.assertEqual(command[-1], str(Path(PACKAGE).absolute()))


class ReleaseWorkflowTests(unittest.TestCase):
    def test_oidc_is_only_available_to_the_main_release_job(self):
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
        ci = (workflows / "ci.yml").read_text()
        ordinary, release = ci.split("\n  release-frontend:\n")
        self.assertNotIn("id-token:", ordinary)
        self.assertIn("steps: &frontend_steps", ordinary)
        self.assertIn("if: github.job == 'release-frontend'\n        uses: ./.github/actions/s3-artifact", ordinary)
        self.assertIn("steps: *frontend_steps", release)
        self.assertEqual(ci.count("id-token: write"), 1)
        gate = release.split("    if: >-\n", 1)[1].split("    permissions:", 1)[0]
        self.assertEqual(" ".join(gate.split()), (
            "inputs.release_version != '' && github.event_name == 'workflow_dispatch' && "
            "github.repository == 'shiyi-work/bot' && github.ref == 'refs/heads/main' && "
            "github.workflow_ref == 'shiyi-work/bot/.github/workflows/fuwu-release.yml@refs/heads/main'"
        ))
        caller = (workflows / "fuwu-release.yml").read_text()
        self.assertIn("release_version: ${{ inputs.version }}", caller)
        self.assertIn("needs: validate", caller)
        self.assertIn("operation: download", caller)
        self.assertIn("if: ${{ !inputs.release_version }}", ordinary)
        self.assertIn("if: github.repository == 'shiyi-work/bot' && github.ref == 'refs/heads/main'", caller)


if __name__ == "__main__":
    unittest.main()
