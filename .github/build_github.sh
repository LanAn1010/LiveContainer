#!/bin/sh
# Any failed step stops packaging. Without this, a failed
# SideStore download still zipped whatever was lying around
# and exited 0, so a combined IPA with no (or a stale)
# SideStore inside could be published as a good build.
set -eu

# copy lc
wget https://github.com/LiveContainer/dylibify/releases/download/1.0/dylibify
test -s dylibify
chmod +x dylibify
brew install ldid

# move lc to working folder
mv "$archive_path.xcarchive/Products/Applications" Payload

# Fork version stamp (Ann 2026-11-30): four
# segments — upstream's three, plus the build
# number alone as the fourth, so every nightly
# is distinguishable and her own source can spot
# a newer build. (The first cut packed the build
# date in front of the number; she found that
# too long and ordered it dropped.) The number
# comes from next_nightly_number.py on both
# routes (Codemagic feeds it as GITHUB_RUN_NUMBER
# through $CM_ENV, GitHub Actions as BUILD_NUMBER
# because the runner's own GITHUB_RUN_NUMBER is
# its run counter, not the nightly sequence).
# No number, no package: silently stamping ".1"
# would collide with nothing and update nobody.
# Stamped here, before both zips, so the
# standalone and combined IPAs agree.
BUILD_NUMBER="${BUILD_NUMBER:-${GITHUB_RUN_NUMBER:-}}"
case "$BUILD_NUMBER" in
  ''|*[!0-9]*)
    echo "BUILD_NUMBER/GITHUB_RUN_NUMBER missing or not a number: run .github/next_nightly_number.py first" >&2
    exit 1
    ;;
esac
FORK_VERSION="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' Payload/LiveContainer.app/Info.plist).${BUILD_NUMBER}${VERSION_SUFFIX:-}"
echo "LiveContainer version: $FORK_VERSION"
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $FORK_VERSION" Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion $FORK_VERSION" Payload/LiveContainer.app/Info.plist

# temporarily move sidestore support framrwork to tmp before zip
mkdir tmp
mv Payload/LiveContainer.app/Frameworks/SideStoreSupport.framework ./tmp

zip -r "$scheme.ipa" "Payload" -x "._*" -x ".DS_Store" -x "__MACOSX"

mv ./tmp/SideStoreSupport.framework Payload/LiveContainer.app/Frameworks

# put sidestore related keys into Info.plist and settings bundle
/usr/libexec/PlistBuddy -c 'Add :ALTAppGroups array' ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c 'Add :ALTAppGroups: string group.com.SideStore.SideStore' ./Payload/LiveContainer.app/Info.plist

/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:1 dict" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:1:CFBundleURLName string com.kdt.livecontainer.sidestoreurlscheme" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:1:CFBundleURLSchemes array" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:1:CFBundleURLSchemes:0 string sidestore" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:2 dict" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:2:CFBundleURLName string com.kdt.livecontainer.sidestorebackupurlscheme" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:2:CFBundleURLSchemes array" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :CFBundleURLTypes:2:CFBundleURLSchemes:0 string sidestore-com.kdt.livecontainer" ./Payload/LiveContainer.app/Info.plist

/usr/libexec/PlistBuddy -c "Add :INIntentsSupported array" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :INIntentsSupported:0 string RefreshAllIntent" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :INIntentsSupported:1 string ViewAppIntent" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :NSUserActivityTypes array" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :NSUserActivityTypes:0 string RefreshAllIntent" ./Payload/LiveContainer.app/Info.plist
/usr/libexec/PlistBuddy -c "Add :NSUserActivityTypes:1 string ViewAppIntent" ./Payload/LiveContainer.app/Info.plist

/usr/libexec/PlistBuddy -c "Add :PreferenceSpecifiers:3:Type string PSToggleSwitchSpecifier" ./Payload/LiveContainer.app/Settings.bundle/Root.plist
/usr/libexec/PlistBuddy -c "Add :PreferenceSpecifiers:3:Title string Open SideStore" ./Payload/LiveContainer.app/Settings.bundle/Root.plist
/usr/libexec/PlistBuddy -c "Add :PreferenceSpecifiers:3:Key string LCOpenSideStore" ./Payload/LiveContainer.app/Settings.bundle/Root.plist
/usr/libexec/PlistBuddy -c "Add :PreferenceSpecifiers:3:DefaultValue bool false" ./Payload/LiveContainer.app/Settings.bundle/Root.plist

