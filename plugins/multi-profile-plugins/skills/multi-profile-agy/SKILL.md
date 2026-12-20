---
name: multi-profile-agy
description: >-
  How to run a second Antigravity CLI (agy) account beside the first on one machine. agy has no
  profile variable and ignores GEMINI_CLI_HOME; it finds its account under HOME, so a second
  account is agy run with a HOME of its own (an `agy2` shim with `HOME=~/.agy2`). Use when
  setting up or debugging a second agy account, choosing what the accounts share (global rules,
  plugins and MCP servers, agent memory), or when agy2 shows the first account's quota or asks to
  sign in again, or when macOS shows "Keychain Not Found" for "antigravity".
---

# A second Antigravity CLI (agy) account

## What selects the account

agy keeps everything for one account under `$HOME`:

- `$HOME/.gemini/antigravity-cli` — settings, conversations, history, logs, agent memory
  (`knowledge/`).
- `$HOME/.gemini/config` — plugins, hooks, MCP servers and permission rules. The Antigravity
  desktop app reads the same folder.
- `$HOME/.gemini/GEMINI.md` — global rules.

There is no profile variable. `GEMINI_CLI_HOME` belongs to Gemini CLI, and agy ignores it
(measured on agy 1.5.17). So a second account is agy run with a different `HOME`.

## Where the sign-in lives (macOS)

The first account's token is one item in the login Keychain: service `gemini`, account
`antigravity`. The name is fixed, so two accounts cannot both keep a token there.

Under another `HOME`, macOS `security` lists only the System keychain and finds no default
keychain (measured), so agy cannot reach that item and stores the account's token in a file:
`$HOME/.gemini/antigravity-cli/antigravity-oauth-token`, mode 0600. Measured: signing in the
second account left the first account's Keychain item unchanged.

agy still tries the Keychain first each time it renews the sign-in, about once an hour. macOS then
shows a dialog, "Keychain Not Found", naming "antigravity", and agy turns to the file only when you
close the dialog or after 5 seconds (measured on agy 1.6.1). `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`
sends agy straight to the file, with no dialog, so the shim below sets it. If the dialog appears,
choose Cancel, not the button that resets the keychain. Do not set the variable for the first
account: its token is in the Keychain, not in a file.

**Never link `~/Library` into the second account's HOME.** The Keychain then becomes reachable
again, and the second account would read, and overwrite, the first account's token.

This was measured on macOS only. On Linux the Secret Service keyring is reached over D-Bus, not
through `HOME`, so a second HOME may reach the same item. Check that `agy2` asks you to sign in
before trusting it there.

## Setting it up

1. Make the HOME, private to you: `mkdir -m 700 ~/.agy2`.
2. Link what the agent's own commands need. With `HOME=~/.agy2`, every command agy runs sees that
   HOME, so git would have no identity and no SSH keys:

   ```sh
   ln -s ~/.gitconfig ~/.agy2/.gitconfig
   ln -s ~/.ssh ~/.agy2/.ssh
   mkdir -p ~/.agy2/.config && ln -s ~/.config/git ~/.agy2/.config/git
   ```

   Other tools' settings (`gh`, cloud CLIs) are missing too unless you link them.
3. Put a shim on `PATH`, with the path written out in full. A `$HOME`-relative one would stack
   (`~/.agy2/.agy2`) when agy2 starts itself:

   ```sh
   #!/bin/sh
   HOME=/Users/you/.agy2 AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 exec agy "$@"
   ```

4. Run `agy2` and sign in with the second Google account.
5. Verify, rather than assume:
   - `agy2 -p /usage` and `agy -p /usage` show different quotas;
   - `security find-generic-password -s gemini` shows the same `mdat` as before the sign-in;
   - `code-limit` lists both accounts (`agy` and `agy2`).

## What the accounts share

Nothing, by default: each HOME has its own rules, plugins, MCP servers, permission rules,
conversations and agent memory. To share a part, replace the second account's copy with a
symbolic link to the first one's. Quit every `agy2` session first: a running session writes its
in-memory state back and can undo the change.

| Part | Link | Note |
| --- | --- | --- |
| Global rules | `~/.agy2/.gemini/GEMINI.md` → `~/.gemini/GEMINI.md` | Plain text, read only. Safe. |
| Plugins, MCP servers, permissions | `~/.agy2/.gemini/config` → `~/.gemini/config` | Both accounts then read and write one `config.json`, as does the desktop app. |
| Agent memory | `~/.agy2/.gemini/antigravity-cli/knowledge` → `~/.gemini/antigravity-cli/knowledge` | Not tested with two accounts writing one store. |

Never link the whole `.gemini/antigravity-cli` folder: it holds the token file and the
conversation index, so the two accounts would become one.

## Usage limits

`code-limit` reads every account: the user's own as `agy`, and each `~/.agy*` HOME that has a
`.gemini/antigravity-cli` folder by its name without the dot (`agy2`). See
[the code-limits skill](../code-limits/SKILL.md).
