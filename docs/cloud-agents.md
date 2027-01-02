# social-reader for Codex, Antigravity (AGY) and cloud agents

Use Python 3.11+ and uv. Choose one setup for the machine running the agent.

| Environment | Command |
| --- | --- |
| Repository checkout | `uv sync --frozen --no-dev` then `uv run --frozen --no-dev social-reader doctor` |
| Persistent user account | `uv tool install "git+https://github.com/2123345397-star/social-reader@v0.3.6"` |
| Temporary VM | `uvx --from "git+https://github.com/2123345397-star/social-reader@v0.3.6" social-reader --version` |

For stdio MCP, launch `social-reader-mcp` from the installed environment.
See the [connection examples](../README.md#connect-an-agent) for Codex, Claude Code and Antigravity.
For persistent tool storage, set `UV_TOOL_DIR` and `UV_TOOL_BIN_DIR` on a persistent volume and add the bin directory to `PATH`.

## Verify and use

In a checkout, prefix CLI commands with `uv run --frozen --no-dev`. On temporary VMs, replace `--version` in the uvx command with the desired subcommand.
Use `social-reader doctor` for offline diagnostics and [SKILL.md](../SKILL.md) for reading links.
Install FFmpeg for media processing, Tesseract for OCR, and the optional ASR extra for local transcription.

Keep cloud sessions login-free. Never upload personal cookies, share signed URLs or expose an HTTP port.
Enable proxy or custom CA settings only on trusted networks. Keep TLS verification enabled.
If a platform requires login or limits requests, report the restriction.

## Trusted network settings

Run `social-reader doctor --cloud` to inspect sanitized configuration. For a trusted environment proxy and system CA store, add `--cloud` to each CLI command or set `SOCIAL_READER_CLOUD=1` for the process. Use a narrower setting if you only need one capability.

| Need | Environment setting |
| --- | --- |
| Global proxy from the environment | `SOCIAL_READER_TRUST_ENV_PROXY=1` |
| Proxy for one platform | For example, `SOCIAL_READER_DOUYIN_PROXY` or `SOCIAL_READER_X_PROXY` |
| System or custom root certificates | `SOCIAL_READER_USE_SYSTEM_CERTS=1` |
| Trusted TUN using DNS in `198.18.0.0/15` | `SOCIAL_READER_ALLOW_FAKE_IP=1` or `--allow-fake-ip` separately |

A successful offline check does not guarantee access to a platform. See [platform limits](guide.md#platforms) and [search diagnostics](guide.md#search).
