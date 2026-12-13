"""Claude Code tool subsystem (Phase 2D).

The single highest-risk tool in the system: it drives the real Claude
Code CLI headless against a registered workspace, under Model B-mcp/
hybrid governance. Every action Claude Code attempts is routed to
JARVIS policy: native mutating tools are denied by a PreToolUse gate
hook and forced through JARVIS-governed MCP tools that execute via the
same command_policy + sandbox + hash-chained audit as the terminal
tool; native read-only tools are allowed but path-gated against the
workspace + credential blocklist.
"""
