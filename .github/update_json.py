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

def get_file_size(url):
    try:
        response = requests.head(url)
        response.raise_for_status()
        return int(response.headers.get('Content-Length', 0))
    except requests.RequestException as e:
        print(f"Error getting file size: {e}")
        return 194586

def update_json_file_release(repo_url, json_file, latest_release):
    if isinstance(latest_release, list) and latest_release:
        latest_release = latest_release[0]
    else:
        print("Error getting latest release")
        return

    try:
        apps_json_url = f"https://github.com/{repo_url}/releases/download/1.0/apps.json"
        response = requests.get(apps_json_url)
        response.raise_for_status()
        data = response.json()
    except json.JSONDecodeError as e:
        print(f"Error reading JSON file: {e}")
        data = {"apps": []}
        raise

    app = data["apps"][0]

    with open("LiveContainer/Info.plist", 'rb') as infile:
        info_plist = plistlib.load(infile)
    full_version = info_plist["CFBundleVersion"]

    tag = latest_release["tag_name"]
    version = re.search(r"(\d+\.\d+\.\d+)", full_version).group(1)
    version_date = latest_release["published_at"]
    date_obj = datetime.strptime(version_date, "%Y-%m-%dT%H:%M:%SZ")

    description = latest_release["body"]
    description = prepare_description(description)

    assets = latest_release.get("assets", [])
    download_url = None
    size = None
    for asset in assets:
        if asset["name"] == f"LiveContainer.ipa":
            download_url = asset["browser_download_url"]
            size = asset["size"]
            break

    if download_url is None or size is None:
        print("Error: IPA file not found in release assets.")
        return

    version_entry = {
        "version": version,
        "date": version_date,
        "localizedDescription": description,
        "downloadURL": download_url,
        "size": size
    }

    duplicate_entries = [item for item in app["versions"] if item["version"] == version]
    if duplicate_entries:
        app["versions"].remove(duplicate_entries[0])

    app["versions"].insert(0, version_entry)

    app.update({
        "version": version,
        "versionDate": version_date,
        "versionDescription": description,
        "downloadURL": download_url,
        "size": size
    })

    if "news" not in data:
        data["news"] = []

    news_identifier = f"release-{full_version}"
    date_string = date_obj.strftime("%d/%m/%y")
    news_entry = {
        "appID": "com.kdt.livecontainer",
        "caption": f"Update of LiveContainer just got released!",
        "date": latest_release["published_at"],
        "identifier": news_identifier,
        "imageURL": "https://raw.githubusercontent.com/LiveContainer/LiveContainer/main/screenshots/release.png",
        "notify": True,
        "tintColor": "#0784FC",
        "title": f"{full_version} - LiveContainer  {date_string}",
        "url": f"https://github.com/LiveContainer/LiveContainer/releases/tag/{tag}"
    }

    news_entry_exists = any(item["identifier"] == news_identifier for item in data["news"])
    if not news_entry_exists:
        data["news"].append(news_entry)

    try:
        with open(json_file, "w") as file:
            json.dump(data, file, indent=2)
        print("JSON file updated successfully.")
    except IOError as e:
        print(f"Error writing to JSON file: {e}")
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

    nightly_link = os.environ.get("NIGHTLY_LINK", "")
    commit_sha = os.environ.get("commit_sha", "")[:7]
    commit_msg = os.environ.get("commit_msg", "").strip()

    description = f"""\
构建自提交 [{commit_sha}](https://github.com/{repo_url}/commit/{commit_sha}):\
 {commit_msg}

每夜构建，由 GitHub Actions 工作流自动生成（[构建记录]({nightly_link})）。
"""
    description = prepare_description(description)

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

    data["news"] = []

    try:
        with open(json_file, "w") as file:
            json.dump(data, file, indent=2, ensure_ascii=False)
        print("JSON file updated successfully.")
    except IOError as e:
        print(f"Error writing to JSON file: {e}")
        raise

