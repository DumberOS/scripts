#!/usr/bin/env python3
"""Exercise manifest matching and merge safety using only local Git repositories."""

import argparse
import contextlib
import io
import tempfile
import unittest
from pathlib import Path

import merge_dumber_upstreams as merge


class UpstreamTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_manifest_paths_and_revisions(self):
        manifest = self.root / "default.xml"
        manifest.write_text("""<manifest>
            <remote name="github" fetch=".."/>
            <remote name="aosp" revision="refs/tags/android-14.0.0_r67"/>
            <default remote="github" revision="refs/heads/lineage-21.0"/>
            <project name="LineageOS/android_system_apex" path="system/apex"/>
            <project name="LineageOS/android_system_nfc" path="system/nfc"/>
            <project name="platform/system/libbase" path="system/libbase" remote="aosp"/>
            <include name="lineage.xml"/>
        </manifest>""")
        (self.root / "lineage.xml").write_text("""<manifest>
            <project name="LineageOS/android_vendor_apn" path="vendor/apn" revision="main"/>
        </manifest>""")
        projects = merge.parse_manifest(manifest)
        for path in ("system/apex", "system/nfc"):
            spec = merge.resolve_upstream(path, projects, True)
            self.assertTrue(spec.url.startswith("https://github.com/LineageOS/"))
            self.assertEqual(spec.fetch_ref, "refs/heads/lineage-21.0")
        self.assertEqual(
            merge.resolve_upstream("system/libbase", projects, True),
            merge.UpstreamSpec("https://android.googlesource.com/platform/system/libbase",
                               "refs/tags/android-14.0.0_r67"),
        )
        self.assertEqual(merge.resolve_upstream("vendor/apn", projects, True).fetch_ref, "main")
        apn = merge.Project("vendor/apn", "DumberOS/android_vendor_apn", "github",
                            "refs/heads/lineage-21.0", "main")
        self.assertEqual(merge.target_branch(apn), "lineage-21.0")
        self.assertIsNone(merge.resolve_upstream("scripts", projects, False))
        self.assertIsNone(merge.resolve_upstream("vendor/gapps", projects, True))
        self.assertEqual(merge.resolve_upstream("vendor/gapps", projects, False).fetch_ref, "upsilon")

    def git(self, *args):
        return merge.git(self.root, *args)

    def prepare(self):
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Merge test")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "commit.gpgsign", "false")
        self.git("commit", "-qm", "base", "--allow-empty")
        self.git("commit", "-qm", "upstream", "--allow-empty")
        self.git("switch", "-q", "--detach", "HEAD~")
        self.git("commit", "-qm", "local", "--allow-empty")
        self.project = merge.Project(".", "DumberOS/test", "github", "lineage-21.0", None)
        self.upstream = merge.UpstreamSpec(str(self.root), "main")
        self.args = argparse.Namespace(remote_name="upstream", dry_run=False, push=False, allow_dirty=False)

    def run_merge(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return merge.merge_project(self.root, self.project, self.upstream, self.args)

    def test_detached_merge_dry_run_and_repeat(self):
        self.prepare()
        start = self.git("rev-parse", "HEAD")
        self.args.dry_run = True
        self.assertEqual(self.run_merge(), "planned")
        self.assertEqual(self.git("branch", "--show-current"), "")
        self.assertEqual(self.git("remote"), "")
        self.args.dry_run = False
        self.assertEqual(self.run_merge(), "merged")
        self.assertEqual(self.git("branch", "--show-current"), "lineage-21.0")
        self.assertEqual(self.git("rev-parse", "HEAD^1"), start)
        self.assertEqual(self.git("rev-parse", "HEAD^2"), self.git("rev-parse", "main"))
        after = self.git("rev-parse", "HEAD")
        self.assertEqual(self.run_merge(), "already integrated")
        self.assertEqual(self.git("rev-parse", "HEAD"), after)
        self.git("switch", "-q", "--detach", start)
        self.assertEqual(self.run_merge(), "already integrated")
        self.assertEqual(self.git("rev-parse", "HEAD"), after)

    def test_create_tracking_branch_only_for_matching_checkout(self):
        self.prepare()
        self.git("remote", "add", "github", str(self.root))
        self.git("update-ref", "refs/remotes/github/lineage-21.0", "HEAD")
        self.assertEqual(self.run_merge(), "merged")
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "@{u}"), "github/lineage-21.0")

    def test_already_integrated_leaves_detached_checkout_alone(self):
        self.prepare()
        self.git("switch", "-q", "--detach", "main")
        self.assertEqual(self.run_merge(), "already integrated")
        self.assertEqual(self.git("branch", "--show-current"), "")
        self.assertEqual(self.git("branch", "--list", "lineage-21.0"), "")

    def test_divergent_target_does_not_discard_detached_commit(self):
        self.prepare()
        self.git("branch", "lineage-21.0", "main")
        with self.assertRaisesRegex(RuntimeError, "does not contain detached HEAD"):
            self.run_merge()
        self.assertEqual(self.git("branch", "--show-current"), "")
        self.assertEqual(self.git("remote"), "")

    def test_dirty_and_unfinished_merge(self):
        self.prepare()
        (self.root / "changed").write_text("staged")
        self.git("add", "changed")
        with self.assertRaisesRegex(RuntimeError, "tracked local changes"):
            self.run_merge()
        self.args.allow_dirty = True
        (self.root / ".git/MERGE_HEAD").write_text(self.git("rev-parse", "main") + "\n")
        with self.assertRaisesRegex(RuntimeError, "MERGE_HEAD"):
            self.run_merge()


if __name__ == "__main__":
    unittest.main()
