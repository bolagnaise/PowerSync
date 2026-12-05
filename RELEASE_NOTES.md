<!-- release: v2.12.1987 -->

## Day Ahead summary no longer mentions Amber by mistake

The AI-written Day Ahead summary could describe an export or price peak as an "Amber" alert even if you aren't with Amber. Your plan and prices were correct; only the wording was wrong.

The summary now names Amber only when your prices actually carry Amber's own spike labels. Otherwise it uses PowerSync's plain wording. Update through HACS and restart Home Assistant. A new summary is written the next time your plan changes.
