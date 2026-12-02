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

```mermaid
flowchart LR
  subgraph home["Your home"]
    subgraph box["Home Assistant box"]
      subgraph addon["Remote Support add-on (its own network)"]
        nb["NetBird peer"]
        relay["Phone access, HTTPS :443<br/>certificate for your box's name<br/>(private key made on the box)"]
        agent["Support API :8765<br/>fixed list of maintenance calls"]
        panel["Owner panel<br/>agreement · pause · activity"]
      end
      ha["Home Assistant<br/>Core + Supervisor"]
    end
  end
  phone["Your phones<br/>NetBird app"]
  subgraph domova["Domova"]
    mgmt["network.domova.ca<br/>NetBird server"]
    portal["support.domova.ca<br/>support portal"]
    staff["Domova support"]
  end
  le["Let's Encrypt<br/>+ DNS"]

  phone == "encrypted, TCP 443<br/>your box only" ==> relay
  relay --> ha
  staff --> portal
  portal == "encrypted, TCP 8765<br/>after you accept · not while paused" ==> agent
  agent -- "Supervisor / Core API" --> ha
  panel --- agent
  nb -.-> mgmt
  phone -.-> mgmt
  portal -- "signs your box's certificate request,<br/>keeps its name in DNS" --> le
```

- **Your phones** open Home Assistant at `https://<name>.home.domova.ca` (the name is random and says
  nothing about you). They reach only your box, only on that port, and Home Assistant's own login applies.
- **Support** reaches only the add-on's support API, only after you accepted the agreement and never
  while support is paused. Every call is listed in the panel.
- **Nothing else:** boxes can't reach each other, and nothing reaches the rest of your home network.
  Connections are WireGuard-encrypted and go straight between devices when possible; the NetBird server
  only introduces them.

Install: Settings → Add-ons → Add-on store → ⋮ → Repositories → add
`https://github.com/DomovaInc/ha-remote-support`, then install **Remote
Support** and paste the enrollment code Domova gave you. Details are in the
add-on's Documentation tab.
