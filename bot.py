"""Fortnite news -> Discord webhooks.

Posts, each to its own channel:
  - item shop      (once per daily rotation)       fortnite-api.com
  - in-game news   (new BR news messages)          fortnite-api.com
  - leaks          (new cosmetics added in files)  fortnite-api.com
  - server status  (Fortnite incidents + updates)  status.epicgames.com

Run once per check (GitHub Actions runs it every 15 min). Remembers what it
already posted in state.json. Webhook URLs come from environment variables:
  WEBHOOK_SHOP, WEBHOOK_NEWS, WEBHOOK_LEAKS, WEBHOOK_STATUS, WEBHOOK_COMP
Optional:
  PING_ROLE_ID   role to ping on server-status and news posts
  DRY_RUN=1      print instead of posting
Locally you can also put these in a config.json next to this file.
"""
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
STATE_FILE = HERE / "state.json"
CONFIG_FILE = HERE / "config.json"
UA = "fortnite-news-bot/1.0"

COLORS = {
    "shop": 0x00B4FF,
    "news": 0x9D4DFF,
    "comp": 0xFFC400,
    "leaks": 0xFF3D7F,
    "status_bad": 0xFF4040,
    "status_ok": 0x3DDC84,
}
RARITY_COLORS = {
    "common": 0xB1B1B1, "uncommon": 0x60AA3A, "rare": 0x49ACF2,
    "epic": 0xB15BE2, "legendary": 0xD37841, "mythic": 0xFFD84C,
}


# ---------- config / state ----------

def load_config():
    cfg = {}
    if CONFIG_FILE.exists():
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig")))
    for key in ("WEBHOOK_SHOP", "WEBHOOK_NEWS", "WEBHOOK_LEAKS",
                "WEBHOOK_STATUS", "WEBHOOK_COMP", "PING_ROLE_ID", "DRY_RUN"):
        if os.environ.get(key):
            cfg[key] = os.environ[key]
    return cfg


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


# ---------- http ----------

def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def post(cfg, hook_key, content=None, embeds=None):
    url = cfg.get(hook_key)
    payload = {"username": "Fortnite News", "allowed_mentions": {"parse": [], "roles": []}}
    if content:
        payload["content"] = content
        role = cfg.get("PING_ROLE_ID")
        if role and f"<@&{role}>" in content:
            payload["allowed_mentions"]["roles"] = [role]
    if embeds:
        payload["embeds"] = embeds
    if cfg.get("DRY_RUN") or not url:
        why = "DRY_RUN" if cfg.get("DRY_RUN") else f"no {hook_key} set"
        titles = [e.get("title") for e in embeds or []]
        print(f"[{why}] would post to {hook_key}: {content or ''} {titles}")
        return True
    data = json.dumps(payload).encode("utf-8")
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": UA})
        try:
            urllib.request.urlopen(req, timeout=30).close()
            time.sleep(1.2)  # stay under Discord webhook rate limits
            return True
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(float(json.loads(e.read() or b"{}").get("retry_after", 2)) + 0.5)
                continue
            print(f"Discord error {e.code} on {hook_key}: {e.read()[:200]!r}", file=sys.stderr)
            return False
    return False


def ping(cfg):
    role = cfg.get("PING_ROLE_ID")
    return f"<@&{role}>" if role else None


def chunks(items, n):
    for i in range(0, len(items), n):
        yield items[i:i + n]


# ---------- item shop ----------

def entry_name(e):
    if e.get("bundle") and e["bundle"].get("name"):
        return e["bundle"]["name"]
    for key in ("brItems", "tracks", "instruments", "cars", "legoKits"):
        items = e.get(key) or []
        if items:
            it = items[0]
            return it.get("name") or it.get("title") or "Item"
    return None


