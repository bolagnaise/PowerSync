<!-- release: v2.12.1986 -->

## Grid-only operation during negative import prices

Smart Optimisation now uses your existing solar-curtailment setup to stop compatible DC and AC solar production when the retail import price is below zero and your battery supports a compatible hold. PowerSync holds battery discharge so the house can use grid power. Your existing grid charging permissions still apply.

PowerSync restores the previous solar settings when the negative price ends or grid connection is lost. Your configured controls need to support a real production stop.
