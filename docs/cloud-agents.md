# social-reader for Codex, Antigravity (AGY) and cloud agents

Use Python 3.11+ and uv. Choose one setup for the machine running the agent.

| Environment | Command |
| --- | --- |
| Repository checkout | `uv sync --frozen --no-dev` then `uv run --frozen --no-dev social-reader doctor` |
| Persistent user account | `uv tool install "git+https://github.com/2123345397-star/social-reader@v0.3.5"` |
| Temporary VM | `uvx --from "git+https://github.com/2123345397-star/social-reader@v0.3.5" social-reader --version` |

For stdio MCP, launch `social-reader-mcp` from the installed environment.
See the [README](../README.md) for Antigravity JSON and Codex TOML examples.
For persistent tool storage, set `UV_TOOL_DIR` and `UV_TOOL_BIN_DIR` on a persistent volume and add the bin directory to `PATH`.

## Verify and use

In a checkout, prefix CLI commands with `uv run --frozen --no-dev`. On temporary VMs, replace `--version` in the uvx command with the desired subcommand.
Use `social-reader doctor` for offline diagnostics and [SKILL.md](../SKILL.md) for reading links.
Install FFmpeg for media processing, Tesseract for OCR, and the optional ASR extra for local transcription.

Keep cloud sessions login-free. Never upload personal cookies, share signed URLs or expose an HTTP port.
Enable proxy or custom CA settings only on trusted networks. Keep TLS verification enabled.
If a platform requires login or limits requests, report the restriction.
