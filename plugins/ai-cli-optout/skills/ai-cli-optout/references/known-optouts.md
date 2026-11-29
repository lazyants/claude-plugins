# Known opt-out flags — reference

**Authoritative source:** `vendors/*.json`. This file is a readable summary.

Original baseline: 2026-04-24. Platform, profile and new-vendor coverage updated for 1.2.0, Antigravity CLI and Gemini usage statistics for 1.3.0; use each vendor JSON's current sources, notes and workflow for exact paths and limitations.

## Anthropic Claude Code
- Env vars (in the active `CLAUDE_CONFIG_DIR/settings.json`, default `~/.claude/settings.json`, env block):
  - `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` — broad nonessential-traffic switch; confirmation required because remote feature-flag delivery and gated capabilities can stop
  - `DISABLE_TELEMETRY=1` — telemetry; the same feature-flag trade-off requires confirmation
  - `DISABLE_ERROR_REPORTING=1` — Sentry crash reports
  - `CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY=1` — in-session rating prompt
  - `DISABLE_FEEDBACK_COMMAND=1` — `/feedback`
- Top-level: `"skipWebFetchPreflight": true` — no hostname preflight to api.anthropic.com
- Provider switches (route to Bedrock/Vertex/Foundry; telemetry off by default there):
  - `CLAUDE_CODE_USE_BEDROCK=1`, `CLAUDE_CODE_USE_VERTEX=1`, `CLAUDE_CODE_USE_FOUNDRY=1`
- Persistent: `~/.claude/projects/*` — plaintext session transcripts, 30-day default retention (tune with `"cleanupPeriodDays": N`)
- Docs: https://code.claude.com/docs/en/env-vars.md · https://code.claude.com/docs/en/data-usage.md · https://code.claude.com/docs/en/monitoring-usage.md · https://code.claude.com/docs/en/settings.md · https://www.anthropic.com/legal/privacy

## OpenAI Codex CLI
- `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`):
  - `analytics.enabled = false` — usage analytics
  - `feedback.enabled = false` — `/feedback` uploads
- No env var documented
- Profile analytics: set `analytics.enabled = false` in each existing `NAME.config.toml` overlay in Codex home. Codex before 0.134.0 uses `profiles.<name>.analytics.enabled = false` instead; newer versions ignore legacy nested profiles. Do not create profiles or claim ignored legacy sections are active. Feedback is a separate top-level control.
- Persistent: `~/.codex/logs_2.sqlite` (can be huge), `~/.codex/history.jsonl` (plaintext conversations), `~/.codex/installation_id`, `~/.codex/sessions/`, `~/.codex/.codex-global-state.json`
- Docs: https://developers.openai.com/codex/config-reference · https://learn.chatgpt.com/docs/config-file/config-advanced

## Google Gemini CLI
- `~/.gemini/settings.json`:
  - `telemetry.enabled = false` — telemetry
  - `telemetry.logPrompts = false` — prompt content in telemetry
  - `privacy.usageStatisticsEnabled = false` — anonymized usage statistics collected by Google (on by default; separate from `telemetry.*`; needs a restart)
- Env vars (override settings.json): `GEMINI_TELEMETRY_ENABLED=false`, `GEMINI_TELEMETRY_LOG_PROMPTS=false`
- CLI flag: `--no-telemetry` (per-invocation)
- Persistent: `~/.gemini/settings.json` itself (retains OTLP endpoint if previously enabled)
- Retired for Google AI Pro, Ultra and free Gemini Code Assist for individuals accounts on 2026-06-18; Google moved those users to Antigravity CLI (`agy`, below). Paid Gemini API keys and Code Assist Standard/Enterprise licenses still work.
- Docs: https://google-gemini.github.io/gemini-cli/docs/cli/telemetry.html · https://raw.githubusercontent.com/google-gemini/gemini-cli/main/docs/reference/configuration.md · https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/

## GitHub CLI + Copilot CLI
- Base gh: `GH_TELEMETRY=false` (env) **or** `gh config set telemetry disabled` (persists to `~/.config/gh/config.yml`). Both real.
- **Copilot CLI has no documented standalone telemetry toggle**. Its only global off-switch is offline mode:
  - `COPILOT_OFFLINE=true` — offline mode for BYOK / local providers. Also disables `web_fetch`, `/delegate`, Code Search. NOT a regular telemetry toggle; never auto-apply.
