<!-- release: v2.12.2120 -->

## Smart Schedule solar windows now start the car when the plan also charges the home battery

v2.12.2116 let a Smart Schedule solar window use solar that was going into the home battery, but only when the plan gave the battery no charge at all. When the plan shared the solar between the battery and the car, live control still held back everything the battery was taking, so the car showed "Surplus: 0.0kW" and stayed idle while the plan showed it charging.

Live control now holds back only the battery's planned share. The rest of the solar going into the battery is available to the car, up to the planned car power. Battery discharge and battery charging supplied by the grid are never counted as solar, and standalone Solar Surplus charging is unchanged. Update through HACS and restart Home Assistant.
