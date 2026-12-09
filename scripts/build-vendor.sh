#!/usr/bin/env bash
# build-vendor.sh — Rebuild vendor.js for the chat UI
#
# Bundles preact, htm, marked, and DOMPurify into a single IIFE that
# exposes globals (window.preact, window.preactHooks, window.html,
# window.marked, window.DOMPurify).
#
# Prerequisites: Node.js >= 22.18, npm >= 11.10
#
# Usage:
#   bash scripts/build-vendor.sh
#
# The output is written to src/chat_plugin/static/vendor.js and should
# be committed alongside any dependency-version changes.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
OUT="$ROOT_DIR/src/chat_plugin/static/vendor.js"

cd "$ROOT_DIR"

# npm before 11.10 does not enforce .npmrc's dependency cooldown.
NPM_VERSION="$(npm --version)"
node -e 'const [major, minor] = process.argv[1].split(".").map(Number);
  if (major < 11 || (major === 11 && minor < 10)) {
    console.error("Vendor builds require npm >= 11.10 (dependency cooldown).");
    process.exit(1);
  }' "$NPM_VERSION"

echo "Installing vendor dependencies..."
npm ci

echo "Bundling vendor.js..."
./node_modules/.bin/esbuild scripts/vendor-entry.js \
  --bundle \
  --format=iife \
  --global-name=_vendor \
  --minify \
  --target=es2020 \
  --outfile="$OUT" \
  --banner:js="// vendor.js — generated from package-lock.json
// To rebuild: bash scripts/build-vendor.sh"

echo "Done → $OUT ($(wc -c < "$OUT" | tr -d ' ') bytes)"
