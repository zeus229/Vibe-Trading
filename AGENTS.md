# AGENTS.md — Fork maintenance policy

These instructions apply to authorized maintenance of the `zeus229/Vibe-Trading` fork by automated agents and their delegates. They do not change upstream project policy or grant new permissions.

## GitHub identity and authorization

- The only authorized authenticated GitHub identity for this fork's maintenance is `zeus229` (account ID `69399886`). Never use an unrelated account or credentials.
- Before every authenticated read or remote write (including fetch, push, PR, comment, review, issue, merge, release or ref change), verify the effective login and numeric account ID using the **same credential and transport** that will perform the operation, the exact destination and the task's authorization. An SSH greeting alone does not establish the numeric ID; block remote operations through any transport that cannot satisfy the full gate.
- A local OS username, editor account, commit author or repository access does not prove GitHub identity. If the authorized identity or destination cannot be established, stop the authenticated read or remote write and report the blocker. Do not switch accounts, tokens, connectors, executables or browser sessions to bypass it.
- Use only the maintainer-approved, identity-checked Git or API path for the environment. Never bypass a credential guard or re-enable a disabled connector. Do not transfer credentials to delegated agents or sandboxes.
- Read-only public research without authentication is permitted; authenticated operations must use the authorized identity and scope. Do not expose secrets or unrelated account details in issues, PRs, logs or documentation.
- This identity gate does not grant permission to merge, deploy, modify production, access other repositories or perform trading operations. Preserve existing review and approval requirements.

Keep fork-specific operational policy out of contributions to upstream; follow upstream contribution guidelines for authorized upstream work.
