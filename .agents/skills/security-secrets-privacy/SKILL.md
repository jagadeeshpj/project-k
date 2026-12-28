---
name: security-secrets-privacy
description: Secure NEXUS PRO application code, API credentials, local databases, authentication, dependencies and user financial data.
---

# Security and Privacy

- Never commit API keys, tokens, passwords or .env files.
- Keep .env.example free of real credentials.
- Validate and sanitize external inputs.
- Apply least privilege to integrations and filesystem access.
- Protect local databases, backups and logs.
- Avoid exposing account identifiers and sensitive financial data.
- Check dependency vulnerabilities and unsafe packages.
- Review authentication, authorization, CORS and API exposure.
- Never weaken security checks to make tests pass.
- Report severity, affected files, exploitability and remediation.
