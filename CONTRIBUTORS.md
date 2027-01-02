# Contributors

Slack Agent Desk is directed and reviewed by its author, with implementation and documentation contributions from AI coding assistants.

| Contributor | Role & Contributions |
|---|---|
| **[enzo9355](https://github.com/enzo9355)** | Author — product vision, requirements, architecture trade-offs, security policy, and final acceptance review. |
| **Claude Code** | Initial core service, tests, and local CLI integration; waiting list (`todo`), waking Claude Duet (`wake_assistant`), outage mail (`alarm`), discussions that end with the opinions there are, and the flow picture. |
| **Codex** | Core modules, safety checks, and automated test coverage; the desk for secretaries (`!desk`, `!progress`). |
| **Antigravity** | Originating-secretary callback loop (`callback_origin`), `recent-activity.txt` live digest (`【目前進行中】` + latest 20 jobs), the longer offline `demo.py`, 6-agent E2E integration tests (`tests/test_e2e_flow.py`), live E2E acceptance checklist (`docs/e2e-checklist.md`), and cross-timezone CI fix. |

> **Note on GitHub's Contributors sidebar:** GitHub only displays avatars for email addresses tied to real GitHub user accounts, so AI assistants (Claude Code, Codex, Antigravity) are credited here, in [README.md](README.md), and via `Co-authored-by` trailers in commit history.
