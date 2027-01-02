#!/usr/bin/env python3
"""Build simple, bilingual Home Assistant dashboards from one site file.

    build(site, lang) -> a Home Assistant dashboard config (the box saves it; see dashboards.py)

Made for people who never used Home Assistant: every group of devices sits in its own
framed box with a plain title, each device is one row with its name and an on/off switch
(or open/close, lock/unlock buttons), and the first page says in sentences what is going
on right now ("2 lights on", "Front door: locked", "No leaks").

The site file lists the home's floors and the devices worth showing, each with a kind
(light, climate, blind, ...) and a label per language. Every dashboard has:

  * Home      "Right now" in sentences, big buttons by type, a box per floor
  * by type   one page per type (Lights, Climate, ...), a box per floor
  * by floor  one page per floor, a box per type
  * per integration  (optional) one page per integration the family added, a box per device:
              WLED has its own card (brightness, colour, effects, presets, speed); any other
              integration gets its devices' controls as plain tiles

Only built-in cards (sections view, entities, markdown, grid, button, thermostat,
picture-entity), so nothing breaks when Home Assistant updates. Unavailable devices hide
themselves. Labels come from the site file, never from Home Assistant's own names, so each
language reads right whatever the devices were called when they were set up; states
(On/Off, Open/Closed) follow each person's language in their Home Assistant profile.
"""
import json

# Words used on the pages. A site file may add or override them under "strings".
STRINGS = {
    "en": {"home": "Home", "lights": "Lights", "climate": "Climate", "blinds": "Blinds", "battery": "Battery", "security": "Security",
           "cameras": "Cameras", "media": "TV & music", "appliances": "Appliances", "system": "System",
           "right_now": "Right now", "choose": "What would you like to control?", "floors": "Floors",
           "all_off": "Turn all lights off", "all_on": "Turn all lights on", "turn_off": "Turn off", "turn_on": "Turn on",
           "open": "Open", "see_floor": "See everything on this floor", "whole_house": "Whole house",
           "lock": "Locks & garage", "door": "Doors", "water": "Water leaks", "motion": "Motion", "air": "Air quality",
           "temperature": "Temperatures", "batteries": "Batteries", "internet": "Internet", "printer": "Printer",
           "lights_on_0": "All lights are off", "lights_on_1": "1 light on", "lights_on_n": "{n} lights on",
           "locked": "locked", "unlocked": "unlocked", "closed_f": "closed", "open_f": "open",
           "doors_ok": "All doors are closed", "doors_open": "Open", "leaks_ok": "No water leaks", "leaks": "Water leak",
           "nobody": "Nobody is home", "home_people": "At home",
           "preset": "Preset", "playlist": "Playlist", "color_palette": "Colour palette", "speed": "Speed",
           "intensity": "Intensity", "nightlight": "Nightlight", "audio_reactive": "Reacts to music", "all_segments": "Whole strip"},
    "fr": {"home": "Maison", "lights": "Lumières", "climate": "Climat", "blinds": "Stores", "battery": "Batterie", "security": "Sécurité",
           "cameras": "Caméras", "media": "Télé et musique", "appliances": "Électroménagers", "system": "Système",
           "right_now": "En ce moment", "choose": "Que voulez-vous contrôler?", "floors": "Étages",
           "all_off": "Éteindre toutes les lumières", "all_on": "Allumer toutes les lumières", "turn_off": "Éteindre",
           "turn_on": "Allumer", "open": "Ouvrir", "see_floor": "Tout voir à cet étage", "whole_house": "Toute la maison",
           "lock": "Serrures et garage", "door": "Portes", "water": "Fuites d'eau", "motion": "Mouvement",
           "air": "Qualité de l'air", "temperature": "Températures", "batteries": "Piles", "internet": "Internet",
           "printer": "Imprimante",
           "lights_on_0": "Toutes les lumières sont éteintes", "lights_on_1": "1 lumière allumée",
           "lights_on_n": "{n} lumières allumées", "locked": "verrouillée", "unlocked": "déverrouillée",
           "closed_f": "fermée", "open_f": "ouverte", "doors_ok": "Toutes les portes sont fermées",
           "doors_open": "Ouverte", "leaks_ok": "Aucune fuite d'eau", "leaks": "Fuite d'eau",
           "nobody": "Personne à la maison", "home_people": "À la maison",
           "preset": "Préréglage", "playlist": "Liste de lecture", "color_palette": "Palette de couleurs", "speed": "Vitesse",
           "intensity": "Intensité", "nightlight": "Veilleuse", "audio_reactive": "Réagit à la musique",
           "all_segments": "Toute la bande"},
}

