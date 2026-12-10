<!-- release: v2.12.2065 -->

## Powerwall battery targets explain a refusal

When Advanced battery controls refused a battery target, the dashboard showed only "Request unconfirmed" and the Home Assistant log had no entry. The dashboard now shows the actual reason, such as a site import limit or the charge limit. Each refused target is also logged as a warning in Home Assistant.

Tesla Powerwall with local control only. Update through HACS and restart Home Assistant.
