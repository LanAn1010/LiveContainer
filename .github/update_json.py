import hashlib
import json
import plistlib
import re
import requests
import os
import time
import zipfile
from datetime import datetime, timezone
from urllib.parse import quote

import release_notes

def prepare_description(text):
    text = re.sub('<[^<]+?>', '', text) # Remove HTML tags
    text = re.sub(r'#{1,6}\s?', '', text) # Remove markdown header tags
    text = re.sub(r'\*{2}', '', text) # Remove all occurrences of two consecutive asterisks
    text = re.sub(r'(?<=\r|\n)-', '•', text) # Only replace - with • if it is preceded by \r or \n
    text = re.sub(r'`', '"', text) # Replace ` with "
    text = re.sub(r'\r\n\r\n', '\r \n', text) # Replace \r\n\r\n with \r \n (avoid incorrect display of the description regarding paragraphs)
    return text

def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_ipa_version(path):
    """Version stamped inside a local IPA; both plist keys must agree."""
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


def local_package(repo_url, ipa_path, prefix):
    """Feed fields for the just-built local IPA.

    Version, size and SHA-256 all come from the local package,
    never from the previous release's assets, and the download
    URL names the versioned asset so the next build cannot
    overwrite the package this feed entry describes.
    """
    version = read_ipa_version(ipa_path)
    asset_name = f"{prefix}-{version}.ipa"
    return {
        "version": version,
        "downloadURL": (
            f"https://github.com/{repo_url}/releases/download/nightly/"
            f"{quote(asset_name)}"
        ),
        "size": os.path.getsize(ipa_path),
        "sha256": sha256_file(ipa_path),
    }


