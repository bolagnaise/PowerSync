<!-- release: v2.12.2069 -->

## Reminder to update Home Assistant for the orjson security flaw

Home Assistant 2026.12.2 fixes serious security flaws in orjson, the JSON library Home Assistant uses. PowerSync runs inside Home Assistant, so it is protected once Home Assistant itself is updated.

If your Home Assistant is older than 2026.12.2, PowerSync now shows a critical notice in **Settings > Repairs**. To fix it, create a backup, open **Settings**, use the three-dot menu at the top right, select **Check for updates**, and install Home Assistant 2026.12.2 or newer. The notice clears after Home Assistant restarts on the fixed version.

Update through HACS and restart Home Assistant.
