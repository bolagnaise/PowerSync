<!-- release: v2.12.1992 -->

## Ignored Powerwall settings notice stays ignored

After a supervised Powerwall settings recovery, ignoring the old "local settings request is unresolved" notice in Settings > Repairs did not stick: it came back after the next settings change or Home Assistant restart. Ignore now applies to that incident and stays in place. A new unresolved settings request is still always shown. If the notice is visible after updating, ignore it once more. Update through HACS and restart Home Assistant.
