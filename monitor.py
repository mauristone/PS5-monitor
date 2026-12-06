#!/usr/bin/env python3
"""Monitor PS5 Slim su Unieuro, MediaWorld e Gamelife, con notifica ntfy.

Regole:
  - solo console nuove PS5 Slim (Digital o con lettore, 825 GB o 1 TB), bundle inclusi
  - nessun tetto di prezzo: il prezzo compare nella notifica
  - avviso solo se la pagina risulta davvero acquistabile (InStock)
  - offerte di venditori terzi (marketplace) scartate quando il venditore e' leggibile
  - bundle con GTA 6 = priorita' massima

Variabile d'ambiente: NTFY_TOPIC (obbligatoria)

Uso:
  python monitor.py            controllo normale (notifica + salva stato)
  python monitor.py --report   stampa cosa legge su ogni pagina, senza notificare
  python monitor.py --test     invia una notifica di prova
"""
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html import unescape
from urllib.parse import urljoin

TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
}

# ---------------------------------------------------------------------------
# Negozi. "lists" = pagine elenco da cui scoprire nuovi link prodotto.
# "seeds" = pagine prodotto note. "sellers" = nomi del venditore accettati.
# Per aggiungere un prodotto basta incollare il suo URL in "seeds".
# ---------------------------------------------------------------------------
STORES = {
    "Unieuro": {
        "lists": ["https://www.unieuro.it/online/Console/Playstation-5/Console-Playstation-5"],
        "link_re": r'href="((?:https://www\.unieuro\.it)?/online/(?:online/)?Console-Playstation-5/[^"]*-pid[A-Za-z0-9]+)"',
        "sellers": ["unieuro"],
        "seeds": [
            "https://www.unieuro.it/online/Console-Playstation-5/PlayStation-5-Slim-Digital-pidSON1000040657",
            "https://www.unieuro.it/online/Console-Playstation-5/Playstation-5-Slim-Digital-pidSON1000050120",
            "https://www.unieuro.it/online/Console-Playstation-5/PlayStation-5-Digital-Edition-pidSON1000049749",
            "https://www.unieuro.it/online/Console-Playstation-5/Console-PlayStation-5-edizione-gruppo-modello-slim-pidSON1000049741",
            "https://www.unieuro.it/online/Console-Playstation-5/1000050116-pidSON1000050116",
            "https://www.unieuro.it/online/Console-Playstation-5/PlayStation-5-model-group--slim-pidSON1000040586",
        ],
    },
    "MediaWorld": {
        "lists": ["https://www.mediaworld.it/it/category/ps5-console-300101.html"],
        "link_re": r'href="((?:https://www\.mediaworld\.it)?/it/product/[^"]+\.html)"',
        "sellers": ["mediaworld", "media world"],
        "seeds": [
            "https://www.mediaworld.it/it/product/_sony-playstation-5-digital-edition-nero-bianco-165421836.html",
            "https://www.mediaworld.it/it/product/_sony-ps5-slim-825gb-2-dualsense-white-170016284.html",
            "https://www.mediaworld.it/it/product/_sony-ps5-playstation-slim-bianco-134579763.html",
            "https://www.mediaworld.it/it/product/_playstation-5-slim-a-colori-bianconero-bianco-nero-171276287.html",
            "https://www.mediaworld.it/it/product/_sony-ps5-dig-e-chassis-825gb-white-528663.html",
            "https://www.mediaworld.it/it/product/_sony-ps5-digital-2-dualsense-white-168296498.html",
            "https://www.mediaworld.it/it/product/_sony-playstation-1000042051-nero-bianco-159020434.html",
            "https://www.mediaworld.it/it/product/_playstation-5-digital-edition-slim-a-colori-bianconero-bianco-nero-171276906.html",
        ],
    },
    "Gamelife": {
        "lists": [
            "https://www.gamelife.it/en/4-playstation-5",
            "https://www.gamelife.it/en/736-bundle-ps5-digital",
        ],
        "link_re": r'href="((?:https://www\.gamelife\.it)?/(?:en/)?hwp\d+[^"]*)"',
        "sellers": ["gamelife", "gamestop"],
        "seeds": [
            "https://www.gamelife.it/en/hwp50056-playstation-5-slim-digital-edition-e-chassis",
            "https://www.gamelife.it/hwp50041-playstation-5-slim-digital-edition-d-chassis",
            "https://www.gamelife.it/en/hwp50055-playstation-5-slim-e-chassis",
            "https://www.gamelife.it/en/hwp50050-playstation5-slim-digital-bundle-edizione-limitata-30-anniversario",
            "https://www.gamelife.it/hwp50063-playstation-5-slim-digital-825gb-2-controller-wireless-dualsense",
            "https://www.gamelife.it/en/hwp50039-playstation-5-slim-d-chassis",
        ],
    },
}

MAX_DISCOVERED_PER_LIST = 40

