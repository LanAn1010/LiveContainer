#!/usr/bin/env python3
"""Release notes in Ann's format (same shape as SideStore's).

The update bullets come from .github/RELEASE_NOTES.md: one
important improvement per line, written by hand before a
release. Minor fixes are not listed, and commit subjects are
never dumped in automatically. A missing or empty file simply
omits the 更新内容 section.

Usage:
    release_notes.py nightly [--version X]
    release_notes.py stable --version X --from-nightly N

Without --version the version is read from the just-built
LiveContainer.ipa next to the repo root.
"""

import argparse
import os
import plistlib
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

NOTES_FILE = Path(__file__).with_name("RELEASE_NOTES.md")


def short_commit():
    sha = os.environ.get("commit_sha") or os.environ.get("GITHUB_SHA") or ""
    if not sha:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()
    return sha[:7]


def ipa_version(path="LiveContainer.ipa"):
    with zipfile.ZipFile(path) as archive:
        names = [
            name for name in archive.namelist()
            if name.startswith("Payload/")
            and name.endswith(".app/Info.plist")
            and name.count("/") == 2
        ]
        info = plistlib.loads(archive.read(names[0]))
    return info["CFBundleShortVersionString"]


def update_bullets():
    try:
        lines = NOTES_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    bullets = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        bullets.append(line if line.startswith("- ") else f"- {line}")
    return bullets


def build_info(version):
    raw = os.environ.get("RELEASE_DATE", "")
    try:
        moment = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        moment = datetime.now(timezone.utc)
    info = (
        "## 构建信息\n\n"
        f"构建时间（UTC）：`{moment:%H:%M}`\n"
        f"构建日期（UTC）：`{moment:%Y-%m-%d}`\n"
        f"提交：`{short_commit()}`\n"
        f"版本：`{version}`\n"
    )
    # Recorded so the same-commit guard can tell "same LC
    # commit, newer embedded SideStore" from a plain rerun
    # (release_assets.py parses this exact line back).
    embedded_ss = os.environ.get("EMBEDDED_SS_VERSION")
    if embedded_ss:
        info += f"内嵌 SideStore：`{embedded_ss}`\n"
    return info


def with_updates(body):
    bullets = update_bullets()
    if bullets:
        body += "\n## 更新内容\n\n" + "\n".join(bullets) + "\n"
    return body


def nightly_notes(version):
    body = (
        f"这是 ⚠️ **实验性** ⚠️ LiveContainer 每夜版构建，"
        f"基于提交 `{short_commit()}`。\n\n"
        "LiveContainer 每夜版构建为**实验性版本，仅供开发者与测试用户使用，"
        "可能包含缺陷与未完成功能，使用风险自负。**\n\n"
        + build_info(version)
    )
    return with_updates(body)


def stable_notes(version, from_nightly):
    body = f"稳定版，转正自每夜构建 {from_nightly}。\n\n" + build_info(version)
    return with_updates(body)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("channel", choices=["nightly", "stable"])
    parser.add_argument("--version")
    parser.add_argument("--from-nightly")
    args = parser.parse_args()

    version = args.version or ipa_version()
    if args.channel == "nightly":
        sys.stdout.write(nightly_notes(version))
    else:
        if not args.from_nightly:
            parser.error("stable 需要 --from-nightly <每夜构建号>")
        sys.stdout.write(stable_notes(version, args.from_nightly))
    return 0


if __name__ == "__main__":
    sys.exit(main())
