# Battery System Setup

Start with the system PowerSync will read or control. Its guide explains the available connection methods, requirements and checks. Choose [electricity pricing](Electricity-Providers) separately.

| Battery system | Connection reference |
| --- | --- |
| <a id="tesla-powerwall"></a><a id="option-1-powersync-recommended--free"></a><a id="option-2-tesla-fleet-api-free"></a><a id="option-3-teslemetry-4month"></a><a id="negative-prices-in-tesla-tariff-sync"></a><a id="powerwall-local-control-pairing"></a>Tesla Powerwall | [Tesla energy provider or monitoring through Home Assistant](Battery-Tesla-Powerwall) |
| <a id="force-chargedischarge-v250"></a><a id="sigenergy"></a><a id="connection-requirements"></a><a id="getting-cloud-api-credentials"></a><a id="force-chargedischarge-v250-1"></a><a id="sigenergy-configuration"></a>Sigenergy | [Direct Modbus or local integration for monitoring](Battery-Sigenergy) |
| <a id="sungrow-sh-series"></a><a id="ihomemanager--winet-s-telemetry-only-connection"></a><a id="dual-inverter-setup-optional"></a>Sungrow SH-series | [Direct inverter Modbus, iHomeManager control or monitoring](Battery-Sungrow) |
| <a id="foxess"></a><a id="h3-smart-setup"></a><a id="foxess-cloud-optional"></a><a id="work-modes"></a>FoxESS | [Direct TCP/serial, FoxESS Cloud API or a Home Assistant companion](Battery-FoxESS) |
| <a id="connection-options"></a><a id="goodwe"></a><a id="connection-options-1"></a><a id="goodwe-setup"></a><a id="whole-site-solar-for-ac-coupled-arrays"></a><a id="modbus-tcp-gateway-setup"></a><a id="operation-modes"></a><a id="backup-reserve"></a>GoodWe | [Direct IP or shared EMS and telemetry through Home Assistant](Battery-GoodWe) |
| <a id="connection-settings"></a><a id="alphaess"></a><a id="dc-curtailment-firmware-requirement"></a><a id="connection-settings-1"></a><a id="alphaess-configuration"></a><a id="troubleshooting-curtailment-enabled-but-export-continues"></a>AlphaESS | [Direct Modbus or monitoring through the cloud or Home Assistant](AlphaESS) |
| <a id="esy-sunhome"></a><a id="esy-sunhome-setup"></a><a id="extra-sensors"></a><a id="reconfiguring-the-esy-entry"></a>ESY Sunhome | [ESY Sunhome Home Assistant integration](Battery-ESY-Sunhome) |
| <a id="solax-hybrid-battery-system"></a>Solax Hybrid (Battery System) | [SolaX Modbus Home Assistant integration](Battery-Solax) |
| Solplanet | [Solplanet Home Assistant integration](Battery-Solplanet) |
| <a id="supported-models"></a><a id="supported-models-1"></a><a id="supported-models-2"></a><a id="supported-models-3"></a><a id="supported-models-4"></a><a id="saj-h2--hs2"></a><a id="supported-models-5"></a><a id="saj-h2-setup"></a><a id="battery-capacity"></a>SAJ H2 / HS2 | [SAJ H2 Modbus Home Assistant integration](Battery-SAJ) |
| <a id="entities-used"></a><a id="reconfiguring"></a><a id="status"></a><a id="status-1"></a><a id="status-2"></a><a id="how-control-works"></a><a id="status-3"></a><a id="fronius-reserva"></a><a id="entities-used-1"></a><a id="how-control-works-1"></a><a id="reconfiguring-1"></a><a id="status-4"></a>Fronius Reserva | [Fronius Modbus Home Assistant integration](Battery-Fronius) |
| <a id="neovolt--bytewatt"></a><a id="required-entities"></a><a id="independent-stacks-without-bms-coordination"></a>Neovolt / Bytewatt | [Neovolt Modbus Home Assistant integration](Battery-Neovolt) |
| <a id="features"></a><a id="features-1"></a><a id="features-2"></a><a id="prerequisites"></a><a id="features-3"></a><a id="setup"></a><a id="prerequisites-1"></a><a id="features-4"></a><a id="prerequisites-2"></a><a id="features-5"></a><a id="known-limitations"></a><a id="prerequisites-3"></a><a id="features-6"></a><a id="known-limitations-1"></a><a id="prerequisites-4"></a><a id="features-7"></a><a id="setup-1"></a><a id="known-limitations-2"></a><a id="prerequisites-5"></a><a id="features-8"></a><a id="setup-2"></a><a id="known-limitations-3"></a><a id="solaredge-home-battery--inverter-curtailment"></a><a id="prerequisites-6"></a><a id="features-9"></a><a id="setup-3"></a><a id="known-limitations-4"></a><a id="sungrow-with-globird-vpp"></a>SolarEdge Home Battery / inverter curtailment | [SolarEdge entities and optional separate curtailment connection](Battery-SolarEdge) |
| <a id="anker-solix"></a><a id="path-1-direct-x1-modbus"></a><a id="path-2-official-anker-local-ha-integration"></a><a id="path-3-unofficial-cloud-ha-integration"></a><a id="control-capability-matrix"></a>Anker Solix | [Direct X1 Modbus or a Home Assistant bridge](Battery-Anker-Solix) |
| <a id="custom--external-controller"></a><a id="behaviour"></a>Custom / External Controller | [Selected Home Assistant sensors for planning](Battery-Custom-Controller) |

## Related references

- <a id="at-a-glance"></a> [Choose, change or verify a connection](Connection-Methods).
- <a id="solax-ac-coupled-inverter-curtailment"></a> [Configure a separate AC-coupled inverter](AC-Inverter-Curtailment).

## Field reference

### Battery system — initial setup

| Field | Meaning / input | Fallback / limits |
| --- | --- | --- |
| Battery system | If you have multiple battery brands, choose the primary system that PowerSync should control. | Tesla is selected by default on a new setup. |

### Battery / control method — existing installation

| Field | Meaning / input | Fallback / limits |
| --- | --- | --- |
| Battery / control method | Choose the primary battery, inverter, or external controller PowerSync should use. | Saved/detected value or the form’s shown fallback |

## Amber Smart Shift

Choose **Amber Smart Shift — native cloud battery control** and the **PowerSync native Amber Smart Shift** profile. See [native Amber battery setup and operation](Amber-Smart-Shift).