# Type pages, in order: key, icon, kinds shown, whether its boxes are per floor (else per kind).
TYPES = [
    ("lights", "mdi:lightbulb-group", ["light"], True),
    ("climate", "mdi:thermostat", ["climate", "temperature", "humidity", "air", "climate_extra"], True),
    ("blinds", "mdi:blinds", ["blind"], True),
    ("security", "mdi:shield-home", ["lock", "garage", "door", "water", "motion"], False),
    ("cameras", "mdi:cctv", ["camera"], False),
    ("media", "mdi:television-speaker", ["media"], True),
    ("appliances", "mdi:washing-machine", ["appliance"], True),
]
KIND_BOX = {"lock": "lock", "garage": "lock", "door": "door", "water": "water", "motion": "motion",
            "temperature": "temperature", "humidity": "temperature", "air": "air"}
ICON = {"lock": "mdi:lock", "door": "mdi:door", "water": "mdi:water-alert", "motion": "mdi:motion-sensor",
        "temperature": "mdi:thermometer", "air": "mdi:air-filter"}
# Integrations with a card made for them, and the label and icon a page starts with when the family adds it.
APP_DEFAULTS = {"wled": {"en": "Light strips", "fr": "Bandes lumineuses", "icon": "mdi:led-strip-variant", "made_for": True}}
APP_ICON = "mdi:puzzle-outline"
NEW_FEATURES = (2026, 11)   # light colour and effect rows on tiles: Home Assistant 2026.11 and later


def app_path(domain):
    return "app-" + domain.replace("_", "-")


def label(item, lang):
    return item.get(lang) or item.get("en") or item["entity"]


def row(item, lang):
    """One device as one row; it disappears while the device is unavailable."""
    r = {"entity": item["entity"], "name": label(item, lang)}
    if item.get("icon"):
        r["icon"] = item["icon"]
    return {"type": "conditional", "conditions": [{"entity": item["entity"], "state_not": "unavailable"}], "row": r}


def box(title, icon, items, lang, toggle=False, extra_rows=()):
    """A framed card with a title: the clearest way to say 'these belong together'."""
    return {"type": "entities", "title": title, "icon": icon, "state_color": True, "show_header_toggle": toggle,
            "entities": [row(i, lang) for i in items] + list(extra_rows)}


def nav_row(name, icon, path, action_name):
    return {"type": "button", "name": name, "icon": icon, "action_name": action_name,
            "tap_action": {"action": "navigate", "navigation_path": path}}


def action_row(name, icon, service, targets, action_name):
    return {"type": "button", "name": name, "icon": icon, "action_name": action_name,
            "tap_action": {"action": "perform-action", "perform_action": service, "target": {"entity_id": targets}}}


def big_button(name, icon, path):
    return {"type": "button", "name": name, "icon": icon, "icon_height": "48px", "show_state": False,
            "tap_action": {"action": "navigate", "navigation_path": path}}


def section(*cards):
    return {"type": "grid", "cards": [dict(c, grid_options={"columns": 12}) for c in cards]}


