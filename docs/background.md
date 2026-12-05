# Background

This was the original planning brief, kept for context.

## Idea
Use spare Claude subscription (Pro or Max) capacity (quota that would otherwise go unused before the 5-hour window or the weekly limit resets) for background agent work: grooming and fixing issues in the owner's repos first, and opt-in open source projects later.

## What we found
- Subscription limits (observed on Max): rolling 5-hour window plus weekly limits. "Spare" means headroom close to a reset.
- Prior art: Imbue's mngr (https://github.com/imbue-ai/mngr), MIT licensed, Python 3.12+.
  - Install: `uv tool install imbue-mngr`
  - Runs agents (Claude Code, Codex) in tmux on local, Docker, Modal, Lima or SSH hosts.
  - Commands: create, start, stop, list, message, transcript, clone, destroy.
  - The usage plugin (`libs/mngr_usage`) reports quota through `mngr usage --format json`.
  - The spare-capacity logic is a DIY cron/LaunchAgent script from `libs/mngr_usage/docs/cron_recipes.md`, not a built-in feature.
- Alternatives: Claude Code scheduled tasks (cloud, prompt + repo + schedule, no quota awareness) and `anthropics/claude-code-action` (label or @claude, issue to PR).
- Risk: maintainers are pushing back hard on unsolicited AI PRs (Ghostty, tldraw, Godot). Prefer opt-in queues, reproductions with failing tests, and human review before anything public.

## Dispatcher recipe (from mngr docs)
Run every 5 minutes. START when more than 90% of the 5-hour window has elapsed, less than 80% of it is used, and weekly usage is under the pace line. STOP when the window resets or weekly usage is ahead of pace.

```bash
#!/usr/bin/env bash
set -euo pipefail

AGENT="spare-agent"

snapshot="$(mngr usage --format json)"

status="$(jq -r '
  .sources[]
  | select(.source == "claude")
  | (.five_hour.seconds_until_reset // 0) as $open
  | (.five_hour.elapsed_percentage // 0) as $el5
  | (.five_hour.used_percentage // 100) as $u5
  | (.seven_day.elapsed_percentage // 0) as $elw
  | (.seven_day.used_percentage // 100) as $uw
  | if ($open <= 0 or $el5 <= 90 or $uw > $elw) then "STOP"
    elif ($u5 < 80 and $uw < $elw * (1 - 0.30 * (100 - $elw) / 100)) then "START"
    else "KEEP"
    end
' <<<"$snapshot")"

state="$(mngr list --include "name == \"$AGENT\"" --format json | jq -r '.agents[0].state // "MISSING"')"

case "$state" in
  STOPPED)
    if [[ "$status" == "START" ]]; then
      mngr start "$AGENT" && mngr message "$AGENT" --message "continue where you left off"
    fi
    ;;
  RUNNING | WAITING)
    if [[ "$status" == "STOP" ]]; then
      mngr stop "$AGENT"
    fi
    ;;
  *)
    : # MISSING / DONE / REPLACED / UNKNOWN -- leave it alone.
    ;;
esac
```

## Next steps
See docs/ROADMAP.md.