def update_json_file_release_ss_lc(repo_url, json_file, latest_release, is_nightly: bool):
    if isinstance(latest_release, list) and latest_release:
        latest_release = latest_release[0]
    else:
        print("Error getting latest release")
        return

    try:
        apps_json_url = f"https://github.com/{repo_url}/releases/download/1.0/apps_ss_lc.json"
        response = requests.get(apps_json_url)
        response.raise_for_status()
        data = response.json()
    except json.JSONDecodeError as e:
        print(f"Error reading JSON file: {e}")
        data = {"apps": []}
        raise

    app = data["apps"][0]

    with open("LiveContainer/Info.plist", 'rb') as infile:
        info_plist = plistlib.load(infile)
    full_version = info_plist["CFBundleVersion"]

    tag = latest_release["tag_name"]
    version = re.search(r"(\d+\.\d+\.\d+)", full_version).group(1)
    version_date = latest_release["published_at"]
    date_obj = datetime.strptime(version_date, "%Y-%m-%dT%H:%M:%SZ")

    commit_sha = os.environ.get("commit_sha", "")[:7]
    commit_msg = os.environ.get("commit_msg", "").strip()

    description = f"""\
Nightly build from [{commit_sha}](https://github.com/LiveContainer/LiveContainer/commit/{commit_sha}):\
 {commit_msg}
    """
    assets = latest_release.get("assets", [])
    download_url = None
    size = None
    for asset in assets:
        if asset["name"] == f"LiveContainer+SideStore.ipa":
            download_url = asset["browser_download_url"]
            size = asset["size"]
            break

    if download_url is None or size is None:
        print("Error: IPA file not found in release assets.")
        return

    version_entry = {
        "version": version,
        "date": version_date,
        "localizedDescription": description,
        "downloadURL": download_url,
        "size": size
    }

    if not is_nightly:
        duplicate_entries = [item for item in app["versions"] if item["version"] == version]
        if duplicate_entries:
            app["versions"].remove(duplicate_entries[0])

        app["versions"].insert(0, version_entry)

        app.update({
            "version": version,
            "versionDate": version_date,
            "versionDescription": description,
            "downloadURL": download_url,
            "size": size
        })
        channels = app['releaseChannels']
        for channel in channels:
            if channel['track'] != 'stable':
                continue
            channel['releases'] = app["versions"]


        if "news" not in data:
            data["news"] = []

        news_identifier = f"release-{full_version}"
        date_string = date_obj.strftime("%d/%m/%y")
        news_entry = {
            "appID": "com.kdt.livecontainer",
            "caption": f"Update of LiveContainer just got released!",
            "date": latest_release["published_at"],
            "identifier": news_identifier,
            "imageURL": "https://raw.githubusercontent.com/LiveContainer/LiveContainer/main/screenshots/release.png",
            "notify": True,
            "tintColor": "#0784FC",
            "title": f"{full_version} - LiveContainer  {date_string}",
            "url": f"https://github.com/LiveContainer/LiveContainer/releases/tag/{tag}"
        }

        news_entry_exists = any(item["identifier"] == news_identifier for item in data["news"])
        if not news_entry_exists:
            data["news"].append(news_entry)
    else:
        channels = app['releaseChannels']
        for channel in channels:
            if channel['track'] != 'nightly':
                continue
            channel['releases'] = [version_entry]
    try:
        with open(json_file, "w") as file:
            json.dump(data, file, indent=2)
        print("JSON file updated successfully.")
    except IOError as e:
        print(f"Error writing to JSON file: {e}")
        raise


def preserved_channels(previous_app, template_app):
    """Pick the non-nightly channels that survive a regeneration.

    The previously published feed is the live truth and wins; the
    committed template only seeds the first channeled build
    (previous feed 404). A stable entry whose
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

    commit_sha = os.environ.get("commit_sha", "")[:7]
    commit_msg = os.environ.get("commit_msg", "").strip()
    if commit_sha:
        description = f"构建自提交 [{commit_sha}](https://github.com/{repo_url}/commit/{commit_sha})：{commit_msg}"
    else:
        description = "Nightly 构建。"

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

    data["news"] = []

    with open(json_file, "w") as file:
        json.dump(data, file, indent=2, ensure_ascii=False)
    print("apps_ss_lc.json regenerated for", version)


def main():
    # The repo this workflow runs in (Ann's fork), not upstream's:
    # the old hardcoded value made her builds mirror upstream's
    # releases and feed instead of her own.
    repo_url = os.environ.get("GITHUB_REPOSITORY", "LiveContainer/LiveContainer")
    is_nightly = "NIGHTLY_LINK" in os.environ

    try:
        if os.environ.get("SS_LC_ONLY"):
            fetched_data_latest = fetch_latest_release(repo_url, True)
            regenerate_ss_lc_feed(repo_url, fetched_data_latest)
            return

        fetched_data_latest = fetch_latest_release(repo_url, is_nightly)
        if is_nightly:
            json_file = "./.github/apps_nightly.json"
            update_json_file_nightly(repo_url, json_file, fetched_data_latest)
            # apps_ss_lc.json is intentionally NOT touched here:
            # it is regenerated after the nightly release step
            # (SS_LC_ONLY=1) so it describes the current build.
        else:
            json_file = "./.github/apps.json"
            update_json_file_release(repo_url, json_file, fetched_data_latest)
            update_json_file_release_ss_lc(repo_url, "./.github/apps_ss_lc.json", fetched_data_latest, False)
    except Exception as e:
        print(f"An error occurred: {e}")
        raise

if __name__ == "__main__":
    main()
