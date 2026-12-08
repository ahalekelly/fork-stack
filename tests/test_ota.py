import json
import plistlib
import re
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fork_stack.ota import Page
from fork_stack.runner import Runner


class PageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "state").mkdir()
        self.tag = "ios-0.1.6-fork-0030"
        self.tags = ["ios-0.1.6-fork-0009", self.tag, "ios-0.1.6-fork-0012"]
        self.downloads = []

        def capture(runner, *args, cwd=None):
            if args[:2] == ("gh", "api"):
                self.assertEqual(args[2], "repos/example/fork/git/matching-refs/tags/ios-")
                # GitHub's tag order says nothing about recency.
                return json.dumps([{"ref": f"refs/tags/{tag}"} for tag in self.tags])
            self.assertEqual(args[:4], ("gh", "release", "view", self.tag))
            return json.dumps({"assets": [{"name": f"App-{self.tag[4:]}.ipa"}]})

        def command(runner, *args, cwd=None):
            self.downloads.append(args[3])
            with zipfile.ZipFile(args[args.index("--output") + 1], "w") as ipa:
                ipa.writestr("Payload/App.app/Info.plist", plistlib.dumps({
                    "CFBundleIdentifier": "com.example.app", "CFBundleShortVersionString": "2.2.0",
                    "CFBundleVersion": str(int(self.tag.rpartition("-")[2]))}))

        for item in (patch.object(Runner, "capture", capture),
                     patch.object(Runner, "command", command),
                     patch.object(subprocess, "run",
                                  lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, b"png", b""))):
            item.start()
            self.addCleanup(item.stop)
        self.runner = Runner(
            repo=self.root / "repo", manifest=self.root / "manifest.txt", state_dir=self.root / "state",
            github_repo="example/fork", release_workflow="Release", upstream_branch="upstream/main",
            release_tag=re.compile(r"v\d+\.\d+\.\d+"), regenerated={}, env={}, checks=[], notify=None)
        self.runner.state = {}
        self.page = Page(directory=self.root / "page", url="https://builds.example.com", title="App", ipa="App.ipa",
                         icon="icon.png", tag_prefix="ios-")

    def test_each_release_publishes_its_ipa_once(self):
        self.page.publish(self.runner)
        self.page.publish(self.runner)
        self.assertEqual(self.downloads, [self.tag])
        page = self.root / "page"
        self.assertEqual((page / "icon.png").read_bytes(), b"png")
        manifest = plistlib.loads((page / "manifest.plist").read_bytes())["items"][0]
        self.assertEqual(manifest["metadata"]["bundle-version"], "2.2.0")
        self.assertEqual(manifest["assets"][0]["url"], "https://builds.example.com/App.ipa")
        self.assertIn(f"App {self.tag}, build 30", (page / "index.html").read_text())
        self.tag = "ios-0.1.6-fork-0031"
        self.tags.append(self.tag)
        self.page.publish(self.runner)
        self.assertEqual(self.downloads, ["ios-0.1.6-fork-0030", "ios-0.1.6-fork-0031"])

    def test_a_fork_without_a_release_does_not_publish(self):
        self.tags = []
        self.page.publish(self.runner)
        self.assertFalse(self.page.directory.exists())
        self.assertEqual(self.runner.state, {})
        self.assertEqual(self.downloads, [])


if __name__ == "__main__":
    unittest.main()