def jq(text):
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def right_now(items, people, s, floors, lang):
    """A short status in sentences; Home Assistant fills it in live (Jinja, built into the markdown card)."""
    lights = [i["entity"] for i in items if i["kind"] == "light" and i.get("all", "both") != "off"]
    lines = []
    if lights:
        lines.append("{% set n = " + json.dumps(lights) + " | select('is_state', 'on') | list | count %}"
                     "💡 {% if n == 0 %}" + s["lights_on_0"] + "{% elif n == 1 %}" + s["lights_on_1"]
                     + "{% else %}" + s["lights_on_n"].replace("{n}", "{{ n }}") + "{% endif %}")
    for i in items:
        if i["kind"] == "lock":
            lines.append(f"🔒 {label(i, lang)} : " if lang == "fr" else f"🔒 {label(i, lang)}: ")
            lines[-1] += "{{ " + jq(s["locked"]) + " if is_state(" + jq(i["entity"]) + ", 'locked') else " + jq(s["unlocked"]) + " }}"
        if i["kind"] == "garage":
            lines.append((f"🚗 {label(i, lang)} : " if lang == "fr" else f"🚗 {label(i, lang)}: ")
                         + "{{ " + jq(s["closed_f"]) + " if is_state(" + jq(i["entity"]) + ", 'closed') else " + jq(s["open_f"]) + " }}")
    for kind, ok, bad, emoji in (("door", "doors_ok", "doors_open", "🚪"), ("water", "leaks_ok", "leaks", "💧")):
        group = [i for i in items if i["kind"] == kind]
        if group:
            names = "{" + ", ".join(f"{jq(i['entity'])}: {jq(label(i, lang))}" for i in group) + "}"
            lines.append("{% set m = " + names + " %}{% set on = m.keys() | select('is_state', 'on') | list %}"
                         + emoji + " {% if on %}**" + s[bad] + " : {% else %}" + s[ok] + "{% endif %}"
                         + "{% for e in on %}{{ m[e] }}{{ ', ' if not loop.last }}{% endfor %}{% if on %}**{% endif %}")
            if lang != "fr":
                lines[-1] = lines[-1].replace(" : {% else %}", ": {% else %}")
    temps = [(f, t[0]) for f in floors for t in [[i for i in f["items"] if i["kind"] == "temperature"]] if t]
    if temps:
        lines.append("🌡️ " + " · ".join(f"{label(f, lang)} {{{{ states({jq(i['entity'])}) }}}} °C" for f, i in temps))
    if people:
        names = "{" + ", ".join(f"{jq(p['entity'])}: {jq(label(p, lang))}" for p in people) + "}"
        lines.append("{% set m = " + names + " %}{% set h = m.keys() | select('is_state', ['home', 'Home']) | list %}"
                     "🏠 {% if h %}" + s["home_people"] + (" : " if lang == "fr" else ": ")
                     + "{% for e in h %}{{ m[e] }}{{ ', ' if not loop.last }}{% endfor %}{% else %}" + s["nobody"] + "{% endif %}")
    return {"type": "markdown", "title": s["right_now"], "content": "\n\n".join(lines)}


def tiles(item, lang, wide=False):
    """A big button for one device, and a blind's battery level beside it."""
    card = tile(item, lang, wide)
    if item["kind"] != "blind" or not item.get("battery"):
        return [card]
    card["grid_options"] = {"columns": 8, "rows": 2}
    b = item["battery"]
    return [card, {"type": "tile", "entity": b, "name": STRINGS[lang]["battery"], "vertical": True,
                   "grid_options": {"columns": 4, "rows": 2},
                   "visibility": [{"condition": "state", "entity": b, "state_not": "unavailable"}]}]


def tile(item, lang, wide=False):
    """A big button for one device: tap toggles lights and switches, opens details otherwise."""
    e, kind = item["entity"], item["kind"]
    card = {"type": "tile", "entity": e, "name": label(item, lang), "vertical": False,
            "grid_options": {"columns": 12 if wide else 6, "rows": 1}}
    if item.get("icon"):
        card["icon"] = item["icon"]
    if e.split(".")[0] in ("light", "switch") and kind in ("light", "appliance", "media"):
        card["tap_action"] = {"action": "toggle"}
        card["icon_tap_action"] = {"action": "toggle"}
    if kind in ("blind", "garage"):
        card["features"] = [{"type": "cover-open-close"}]
        card["grid_options"] = {"columns": 12, "rows": 2}
    return {**card, "visibility": [{"condition": "state", "entity": e, "state_not": "unavailable"}]}