def check_shop(cfg, state):
    data = get_json("https://fortnite-api.com/v2/shop")["data"]
    date = data.get("date") or data.get("hash")
    if state.get("shop_date") == date:
        return
    entries = data.get("entries") or []
    # group by shop section
    sections = {}
    seen = set()
    for e in entries:
        name = entry_name(e)
        if not name:
            continue
        section = (e.get("layout") or {}).get("name") or "Featured"
        key = (section, name)
        if key in seen:
            continue
        seen.add(key)
        price = e.get("finalPrice")
        sections.setdefault(section, []).append(f"{name} - {price:,} V-Bucks" if price else name)

    lines = []
    for section, names in sections.items():
        lines.append(f"**{section}**")
        lines += [f"> {n}" for n in names]
    text = "\n".join(lines)
    pages = []
    while text:
        cut = text[:3900]
        if len(text) > 3900:
            cut = cut[:cut.rfind("\n")]
        pages.append(cut)
        text = text[len(cut):].lstrip("\n")

    day = (date or "")[:10]
    embeds = []
    for i, page in enumerate(pages[:10]):
        embeds.append({
            "title": f"ðŸ›’ Item Shop - {day}" + (f" ({i + 1}/{len(pages)})" if len(pages) > 1 else ""),
            "description": page,
            "color": COLORS["shop"],
            "footer": {"text": f"{len(seen)} items in the shop today"},
        })
    # one embed per message: Discord caps a whole message at 6000 characters
    ok = all([post(cfg, "WEBHOOK_SHOP", embeds=[e]) for e in embeds])
    if ok:
        state["shop_date"] = date


# ---------- in-game news ----------

def check_news(cfg, state, first_run):
    data = get_json("https://fortnite-api.com/v2/news/br")["data"] or {}
    motds = data.get("motds") or []
    posted = set(state.get("news_ids", []))
    new = [m for m in motds if m.get("id") and m["id"] not in posted]
    if not first_run:
        for m in new:
            embed = {
                "title": f"ðŸ“° {m.get('title') or 'Fortnite News'}",
                "description": m.get("body") or "",
                "color": COLORS["news"],
            }
            if m.get("image"):
                embed["image"] = {"url": m["image"]}
            post(cfg, "WEBHOOK_NEWS", content=ping(cfg), embeds=[embed])
    state["news_ids"] = sorted(posted | {m["id"] for m in motds if m.get("id")})[-200:]


# ---------- leaks (new cosmetics) ----------

def check_leaks(cfg, state, first_run):
    data = get_json("https://fortnite-api.com/v2/cosmetics/new")["data"]
    marker = (data.get("hashes") or {}).get("all") or data.get("build")
    if state.get("leaks_hash") == marker:
        return
    items = ((data.get("items") or {}).get("br")) or []
    posted = set(state.get("leak_ids", []))
    new = [it for it in items if it.get("id") not in posted]
    if not first_run and new:
        build = data.get("build") or "new update"
        post(cfg, "WEBHOOK_LEAKS",
             content=f"ðŸ”“ **{len(new)} new cosmetics found in the files** ({build})")
        embeds = []
        for it in new[:40]:
            rarity = ((it.get("rarity") or {}).get("value") or "").lower()
            embeds.append({
                "title": it.get("name") or it.get("id"),
                "description": f"{(it.get('type') or {}).get('displayValue', '')} â€¢ "
                               f"{(it.get('rarity') or {}).get('displayValue', '')}\n"
                               f"{it.get('description') or ''}",
                "thumbnail": {"url": (it.get("images") or {}).get("icon")},
                "color": RARITY_COLORS.get(rarity, COLORS["leaks"]),
            })
        for group in chunks(embeds, 5):
            post(cfg, "WEBHOOK_LEAKS", embeds=group)
        if len(new) > 40:
            post(cfg, "WEBHOOK_LEAKS", content=f"...and {len(new) - 40} more.")
    state["leaks_hash"] = marker
    state["leak_ids"] = sorted(posted | {it["id"] for it in items if it.get("id")})[-3000:]


# ---------- server status ----------

def fortnite_component_ids():
    summary = get_json("https://status.epicgames.com/api/v2/summary.json")
    ids = set()
    for c in summary.get("components", []):
        if c.get("group") and "fortnite" in c.get("name", "").lower():
            ids.update(c.get("components") or [])
            ids.add(c["id"])
        elif "fortnite" in c.get("name", "").lower():
            ids.add(c["id"])
    return ids


