#!/usr/bin/env python3
"""Publish LiveContainer nightly packages without overwriting versioned assets.

The rolling ``nightly`` release holds two kinds of packages:

* fixed names (``LiveContainer.ipa`` and
  ``LiveContainer+SideStore.ipa``) for manual downloads of the
  newest build -- these are replaced every run;
* versioned names (``LiveContainer-<version>.ipa`` and
  ``LiveContainer+SideStore-<version>.ipa``) that the source
  feeds point at -- these are immutable.  If a versioned asset
  already exists, its GitHub digest must match the local package
  exactly, otherwise publishing stops instead of overwriting it.

Source feeds are uploaded only after the packages, in separate
workflow steps, so a feed never points at a package that has not
been uploaded yet.  The nightly tag moves last of all (finalize),
so a failed feed step can simply be rerun.

Only the newest three versioned packages of each kind are kept
(Ann, 2026-12-28); finalize prunes older ones after the feeds
are live.  A package a non-nightly channel (stable / alpha)
still points at is kept on top of the three, and any pruning
failure only warns -- it never fails the publish.
"""

import argparse
import hashlib
import os
import plistlib
import re
import shutil
import sys
import zipfile
from datetime import datetime, timezone
from urllib.parse import quote

import requests

API_ROOT = "https://api.github.com"
UPLOAD_ROOT = "https://uploads.github.com"

PACKAGES = (
    ("LiveContainer.ipa", "LiveContainer"),
    ("LiveContainer+SideStore.ipa", "LiveContainer+SideStore"),
)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_ipa_version(path):
    """Return the version stamped inside an IPA, verifying both keys agree."""
    with zipfile.ZipFile(path) as archive:
        plist_names = [
            name
            for name in archive.namelist()
            if name.startswith("Payload/")
            and name.endswith(".app/Info.plist")
            and name.count("/") == 2
        ]
        if len(plist_names) != 1:
            raise ValueError(
                f"{path}: expected one Payload/*.app/Info.plist, "
                f"found {len(plist_names)}"
            )
        info = plistlib.loads(archive.read(plist_names[0]))

    short_version = info.get("CFBundleShortVersionString")
    bundle_version = info.get("CFBundleVersion")
    if not short_version:
        raise ValueError(f"{path}: CFBundleShortVersionString is missing")
    if bundle_version and bundle_version != short_version:
        raise ValueError(
            f"{path}: CFBundleVersion {bundle_version!r} does not match "
            f"CFBundleShortVersionString {short_version!r}"
        )
    return short_version


def versioned_name(prefix, version):
    return f"{prefix}-{version}.ipa"


def prepare_packages():
    """Verify both IPAs carry the same version and copy them to versioned names."""
    packages = []
    versions = set()
    for fixed_name, prefix in PACKAGES:
        version = read_ipa_version(fixed_name)
        versions.add(version)
        packages.append(
            {
                "fixed_name": fixed_name,
                "versioned_name": versioned_name(prefix, version),
                "version": version,
                "size": os.path.getsize(fixed_name),
                "sha256": sha256_file(fixed_name),
            }
        )
    if len(versions) != 1:
        raise ValueError(
            "Standalone and combined IPAs carry different versions: "
            + ", ".join(sorted(versions))
        )

    for package in packages:
        shutil.copyfile(package["fixed_name"], package["versioned_name"])
        # The copy is what gets uploaded under the versioned name;
        # verify it still describes the same package.
        if read_ipa_version(package["versioned_name"]) != package["version"]:
            raise ValueError(
                f"{package['versioned_name']}: internal version does not "
                f"match the version in its file name"
            )
        if sha256_file(package["versioned_name"]) != package["sha256"]:
            raise ValueError(f"{package['versioned_name']}: copy changed contents")

    return packages