def group_section(title, icon, items, lang, path=None, buttons=()):
    """A framed group for a drill-down page: big heading, big buttons two per row, then actions."""
    head = {"type": "heading", "heading": title, "heading_style": "title", "icon": icon}
    if path:
        head["tap_action"] = {"action": "navigate", "navigation_path": path}
    cards = [head]
    wide = any(len(label(i, lang)) > 16 for i in items)  # one width per group: tidy columns
    for i in items:
        if i["kind"] == "camera":
            cards.append({"type": "picture-entity", "entity": i["entity"], "name": label(i, lang), "camera_view": "auto",
                          "show_state": False, "grid_options": {"columns": 12}})
        elif i["kind"] == "climate":
            cards.append({"type": "thermostat", "entity": i["entity"], "name": label(i, lang), "grid_options": {"columns": 12}})
        else:
            cards += tiles(i, lang, wide=wide)
    cards += list(buttons)
    return {"type": "grid", "background": True, "cards": cards}


def ha_at_least(version, want):
    try:
        return tuple(int(x) for x in str(version).split(".")[:2]) >= want
    except ValueError:
        return False


def shown(card, e):
    return {**card, "visibility": [{"condition": "state", "entity": e, "state_not": "unavailable"}]}


def app_tile(e, name, features=(), cols=12, rows=None, tap=None):
    card = {"type": "tile", "entity": e, "name": name, "vertical": False, "grid_options": {"columns": cols}}
    if features:
        card["features"] = list(features)
        card["grid_options"]["rows"] = rows or 1 + len(features)
    if tap:
        card["tap_action"] = card["icon_tap_action"] = tap
    return shown(card, e)


def wled_cards(dev, lang, s, version):
    """WLED: the strip (brightness; colour and effects where the tile has them), then presets, playlist,
    palette, speed, intensity and the nightlight. Holding the strip opens the full colour and effect picker."""
    ents = dev["entities"]
    by_role = {}
    for x in ents:
        by_role.setdefault(x.get("role"), []).append(x)
    lights = [x for x in ents if x["domain"] == "light"]
    main = by_role.get("main") or []
    segs = [x for x in lights if x not in main]
    rich = ha_at_least(version, NEW_FEATURES)
    strip = [{"type": "light-brightness"}] + ([{"type": "light-color", "controls": "hue"}, {"type": "light-effect"}] if rich else [])
    cards = []
    for x in main:
        cards.append(app_tile(x["entity_id"], s["all_segments"], strip))
    for x in segs:
        alone = len(segs) == 1 and not main
        name = label(dev, lang) if alone else (x.get(lang) or x.get("en") or label(dev, lang))
        cards.append(app_tile(x["entity_id"], name, strip if alone else [{"type": "light-brightness"}],
                              cols=12 if alone else 6))
    for role in ("preset", "playlist", "color_palette"):
        for x in by_role.get(role, []):
            if x["domain"] == "select":
                cards.append(app_tile(x["entity_id"], s[role], [{"type": "select-options", "style": "dropdown"}]))
    for role in ("speed", "intensity"):
        for x in by_role.get(role, []):
            if x["domain"] == "number":
                cards.append(app_tile(x["entity_id"], s[role], [{"type": "numeric-input", "style": "slider"}], cols=6))
    for role in ("nightlight", "audio_reactive"):
        for x in by_role.get(role, []):
            if x["domain"] == "switch":
                cards.append(app_tile(x["entity_id"], s[role], cols=6, tap={"action": "toggle"}))
    return cards


