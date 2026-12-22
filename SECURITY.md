# Security Policy

Centsibility handles sensitive personal financial data locally. Security and privacy are first-class priorities.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.
Instead, use GitHub's **Private Vulnerability Reporting** feature on this repository (Security → Advisories → Report a vulnerability) and include:

- A description of the vulnerability and its potential impact.
- Steps to reproduce or a minimal proof of concept.
- Any suggested remediation if known.

## Security Model

- **Local-first**: No telemetry, no analytics, and no cloud sync of financial data.
- **Authentication**: Argon2id passphrase hashing, signed HttpOnly session cookies, IP rate limiting, CSRF tokens, and Origin/Host validation.
- **Container hardening**: Non-root user (`10001:10001`), read-only root filesystem, `cap_drop: ALL`, `no-new-privileges`.
- **Deployment**: Always run behind HTTPS (reverse proxy or Tailscale/LAN TLS) with `SECURE_COOKIES=true` when accessed outside `127.0.0.1`.
