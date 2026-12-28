# Security Policy

## Supported Versions

Security fixes are maintained for the current `0.2.x` release line on `main`.

## Security Model & Boundaries

`social-reader` is designed as a local MCP server with strict defense-in-depth boundaries:

- **URL allowlist and DNS pinning.** User-supplied links must match the supported platform domains (`douyin.com`, `iesdouyin.com`, `x.com`, `twitter.com`, `fxtwitter.com`, `vxtwitter.com`, `fixupx.com`, `t.co`, `bilibili.com`, `b23.tv`, `youtube.com`, `youtu.be`) on standard HTTP(S) ports. The URL guard rejects literal IPs and URL credentials and validates each redirect before contact. Direct connections pin a checked public address and preserve the hostname for TLS. Only resolved video downloads may use HTTPS CDN ports ending in 443.
- **Trusted egress proxy.** `SOCIAL_READER_TRUST_ENV_PROXY=1` (global) or `SOCIAL_READER_<PLATFORM>_PROXY` (per-platform) allows the configured proxy to resolve allowlisted platform and known CDN hosts. The operator must trust the proxy to enforce public-only destinations and protect any traffic it terminates. Guarded URLs retain scheme, hostname, credential, port and redirect validation, and proxied clients disable `.netrc` auto-auth. With no applicable proxy, including `NO_PROXY` matches, the guard checks and pins local DNS. Unfamiliar rotating media hosts require direct pinning. The configured `DOUYIN_API_BASE_URL` uses a direct client with redirects disabled; optional `DOUYIN_API_TOKEN` is sent only as a Bearer header to that configured base URL and never to third-party or CDN hosts.
- **Trusted CAs.** `SOCIAL_READER_USE_SYSTEM_CERTS=1` enables OS trust roots. Export `SSL_CERT_FILE` or `SSL_CERT_DIR` for OpenSSL paths. The guarded client also accepts a Requests/cURL CA bundle when no SSL certificate file is configured. Certificate and hostname verification remain enabled.
- **Transparent Fake-IP DNS.** `SOCIAL_READER_ALLOW_FAKE_IP=1` permits only the additional `198.18.0.0/15` range on a trusted desktop TUN or transparent-proxy cloud VM. Local address checks continue to block loopback, RFC 1918 private, CGNAT, link-local/metadata (including `169.254.169.254`) and IPv6 transition ranges.
- **FFmpeg Container & Protocol Hardening**: External `ffmpeg`/`ffprobe` invocations (`extract_keyframes` and `extract_audio`) run with `shell=False`, `-protocol_whitelist file`, and a container `-format_whitelist` to prevent playlist/concat SSRF or arbitrary local file reads. Windows UNC paths are rejected.
- **BYO Cookie Isolation**: No accounts, credentials, or browser-profile readers are shipped. Optional local Netscape `cookies.txt` files are filtered to non-expired first-party entries into a temporary per-request jar (never mutating the user's source file) and are never sent to third-party endpoints (`api.fxtwitter.com`, `DOUYIN_API_BASE_URL`, or rotating media CDNs). Cookie names and values are redacted from outputs and error messages.
- **Cloud mode.** `--cloud` enables trusted environment proxies and system CAs. TLS verification and redirect checks remain enabled. `--allow-fake-ip` is separate. Doctor reports network flag and credential presence only. Treat returned signed media URLs as sensitive.
- **Telemetry.** Before importing faster-whisper, the ASR path defaults Hugging Face and ONNX telemetry opt-outs to enabled and requests ONNX Runtime telemetry shutdown when supported. Model downloads still need network access unless cached.
- **Licenses.** The default installation has zero GPL/AGPL distributions under the CI audit. The optional `social-reader[asr]` extra installs `faster-whisper` and NumPy. Standard transitive PyAV (`av`) wheels bundle GPL-enabled FFmpeg unless built differently. External FFmpeg decoding does not change the wheel's license.

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for suspected security vulnerabilities (such as SSRF bypasses, credential leaks, or command injection). Instead, use GitHub's **Private Vulnerability Reporting** ("Report a vulnerability" under the repository's **Security** tab) with reproduction steps and impact details.
