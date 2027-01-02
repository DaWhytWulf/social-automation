# Social Automation

A local app that schedules posts to YouTube, Facebook Pages and Instagram from files on your PC, with
an MCP server so Claude can do the scheduling. Each user signs in and can connect several accounts per
platform. Files are checked against each network's limits before they are queued.

- Setup and daily use: [SETUP.md](SETUP.md)
- Design decisions: [docs/ADR-001-architecture.md](docs/ADR-001-architecture.md),
  users and sign-in: [docs/ADR-003-users-and-logins.md](docs/ADR-003-users-and-logins.md)

Secrets (OAuth clients, tokens) are stored in Windows Credential Manager, never in this repository.
The queue database and cache live in `data/`, which is git-ignored.