def feed_date(release):
    return (
        os.environ.get("RELEASE_DATE")
        or (release or {}).get("published_at")
        or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def fetch_previous_app(repo_url, feed_name, label):
    """Currently published feed's app entry, for channel carry-over.

    A 404 means the feed was never published (first channeled
    build): return None and let the template seed the channels.
    Any other failure -- network, rate limit, unparseable body --
    is retried, then raised: falling back to the template here
    would silently drop the stable/alpha channels from the new
    feed, and the next build could not carry them back because
    the published feed would no longer have them.
    """
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = (
        f"https://github.com/{repo_url}/releases/download/"
        f"{'nightly' if feed_name == 'apps_nightly.json' else '1.0'}"
        f"/{feed_name}"
    )
    last_error = None
    for attempt in range(3):
        try:
            response = requests.get(url, headers=headers, timeout=30)
            if response.status_code == 404:
                print(f"Previous {label} feed not published yet; "
                      "using template channels.")
                return None
            response.raise_for_status()
            return response.json()["apps"][0]
        except Exception as e:
            last_error = e
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
    raise RuntimeError(
        f"Previous {label} feed could not be fetched ({last_error}); "
        "refusing to regenerate it without its stable/alpha channels"
    )


def real_channel_tracks(app):
    """Non-nightly tracks in an app entry that carry a real release.

    A stable placeholder (version 0.0.0, or pointing at a rolling
    fixed-name nightly asset) does not count: preserved_channels
    drops those on purpose.
    """
    rolling_names = (
        "/releases/download/nightly/LiveContainer.ipa",
        "/releases/download/nightly/LiveContainer+SideStore.ipa",
        "/releases/download/nightly/LiveContainer%2BSideStore.ipa",
    )
    tracks = set()
    for channel in (app or {}).get("releaseChannels", []):
        track = channel.get("track")
        releases = channel.get("releases") or []
        if not track or track == "nightly" or not releases:
            continue
        first = releases[0]
        if track == "stable" and (
            first.get("version") == "0.0.0"
            or first.get("downloadURL", "").endswith(rolling_names)
        ):
            continue
        tracks.add(track)
    return tracks


def assert_channels_preserved(previous_app, new_channels, label):
    """Stop if regeneration would lose a real stable/alpha channel."""
    before = real_channel_tracks(previous_app)
    after = {
        channel.get("track")
        for channel in new_channels
        if channel.get("track") not in (None, "nightly")
    }
    lost = before - after
    if lost:
        raise RuntimeError(
            f"Regenerated {label} feed would lose channel(s) "
            f"{sorted(lost)}; refusing to publish it"
        )

def assert_stable_present(channels, label):
    """Stop if the regenerated feed would ship without stable.

    The stable channel normally carries over from the online
    feed, with the committed template's stable seed as the
    fallback if the online feed ever loses it.  If neither has
    a real stable entry, publishing would silently drop the
    formal release from the source, so refuse instead.
    """
    tracks = real_channel_tracks({"releaseChannels": channels})
    if "stable" not in tracks:
        raise RuntimeError(
            f"Regenerated {label} feed has no real stable channel "
            "(online feed and repo template seed both missing it); "
            "refusing to publish without the formal release"
        )


def fetch_latest_release(repo_url, is_nightly: bool):
    # The nightly release is old; as stable releases accumulate
    # it falls off the first page of the release list, so look
    # it up by tag directly instead of searching the list.
    api_url = (
        f"https://api.github.com/repos/{repo_url}/releases/tags/nightly"
        if is_nightly
        else f"https://api.github.com/repos/{repo_url}/releases"
    )
    headers = {
        "Accept": "application/vnd.github+json",
    }
    # Authenticate when a token is available (the workflow provides
    # GITHUB_TOKEN): unauthenticated calls share the runner egress IP's
    # 60 req/h quota and intermittently fail this step with a 403,
    # which blocks the whole nightly release.
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.get(api_url, headers=headers, timeout=30)
        if is_nightly and response.status_code == 404:
            return []
        response.raise_for_status()
        if is_nightly:
            return [response.json()]
        releases = response.json()
        latest_release = next((
            release for release in releases
            if release["tag_name"] != "nightly"
        ), None)
        return [latest_release] if latest_release else []
    except requests.RequestException as e:
        print(f"Error fetching releases: {e}")
        raise


def update_json_file_nightly(repo_url, json_file, nightly_release):
    if isinstance(nightly_release, list) and nightly_release:
        nightly_release = next((item for item in nightly_release if item["tag_name"] == "nightly"), None)
    if not isinstance(nightly_release, dict):
        # Packages upload before this feed; a missing nightly
        # release here means publishing is already broken, and
        # uploading the stale template would make it worse.
        raise RuntimeError("Nightly release not found after package upload")

    try:
        with open(json_file, "r") as file:
            data = json.load(file)
    except json.JSONDecodeError as e:
        print(f"Error reading JSON file: {e}")
        data = {"apps": []}
        raise

    app = data["apps"][0]

    # The feed describes the just-built local package.  This step
    # runs after the packages are uploaded and before this feed
    # is, so the versioned asset named here already exists.
    package = local_package(repo_url, "LiveContainer.ipa", "LiveContainer")
    version = package["version"]
    version_date = feed_date(nightly_release)

    commit_sha = os.environ.get("commit_sha", "")[:7]
    commit_msg = os.environ.get("commit_msg", "").strip()

    description = prepare_description(release_notes.nightly_notes(version))

    version_entry = {
        "version": version,
        "date": version_date,
        "localizedDescription": description,
        "downloadURL": package["downloadURL"],
        "size": package["size"],
        "sha256": package["sha256"],
        "commit": commit_sha,
        "headline": commit_msg
    }

    app["versions"].clear()
    app["versions"].append(version_entry)

    app.update({
        "version": version,
        "versionDate": version_date,
        "versionDescription": description,
        "downloadURL": package["downloadURL"],
        "size": package["size"],
        "sha256": package["sha256"],
        "commit": commit_sha,
        "headline": commit_msg
    })

    # Only the nightly channel describes this build. The stable
    # channel changes solely on an explicit promotion, so carry
    # the non-nightly channels over from the currently published
    # feed (the packages are uploaded before this feed, so the
    # published feed is still the previous build's). A fetch
    # failure other than 404 stops the build instead of falling
    # back to the template and dropping those channels. Same pattern
    # as regenerate_ss_lc_feed and generate_vaeann_feed.py. The
    # template's stable entry is an unseeded placeholder
    # (version 0.0.0 / rolling nightly URL) until a permanent
    # per-version release exists, and preserved_channels drops
    # such placeholders, so no fake stable ever ships.
    previous_app = fetch_previous_app(repo_url, "apps_nightly.json", "nightly")
    nightly_channel = {"track": "nightly", "releases": [dict(version_entry)]}
    app["releaseChannels"] = [nightly_channel] + preserved_channels(
        previous_app, app
    )
    assert_channels_preserved(previous_app, app["releaseChannels"], "nightly")
    assert_stable_present(app["releaseChannels"], "nightly")

    data["news"] = []

    try:
        with open(json_file, "w") as file:
            json.dump(data, file, indent=2, ensure_ascii=False)
        print("JSON file updated successfully.")
    except IOError as e:
        print(f"Error writing to JSON file: {e}")
        raise


def preserved_channels(previous_app, template_app):
    """Pick the non-nightly channels that survive a regeneration.

    The previously published feed is the live truth and wins; the
    committed template carries a stable seed (snapshot of the
    formal release) that only takes over if the online feed
    loses the channel. A stable entry whose
    downloadURL still points into the rolling nightly release is
    a leftover mirror from before the channels were separated,
    not a promotion, and is ignored: a real promotion always
    points at a permanent per-version release, because the
    nightly asset is overwritten by the next build.
    """
    # A stable entry pointing at a rolling fixed-name nightly
    # asset is a leftover mirror, not a promotion.  A versioned
    # nightly asset (LiveContainer-<version>.ipa) is immutable,
    # so a stable entry pointing at one is a real promotion and
    # is carried over.
    rolling_names = (
        "/releases/download/nightly/LiveContainer.ipa",
        "/releases/download/nightly/LiveContainer+SideStore.ipa",
        "/releases/download/nightly/LiveContainer%2BSideStore.ipa",
    )
    picked = {}
    for source in (previous_app, template_app):
        if not source:
            continue
        for channel in source.get("releaseChannels", []):
            track = channel.get("track")
            if not track or track == "nightly" or track in picked:
                continue
            releases = channel.get("releases") or []
            if not releases:
                continue
            first = releases[0]
            if track == "stable" and (
                first.get("version") == "0.0.0"
                or first.get("downloadURL", "").endswith(rolling_names)
            ):
                continue
            picked[track] = channel
    ordered = [picked[t] for t in ("stable", "alpha") if t in picked]
    ordered.extend(
        channel
        for track, channel in picked.items()
        if track not in ("stable", "alpha")
    )
    return ordered


def regenerate_ss_lc_feed(repo_url, nightly_release):
    # Ann's fork: the apps_ss_lc feed is the bundled SideStore's
    # built-in source, and it must describe HER latest combined
    # build. Rebuild it from the committed template
    # (.github/apps_ss_lc.json) plus the just-built local
    # LiveContainer+SideStore.ipa. Runs after the packages and
    # apps_nightly.json are uploaded (SS_LC_ONLY=1), and this
    # feed is uploaded last, so it never points at a package
    # that has not been published yet. Version, size and
    # SHA-256 come from the local package, and the download
    # URL names the immutable versioned asset.
    if isinstance(nightly_release, list) and nightly_release:
        nightly_release = nightly_release[0]
    elif not isinstance(nightly_release, dict):
        nightly_release = None

    json_file = "./.github/apps_ss_lc.json"
    with open(json_file, "r") as file:
        data = json.load(file)

    app = data["apps"][0]
    package = local_package(
        repo_url, "LiveContainer+SideStore.ipa", "LiveContainer+SideStore"
    )
    version = package["version"]
    version_date = feed_date(nightly_release)

    description = prepare_description(release_notes.nightly_notes(version))

    version_entry = {
        "version": version,
        "date": version_date,
        "localizedDescription": description,
        "downloadURL": package["downloadURL"],
        "size": package["size"],
        "sha256": package["sha256"]
    }

    app["versions"] = [version_entry]
    app.update({
        "version": version,
        "versionDate": version_date,
        "versionDescription": description,
        "downloadURL": package["downloadURL"],
        "size": package["size"],
        "sha256": package["sha256"]
    })
    # Only the nightly channel describes this build. The stable /
    # alpha channels change solely on an explicit promotion, so
    # carry them over from the currently published feed (fetched
    # from Release 1.0, where the feed lives). A fetch failure
    # other than 404 stops the build instead of falling back to
    # the template and dropping those channels.
    previous_app = fetch_previous_app(repo_url, "apps_ss_lc.json", "combo")
    nightly_channel = {"track": "nightly", "releases": [dict(version_entry)]}
    app["releaseChannels"] = [nightly_channel] + preserved_channels(
        previous_app, app
    )
    assert_channels_preserved(previous_app, app["releaseChannels"], "combo")
    assert_stable_present(app["releaseChannels"], "combo")

    data["news"] = []

    with open(json_file, "w") as file:
        json.dump(data, file, indent=2, ensure_ascii=False)
    print("apps_ss_lc.json regenerated for", version)


def main():
    # The repo this workflow runs in (Ann's fork), not upstream's:
    # the old hardcoded value made her builds mirror upstream's
    # releases and feed instead of her own.
    repo_url = os.environ.get("GITHUB_REPOSITORY", "LiveContainer/LiveContainer")

    # Only the two nightly routes remain.  The old release route
    # (update_source.yml) wrote three-segment versions over
    # apps.json / apps_ss_lc.json and could erase the stable
    # channel history; it is gone, and running this script
    # without a nightly marker now stops instead of guessing.
    if os.environ.get("SS_LC_ONLY"):
        regenerate_ss_lc_feed(repo_url, fetch_latest_release(repo_url, True))
    elif "NIGHTLY_LINK" in os.environ:
        update_json_file_nightly(
            repo_url, "./.github/apps_nightly.json",
            fetch_latest_release(repo_url, True),
        )
        # apps_ss_lc.json is intentionally NOT touched here:
        # it is regenerated after the nightly release step
        # (SS_LC_ONLY=1) so it describes the current build.
    else:
        raise RuntimeError(
            "Set NIGHTLY_LINK (apps_nightly.json) or SS_LC_ONLY=1 "
            "(apps_ss_lc.json); the old release source writer is retired"
        )

if __name__ == "__main__":
    main()
