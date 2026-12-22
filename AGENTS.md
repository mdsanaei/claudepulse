# AGENTS.md

The guidance for coding agents working in this repository is in [CLAUDE.md](CLAUDE.md), whichever agent you are: read it before you change anything, and the file in [docs/](docs) for the part you are changing. It is kept in one place only, so do not copy it here.

ClaudePulse reads Claude Code's logs and settings, so names and paths such as `~/.claude.json` and `~/.claude/projects` are literal: do not replace them with your own tool's.

Two rules from it that matter most:

- Never use Claude Code's sign-in: no read of `~/.claude/.credentials.json` and no request to Anthropic.
- This repository is public: never commit a real project name, session title, folder path, measured figure, server address or key.
