# Security Policy

## Supported Versions

Security fixes are maintained for the current `0.2.x` release line on `main`.

## Security Model & Boundaries

`social-reader` is designed as a local MCP server with strict defense-in-depth boundaries:

- **URL Allowlist & DNS-Pinned SSRF Guard**: User-supplied links must match the supported platform allowlist (`douyin.com`, `iesdouyin.com`, `x.com`, `twitter.com`, `fxtwitter.com`, `vxtwitter.com`, `fixupx.com`, `t.co`, `bilibili.com`, `b23.tv`, `youtube.com`, `youtu.be`) on standard HTTP(S) ports (80/443). Short-link redirects and resolved media downloads are followed manually hop-by-hop with DNS-pinned public IP verification (loopback, RFC 1918 private networks, link-local/metadata, CGNAT, and IPv6 transition ranges are blocked); HTTPS `*443` CDN ports are permitted only for verified resolved media downloads. `SOCIAL_READER_ALLOW_FAKE_IP=1` is opt-in only and permits `198.18.0.0/15` on trusted local desktops while keeping all private/loopback/metadata blocks intact.
- **FFmpeg Container & Protocol Hardening**: External `ffmpeg`/`ffprobe` invocations (`extract_keyframes` and `extract_audio`) run with `shell=False`, `-protocol_whitelist file`, and a container `-format_whitelist` to prevent playlist/concat SSRF or arbitrary local file reads. Windows UNC paths are rejected.
- **BYO Cookie Isolation**: No accounts, credentials, or browser-profile readers are shipped. Optional local Netscape `cookies.txt` files are filtered to non-expired first-party entries into a temporary per-request jar (never mutating the user's source file) and are never sent to third-party endpoints (`api.fxtwitter.com`, `DOUYIN_API_BASE_URL`, or rotating media CDNs). Cookie names and values are redacted from outputs and error messages.
- **Zero Telemetry & Zero GPL/AGPL**: No telemetry endpoints exist in this codebase (and HuggingFace telemetry is disabled when optional local ASR is invoked).

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for suspected security vulnerabilities (such as SSRF bypasses, credential leaks, or command injection). Instead, use GitHub's **Private Vulnerability Reporting** ("Report a vulnerability" under the repository's **Security** tab) with reproduction steps and impact details.
