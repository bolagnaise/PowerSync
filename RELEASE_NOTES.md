<!-- release: v2.12.2084 -->
## Localvolts: peer-to-peer share sensors

Localvolts customers get two new sensors, **Localvolts P2P export share** and **Localvolts P2P import share**. They show how much of each 5-minute interval's export or import Localvolts matched with peers. The attributes show the matched rate in c/kWh, the matched cost and the volume.

The optimizer still values exports at Localvolts' price for each extra kWh exported, which already covers both peer-matched and spot sales, so these sensors don't change battery decisions. If Localvolts doesn't report P2P figures for an interval, the sensors show unknown.

Update through HACS and restart Home Assistant.