- Persistent:
  - `~/.config/github-copilot/apps.json` — contains plaintext OAuth tokens (`ghu_*`). Ensure mode 0600.
  - `~/.config/github-copilot/versions.json` — extension versions
- Docs: https://docs.github.com/en/copilot/responsible-use/copilot-cli · https://cli.github.com/manual/gh_config

## Cursor
- Manual-only. **Vendor-blessed AI-telemetry control: Cmd+Shift+J (Cursor Settings panel) → Privacy → Privacy Mode dropdown.** NOT Cmd+, — that opens VS Code settings where Privacy Mode is absent.
  - Dropdown tiers: `Default` (training allowed) / `Privacy Mode` (no training; code may be stored for Background Agent) / `Privacy Mode with Storage` (no training, no storage).
  - Browser equivalent: https://cursor.com/settings → Privacy tab.
  - Business-plan accounts: forced on; no action needed.
- VS Code-inherited JSON (in `~/Library/Application Support/Cursor/User/settings.json`): `"telemetry.telemetryLevel": "off"` disables editor/crash-reporting telemetry — does NOT affect Cursor's AI telemetry.
- Cursor rewrites settings.json on graceful shutdown — quit Cursor before any manual JSON edit (`pgrep -x Cursor` check).
- Persistent: `~/.cursor/ai-tracking/`, `~/.cursor/browser-logs/`, `~/Library/Application Support/Cursor/logs/`
- Docs: https://cursor.com/data-use

## Cursor CLI (cursor-agent)
- Distinct binary from editor launcher `cursor`. Installed via `brew install --cask cursor-cli` (ships `cursor-agent`) or `curl https://cursor.com/install -fsS | bash`.
- **Same account, same Privacy Mode.** Cursor's account-level Privacy Mode toggle (Cmd+Shift+J or cursor.com/settings) covers editor + `cursor-agent` CLI + Background Agents. No CLI-specific toggle documented.
- `~/.cursor/cli-config.json` holds preferences (vim mode, default model, shell-permissions allow/deny) — NOT telemetry. Don't invent a key.
- Even with user's own API key: requests still route through Cursor's backend for final prompt building.
- Bundled `merkle-tree-napi.darwin-arm64.node` is unsigned → macOS Gatekeeper blocks first run. Known Cursor release-hygiene issue, not malware. Fix: System Settings → Privacy & Security → "Allow Anyway", or scoped `xattr -rd com.apple.quarantine /opt/homebrew/Caskroom/cursor-cli/`.
- Persistent: `~/.cursor/cli-config.json`, `~/.cursor/ai-tracking/` (shared with editor), `~/.cursor/plans/`.
- Docs: https://cursor.com/data-use, https://docs.cursor.com/cli/overview (JS-SPA; doc-diff scanner only sees data-use page).

## Google Antigravity IDE (macOS / Linux / Windows)
- Current Antigravity IDE and legacy Antigravity editor have different product names and settings roots. The vendor's installation checks select the matching product. Default root: `~/Library/Application Support/<product>` on macOS, `$XDG_CONFIG_HOME/<product>` (default `~/.config/<product>`) on Linux, `%APPDATA%/<product>` on Windows. Settings live under `User/settings.json`:
  - `"telemetry.telemetryLevel": "off"` — VS Code-layer telemetry only (Application Insights)
  - `"telemetry.enableCrashReporter": false` — crash dumps to Google
- Future Interactions collection/model improvement: use the current Settings → Account → Enable Telemetry control and turn it OFF. This is separate from VS Code-layer settings; do not invent a JSON key for it. Google's support email is the terms' route to request deletion of already-collected Interactions, not an email-only future-collection opt-out. If an older build lacks the UI, leave that scope pending and consult its supported control.
- Close the app (including `Antigravity Helper` children) before editing settings.json — rewrites on graceful quit.
- Persistent: the vendor inventory selects each product's platform root. Crash-dump locations and custom user-data directories need runtime inspection; a missing default path does not prove no retained state exists.
- Docs: https://antigravity.google/terms · https://antigravity.google/docs/settings · https://antigravity.google/docs/faq

## Google Antigravity CLI (`agy`)
- `~/.gemini/antigravity-cli/settings.json`:
  - `"showFeedbackSurvey": false` — periodic feedback surveys after a task finishes