def check_status(cfg, state, first_run):
    fn_ids = fortnite_component_ids()
    incidents = get_json("https://status.epicgames.com/api/v2/incidents.json").get("incidents", [])
    posted = set(state.get("status_update_ids", []))
    to_post = []
    for inc in incidents:
        comps = inc.get("components") or []
        is_fn = any(c.get("id") in fn_ids for c in comps) or "fortnite" in inc.get("name", "").lower()
        if not is_fn:
            continue
        for upd in inc.get("incident_updates") or []:
            if upd.get("id") and upd["id"] not in posted:
                to_post.append((upd.get("created_at") or "", inc, upd))
    to_post.sort(key=lambda x: x[0])
    if not first_run:
        for _, inc, upd in to_post[-10:]:
            status = upd.get("status", "")
            ok = status in ("resolved", "completed", "postmortem")
            emoji = "âœ…" if ok else ("ðŸ› ï¸" if inc.get("impact") == "maintenance" else "âš ï¸")
            post(cfg, "WEBHOOK_STATUS", content=None if ok else ping(cfg), embeds=[{
                "title": f"{emoji} {inc.get('name')}",
                "description": f"**{status.replace('_', ' ').title()}**\n{upd.get('body') or ''}"[:4000],
                "url": inc.get("shortlink"),
                "color": COLORS["status_ok"] if ok else COLORS["status_bad"],
                "timestamp": upd.get("created_at"),
            }])
    state["status_update_ids"] = sorted(posted | {u["id"] for _, _, u in to_post})[-500:]


# ---------- competitive (new tournaments from Epic's game content) ----------

def check_comp(cfg, state):
    if not cfg.get("WEBHOOK_COMP") and not cfg.get("DRY_RUN"):
        return  # no #competitive webhook yet: start tracking once it's added
    page = get_json("https://fortnitecontent-website-prod07.ol.epicgames.com"
                    "/content/api/pages/fortnite-game")
    tours = ((page.get("tournamentinformation") or {}).get("tournament_info") or {}).get("tournaments") or []
    tours = [t for t in tours if t.get("tournament_display_id")]
    seeded = "comp_ids" in state
    posted = set(state.get("comp_ids", []))
    new = [t for t in tours if t["tournament_display_id"] not in posted]
    if seeded:
        for t in new[:10]:
            title = t.get("long_format_title") or " ".join(
                x for x in (t.get("title_line_1"), t.get("title_line_2")) if x) or t["tournament_display_id"]
            lines = [x for x in (t.get("schedule_info"), t.get("flavor_description"),
                                 t.get("details_description")) if x]
            embed = {
                "title": f"\U0001F3C6 New tournament: {title}",
                "description": "\n\n".join(lines)[:4000],
                "color": COLORS["comp"],
                "footer": {"text": "Check the Compete tab in Fortnite for times"},
            }
            img = t.get("square_poster_image") or t.get("loading_screen_image") or t.get("poster_front_image")
            if img:
                embed["image"] = {"url": img}
            if not post(cfg, "WEBHOOK_COMP", content=ping(cfg), embeds=[embed]):
                return  # try the rest next run
            posted.add(t["tournament_display_id"])
    else:
        posted |= {t["tournament_display_id"] for t in tours}
    state["comp_ids"] = sorted(posted)


# ---------- main ----------

def main():
    cfg = load_config()
    state = load_state()
    first_run = not state  # first run: remember what exists, only post the shop
    if first_run:
        print("First run: saving current news/leaks/status without posting them.")
    for name, fn in (("shop", lambda: check_shop(cfg, state)),
                     ("news", lambda: check_news(cfg, state, first_run)),
                     ("leaks", lambda: check_leaks(cfg, state, first_run)),
                     ("status", lambda: check_status(cfg, state, first_run)),
                     ("competitive", lambda: check_comp(cfg, state))):
        try:
            fn()
        except Exception as e:  # one source failing shouldn't stop the others
            print(f"{name} check failed: {e!r}", file=sys.stderr)
    save_state(state)


if __name__ == "__main__":
    main()
