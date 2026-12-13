# Mistral plan and spend for Omarchy

An [Omarchy](https://omarchy.org) shell plugin that adds your Mistral plan, Vibe
budget and API budget to the Agents panel, next to Claude Code, OpenRouter and
the rest. Omarchy's built-in Mistral Vibe section only shows local stats.

```
Mistral Vibe                       Team · PAYG
Vibe     ▓▓▓▓▓░░░░░░░░░              23d 15h
API      ░░░░░░░░░░░░░░              23d 15h
Balance  ▓▓▓▓▓▓▓▓░░░░░░              €180.00
€120.00 spent of €300.00 funded
```

These are example numbers.

## Install

You need Omarchy with the Agents panel, and Mistral Vibe installed with `uv tool`
(or Mistral's installer, which uses it) and signed in, by browser or API key.
The plugin's helpers run with `python3`, which Omarchy includes.
Without a usable Vibe or sign-in, the plugin falls back to an API key in
`MISTRAL_API_KEY` or `~/.vibe/.env`.

```bash
omarchy plugin add https://github.com/jeesondk/omarchy-mistral-plan.git --enable
```

If nothing appears, run `omarchy restart shell`. To turn it off:

```bash
omarchy plugin disable io.github.jeesondk.mistral-plan
```

The panel's next refresh removes everything the plugin added.

## Remove

```bash
omarchy plugin remove io.github.jeesondk.mistral-plan
rm -rf ~/.local/state/omarchy/mistral-plan
```

The second line deletes the last figures the plugin saved. Nothing else is
left behind: Vibe's own files and sign-in are Vibe's, and the Agents panel
drops the plugin's figures at its next refresh.

## What it reads

- **Network:** every 15 minutes, or 5 minutes after a failed check, it calls
  `GET /v1/billing/budget` and `GET /v1/billing/subscription` on `api.mistral.ai`.
  These are the calls Vibe uses for its footer.
- **Sign-in:** `vibe-billing.py` runs in Vibe's own Python and uses Vibe's code to
  make those calls, so Vibe reads and renews its own sign-in in the system keyring.
  The plugin itself never sees those tokens.
- **Files:** it writes the result to
  `~/.local/state/omarchy/mistral-plan/budget.json` and adds it to the panel's
  `vibe.json` record. It may read `~/.vibe/.env`. Vibe's code can
  update its own files in `~/.vibe`, as it does when you start Vibe.

## What it can't show

- **Pay-as-you-go spend or credit balance.** The API only says whether PAYG is on,
  so `PAYG` in the header doesn't mean anything has been charged. Check the
  [Admin Panel](https://admin.mistral.ai/organization/usage) for those.
- **Spend past the included budget.** Mistral documents usage as 0-100%, so the
  balance line is expected to stop at the full budget while PAYG keeps charging.
- **Your overage spending cap.** The API doesn't report it.

"Spent" is the reported percentage times the budget, which is your use of the
included allowance, not an invoice.

## Limitations

- It uses Vibe's internal modules, so a Vibe update can break it. It then falls back
  to an API key, if there is one. Tested with Vibe 3.2.3.
- Only tested on one Team plan. Other plans may answer differently.
- Mistral's billing API is tagged beta and could change.
- `/v1/billing/budget` needs the `see_org_inference_usage` permission. Without it,
  or if the sign-in is refused, the plugin removes its figures.
- It re-applies its figures each time Omarchy's collector rewrites the record, so
  they're missing for a few milliseconds on each panel refresh.
- After editing `Service.qml`, run `omarchy restart shell` to load the new code.

## Goes well with

[omarchy-vibe](https://github.com/jeesondk/omarchy-vibe), which gives Mistral
Vibe what Omarchy gives Claude Code and Codex: an app launcher with an icon in
your theme, Install and Remove menu entries, the shared `~/.agents/AGENTS.md`
rules, and a terminal button and Make icons on the Vibe section this plugin
fills in. It's an installer rather than a plugin, because those live outside
the shell:

```bash
git clone https://github.com/jeesondk/omarchy-vibe.git
cd omarchy-vibe && ./install.sh
```

## Tests

```bash
python3 -I -B test/test_refresh_budget.py
```

Not affiliated with Mistral AI or Omarchy.
