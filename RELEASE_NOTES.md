<!-- release: v2.12.2228 -->

## Copy buttons work when you open Home Assistant over HTTP

On a plain `http://` address, the Copy buttons in the PowerSync Support card and the referral card did not copy anything. The browser blocks the usual way of copying on those addresses.

These buttons now copy on `http://` addresses too: **Copy pairing code**, **Copy setup identity**, **Copy signed reply**, **Copy code** and **Copy link**. If your browser still refuses, the card says so and you can copy the text by hand.

Install the update, restart Home Assistant and refresh your browser. There is nothing to turn on.