# Tetto di sicurezza: scarta le offerte gonfiate (tipicamente venditori terzi).
# 900 lascia passare il bundle GTA 6 di Gamelife (831,97 EUR). Metti None per toglierlo.
MAX_PRICE = 900.0

# ---------------------------------------------------------------------------
# Filtri sul nome prodotto
# ---------------------------------------------------------------------------
EXCLUDE = re.compile(
    r"\b(pro|ricondizionat\w*|refurbished|usato|used|cuffie|headset|portal|"
    r"gift card|abbonamento|ps plus|lettore|vertical\w*)\b",
    re.I,
)
ACCESSORY_START = re.compile(r"^\W*(sony\s+)?(dualsense|controller|pulse|dualshock)", re.I)
IS_PS5 = re.compile(r"ps5|playstation\s*®?\s*5", re.I)
CONSOLE_SIGNAL = re.compile(
    r"console|slim|chassis|digital edition|edizione digit|\b825\s?gb|\b1\s?tb|bundle", re.I
)
GTA = re.compile(r"\bgta\b|grand theft auto", re.I)


def wanted(name, curated):
    """Le pagine in 'seeds' sono scelte a mano: controllo solo usato/ricondizionato/Pro."""
    if not name or EXCLUDE.search(name):
        return False
    if curated:
        return True
    return bool(IS_PS5.search(name) and CONSOLE_SIGNAL.search(name) and not ACCESSORY_START.search(name))


# ---------------------------------------------------------------------------
# Lettura pagina
# ---------------------------------------------------------------------------
def fetch(url):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        charset = r.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


def to_price(value):
    s = str(value).strip().replace("\xa0", "")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def page_title(html):
    m = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', html, re.I)
    if not m:
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    return unescape(m.group(1)).strip() if m else ""


def ld_objects(html):
    found = []
    pattern = r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>'
    for m in re.finditer(pattern, html, re.S | re.I):
        try:
            data = json.loads(m.group(1).strip())
        except ValueError:
            continue
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack.extend(x)
            elif isinstance(x, dict):
                found.append(x)
                stack.extend(v for v in x.values() if isinstance(v, (dict, list)))
    return found


def has_type(obj, wanted_type):
    t = obj.get("@type")
    return wanted_type in (t if isinstance(t, list) else [t])


def analyze(html, sellers):
    """Ritorna dict(name, status, price, via, note). status: in_stock | out_of_stock | unknown."""
    title = page_title(html)

    # 1) Unieuro: nel titolo c'e' "...|SKU|inStock|649.99|1"
    m = re.search(r"\|(inStock|outOfStock)\|(\d+(?:\.\d+)?)\|", html)
    if m:
        return {
            "name": title.split("|")[0].strip(),
            "status": "in_stock" if m.group(1) == "inStock" else "out_of_stock",
            "price": float(m.group(2)),
            "via": "unieuro-title",
            "note": "",
        }

    # 2) Dati strutturati schema.org
    objs = ld_objects(html)
    name = next((o.get("name") for o in objs if has_type(o, "Product") and o.get("name")), None)
    offers = [o for o in objs if has_type(o, "Offer") or has_type(o, "AggregateOffer")]
    if offers:
        statuses, prices, note = [], [], ""
        for o in offers:
            cond = str(o.get("itemCondition", ""))
            if "Used" in cond or "Refurbished" in cond:
                continue
            seller = o.get("seller")
            seller_name = (seller.get("name") if isinstance(seller, dict) else seller) or ""
            if seller_name and not any(s in str(seller_name).lower() for s in sellers):
                note = f"venditore terzo: {seller_name}"
                continue
            avail = str(o.get("availability", ""))
            ok = any(k in avail for k in ("InStock", "LimitedAvailability", "OnlineOnly"))
            statuses.append(ok)
            p = to_price(o.get("price", o.get("lowPrice", "")))
            if p:
                prices.append(p)
        if statuses:
            return {
                "name": name or title,
                "status": "in_stock" if any(statuses) else "out_of_stock",
                "price": min(prices) if prices else None,
                "via": "json-ld",
                "note": note,
            }
        if note:
            return {"name": name or title, "status": "out_of_stock", "price": None,
                    "via": "json-ld", "note": note}

    # 3) Ripiego sul testo della pagina (meno affidabile)
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S | re.I).lower()
    pm = re.search(r"(\d{1,4}(?:\.\d{3})*,\d{2})\s*(?:€|eur)|(?:€|eur)\s*(\d{1,4}(?:\.\d{3})*,\d{2})", text)
    price = to_price(pm.group(1) or pm.group(2)) if pm else None
    out = re.search(r"esaurito|non disponibile|out of stock|sold out|avvisami", text)
    buy = re.search(r"aggiungi al carrello|add to cart|acquista ora", text)
    if buy and not out:
        status = "in_stock"
    elif out and not buy:
        status = "out_of_stock"
    else:
        status = "unknown"
    return {"name": name or title, "status": status, "price": price, "via": "testo", "note": ""}


