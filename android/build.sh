#!/bin/sh
# Rebuild android/gmc-clip.dex (checked in, so users need no Android SDK).
set -e
cd "$(dirname "$0")"
SDK=${ANDROID_HOME:-$HOME/Android/Sdk}
JAR=$(ls -d "$SDK"/platforms/android-*/android.jar | sort -V | tail -1)
D8=$(ls -d "$SDK"/build-tools/*/d8 | sort -V | tail -1)
tmp=$(mktemp -d)
javac --release 8 -cp "$JAR" -d "$tmp" ClipSet.java 2>&1 | grep -v "^warning\|^Note" || true
"$D8" --release --min-api 26 --lib "$JAR" --output "$tmp" "$tmp"/*.class
mv "$tmp/classes.dex" gmc-clip.dex
rm -rf "$tmp"
echo built android/gmc-clip.dex
