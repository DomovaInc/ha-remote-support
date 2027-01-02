# Remote Support

This add-on lets your support provider look after this Home Assistant box:
updates, backups, and setting up devices and integrations. It connects over a
private, encrypted NetBird link that ends inside this add-on. Support cannot
reach your Home Assistant dashboard or anything else on your network.

## Setup

1. Start the add-on and open **Remote Support** in the sidebar.
2. Read the agreement, enter your name and click **Accept and ask for support**.
   The page shows a short check code, for example `K7M-4QX`.
3. Your support provider sees your request with the same code and approves it.
   The box then connects by itself; you can leave the page.

Support can reach the box only after you accept the agreement *and* your provider
approves it. If your provider gave you an **enrollment code** instead, paste it in
the **Configuration** tab, save and restart the add-on, then accept the agreement.

## What support can and cannot do

Support **can** install OS, Core, Supervisor, add-on and device firmware
updates (a backup is taken first), take backups, add and reload integrations,
see which devices are offline (names only), read masked logs, restart, and
manage the people in your household app (names and settings only), and set up the
family dashboards (device names, types and rooms only).

Support **cannot** view cameras, alarms, locks, alerts, notifications,
locations or sensor readings. It cannot download backups or touch the camera
and alarm integrations listed under *blocked integrations*.

## Options

| Option | What it does |
| --- | --- |
| `enrollment_code` | Only if your provider gave you one; otherwise ask for support from the panel |
| `support_portal` | Where the box asks for support; empty means Domova (`https://support.domova.ca`) |
| `allow_updates` | Updates and backups |
| `allow_integration_setup` | Add or reload integrations, install the listed add-ons, remove add-ons and unused integrations (a backup is taken first) |
| `allow_logs` | Logs, with passwords, tokens and e-mail addresses masked |
| `allow_restart` | Restart Home Assistant, reboot the box |
| `allow_marketplace` | Install and update Marketplace (community, formerly HACS) items. On by default, as the agreement says (accepting the agreement also accepts the Marketplace warning for support). Community code is not reviewed by Home Assistant |
| `allow_household` | Add, change, turn off and remove people in the household app and set their PIN or password. Support sees names and settings only, never device states or activity |
| `allow_dashboards` | Set up and update the family dashboards Remote Support creates (Home, Maison). Support sees device names, types and rooms only, never states, readings or pictures, and never touches your own dashboards |
| `allow_self_update` | Keep Remote Support up to date: Home Assistant's automatic updates are on for this add-on (a new version installs itself a day after release) and support can install a new version at once. Off: you update it yourself |
| `phone_access` | On by default. Your own phones, joined to your provider's NetBird network with the phone code they give you, open Home Assistant at `https://<name>` (for example `https://akta.home.domova.ca`). This add-on keeps the certificate for that name (its private key is made here and never leaves the box) and passes the connection on to Home Assistant, whose own login applies. Only your phones can reach it; support does not get this access |
| `household` | On by default. The household app, see below |
| `installable_addons` | Add-ons support may install or restart |
| `blocked_integrations` | Integrations support may never set up or reload |

## Your phones and computers

With `phone_access` on, open this add-on's panel and click **Add a device** under *Your phones and computers*.
Scan the QR code with a phone's camera, or open the link on a Windows PC or Mac. The page shows the steps for
that device, with a one-time code (good for one device, 24 hours):

- **Phone or tablet:** install the NetBird app, paste your provider's server and the code.
- **Windows:** paste one command into PowerShell (as administrator). It installs NetBird from netbird.io and
  connects it with the code.
- **Mac:** paste one command into Terminal. It installs NetBird from netbird.io and connects it with the code.

The device then reaches only this box, from anywhere. The list shows every device with when it was last
online; **Remove** cuts a lost one off at once. At home, the household app also works without NetBird.