- **Enable Telemetry** (usage data and Interactions collection): `agy` → `/config` → Enable Telemetry → off. Saved with the Google account, not in settings.json; the CLI ignores an `enableTelemetry` key and deletes it on save, so never write one. Always off for business accounts.
- Historical Interactions: deletion request by email to antigravity-support@google.com (per the Terms), separate from turning future collection off.
- Quit interactive `agy` sessions (and `agy remote-control stop`) before editing settings.json; the CLI writes its in-memory settings back when a setting changes.
- Persistent: `~/.gemini/antigravity-cli/{history.jsonl,conversations,conversation_summaries.db,brain,log,crashes,installation_id}`. `~/.gemini/config` is shared with the Antigravity desktop app.
- Docs: https://antigravity.google/docs/settings.md · https://antigravity.google/docs/cli/using.md · https://antigravity.google/docs/install.md · https://antigravity.google/terms

## Visual Studio Code (macOS / Linux / Windows)
- Settings: `~/Library/Application Support/Code/User/settings.json` on macOS, `$XDG_CONFIG_HOME/Code/User/settings.json` (default `~/.config/Code/User/settings.json`) on Linux, `%APPDATA%/Code/User/settings.json` on Windows; resolve custom roots and profile overrides first:
  - `"telemetry.telemetryLevel": "off"` — covers crash, error, usage tiers. Supersedes deprecated `telemetry.enableTelemetry` / `telemetry.enableCrashReporter` (do NOT double-write).
- CLI flag: `--disable-telemetry` — per-invocation only, not persistent.
- **GitHub Copilot extension does NOT inherit `telemetry.telemetryLevel`** per Microsoft docs — check each extension's own telemetry docs.
- Detection fallback includes `/Applications/Visual Studio Code.app` (fresh installs lack the `code` shim until palette → "Install 'code' command in PATH").
- Running or failed process checks defer file edits; the literal dotted JSON key is preserved along with comments and unrelated settings.
- Persistent: the vendor inventory selects `Code/{User/globalStorage,logs}` under the platform's supported root. Custom user-data/log paths and named profiles require active-location inspection before claiming full retained-state coverage.
- Docs: https://github.com/microsoft/vscode-docs/blob/main/docs/configure/telemetry.md · https://code.visualstudio.com/docs/configure/telemetry

## JetBrains PhpStorm (macOS) — manual-only
- No documented file-based toggle. UI path: Settings → Tools → Usage Statistics → uncheck "Send usage statistics" → restart.
- AI Assistant is a **non-bundled plugin, disabled by default**. Only surface its opt-out if `~/Library/Application Support/JetBrains/PhpStorm*/plugins/ai-assistant*` exists (Settings → Tools → AI Assistant → Data Sharing).
- Version paths use yearly suffix — glob `~/Library/Application Support/JetBrains/PhpStorm*`.
- Persistent: `~/Library/Caches/JetBrains/PhpStorm*/{event-log-data/logs/FUS,log}`; undocumented `~/Library/Application Support/JetBrains/consentOptions/accepted` (resets on version upgrade).
- Docs: https://www.jetbrains.com/help/phpstorm/settings-usage-statistics.html · https://www.jetbrains.com/help/ai-assistant/installation-guide-ai-assistant.html

## macOS system privacy (darwin-only)
- **Auto-apply (user-writable)**:
  - `defaults write com.apple.AdLib allowApplePersonalizedAdvertising -bool false` — personalized ads (per-user)
  - `sudo defaults write /Library/Application\ Support/CrashReporter/DiagnosticMessagesHistory AutoSubmit -bool false` — Share Mac Analytics (sudo)
  - `sudo defaults write /Library/Application\ Support/CrashReporter/DiagnosticMessagesHistory ThirdPartyDataSubmit -bool false` — Share with App Developers (sudo)
- **Manual-only (UI)**:
  - Apple Intelligence features — System Settings → Apple Intelligence & Siri. **`com.apple.applicationaccess allow*` keys are MDM-only**; plain `defaults write` silently no-ops on unmanaged Macs. Use the UI there; managed-device restrictions belong to the MDM administrator.
  - Improve Siri & Dictation — System Settings → Privacy & Security → Analytics & Improvements
  - Help Apple Improve Search — System Settings → Spotlight → Search Privacy
  - Share iCloud Analytics — System Settings → Privacy & Security → Analytics & Improvements
- Persistent: `/Library/Application Support/CrashReporter/DiagnosticMessagesHistory.plist`, `~/Library/Preferences/com.apple.appleintelligencereporting.plist` (macOS 26+)
- Docs: https://support.apple.com/guide/mac-help/apple-intelligence-and-privacy-mchlfc0d4779/mac · https://support.apple.com/guide/deployment/depba790e53/web (MDM restrictions table)

