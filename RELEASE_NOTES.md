<!-- release: v2.12.1982 -->

## Faster decisions on 5-minute prices

On smaller Home Assistant hosts such as Home Assistant Green, a full Smart Optimization plan can take longer than a 5-minute Amber price interval, especially with Cost Neutral or EV charging. A price update that arrived during that time was skipped, so the battery could keep following a decision made on an older price.

Price updates that arrive while a plan is calculating are now queued and planned straight afterwards. With Amber, while a full plan is still calculating or when plans take 20 seconds or more, PowerSync also re-plans the next two hours against the new live price, usually in well under a second. That short update keeps the full plan's battery level at the end of those two hours, its EV charging and its Cost Neutral exports, and the next full plan replaces it.

## Solcast caching proxy

PowerSync's built-in Solcast forecast can now use a Solcast-compatible caching proxy, such as the Solcast Cloudflare proxy, so one hobbyist API quota can be shared between several apps. Enter it in *Solcast API URL (optional proxy)* under Weather & solar forecast, or leave it blank to keep connecting to Solcast directly. With a proxy, PowerSync reads the forecast just after each scheduled proxy update and keeps the last forecast while the proxy has nothing new. The PowerSync app can now show and change these forecast settings too. If you use the Solcast Solar integration, nothing changes.

Update through HACS and restart Home Assistant. No settings change is needed.
