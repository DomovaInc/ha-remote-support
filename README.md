# Domova add-ons for Home Assistant

[![Add repository](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FDomovaInc%2Fha-remote-support)

## Remote Support

Lets Domova look after your Home Assistant box as part of your support plan:
OS, Core, add-on and device firmware updates, backups, and setting up devices
and integrations. It connects over a private, encrypted NetBird link that ends
inside the add-on.

It gives **no** access to cameras, alarms, locks, alerts, notifications,
locations or sensor readings, and none to the rest of your network. You
accept the support agreement once in the add-on panel. You can pause support
at any time, and every action is listed there.

### How it fits together

![How Domova Remote Support fits together: your phones reach Home Assistant on TCP 443, Domova support reaches only the support API on TCP 8765, both encrypted through NetBird](docs/architecture.svg)

- **Your phones** open Home Assistant at `https://<name>.home.domova.ca` (the name is random and says
  nothing about you). They reach only your box, only on that port, and Home Assistant's own login applies.
- **Support** reaches only the add-on's support API, only after you accepted the agreement and never
  while support is paused. Every call is listed in the panel.
- **Your family** signs in to the household app (adults with a password, kids with a PIN) and sees only
  the rooms and devices you picked for them. Kids never get locks, alarms or cameras. You or your support
  provider manage the people (support sees names and settings only). See the add-on's Documentation tab.
- **Nothing else:** boxes can't reach each other, and nothing reaches the rest of your home network.
  Connections are WireGuard-encrypted and go straight between devices when possible; the NetBird server
  only introduces them.

Install: Settings → Add-ons → Add-on store → ⋮ → Repositories → add
`https://github.com/DomovaInc/ha-remote-support`, then install **Remote
Support**, open it in the sidebar, accept the agreement and click **Ask for support**. Domova
approves the request (they check the short code on your screen) and the box connects by itself.
Details are in the add-on's Documentation tab.
