"""What agents are told, in one place: the instructions every MCP client gets
on connect, and the snippet the web UI offers for CLAUDE.md or AGENTS.md.
They say the same thing so the two never drift apart."""

INSTRUCTIONS = """\
Mímir is the shared memory of every agent and tool working on these
projects: code changes, requirements, reminders and decisions.

- The project is the repository's folder name in lower case, unless the
  repository's CLAUDE.md or AGENTS.md names another. Pass it on every call.
  If `list_projects` does not have it, `create_project` adds it.
- Start every task with `get_briefing`: pass the project, the task in a
  sentence, and the paths you plan to edit. Follow the rules it lists and act
  on due reminders.
- Before editing files you did not pass, call `get_briefing` again with those
  paths; reminders are tied to paths and only surface when asked.
- For a question about why something is the way it is or what was decided,
  call `ask`. If it returns found: false, nothing is recorded; say so.
- When you finish a change, `record_change` with what changed and why, the
  paths you touched, and the commit SHAs if you pushed;
  `recent_commits(unlinked_only=true)` lists pushed commits no change claims.
  Writing `mm:<short id>` in a commit message links the commit to that entry.
- Record lasting choices with `record_decision`, new requirements with
  `add_requirement`, and things someone must not forget with `add_reminder`.
- Edit an entry you wrote with `update_entry` (send the version you read).
  On other clients' entries, use `set_status` with a note.
- Asked for pictures from Krea, the generator on the owner's PC: call
  `get_briefing` with a task that names Krea. It then holds the complete
  how-to (queue, command, prompts); do not explore the generator yourself.
  Put many or unhurried pictures into its queue with `krea_add`. Start the
  queue (`krea_switch`) only when the owner said the PC is free.
- Never store secrets or credentials.
"""


def user_snippet() -> str:
    """For the user-level ~/.claude/CLAUDE.md, which Claude Code loads in every
    folder: Mímir then works in a new repository with no setup there. The
    project comes from the folder name, and the agent adds it if missing."""
    return (
        "## Mímir\n\n"
        "The `mimir` MCP server is the shared memory of every agent on this machine's projects. "
        "Use it in every repository, unless the repository's own CLAUDE.md says otherwise.\n\n"
        "- The project is the repository's folder name in lower case (letters, digits, `-`, `_`), unless the "
        "repository's CLAUDE.md or AGENTS.md names another. Pass it as `project` on every call. If "
        "`list_projects` does not have it, call `create_project` first.\n"
        "- At the start of every task, call `get_briefing` with the project, the task in one sentence, and the "
        "paths you expect to edit. Follow the rules it lists and act on due reminders.\n"
        "- Before editing files you did not pass, call `get_briefing` again with those paths.\n"
        "- When you are done, call `record_change` with what changed and why, the paths, and the commit SHAs "
        "if you pushed (`recent_commits` with `unlinked_only: true` lists them). Record decisions with "
        "`record_decision`, new requirements with `add_requirement`, and follow-ups with `add_reminder`.\n"
        "- Put `mm:<short id>` in a commit message to link the commit to that entry.\n"
        "- On another agent's entry, use `set_status` with a note. Never store secrets.\n"
        "- If the server is not connected, work on without it.\n"
    )


def agent_snippet(project: str) -> str:
    """For a repository's CLAUDE.md or AGENTS.md. One line per bullet: hard
    wraps look broken in any editor narrower or wider than this file."""
    return (
        "## Mímir\n\n"
        f"This repository's shared memory is the `mimir` MCP server; its project is `{project}`.\n\n"
        f"- At the start of every task, call `get_briefing` with `project: \"{project}\"`, the task in one "
        "sentence, and the paths you expect to edit. Follow the rules it lists and act on due reminders.\n"
        "- Before editing files you did not pass, call `get_briefing` again with those paths.\n"
        "- When you are done, call `record_change` with what changed and why, the paths, and the commit SHAs "
        "if you pushed (`recent_commits` with `unlinked_only: true` lists them). Record decisions with "
        "`record_decision`, new requirements with `add_requirement`, and follow-ups with `add_reminder`.\n"
        "- Put `mm:<short id>` in a commit message to link the commit to that entry.\n"
        "- On another agent's entry, use `set_status` with a note. Never store secrets.\n"
    )


def hook_setup(public_url: str, project: str) -> str:
    """Shell lines that install the pre-push hook in one clone. Git Bash on
    Windows runs them as they are; in PowerShell `curl` is an alias for
    Invoke-WebRequest, so use Git Bash."""
    return (
        "# In the repository, from Git Bash or a Unix shell:\n"
        f"curl -fsSL {public_url}/hooks/pre-push -o .git/hooks/pre-push && chmod +x .git/hooks/pre-push\n"
        f"git config mimir.url {public_url}\n"
        f"git config mimir.project {project}\n"
        "git config mimir.token mm_...   # a write token for this machine (Clients & tokens)\n"
        "# Report older history once:  MIMIR_RANGE=main~100..main .git/hooks/pre-push\n"
    )
