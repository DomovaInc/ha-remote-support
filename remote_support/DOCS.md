# Remote Support

This add-on lets your support provider look after this Home Assistant box:
updates, backups, and setting up devices and integrations. It connects over a
private, encrypted NetBird link that ends inside this add-on. Support cannot
reach your Home Assistant dashboard or anything else on your network.

## Setup

1. Paste the **enrollment code** from your support provider in the
   **Configuration** tab and save.
2. Start the add-on and open **Remote Support** in the sidebar.
3. Read the agreement and accept it. Support can reach the box only after this.

## What support can and cannot do

Support **can** install OS, Core, Supervisor, add-on and device firmware
updates (a backup is taken first), take backups, add and reload integrations,
see which devices are offline (names only), read masked logs, and restart.

Support **cannot** view cameras, alarms, locks, alerts, notifications,
locations or sensor readings. It cannot download backups or touch the camera
and alarm integrations listed under *blocked integrations*.

## Options

| Option | What it does |
| --- | --- |
| `allow_updates` | Updates and backups |
| `allow_integration_setup` | Add or reload integrations, install the listed add-ons, remove add-ons and unused integrations (a backup is taken first) |
| `allow_logs` | Logs, with passwords, tokens and e-mail addresses masked |
| `allow_restart` | Restart Home Assistant, reboot the box |
| `allow_marketplace` | Install and update Marketplace (community, formerly HACS) items. On by default, as the agreement says (accepting the agreement also accepts the Marketplace warning for support). Community code is not reviewed by Home Assistant |
| `phone_access` | On by default. Your own phones, joined to your provider's NetBird network with the phone code they give you, open Home Assistant at `https://<name>` (for example `https://akta.home.domova.ca`). This add-on keeps the certificate for that name (its private key is made here and never leaves the box) and passes the connection on to Home Assistant, whose own login applies. Only your phones can reach it; support does not get this access |
| `installable_addons` | Add-ons support may install or restart |
| `blocked_integrations` | Integrations support may never set up or reload |

## Staying in control

- The panel lists every action. Each change also shows up as a notification.
- **Pause support** cuts support off at once. With `phone_access` on, the link stays up for your phones
  only. Stopping the add-on cuts everything.
- **Withdraw agreement** ends support until you accept it again.
