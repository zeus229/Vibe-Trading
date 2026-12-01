# Agent instructions

Follow the repository's [Agent Contributor Guide](AGENT_CONTRIBUTOR_GUIDE.md),
including its safety rules and validations for the affected surfaces.

GitHub Actions is intentionally disabled. While it remains disabled, integration
requires the applicable local checks. Codex runs and records the tests, reviews,
builds, and integration validations. GitHub hosts the repositories, pull requests,
documentation, and change history.

Run the checks on the final tree intended for integration and deployment. Verify
that tree against the SHA integrated into `main` and repeat affected checks if it
changes. For production, use the applicable smoke tests, System Health, and natural
scheduled executions. Follow the operational runbook for the affected component.