# download SideStore (rolling fixed-name nightly package;
# the version actually embedded is read back from its
# Info.plist below and recorded, so the publish guard can
# tell "same LC commit, newer SideStore" apart from a plain
# rerun)
cd tmp
wget https://github.com/vaeann/SideStore/releases/download/nightly/SideStore.ipa
test -s SideStore.ipa
unzip SideStore.ipa
cd ..
test -f ./tmp/Payload/SideStore.app/Info.plist
test -f ./tmp/Payload/SideStore.app/SideStore
EMBEDDED_SS_VERSION="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' ./tmp/Payload/SideStore.app/Info.plist)"
case "$EMBEDDED_SS_VERSION" in
  [0-9]*.[0-9]*.[0-9]*.[0-9]*) ;;
  *)
    echo "Embedded SideStore version looks wrong: $EMBEDDED_SS_VERSION" >&2
    exit 1
    ;;
esac
echo "Embedded SideStore version: $EMBEDDED_SS_VERSION"
printf '%s\n' "$EMBEDDED_SS_VERSION" > embedded_ss_version.txt

# SideStore
mv ./tmp/Payload/SideStore.app ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework
./dylibify ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework/SideStore ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework/SideStore.dylib
rm ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework/SideStore
mv ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework/SideStore.dylib ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework/SideStore
ldid -S"" ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework/SideStore
cp ./.github/sidelc/LCAppInfo.plist ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework/

# Strip the cellular-workflow intents from the bundled SideStore's
# own AppIntents metadata BEFORE it is copied anywhere: the combined
# app registers the same four intents through its host proxies, and
# with both registrations present Shortcuts resolves to the
# framework's copies, which are not performable until SideStore has
# been opened once (LNPerformActionErrorCodeActionNotFound on a cold
# run). See .github/strip_ss_workflow_intents.py for the full story.
python3 ./.github/strip_ss_workflow_intents.py ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework/Metadata.appintents/extract.actionsdata

# copy intents
cp ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework/Intents.intentdefinition ./Payload/LiveContainer.app/
cp ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework/ViewApp.intentdefinition ./Payload/LiveContainer.app/

# AltWidgetExtension
mv ./Payload/LiveContainer.app/Frameworks/SideStoreApp.framework/PlugIns/AltWidgetExtension.appex ./Payload/LiveContainer.app/PlugIns/LiveWidgetExtension.appex
/usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier com.kdt.livecontainer.LiveWidget"  ./Payload/LiveContainer.app/PlugIns/LiveWidgetExtension.appex/Info.plist
/usr/libexec/PlistBuddy -c "Set :CFBundleExecutable LiveWidgetExtension"  ./Payload/LiveContainer.app/PlugIns/LiveWidgetExtension.appex/Info.plist
mv ./Payload/LiveContainer.app/PlugIns/LiveWidgetExtension.appex/AltWidgetExtension ./Payload/LiveContainer.app/PlugIns/LiveWidgetExtension.appex/LiveWidgetExtension

# Sign
rm -rf .zsign_cache
# payloadlc/ has never existed in this layout, so this find
# has always been a no-op; keep it non-fatal under set -e
# rather than silently changing what the package contains.
find payloadlc/Payload -type d -name "_CodeSignature" -exec rm -r {} + || true

ldid -S.github/sidelc/LiveWidgetExtension_adhoc.xml ./Payload/LiveContainer.app/PlugIns/LiveWidgetExtension.appex/LiveWidgetExtension

# SideStore translator tweak (dompling/LC-SS-widget-export, pinned
# release): shipped base64-encoded like CZFKeepAlive -- a loose dylib
# in the bundle gets its load commands rewritten by install-time
# re-signing. LC decodes, deploys and signs it at runtime, and
# LCBootstrap loads it into the bundled SideStore only. Only the
# +SideStore IPA gets it (the standalone has no SideStore).
wget https://github.com/dompling/LC-SS-widget-export/releases/download/sidestore-translator-settings-20261116-163605/SideStoreTranslator.dylib
echo "fb101c56f68be61afeb63d5591552adc9a1e721a9d8d6490199306b5990f290b  SideStoreTranslator.dylib" | shasum -a 256 -c - || exit 1
base64 -i SideStoreTranslator.dylib -o ./Payload/LiveContainer.app/SideStoreTranslator.dylib.b64
rm SideStoreTranslator.dylib

# package
zip -r "$scheme+SideStore.ipa" "Payload" -x "._*" -x ".DS_Store" -x "__MACOSX"

test -s "$scheme.ipa"
test -s "$scheme+SideStore.ipa"