The page's **Open in the app** button opens the Home Assistant app with your address already filled in;
the person only signs in. If Home Assistant's *External URL* (Settings → System → Network) is empty, the add-on
sets it to the phone address, so app and notification links work away from home. It never replaces an address
you set; *Your phones* offers a button to switch to the phone address if you want to.

To keep NetBird connected on Android, turn on *Always-on VPN* for it (Settings → Network → VPN) and set its
battery use to *Unrestricted*. On iPhone, keep *Background App Refresh* on for NetBird; Low Power Mode can
pause it.

## Family dashboards (English and French)

Open this add-on's panel, then **Dashboards**. Remote Support suggests a first version from your Home
Assistant floors and rooms: every light, thermostat, blind, lock, door and leak sensor, camera and TV,
sorted by type, with an English and a French name. Untick what you don't want, fix names, move devices
between floors, then **Publish**. You get one dashboard per language (**Home** and **Maison** by default)
in the sidebar:

- **First page:** what is going on right now in sentences (lights on, front door locked, doors, leaks,
  temperatures, who's home), big buttons by type, a box per floor.
- **Each type or floor:** big buttons, two per row, that light up when on; *All on* / *All off* per floor.
  Battery blinds show their battery level beside them.
- **Integrations:** in the editor's **Integrations** box, click any integration (built in or custom/HACS)
  to give it its own page and a button on the first page, with a box per device. **WLED** has a card
  made for it: brightness, colour and effects (Home Assistant 2026.11 or later), presets, playlist,
  palette, speed, intensity and nightlight. Others show their devices' controls and readings. New
  devices of an added integration appear at the next **Publish**.

Each person picks their language in their Home Assistant profile (Profile, Language) so states and menus
match, and sets the dashboard in the same language as their default (Profile, Dashboard). Your provider
can edit the same dashboards from their side (option `allow_dashboards`). Remote Support only ever writes
the dashboards it created; your own are never changed.

## Household: adults and kids

Home Assistant only knows admins and non-admins, and a non-admin can still control every
device. So the rest of the family gets **no Home Assistant account**. They sign in to the
household app instead, which allows only what you chose for each person.

- **Manage people:** open this add-on's panel, then **Household**. Add each person as an
  **adult** (password) or a **kid** (PIN, 4 to 6 digits). Pick their **rooms** (your Home Assistant
  areas) and the **kinds of devices** they may use (lights, TV and speakers, blinds, ...).
  **Exceptions** allow one device outside their rooms or block one inside them. **Access ends**
  turns a person off on a date, for a babysitter or a guest.
- **Kids never get locks, alarms or cameras,** even by exception.
- **Open the app** at `http://<box address>:8100` at home. With phone access, phones with the NetBird
  app also open `https://<name>-family.<domain>` away from home (older certificates: `https://<name>:8443`). Pick your name, enter the PIN or password.
  "Add to Home Screen" makes it an app. Kids stay signed in on their own device; adults sign in again
  after 30 days.
- **Preview** shows exactly what a person sees. **Sign out** ends their sign-ins everywhere, and a new
  PIN or password does the same. Five wrong tries lock the person for a while.
- **Dashboards:** everyone gets an automatic one with a section per room. **New dashboard** builds your own:
  tabs, sections, and cards for one device (with your own label) or a whole room. Tick who uses it, and
  **Preview** as any person before saving. A card for a device the person may not use is never shown.
- Every action is listed under **Activity** on the Household page, with who did it. With `allow_household` on,
  your support provider can manage people for you (names and settings only); each change also shows up as a
  notification. Support never sees device states, previews or the activity list.

To keep the app off your home network, clear port 8100 in this add-on's **Network** tab.

## Staying in control

- The panel lists every action. Each change also shows up as a notification.
- **Pause support** cuts support off at once. With `phone_access` on, the link stays up for your phones
  only. Stopping the add-on cuts everything.
- **Withdraw agreement** ends support until you accept it again.
