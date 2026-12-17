<!-- release: v2.12.2130 -->

## Smart Schedule no longer controls a Sigenergy EV charger you have turned off

If your car's Smart Schedule was set up while **Enable Sigenergy EV charger** was on, PowerSync kept starting, stopping and setting amps through the Sigenergy charger over Modbus after you turned that option off. It also kept reading the charger, which could make House Load jump around while the car charged.

Smart Schedule now follows the option: with the Sigenergy charger disabled, a Tesla is controlled through the Tesla control method again. Update through HACS and restart Home Assistant.