def plain_cards(dev, lang):
    """Any other integration: each device's own controls and readings (never its settings) as tiles."""
    cards = []
    for x in [x for x in dev["entities"] if not x["config"]][:12]:
        e, d = x["entity_id"], x["domain"]
        name = x.get(lang) or x.get("en") or label(dev, lang)
        if d == "camera":
            cards.append(shown({"type": "picture-entity", "entity": e, "name": name, "camera_view": "auto",
                                "show_state": False, "grid_options": {"columns": 12}}, e))
        elif d == "climate":
            cards.append(shown({"type": "thermostat", "entity": e, "name": name, "grid_options": {"columns": 12}}, e))
        elif d == "light":
            cards.append(app_tile(e, name, [{"type": "light-brightness"}], cols=6, rows=2))
        elif d in ("switch", "fan", "siren", "humidifier"):
            cards.append(app_tile(e, name, cols=6, tap={"action": "toggle"}))
        elif d == "cover":
            cards.append(app_tile(e, name, [{"type": "cover-open-close"}], cols=6, rows=2))
        elif d == "lock":
            cards.append(app_tile(e, name, [{"type": "lock-commands"}], cols=6, rows=2))
        elif d == "select":
            cards.append(app_tile(e, name, [{"type": "select-options", "style": "dropdown"}]))
        elif d == "number":
            cards.append(app_tile(e, name, [{"type": "numeric-input", "style": "slider"}], cols=6, rows=2))
        elif d == "button":
            cards.append(app_tile(e, name, cols=6, tap={"action": "perform-action", "perform_action": "button.press",
                                                       "target": {"entity_id": e}}))
        else:
            cards.append(app_tile(e, name, cols=6))
    return cards


def app_sections(app, lang, s, version):
    icon = app.get("icon") or APP_DEFAULTS.get(app["domain"], {}).get("icon") or APP_ICON
    out = []
    for dev in app.get("devices") or []:
        cards = wled_cards(dev, lang, s, version) if app["domain"] == "wled" else plain_cards(dev, lang)
        if cards:
            out.append({"type": "grid", "background": True,
                        "cards": [{"type": "heading", "heading": label(dev, lang), "heading_style": "title", "icon": icon}] + cards})
    return out


def light_buttons(lights, s):
    """All on / All off as one slim bar under the group."""
    on = [i["entity"] for i in lights if i.get("all", "both") == "both"]
    off = [i["entity"] for i in lights]
    def b(name, icon, svc, ids):
        return {"entity": lights[0]["entity"], "name": name, "icon": icon, "show_icon": True, "show_name": True,
                "tap_action": {"action": "perform-action", "perform_action": svc, "target": {"entity_id": ids}}}
    bar = ([b(s["all_on"], "mdi:lightbulb-on", "homeassistant.turn_on", on)] if on else []) + \
          [b(s["all_off"], "mdi:lightbulb-off", "homeassistant.turn_off", off)]
    return [{"type": "entities", "state_color": False, "entities": [{"type": "buttons", "entities": bar}], "grid_options": {"columns": 12}}]