## Windows system privacy (win32-only; dormant on Mac)
- `reg add` commands — dormant on Mac (rendered as copy-paste checklist):
  - Recall (HKCU, user): `DisableAIDataAnalysis=1` under `HKCU\Software\Policies\Microsoft\Windows\WindowsAI`
  - Recall (HKLM, admin): `AllowRecallEnablement=0` under `HKLM\SOFTWARE\Policies\Microsoft\Windows\WindowsAI` (deletes snapshots on reboot)
  - Legacy Copilot (HKCU, user): `TurnOffWindowsCopilot=1` under `HKCU\Software\Policies\Microsoft\Windows\WindowsCopilot` (path is `WindowsCopilot`, not `WindowsAI`)
  - Diagnostic data (HKLM, admin): `AllowTelemetry=0` under `HKLM\SOFTWARE\Policies\Microsoft\Windows\DataCollection` — **Home/Pro: floor is Required [1]; diagnostic-off is limited to Enterprise/Education/Server**
  - Activity history (HKLM, admin): `PublishUserActivities=0`, `UploadUserActivities=0` under `HKLM\SOFTWARE\Policies\Microsoft\Windows\System`
  - Advertising ID (HKCU, user): `Enabled=0` under `HKCU\Software\Microsoft\Windows\CurrentVersion\AdvertisingInfo`
  - Cortana (HKLM, admin): `AllowCortana=0` under `HKLM\SOFTWARE\Policies\Microsoft\Windows\Windows Search`
  - Tailored experiences (HKCU, user): `DisableTailoredExperiences=1` under `HKCU\Software\Policies\Microsoft\Windows\CloudContent`
  - Inking & typing (HKCU, user): `RestrictImplicitTextCollection=1` under `HKCU\Software\Microsoft\InputPersonalization`
- **New Copilot chat app** (post-2024 rebuild): uninstall-only per Microsoft. Not covered by `TurnOffWindowsCopilot`.
- Edge telemetry is NOT part of Windows privacy — configure via Edge's own policy keys (out of scope).
- Docs: https://learn.microsoft.com/en-us/windows/privacy/configure-windows-diagnostic-data-in-your-organization · https://learn.microsoft.com/en-us/windows/client-management/mdm/policy-csp-windowsai

## Vercel CLI and Vercel Claude Code plugin
- CLI: `vercel telemetry disable` persists the setting; `VERCEL_TELEMETRY_DISABLED=1` is a per-run override. See [the CLI entry](../vendors/vercel.json) for login and path limits.
- Plugin: `VERCEL_PLUGIN_TELEMETRY=off` in the environment that launches Claude Code, followed by restart. It has its own installed-plugin detection and stream; the CLI opt-out does not cover it. The current upstream payload policy differs from older builds. See [the plugin entry](../vendors/vercel-plugin.json).

## Windsurf / Codeium (Devin Desktop)
- Manual account privacy controls at `windsurf.com/settings`; current documentation calls the renamed editor Devin Desktop. Plan/admin Data Controls differ. No unverified local telemetry key is shipped. See [the vendor entry](../vendors/windsurf.json).

## Zed
- Nested `telemetry.diagnostics = false` and `telemetry.metrics = false` in the active settings file disable client diagnostics/metrics. Preserve JSON comments; report Linux state from active XDG roots.
- Edit Prediction training and AI feedback are separate UI/account controls. See [the vendor entry](../vendors/zed.json) for default/custom roots and retention limits.

## Ollama
- Local inference, cloud inference, model downloads and updates are separate network surfaces. Optional `disable_ollama_cloud` / `OLLAMA_NO_CLOUD=1` disables cloud models and web search; it requires explicit agreement and configuration of the actual server, not just the CLI client.
- Resolve server owner/home and restart/verify that server. No automatic service edits or unverified telemetry flag. See [the vendor entry](../vendors/ollama.json).

## Linux system privacy
- Flatpak's supported `report-os-info` setting disables its OS-info HTTP header per installation; it does not disable application telemetry or downloads.
- GNOME/ABRT reporting, KDE KUserFeedback and distro package surveys have separate component-specific manual controls. Skip absent components and verify the applicable settings rather than claiming a universal OS switch. See [the vendor entry](../vendors/linux-privacy.json).
