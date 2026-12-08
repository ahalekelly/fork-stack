"""An over-the-air install page for a fork's newest iPhone release.

An iPhone installs an IPA from Safari through an itms-services link to a manifest.plist,
both served over HTTPS. The page needs a web server that serves its directory at its URL.
"""

import json
import plistlib
import re
import subprocess
import zipfile
from dataclasses import dataclass
from pathlib import Path

from fork_stack.runner import MAIN


@dataclass(frozen=True)
class Page:
    """directory is served at url. Releases are tagged tag_prefix, then anything ending in
    `-<number>`, the highest number being the newest. icon is a path in main's tree."""
    directory: Path
    url: str
    title: str
    ipa: str
    icon: str
    tag_prefix: str

    def tags(self, runner):
        refs = json.loads(runner.capture(
            "gh", "api", f"repos/{runner.actions.repo}/git/matching-refs/tags/{self.tag_prefix}"))
        return [ref["ref"].removeprefix("refs/tags/") for ref in refs]

    def publish(self, runner):
        """Put the newest release's IPA, its manifest.plist, and an index.html in the directory,
        once per release."""
        runner.step = "publish phone build"
        repo = runner.actions.repo
        tags = self.tags(runner)
        if not tags:
            raise RuntimeError(f"{repo} has no {self.tag_prefix} release to publish yet")
        tag = max(tags, key=lambda tag: int(tag.rpartition("-")[2]))
        if runner.state.get("phone_page") == tag:
            return
        release = json.loads(runner.capture("gh", "release", "view", tag, "-R", repo, "--json", "assets"))
        ipa_name, = (asset["name"] for asset in release["assets"] if asset["name"].endswith(".ipa"))
        staging = runner.state_dir / "phone-page"
        staging.mkdir(exist_ok=True)
        runner.command("gh", "release", "download", tag, "-R", repo, "--pattern", ipa_name,
                       "--output", staging / self.ipa, "--clobber")
        with zipfile.ZipFile(staging / self.ipa) as ipa:
            plist, = (name for name in ipa.namelist() if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", name))
            info = plistlib.loads(ipa.read(plist))
        (staging / "icon.png").write_bytes(subprocess.run(
            ["git", "show", f"origin/{MAIN}:{self.icon}"], cwd=runner.repo, capture_output=True, check=True).stdout)
        (staging / "manifest.plist").write_bytes(plistlib.dumps({"items": [{
            "assets": [{"kind": kind, "url": f"{self.url}/{name}"} for kind, name in (
                ("software-package", self.ipa), ("display-image", "icon.png"), ("full-size-image", "icon.png"))],
            "metadata": {"bundle-identifier": info["CFBundleIdentifier"],
                         "bundle-version": info["CFBundleShortVersionString"],
                         "kind": "software", "title": self.title},
        }]}))
        install = f"itms-services://?action=download-manifest&url={self.url}/manifest.plist"
        (staging / "index.html").write_text(
            '<!doctype html><meta name="viewport" content="width=device-width">'
            f"<title>{self.title} {tag}</title>"
            '<body style="font: 20px -apple-system; text-align: center; padding-top: 30vh">'
            f"<p>{self.title} {tag}, build {info['CFBundleVersion']}</p>"
            f'<p><a href="{install}">Install</a></p>\n')
        self.directory.mkdir(exist_ok=True)
        for name in (self.ipa, "icon.png", "manifest.plist", "index.html"):
            (staging / name).replace(self.directory / name)
        runner.state["phone_page"] = tag
        runner.save()
