<!-- release: v2.12.2076 -->

## Powerwall local settings recovery: refusals now say why

Running "Recover Powerwall local settings under supervision" could fail with only "Unknown error" in Developer tools, for example when a resume was submitted with the two acknowledgement switches left off. The action now reports the reason it refused, such as the missing acknowledgements, so you can correct the input and run it again. The recovery's safety checks are unchanged. Update through HACS and restart Home Assistant.
