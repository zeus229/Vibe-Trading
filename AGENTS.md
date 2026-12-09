# AGENTS.md — Fork maintenance policy

These instructions apply to authorized maintenance of the `zeus229/Vibe-Trading` fork by automated agents and their delegates. They do not change upstream project policy or grant new permissions.

## GitHub identity and authorization

- The only authorized authenticated GitHub identity for this fork's maintenance is `zeus229` (account ID `69399886`). Never use an unrelated account or credentials.
- Before every remote write (push, PR, comment, review, issue, merge, release or ref change), verify the effective identity using the **same credential and transport** that will perform the write, the exact destination and the task's authorization. For API/CLI/connectors, verify login and numeric ID; for SSH, verify the authenticated login for the actual key/host and the destination remote. SSH does not expose the numeric ID.
- A local OS username, editor account, commit author or repository access does not prove GitHub identity. If the authorized identity or destination cannot be established, stop the remote operation and report the blocker. Do not switch accounts, tokens, connectors, executables or browser sessions to bypass it.
- Use only the maintainer-approved, identity-checked Git or API path for the environment. Never bypass a credential guard or re-enable a disabled connector. Do not transfer credentials to delegated agents or sandboxes.
- Read-only public research without authentication is permitted; authenticated operations must use the authorized identity and scope. Do not expose secrets or unrelated account details in issues, PRs, logs or documentation.
- This identity gate does not grant permission to merge, deploy, modify production, access other repositories or perform trading operations. Preserve existing review and approval requirements.

Keep fork-specific operational policy out of contributions to upstream; follow upstream contribution guidelines for authorized upstream work.