class GitHubRelease:
    def __init__(self, repo, token):
        self.repo = repo
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            }
        )

    def request(self, method, url, **kwargs):
        response = self.session.request(method, url, timeout=120, **kwargs)
        response.raise_for_status()
        return response

    def get_release(self, tag):
        response = self.session.get(
            f"{API_ROOT}/repos/{self.repo}/releases/tags/{quote(tag, safe='')}",
            timeout=60,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def create_release(self, tag, target_sha, name, body):
        response = self.request(
            "POST",
            f"{API_ROOT}/repos/{self.repo}/releases",
            json={
                "tag_name": tag,
                "target_commitish": target_sha,
                "name": name,
                "body": body,
                "prerelease": True,
            },
        )
        return response.json()

    def update_release(self, release_id, name, body):
        self.request(
            "PATCH",
            f"{API_ROOT}/repos/{self.repo}/releases/{release_id}",
            json={"name": name, "body": body, "prerelease": True},
        )

    def tag_sha(self, tag):
        ref = f"tags/{tag}"
        response = self.session.get(
            f"{API_ROOT}/repos/{self.repo}/git/ref/{quote(ref, safe='/')}",
            timeout=60,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()["object"]["sha"]

    def move_tag(self, tag, sha):
        ref = f"tags/{tag}"
        response = self.session.get(
            f"{API_ROOT}/repos/{self.repo}/git/ref/{quote(ref, safe='/')}",
            timeout=60,
        )
        if response.status_code == 404:
            self.request(
                "POST",
                f"{API_ROOT}/repos/{self.repo}/git/refs",
                json={"ref": f"refs/{ref}", "sha": sha},
            )
            return
        response.raise_for_status()
        if response.json()["object"]["sha"] != sha:
            self.request(
                "PATCH",
                f"{API_ROOT}/repos/{self.repo}/git/refs/{quote(ref, safe='/')}",
                json={"sha": sha, "force": True},
            )

    def list_assets(self, release_id):
        assets = []
        page = 1
        while True:
            response = self.request(
                "GET",
                f"{API_ROOT}/repos/{self.repo}/releases/{release_id}/assets",
                params={"per_page": 100, "page": page},
            )
            batch = response.json()
            assets.extend(batch)
            if len(batch) < 100:
                return assets
            page += 1

    def delete_asset(self, asset_id):
        self.request(
            "DELETE", f"{API_ROOT}/repos/{self.repo}/releases/assets/{asset_id}"
        )

    def upload_asset(self, release_id, path, name):
        with open(path, "rb") as file:
            response = self.request(
                "POST",
                f"{UPLOAD_ROOT}/repos/{self.repo}/releases/{release_id}/assets",
                params={"name": name},
                headers={"Content-Type": "application/octet-stream"},
                data=file,
            )
        return response.json()


def asset_digest(asset):
    digest = asset.get("digest") or ""
    if digest.startswith("sha256:"):
        return digest.removeprefix("sha256:").lower()
    return None


def check_versioned_assets(assets_by_name, packages):
    """Stop if a versioned asset exists with different or unknown contents."""
    for package in packages:
        existing = assets_by_name.get(package["versioned_name"])
        if existing is None:
            continue
        digest = asset_digest(existing)
        if digest is None:
            raise RuntimeError(
                f"{package['versioned_name']} already exists but GitHub "
                "returned no digest; refusing to overwrite it"
            )
        if digest != package["sha256"]:
            raise RuntimeError(
                f"{package['versioned_name']} already exists with different "
                f"contents (existing sha256 {digest}, local "
                f"{package['sha256']}); refusing to overwrite it"
            )


def upload_packages(github, packages, target_sha, release_name, release_body):
    release = github.get_release("nightly")
    if release is None:
        release = github.create_release(
            "nightly", target_sha, release_name, release_body
        )
    release_id = release["id"]
    assets_by_name = {asset["name"]: asset for asset in github.list_assets(release_id)}

    # Guard first, before changing anything in the release.
    check_versioned_assets(assets_by_name, packages)

    # Versioned packages first: the feeds uploaded later point at
    # these names, so they must exist before any feed moves.
    for package in packages:
        if package["versioned_name"] in assets_by_name:
            print(f"{package['versioned_name']} already published, keeping it")
            continue
        uploaded = github.upload_asset(
            release_id, package["versioned_name"], package["versioned_name"]
        )
        digest = asset_digest(uploaded)
        if digest is None:
            raise RuntimeError(
                f"{package['versioned_name']} uploaded but GitHub returned "
                "no digest; stopping before the feeds are updated"
            )
        if digest != package["sha256"]:
            raise RuntimeError(
                f"{package['versioned_name']} uploaded with digest {digest}, "
                f"expected {package['sha256']}; stopping before the feeds "
                "are updated"
            )
        print(f"Uploaded {package['versioned_name']} ({package['size']} bytes)")

    # Fixed names are the rolling manual-download copies; only
    # these (and the feed below) are ever replaced.
    for package in packages:
        existing = assets_by_name.get(package["fixed_name"])
        if existing is not None:
            github.delete_asset(existing["id"])
        github.upload_asset(release_id, package["fixed_name"], package["fixed_name"])
        print(f"Uploaded {package['fixed_name']} ({package['size']} bytes)")

    # The nightly tag and release notes move only in finalize,
    # after both feeds are uploaded.  Moving them here would
    # make a failed feed step unrecoverable: check-unchanged
    # would see the tag already at this commit and skip the
    # rerun, leaving the feeds on the old build forever.


KEEP_VERSIONED = 3


def stale_versioned_assets(asset_names, prefixes, protected=()):
    """Versioned package names beyond the newest KEEP_VERSIONED per kind.

    Only names shaped exactly ``<prefix>-<numeric version>.ipa``
    count; fixed names, feeds and logs never match.  Protected
    names (pointed at by a non-nightly channel) are kept on top
    of the newest three.
    """
    stale = []
    for prefix in prefixes:
        pattern = re.compile(
            rf"^{re.escape(prefix)}-(\d+(?:\.\d+)*)\.ipa$"
        )
        versioned = []
        for name in asset_names:
            match = pattern.match(name)
            if match:
                version = tuple(int(part) for part in match.group(1).split("."))
                versioned.append((version, name))
        versioned.sort(reverse=True)
        stale.extend(
            name
            for _version, name in versioned[KEEP_VERSIONED:]
            if name not in protected
        )
    return stale


def channel_protected_assets(repo):
    """Nightly asset names the stable / alpha channels point at.

    The nightly channel only ever lists the current build, so
    pruning cannot strand it; a promotion, though, may point at
    a versioned asset inside this release, and that package
    must survive pruning.  Raises on any fetch failure other
    than a missing feed, so the caller can skip pruning rather
    than guess.
    """
    protected = set()
    feeds = (
        "https://github.com/{repo}/releases/download/nightly/apps_nightly.json",
        "https://github.com/{repo}/releases/download/1.0/apps_ss_lc.json",
    )
    for template in feeds:
        response = requests.get(template.format(repo=repo), timeout=60)
        if response.status_code == 404:
            continue
        response.raise_for_status()
        app = response.json()["apps"][0]
        for channel in app.get("releaseChannels", []):
            if channel.get("track") == "nightly":
                continue
            for entry in channel.get("releases") or []:
                url = entry.get("downloadURL", "")
                if "/releases/download/nightly/" in url:
                    protected.add(url.rsplit("/", 1)[-1].replace("%2B", "+"))
    return protected


def prune_old_versioned(github, release_id):
    """Delete versioned packages older than the newest three per kind.

    Runs at finalize, after the feeds are live.  Every failure
    only warns: the publish itself has already succeeded, and
    the next run prunes again.
    """
    try:
        protected = channel_protected_assets(github.repo)
        assets = github.list_assets(release_id)
    except Exception as error:
        print(f"warning: skipping old-package pruning ({error})",
              file=sys.stderr)
        return
    by_name = {asset["name"]: asset for asset in assets}
    prefixes = [prefix for _fixed, prefix in PACKAGES]
    for name in stale_versioned_assets(by_name, prefixes, protected):
        try:
            github.delete_asset(by_name[name]["id"])
            print(f"Pruned old nightly package {name}")
        except Exception as error:
            print(f"warning: could not prune {name} ({error})",
                  file=sys.stderr)


def finalize_release(github, target_sha, release_name, release_body):
    """Move the nightly tag and refresh notes, feeds already live."""
    release = github.get_release("nightly")
    if release is None:
        raise RuntimeError("Nightly release not found at finalize")
    github.move_tag("nightly", target_sha)
    github.update_release(release["id"], release_name, release_body)
    print(f"Nightly tag moved to {target_sha}")
    prune_old_versioned(github, release["id"])


def upload_source(github, tag, path):
    release = github.get_release(tag)
    if release is None:
        raise RuntimeError(f"Release {tag!r} does not exist; cannot upload {path}")
    name = os.path.basename(path)
    for asset in github.list_assets(release["id"]):
        if asset["name"] == name:
            github.delete_asset(asset["id"])
            break
    github.upload_asset(release["id"], path, name)
    print(f"Uploaded {name} to release {tag}")


def write_github_env(packages):
    env_path = os.environ.get("GITHUB_ENV")
    if not env_path:
        return
    version = packages[0]["version"]
    with open(env_path, "a", encoding="utf-8") as file:
        file.write(f"RELEASE_VERSION={version}\n")
        file.write(f"VERSIONED_ARTIFACT={packages[0]['versioned_name']}\n")
        file.write(f"VERSIONED_ARTIFACT2={packages[1]['versioned_name']}\n")


def main(argv=None):
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("prepare")
    subparsers.add_parser("check-unchanged")
    subparsers.add_parser("upload-packages")
    subparsers.add_parser("finalize")
    source_parser = subparsers.add_parser("upload-source")
    source_parser.add_argument("tag")
    source_parser.add_argument("path")
    args = parser.parse_args(argv)

    if args.command in ("prepare", "upload-packages", "upload-source"):
        packages = prepare_packages()
        write_github_env(packages)
        for package in packages:
            print(
                f"{package['versioned_name']}: version {package['version']}, "
                f"{package['size']} bytes, sha256 {package['sha256']}"
            )
        if args.command == "prepare":
            return 0

    repo = os.environ.get("GITHUB_REPOSITORY")
    token = os.environ.get("GITHUB_TOKEN")
    if not repo or not token:
        raise RuntimeError("GITHUB_REPOSITORY and GITHUB_TOKEN are required")
    github = GitHubRelease(repo, token)

    if args.command == "check-unchanged":
        # Preserve the old nightly-release only-when-changed
        # behaviour: a manual dispatch of the commit the
        # nightly tag already points at must not republish
        # (republishing needs a new commit, e.g. to pick up a
        # newer embedded SideStore).
        target_sha = os.environ.get("GITHUB_SHA")
        if not target_sha:
            raise RuntimeError("GITHUB_SHA is required")
        skip = github.tag_sha("nightly") == target_sha
        print(f"nightly tag {'already points at' if skip else 'does not point at'} {target_sha}; skip={skip}")
        env_path = os.environ.get("GITHUB_ENV")
        if env_path:
            with open(env_path, "a", encoding="utf-8") as file:
                file.write(f"SKIP_RELEASE={'true' if skip else 'false'}\n")
        return 0

    if args.command == "upload-packages":
        target_sha = os.environ.get("GITHUB_SHA")
        if not target_sha:
            raise RuntimeError("GITHUB_SHA is required")
        date = datetime.now(timezone.utc).strftime("%Y%m%d")
        upload_packages(
            github,
            packages,
            target_sha,
            os.environ.get("RELEASE_NAME", f"Nightly Release @ {date}"),
            os.environ.get("RELEASE_BODY", ""),
        )
    elif args.command == "upload-source":
        upload_source(github, args.tag, args.path)
    elif args.command == "finalize":
        target_sha = os.environ.get("GITHUB_SHA")
        if not target_sha:
            raise RuntimeError("GITHUB_SHA is required")
        date = datetime.now(timezone.utc).strftime("%Y%m%d")
        finalize_release(
            github,
            target_sha,
            os.environ.get("RELEASE_NAME", f"Nightly Release @ {date}"),
            os.environ.get("RELEASE_BODY", ""),
        )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"release_assets: {error}", file=sys.stderr)
        raise