def build(site, lang):
    s = {**STRINGS["en"], **STRINGS.get(lang, {}), **site.get("strings", {}).get(lang, {})}
    base = "/" + site["url_path"][lang]
    floors = site["floors"]
    items = [dict(i, floor=f["id"]) for f in floors for i in f["items"]]
    items += [dict(i, floor=None) for i in site.get("house", [])]
    of = lambda floor_id, kinds: [i for i in items if i["floor"] == floor_id and i["kind"] in kinds]  # noqa: E731
    types = [t for t in TYPES if any(i["kind"] in t[2] for i in items)]
    lights_on = lambda ls: [i["entity"] for i in ls if i.get("all", "both") == "both"]  # noqa: E731
    lights_all = lambda ls: [i["entity"] for i in ls]  # noqa: E731
    sub = lambda key, icon, title, sections: {"type": "sections", "title": title, "path": key, "icon": icon,  # noqa: E731
                                              "subview": True, "back_path": f"{base}/home", "max_columns": 3,
                                              "sections": sections}

    # ---- Home: status, big buttons, a box per floor
    buttons = [big_button(s[key], icon, f"{base}/{key}") for key, icon, _, _ in types]
    apps = [a for a in site.get("integrations") or [] if a.get("devices")]
    app_icon = lambda a: a.get("icon") or APP_DEFAULTS.get(a["domain"], {}).get("icon") or APP_ICON  # noqa: E731
    buttons += [big_button(label(a, lang), app_icon(a), f"{base}/{app_path(a['domain'])}") for a in apps]
    if site.get("system"):
        buttons.append(big_button(s["system"], "mdi:cog", f"{base}/system"))
    every_light = [i for i in items if i["kind"] == "light"]
    status = right_now(items, site.get("people", []), s, floors, lang)
    whole = {"type": "entities", "title": s["whole_house"], "icon": "mdi:home-lightbulb", "entities": [
        action_row(s["all_on"], "mdi:lightbulb-on", "homeassistant.turn_on", lights_on(every_light), s["turn_on"]),
        action_row(s["all_off"], "mdi:lightbulb-off", "homeassistant.turn_off", lights_all(every_light), s["turn_off"])]}
    home = [section(status, whole) if every_light else section(status),
            section({"type": "grid", "title": s["choose"], "columns": 2, "square": False, "cards": buttons})]
    floor_boxes = []
    for f in floors:
        fl = of(f["id"], ["light"])
        rows = [row(i, lang) for i in of(f["id"], ["temperature", "humidity", "climate"])]
        if fl:
            rows.append(action_row(s["lights"], "mdi:lightbulb-group", "homeassistant.turn_off", lights_all(fl), s["turn_off"]))
        rows.append(nav_row(s["see_floor"], "mdi:arrow-right", f"{base}/{f['id']}", s["open"]))
        floor_boxes.append({"type": "entities", "title": label(f, lang), "icon": f.get("icon"), "state_color": True,
                            "entities": rows})
    home += [section(b) for b in floor_boxes]
    badges = [{"type": "entity", "entity": site["weather"], "show_name": False, "show_state": True}] if site.get("weather") else []
    views = [{"type": "sections", "title": s["home"], "path": "home", "icon": "mdi:home", "max_columns": 3,
              "badges": badges, "sections": home}]

    # ---- a page per type: a group per floor (security and cameras: a group per kind)
    whole_house = {"id": None, "en": s["whole_house"], lang: s["whole_house"], "icon": "mdi:home"}
    for key, icon, kinds, per_floor in types:
        sections = []
        if per_floor:
            for f in floors + [whole_house]:
                group = of(f["id"], kinds)
                if group:
                    sections.append(group_section(label(f, lang), f.get("icon"), group, lang,
                                                  f"{base}/{f['id']}" if f["id"] else None,
                                                  light_buttons(group, s) if key == "lights" else ()))
        else:
            for k in dict.fromkeys(KIND_BOX.get(k, k) for k in kinds):
                group = [i for i in items if i["kind"] in kinds and KIND_BOX.get(i["kind"], i["kind"]) == k]
                if group:
                    sections.append(group_section(s.get(k, s[key]), ICON.get(k, icon), group, lang))
        views.append(sub(key, icon, s[key], sections))

    # ---- a page per floor: a group per type
    for f in floors:
        sections = []
        for key, icon, kinds, _ in types:
            group = of(f["id"], kinds)
            if group:
                sections.append(group_section(s[key], icon, group, lang, f"{base}/{key}",
                                              light_buttons(group, s) if key == "lights" else ()))
        views.append(sub(f["id"], f.get("icon"), label(f, lang), sections))

    # ---- a page per integration the family added: a group per device
    for a in apps:
        sections = app_sections(a, lang, s, site.get("ha_version"))
        if sections:
            views.append(sub(app_path(a["domain"]), app_icon(a), label(a, lang), sections))

    # ---- system
    if site.get("system"):
        views.append(sub("system", "mdi:cog", s["system"],
                         [group_section(s.get(p["title"], p["title"]), p.get("icon"), [dict(i, kind="sensor") for i in p["items"]], lang)
                          for p in site["system"]]))
    return {"title": site["title"][lang], "views": views}
