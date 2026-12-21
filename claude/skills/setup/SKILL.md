---
name: setup
description: 'Interview the person for the local context this machine still needs (who they are, git identities and gh account, Codex model, engagement rules), write ~/.claude/local/machine.local.md and machine.local.json, then apply them through install.py. Use when the user says "setup", "set up this machine", "first run", "onboard me", "who am I", or when the machine.local.md still carries the stub text after a bundle install.'
---

# Setup

The shared CLAUDE.md and the committed machine file travel in every bundle; everything about the person and the engagement lives in two local files. No install overwrites `machine.local.json` in the home (it is merged over the install folder's `machines/<name>.local.json` and wins on a conflict). An install rewrites the home `machine.local.md` only where the install folder carries `machines/<name>.local.md`, keeping a filled Who I am section when the supplied one is missing or a placeholder; on such a machine the install folder's file is the one to edit. This skill fills them by asking, not by leaving placeholders. Ask everything the machine needs in as few rounds as possible, show the files before writing them, then apply.

## 1. Read what is there

Read `~/.claude/local/machine.md`, `~/.claude/local/machine.local.md`, `~/.claude/local/machine.json`, `~/.claude/local/machine-name` and `~/.claude/local/harness-mode`. When the local markdown already carries engagement bullets shipped in a bundle, ask only for the missing sections. Decide what is missing:

- the `## Who I am, for calibration` section is absent, or the file still opens with the installer's stub line "No local machine facts on this machine yet", or the section still carries any placeholder text ("Not written yet", "Replace this paragraph");
- `machine.json` has no `identities` map or no `gh_account`;
- no Codex line in the local markdown: neither a recorded model nor the statement that Codex is not used on this machine;
- no engagement or client rules in the local markdown.

If nothing is missing, say so in one line and offer a review; rewrite nothing that is complete unless asked.

## 2. Probe before asking

Run these first so the questions carry defaults instead of blanks:

```
git config --global user.name; git config --global user.email
gh auth status
codex --version
codex exec --skip-git-repo-check -m gpt-6.3-astra "reply with the single word ok" < /dev/null
codex exec --skip-git-repo-check -m gpt-6.2-sol "reply with the single word ok" < /dev/null
codex exec --skip-git-repo-check -m gpt-6.1-sol "reply with the single word ok" < /dev/null
codex exec --skip-git-repo-check -m gpt-5.6-sol "reply with the single word ok" < /dev/null
python --version
```

Run the Codex probe through the Bash tool (Git Bash), not PowerShell, because PowerShell 5.1 rejects the `< /dev/null` redirection; the `--skip-git-repo-check` flag is there because a first-run session is usually not inside a git repository. Run the gpt-6.3-astra probe first (it needs Codex CLI 0.177.1 or newer), then the gpt-6.2-sol probe (Codex CLI 0.166.0 or newer), then the gpt-6.1-sol probe and then the gpt-5.6-sol probe, each only if the one before returns an unknown model or model not supported error (a Codex CLI older than the probe needs answers that way); record the first that answers as `codex_model` in the local json and confirm it with the provider line of the exec header. When none answers, record no model and set `codex_first` false; report login, network or shell failures as such rather than trying the fallback. Read the interpreter that runs the hooks from the hook commands in `~/.claude/settings.json`; that is the interpreter install.py must run with.

## 3. Ask

Use AskUserQuestion for choices and plain questions for free text, grouped so the person answers in one or two rounds:

- Who you are: role, years, the domains where the assistant should skip textbook explanations, how you want to be told when you are wrong (default: plainly, with the reason, not softened).
- Git: the default commit email, and the name for commits when the probe printed none; every folder that commits under another identity, as folder and email pairs; the gh account name or names; whether to write the gitconfig includeIf blocks now or leave git as it is.
- Engagement: the client name (it stays in the local file and never enters a shared document), where its repos live, the data rules (default for a client machine: client data stays in client systems, samples in docs and tickets are synthesised or redacted, no personal connectors), and any review or PR rule the client imposes on top of the house rules.
- Codex: whether Codex CLI is installed and logged in (the probe says; a missing `codex` command or a login failure means no). If yes, confirm the probed model and version and the reasoning effort (default high). If no, record that Codex is not used here, so the Codex-first rule and its guard hook stay off; the person can run this skill again after installing Codex.
- Optional: the context save threshold (default from machine.json), MCP servers to add (context7 for library docs), anything else the person wants every session to know.

Never ask for or store a secret (token, password, key) in either file.

## 4. Write the two files

Show both before writing; they are short. When the local markdown already exists with engagement bullets, keep every existing bullet as it is and replace only the `## Who I am, for calibration` section (and add the Codex line if it is missing); do not rewrite bullets the bundle shipped.

`~/.claude/local/machine.local.md`: a title line, one bullet per fact (engagement and where its repos live, data rules, the git identity rule per folder, the Codex model and version or, without Codex, the line "Codex CLI is not set up on this machine: the Codex-first section of the global rules does not apply, Claude edits directly, and the delegate, auto and verify-pass skills are not used", MCP servers), then `## Who I am, for calibration` with two to four sentences in the person's own words and in the first person. One paragraph per line, no hard wrap, no em dashes or double dashes.

`~/.claude/local/machine.local.json`:

```
{
  "identities": {"default": "<email>", "<absolute folder with forward slashes>": "<email>"},
  "gh_account": "<account>",
  "codex_model": "<model that answered>",
  "codex_first": true
}
```

`codex_effort` and `claude_effort` are optional: `codex_effort` defaults to high and `claude_effort` defaults to claude-fable-5-2 medium, claude-fable-5-1 medium, claude-opus-5-6 high, claude-opus-5-5 high, claude-sonnet-5-6 medium, claude-sonnet-5-5 medium and claude-haiku-5-5 medium; set them in the local json only to override the committed machine file.

`codex_first` is true when Codex answered the probe and false when Codex is not used on this machine; omit `codex_model` in the false case. install.py reads the merged `codex_first` value: true installs the Codex-first guard hook, false leaves it out of the hook entries (the hook file is still copied). The values for `codex_effort` are minimal, low, medium, high or xhigh; values in `claude_effort` are low, medium, high or xhigh. Add `"context_save_at": <tokens>` only when the person gave one. The commit-msg guard and the session context hook read `identities` from the installed `machine.json`; install.py merges this file into it.

## 5. Apply

From the install folder named in `machine.md`, with the interpreter from step 2 in place of `python`: `python install.py --dry-run`, read every line, then the real run (through the `!` prefix where the permission classifier blocks config edits under `~/.claude`). On the first run after writing the json the dry run lists `~/.claude/local/machine.json` as a write, and `~/.claude/settings.json` too when the Codex answer changed the hook entries; `machine.local.md` is reported unchanged because the installer keeps the person's section, and a re-run with nothing new reports both unchanged.

install.py never writes the git identity: the only thing it adds to `~/.gitconfig` is the gh credential block, so the commands below are the step that sets the name and the email. If the person agreed to git changes, show the commands and then run them in this session: `git config --global user.email <default>`, and `git config --global user.name "<name>"` when the probe in step 2 printed no name; per folder, `git config --global includeIf."gitdir:<folder>/".path ~/.gitconfig-<label>` and a two-line `[user]` file at that path with the folder's email; then `gh auth switch --user <account> # plain-gh-ok: default account at setup` (the command_guard hook refuses the switch without that comment). Confirm outside any repository with `git config user.name` and `git config user.email`, and inside a repo of each mapped folder with `git config user.email`. Where the permission classifier refuses the write, give the person the exact commands to run with the `!` prefix and confirm the same way afterwards. Never set a repo-local email and never pass `-c user.email`.

## 6. Report

Five lines or fewer: the two paths written, the identities as folder to email, the Codex model recorded or the statement that Codex is off here and the guard with it, what install.py changed, what was skipped and why. A restart of Claude Code picks up the new CLAUDE.md import.
