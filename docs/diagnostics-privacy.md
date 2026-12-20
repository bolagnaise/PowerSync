# Diagnostics and privacy

PowerSync offers optional ongoing diagnostic support and private offline
optimizer testing. Both require configuration and approval by a Home Assistant
administrator. Installing or updating PowerSync does not enroll your
installation or grant access. Software availability does not mean that a
diagnostics service or testing pilot is active.

## What you approve

The **Support** card, with **Allow ongoing support** selected, shows the
connected application, operator, processor, purposes and disclosure for review
before approval. Codex and Claude Code have
separate client registrations. Review the actual invitation for the application
and processor that will receive your information.

One confirmation can approve ongoing diagnostic support and private offline
testing together. These retain separate technical permissions, and combined
access is shown as connected only when both are connected. Existing read-only
approvals keep their original scope until you review and approve a combined
invitation. A legacy single-purpose invitation retains its stated scope.

Approval survives Home Assistant restarts until revoked. It avoids repeating
setup for each covered request or test; it does not authorize unrelated browsing,
settings changes, candidate installation or live hardware control.

After a temporary connection failure, diagnostic reads pause while PowerSync
waits for the previous connection's lease to end before reconnecting. Other
approved connections can continue independently. An inactive authorization
still requires a new invitation and approval in Home Assistant.

## Battery report contributions

A temporary support session can also include **Battery energy and health (last
30 days, hourly)** when the Home Assistant administrator ticks it. It is off by
default. It shares hourly battery charged and discharged energy, state of charge,
battery health and pack capacity from Home Assistant long-term statistics for
PowerSync's own sensors, and nothing else. The purpose is anonymised reporting
of battery efficiency and health across brands: published figures are
aggregates without names, sites or other identifying details. The same
approval, read-only limits, expiry and revocation apply as for any temporary
session.

## What diagnostic support can read

Diagnostic access can cover the wider Home Assistant installation, including
other integrations. Available sources include:

- Cached entity states and entity, device, area, floor and label registries.
- Bounded history, statistics and logbook events.
- Automation and script definitions, saved or cached traces, integration
  configuration, YAML configuration and dashboards.
- Core, PowerSync and system logs, plus cached system, Supervisor and backup
  metadata. Backup contents are excluded.

Readers use passive sources and bounded queries. Missing components, unavailable
data and unsupported Home Assistant versions are reported explicitly.
Configuration reads exclude secret files and do not resolve YAML includes or
render templates. Diagnostic access does not authorize service calls, settings
changes or hardware commands.

Known credential fields and known installation credential values are redacted.
Arbitrary free text can still contain personal information, so redaction is not
a guarantee that every sensitive detail has been removed. Diagnostic responses
are marked as untrusted data. Relevant diagnostic excerpts may be used in the
approved application's investigation context; private raw optimizer captures
follow the separate policy below.

Incident-specific diagnostic reads require a current active support ticket
linked to the same owner and installation. Support should read the information
needed to investigate the issue, expanding to related sources when necessary.
Approval for private offline testing is separate from incident-specific support
access and does not authorize installing candidate code or controlling hardware.

## What private offline testing uses

With testing approval, identified code changes can be compared against a
baseline using your installation's optimizer inputs and selected observations.
These can include resolved optimizer state, forecasts, battery/site meter
observations and selected reserve-restoration events and acknowledgements.
Testing can continue after the initial enrollment ticket closes.

Capture requires an approved, ready runner reserved for the exact comparison.
Candidate code runs offline in isolated, resource-limited containers without
network access. Private inputs are encrypted for the job and relayed in bounded
memory. They are not made available as raw captures through the Codex/Claude
bridge, committed as test fixtures or copied into public tickets or reports.

Private testing does not install the candidate on your Home Assistant system or
command your hardware. Supported profiles have explicit limits: a simulation,
software acknowledgement or successful replay does not prove a physical effect
or observed savings. Missing observations or calibration remain coverage gaps.
Testing supplements the normal release checks.

## Data lifetime and retained information

Diagnostic query arguments and responses exist only in the authority's memory;
after an authority restart the client requests a fresh read. This describes the
diagnostic transport, not the retention policy of the application or processor
identified in your approval disclosure.

Private testing uses replay, then delete. Jobs have an absolute lifetime of
30 minutes. Raw inputs, effective state, calibration data and trajectories are
discarded with the disposable private processes and containers. There is no raw
archive or unattended backlog, including encrypted captures. A deadline alone
does not count as confirmation that deletion succeeded.

Only bounded trusted testing summaries are retained for seven days after
confirmed purge, together with coordination metadata. Retained summaries are
deleted on revocation. This seven-day summary period does not describe the
lifetime of approval, ownership records or coordination metadata.

The operator separately maintains a private ownership index linking your
verified support identity and installation to approved purposes, public grant
identifiers and local configuration references. It does not store credentials,
HA settings, logs or raw captures. An index entry does not itself authorize
access; current permission is checked with the authority.

## Enable or revoke access

1. Open a private support ticket.
2. In the administrator's **Support** card, select **Allow ongoing support**.
   Under **Ongoing support setup**, create a setup identity. Creating this
   identity and selecting the option grant no access.
3. Send the setup identity in your private ticket. Support replies with a
   sign-up code (it starts with `pse1.`).
4. Paste the sign-up code into **Support sign-up code** and select **Create
   signed reply**, then post the signed reply back in the same ticket. Only your Home Assistant can create
   this reply, so someone who copies your setup identity cannot start a sign-up
   for your system. Signing the code grants no access. Support then
   automatically prepares an invitation; no manual support-owner verification
   is needed.
5. Paste the invitation into **Support invitation** and enter the authority
   public key supplied through the verified support process. Select **Review
   invitation**, review the purposes, application, operator and disclosure, then
   check the approval box and choose **Enable ongoing access** if you agree.

The same card provides temporary support sessions, local diagnostic downloads
and recording. Changing the ongoing-support option changes the setup form; it
does not change existing access. Existing approvals and their revoke controls
remain visible in either mode. Saved HA diagnostics cards open the same Support
interface.

If **Review invitation** fails, the card explains recognized setup problems,
including an expired invitation, a different setup identity, an invalid authority
key or revocation that is still awaiting confirmation. Keep the current setup
identity and follow the displayed next step. A different-identity message means
support needs the identity currently shown under **Ongoing support setup** to
replace the invitation. Reviewing an invitation does not approve access.

Combined approvals have a **Revoke ongoing access** button. Use **Revoke all
ongoing access** to stop all ongoing approvals for the installation.
Revoking either member of a combined approval blocks both purposes locally and
reconciles both revocations centrally. Legacy standalone approvals retain
individual revoke controls.

Revocation stops access locally immediately. Running private jobs lose their
lease and are stopped and purged. HA shows **cleanup pending** until the runner
confirms deletion. An expired job or unavailable service does not turn pending
cleanup into confirmed deletion. Contact support if cleanup remains pending.
