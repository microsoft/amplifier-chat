# AGENTS.md — amplifier-chat

## Dependency cooldown

Third-party package versions must have been published for at least 14 days.
`pyproject.toml` enforces this for uv with `tool.uv.exclude-newer = "14 days"`.
Apply the same minimum to unlocked build/test installs and other package managers;
do not lower or bypass it without the owner's approval.

## Vendor Bundle

The chat UI uses a vendored JavaScript bundle at
`src/chat_plugin/static/vendor.js` containing:

- **preact** 10.x — Virtual DOM
- **htm** 3.x — Tagged-template JSX
- **marked** 9.x — Markdown parser
- **DOMPurify** 3.x — HTML sanitization (XSS protection)

### Rebuilding vendor.js

```bash
bash scripts/build-vendor.sh
```

Prerequisites: Node.js >= 22.18 and npm >= 11.10. The script uses `npm ci`
with the exact versions and integrity hashes in `package-lock.json`, bundles
them via the locked esbuild, and writes the output to
`src/chat_plugin/static/vendor.js`. It does not use a floating `npx` install.

Entry point: `scripts/vendor-entry.js`

After rebuilding, commit the updated `vendor.js`.

## Dependency cooldown

Third-party versions must have been published for at least 14 days before
adoption, including transitive build and test dependencies. Do not bypass or
lower the limit without owner approval. npm's setting is `min-release-age=14`
in the root `.npmrc`; lockfile changes require npm >= 11.10. Python's setting
is `exclude-newer = "14 days"` under `[tool.uv]` in `pyproject.toml`.

## Testing

```bash
uv run pytest tests/ --tb=short -q
```

Tests are Python-based (pytest) and include both backend route tests and
frontend code-pattern assertions that verify structural invariants in
`index.html`. `tests/test_dompurify_integration.py` also exercises the shipped
bundle and rendering helpers in isolated headless Chrome/Chromium, with
synthetic content and no server or model calls. Set `CHROME_BIN` to the browser
executable if needed; `CHAT_REQUIRE_BROWSER=1` makes an unavailable browser a
failure instead of a skip.
