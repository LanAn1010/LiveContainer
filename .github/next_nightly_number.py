#!/usr/bin/env python3
"""Print the next nightly build number, shared by both build routes.

The number is one more than the highest fourth version segment
found in ANY of:

* the published apps_ss_lc.json feed (Release 1.0),
* the published apps_nightly.json feed (nightly release),
* the versioned package assets already on the nightly release
  (``LiveContainer-<version>.ipa`` /
  ``LiveContainer+SideStore-<version>.ipa``).

Scanning the assets as well as the feeds makes a rerun after a
half-finished publish self-heal: if the packages uploaded but a
feed step failed, the next run sees the uploaded package's
number and moves past it instead of reissuing the same number
for different contents (which the immutable-asset guard would
then reject forever).  Any read failure other than a 404 (feed
or release never published yet) stops the build: guessing a
number could collide with an already published package.

Output is ``BUILD_NUMBER=<n>`` plus ``GITHUB_RUN_NUMBER=<n>``
(the name build_github.sh historically read, and the one
Codemagic's $CM_ENV feeds it).  GitHub Actions picks the
BUILD_NUMBER line into $GITHUB_ENV, because the runner's own
GITHUB_RUN_NUMBER cannot be overridden.  ``--file`` reads local
feed copies instead of the network (tests; repeatable, and no
asset scan is done then).  ``FEED_URL`` overrides the
apps_ss_lc.json address.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

DEFAULT_FEED_URLS = (
    "https://github.com/vaeann/LiveContainer/releases/download/"
    "1.0/apps_ss_lc.json",
    "https://github.com/vaeann/LiveContainer/releases/download/"
    "nightly/apps_nightly.json",
)

ASSET_PATTERN = re.compile(
    r"^LiveContainer(?:\+SideStore)?-\d+\.\d+\.\d+\.(\d+)\.ipa$"
)


def fetch_json(url, headers):
    """GET JSON with retries; return None only on a real 404."""
    headers = dict(headers)
    last_error = None
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            last_error = error
            # Public feeds: a bad token must not break reading them.
            if error.code == 401 and "Authorization" in headers:
                del headers["Authorization"]
        except (urllib.error.URLError, ValueError, UnicodeDecodeError) as error:
            last_error = error
        if attempt < 2:
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"could not read {url}: {last_error}")


def auth_headers():
    headers = {"Accept": "application/json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fourth_segment(version):
    segments = str(version).split(".")
    if len(segments) == 4 and segments[3].isdigit():
        return int(segments[3])
    return None


def feed_numbers(feed):
    """Every nightly fourth segment a feed mentions."""
    numbers = []
    apps = (feed or {}).get("apps") or []
    if not apps:
        return numbers
    app = apps[0]
    candidates = [app.get("version")]
    for channel in app.get("releaseChannels", []):
        if channel.get("track") != "nightly":
            continue
        candidates.extend(
            release.get("version") for release in channel.get("releases") or []
        )
    candidates.extend(
        entry.get("version") for entry in app.get("versions") or []
    )
    for version in candidates:
        number = fourth_segment(version)
        # 0.0.0 placeholders have no fourth segment and are
        # skipped by fourth_segment already.
        if number is not None:
            numbers.append(number)
    return numbers


def asset_numbers(repo):
    """Fourth segments of versioned packages on the nightly release."""
    url = f"https://api.github.com/repos/{repo}/releases/tags/nightly"
    headers = auth_headers()
    headers["Accept"] = "application/vnd.github+json"
    release = fetch_json(url, headers)
    if release is None:
        return []
    numbers = []
    for asset in release.get("assets") or []:
        match = ASSET_PATTERN.match(asset.get("name", ""))
        if match:
            numbers.append(int(match.group(1)))
    return numbers


# Test builds 442-455 were handed out without updating the
# feed, so the feed still said 441. Never reissue a number
# below the last test build (Ann, 2026-12-27).
BUILD_NUM_FLOOR = 455


def next_number(numbers):
    return max([BUILD_NUM_FLOOR, *numbers]) + 1


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--file",
        action="append",
        help="read a feed from a local file (repeatable; skips network)",
    )
    args = parser.parse_args(argv)

    numbers = []
    if args.file:
        for path in args.file:
            with open(path, encoding="utf-8") as file:
                numbers.extend(feed_numbers(json.load(file)))
    else:
        urls = list(DEFAULT_FEED_URLS)
        if os.environ.get("FEED_URL"):
            urls[0] = os.environ["FEED_URL"]
        found_feed = False
        for url in urls:
            feed = fetch_json(url, auth_headers())
            if feed is None:
                print(f"next_nightly_number: {url} not published yet",
                      file=sys.stderr)
                continue
            found_feed = True
            feed_nums = feed_numbers(feed)
            print(f"next_nightly_number: {url} max "
                  f"{max(feed_nums) if feed_nums else 'none'}",
                  file=sys.stderr)
            numbers.extend(feed_nums)
        if not found_feed:
            raise RuntimeError("neither published feed could be read")
        repo = os.environ.get("GITHUB_REPOSITORY", "vaeann/LiveContainer")
        assets = asset_numbers(repo)
        print(f"next_nightly_number: nightly assets max "
              f"{max(assets) if assets else 'none'}", file=sys.stderr)
        numbers.extend(assets)

    number = next_number(numbers)
    print(f"BUILD_NUMBER={number}")
    print(f"GITHUB_RUN_NUMBER={number}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"next_nightly_number: {error}", file=sys.stderr)
        raise