# ---------------------------------------------------------------------------
# Notifiche e stato
# ---------------------------------------------------------------------------
def notify(title, message, click_url=None, priority="high", tags="video_game"):
    headers = {"Title": title, "Priority": priority, "Tags": tags}  # header: solo ASCII
    if click_url:
        headers["Click"] = click_url
        headers["Actions"] = f"view, Apri e compra, {click_url}"
    req = urllib.request.Request(
        f"https://ntfy.sh/{TOPIC}", data=message.encode("utf-8"), headers=headers, method="POST"
    )
    urllib.request.urlopen(req, timeout=30).read()


def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("items", {})
    s.setdefault("blocked", {})
    s.setdefault("history", [])
    return s


def save_state(state):
    state["history"] = state["history"][-1000:]
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Esecuzione
# ---------------------------------------------------------------------------
def safe_fetch(task):
    store, url, curated = task
    time.sleep(0.3)
    try:
        return store, url, curated, fetch(url), None
    except Exception as e:  # noqa: BLE001
        return store, url, curated, None, str(e)


def collect_tasks():
    tasks, seen = [], set()
    for store, cfg in STORES.items():
        for url in cfg["seeds"]:
            if url not in seen:
                seen.add(url)
                tasks.append((store, url, True))
        for list_url in cfg["lists"]:
            try:
                html = fetch(list_url)
            except Exception as e:  # noqa: BLE001
                print(f"[{store}] elenco non leggibile ({e}): uso solo i link noti")
                continue
            links = re.findall(cfg["link_re"], html)
            for link in list(dict.fromkeys(links))[:MAX_DISCOVERED_PER_LIST]:
                url = urljoin(list_url, unescape(link))
                if url not in seen:
                    seen.add(url)
                    tasks.append((store, url, False))
    return tasks


def run(report=False):
    state = load_state()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tasks = collect_tasks()
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(safe_fetch, tasks))

    per_store = {s: {"ok": 0, "fail": 0} for s in STORES}
    for store, url, curated, html, err in results:
        if html is None:
            per_store[store]["fail"] += 1
            print(f"[{store}] ERRORE {url}: {err}")
            continue
        per_store[store]["ok"] += 1
        info = analyze(html, STORES[store]["sellers"])
        if not wanted(info["name"], curated):
            if report:
                print(f"[{store}] (scartata) {info['name'][:70]}")
            continue

        if (info["status"] == "in_stock" and MAX_PRICE and info["price"]
                and info["price"] > MAX_PRICE):
            info["status"] = "over_ceiling"
            info["note"] = f"prezzo sopra il tetto di {MAX_PRICE:.0f} EUR, ignorata"

        price = f"{info['price']:.2f} EUR" if info["price"] else "prezzo n/d"
        line = f"[{store}] {info['status']:<13} {price:<12} {info['name'][:60]} ({info['via']}) {info['note']}"
        print(line)
        if report:
            continue

        prev = state["items"].get(url, {}).get("status")
        state["items"][url] = {"store": store, "name": info["name"], "status": info["status"],
                               "price": info["price"], "checked": now}

        if info["status"] == "in_stock" and prev != "in_stock":
            gta = bool(GTA.search(info["name"] + " " + url))
            title = f"{'GTA 6 BUNDLE ' if gta else 'PS5 '}DISPONIBILE: {store}"
            body = f"{info['name']}\nPrezzo: {price}\nTocca per aprire la pagina e acquistare."
            notify(title, body, url,
                   priority="urgent" if gta else "high",
                   tags="rotating_light" if gta else "video_game")
            state["history"].append({"when": now, "event": "restock", "store": store,
                                     "name": info["name"], "price": info["price"]})
        elif info["status"] == "out_of_stock" and prev == "in_stock":
            state["history"].append({"when": now, "event": "sold_out", "store": store,
                                     "name": info["name"]})

    if report:
        return

    # Avviso una sola volta se un negozio blocca tutte le richieste
    for store, c in per_store.items():
        blocked_now = c["ok"] == 0 and c["fail"] > 0
        if blocked_now and not state["blocked"].get(store):
            try:
                notify(f"PS5 Monitor: {store} non leggibile",
                       f"{store} sembra bloccare il monitor. Il controllo su questo negozio non e' affidabile.",
                       priority="default", tags="warning")
            except Exception:  # noqa: BLE001
                pass
        state["blocked"][store] = blocked_now

    state["last_check"] = now
    save_state(state)


def main():
    if not TOPIC:
        sys.exit("Manca NTFY_TOPIC")
    if "--test" in sys.argv:
        notify("Test PS5 Monitor", "Le notifiche funzionano!")
        print("Notifica di prova inviata.")
        return
    run(report="--report" in sys.argv)


if __name__ == "__main__":
  main()
