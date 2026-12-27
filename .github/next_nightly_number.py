#!/usr/bin/env python3
"""Print the next nightly build number for the Codemagic nightly workflow.

Reads the currently published apps_ss_lc.json feed, takes the
nightly channel version's fourth segment and adds one, so the
Codemagic nightly and the GitHub nightly share one number
sequence without anyone hand-editing a build number.  Any
failure to read or parse the feed stops the build: guessing a
number could collide with an already published package.

Output is one ``GITHUB_RUN_NUMBER=<n>`` line, meant to be
appended to Codemagic's $CM_ENV.  ``--file`` reads a local feed
copy instead of the network (used by tests); ``FEED_URL``
overrides the feed address.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_FEED_URL = (
    "https://github.com/vaeann/LiveContainer/releases/download/"
    "1.0/apps_ss_lc.json"
)


def fetch_feed(url):
    headers = {"Accept": "application/json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    last_error = None
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, ValueError, UnicodeDecodeError) as error:
            last_error = error
            # Public feed: a bad token must not break reading it.
            if "401" in str(error) and "Authorization" in headers:
                del headers["Authorization"]
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"could not read published feed {url}: {last_error}")


def nightly_version(feed):
    apps = feed.get("apps") or []
    if not apps:
        raise ValueError("feed has no apps")
    app = apps[0]
    for channel in app.get("releaseChannels", []):
        if channel.get("track") == "nightly" and channel.get("releases"):
            return channel["releases"][0]["version"]
    if app.get("version"):
        return app["version"]
    raise ValueError("feed has no nightly version")


# Test builds 442-455 were handed out without updating the
# feed, so the feed still says 441. Never reissue a number
# below the last test build (Ann, 2026-12-27).
BUILD_NUM_FLOOR = 455


def next_number(feed):
    version = nightly_version(feed)
    segments = str(version).split(".")
    if len(segments) != 4 or not segments[3].isdigit():
        raise ValueError(f"unexpected nightly version {version!r}")
    return max(int(segments[3]), BUILD_NUM_FLOOR) + 1


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", help="read the feed from a local file")
    args = parser.parse_args(argv)

    if args.file:
        with open(args.file, encoding="utf-8") as file:
            feed = json.load(file)
    else:
        feed = fetch_feed(os.environ.get("FEED_URL", DEFAULT_FEED_URL))
    print(f"GITHUB_RUN_NUMBER={next_number(feed)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"next_nightly_number: {error}", file=sys.stderr)
        raise
