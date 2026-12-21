#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
vinted-watcher — alertes "bonnes affaires" Vinted, en lecture seule, sans compte.

Le bot surveille une ou plusieurs recherches Vinted (comme si tu ouvrais la page
de recherche dans ton navigateur) et t'envoie une notification pour chaque
NOUVELLE annonce qui correspond à tes filtres, avec :
  - le prix affiché ET le prix total frais Vinted inclus,
  - l'état, la marque, la photo et le lien,
  - un badge "bonne affaire" si le prix est nettement sous le prix médian
    des annonces récentes de la même recherche.

Notifications : console (par défaut), Telegram, ntfy (appli téléphone),
Discord, webhook générique, notification macOS / Linux.

⚠️ Ce bot NE fait PAS d'achat automatique et n'utilise PAS ton compte :
   il lit seulement les pages publiques de recherche, à un rythme poli.
   Automatiser un achat est interdit par Vinted (risque de bannissement) —
   quand une alerte tombe, c'est toi qui cliques, vérifies et achètes.

Usage :
  python3 bot.py                 # surveillance continue (Ctrl+C pour arrêter)
  python3 bot.py --once          # un seul scan puis sortie (idéal pour cron)
  python3 bot.py --prime         # mémorise les annonces actuelles SANS notifier
  python3 bot.py --dry-run       # affiche seulement, n'envoie rien, ne sauvegarde rien
  python3 bot.py --telegram-test # envoie un message de test Telegram

Dépendance : requests  ->  python3 -m pip install -r requirements.txt
"""

import argparse
import datetime as dt
import html as html_mod
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import time
import unicodedata
import urllib.parse

try:
    import requests
except ImportError:
    sys.exit("Il manque le module 'requests'. Lance : python3 -m pip install -r requirements.txt")

# --------------------------------------------------------------------------- #
#  Constantes
# --------------------------------------------------------------------------- #

# Vinted/Cloudflare refuse le user-agent Chrome des runners GitHub.
# Ce user-agent simple est testé et permet la lecture des pages publiques.
DEFAULT_UA = "Mozilla/5.0"

LANGS = {
    "fr": "fr-FR,fr;q=0.9",
    "be": "fr-BE,fr;q=0.9,nl;q=0.6",
    "es": "es-ES,es;q=0.9",
    "it": "it-IT,it;q=0.9",
    "de": "de-DE,de;q=0.9",
    "nl": "nl-NL,nl;q=0.9",
    "pt": "pt-PT,pt;q=0.9",
    "pl": "pl-PL,pl;q=0.9",
    "lt": "lt-LT,lt;q=0.9",
    "cz": "cs-CZ,cs;q=0.9",
    "sk": "sk-SK,sk;q=0.9",
    "hu": "hu-HU,hu;q=0.9",
    "ro": "ro-RO,ro;q=0.9",
    "at": "de-AT,de;q=0.9",
    "co.uk": "en-GB,en;q=0.9",
}

MIN_INTERVAL = 60  # secondes — en dessous, on refuse (poli et sûr)
QUEUE_MAX_AGE_MINUTES = 5  # une alerte de file doit rester utile et fraîche
MAX_QUEUE_CHECKS_PER_CYCLE = 20  # limite les requêtes de vérification d'une file

CARD_ID_RE = re.compile(r'data-testid="product-item-id-(\d+)--image"')

# couleurs console
C = {
    "reset": "\033[0m", "bold": "\033[1m", "dim": "\033[2m",
    "green": "\033[92m", "yellow": "\033[93m", "red": "\033[91m",
    "cyan": "\033[96m", "magenta": "\033[95m",
}
NO_COLOR = False


def col(name, text):
    if NO_COLOR or not sys.stdout.isatty():
        return text
    return C[name] + text + C["reset"]


def log(msg):
    print(f"{col('dim', dt.datetime.now().strftime('%H:%M:%S'))} {msg}", flush=True)


# --------------------------------------------------------------------------- #
#  Petits utilitaires
# --------------------------------------------------------------------------- #

def norm(text):
    """minuscule + sans accents, pour comparer des mots simplement."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.lower()


def parse_price(text):
    """'183,00 €' / '1 234,56 €' / '183.00 €' -> float. None si illisible."""
    if not text:
        return None
    s = re.sub(r"[€\s\u00a0\u202f]", "", str(text))
    m = re.search(r"\d[\d.,]*", s)
    if not m:
        return None
    num = m.group(0).rstrip(".,")
    if "," in num and "." in num:
        num = num.replace(".", "").replace(",", ".")      # 1.234,56
    elif "," in num:
        num = num.replace(",", ".")                        # 183,00
    elif "." in num:
        head, _, tail = num.rpartition(".")                # 1.234 ou 183.00
        if len(tail) == 3 and head.replace(".", "").isdigit():
            num = num.replace(".", "")
    try:
        return float(num)
    except ValueError:
        return None


def eur(x):
    if x is None:
        return "?"
    return f"{x:,.2f} €".replace(",", " ").replace(".", ",")


def alert_signature(item):
    """Signature pour ne pas alerter 2x la même annonce re-mise en ligne (même titre + prix)."""
    import hashlib
    key = f"{norm(item.get('title') or '')}|{item.get('price')}"
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def paris_now():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("Europe/Paris"))
    except Exception:
        return dt.datetime.now()


def in_quiet_hours(cfg):
    qh = cfg.get("quiet_hours") or []
    if len(qh) != 2:
        return False
    try:
        start = dt.datetime.strptime(qh[0], "%H:%M").time()
        end = dt.datetime.strptime(qh[1], "%H:%M").time()
    except ValueError:
        return False
    now = paris_now().time()
    if start <= end:
        return start <= now < end
    return now >= start or now < end


def alerts_last_hour(state):
    cutoff = (dt.datetime.now() - dt.timedelta(hours=1)).isoformat()
    return sum(1 for t in state.get("alert_log", []) if t >= cutoff)


def alerts_last_hour_for(state, watch_name):
    cutoff = (dt.datetime.now() - dt.timedelta(hours=1)).isoformat()
    return sum(1 for w, t in state.get("alert_log_by_watch", []) if w == watch_name and t >= cutoff)


def record_alert(state, sig, watch_name=""):
    now = today_iso()
    state.setdefault("alert_log", []).append(now)
    state["alert_log"] = state["alert_log"][-300:]
    log_w = state.setdefault("alert_log_by_watch", [])
    log_w.append([watch_name, now])
    state["alert_log_by_watch"] = log_w[-600:]
    state.setdefault("alert_sig", {})[sig] = now


def today_iso():
    return dt.datetime.now().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
#  Chargement de config
# --------------------------------------------------------------------------- #

def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    if not cfg.get("searches"):
        sys.exit("config.json : la liste 'searches' est vide — ajoute au moins une recherche.")
    cfg.setdefault("domain", "www.vinted.fr")
    cfg.setdefault("interval_seconds", 300)
    cfg.setdefault("pages", 1)
    cfg.setdefault("prime_on_first_run", True)
    cfg.setdefault("purge_seen_days", 30)
    cfg.setdefault("max_alerts_per_cycle", 30)
    cfg.setdefault("max_alerts_per_hour", 0)          # 0 = illimité
    cfg.setdefault("max_alerts_per_search_per_hour", 2)  # équité entre niches
    # le plafond global effectif = max_alerts_per_hour, sinon (niches x par-niche)
    if not cfg.get("max_alerts_per_hour"):
        cfg["max_alerts_per_hour"] = max(6, len(cfg["searches"]) * int(cfg["max_alerts_per_search_per_hour"]))
    cfg.setdefault("quiet_hours", [])                 # ex. ["23:00", "07:00"]
    cfg.setdefault("dedupe_alerts_days", 3)           # anti re-mise en ligne
    cfg.setdefault("pause_between_requests", [2, 5])
    cfg.setdefault("telegram", {"enabled": False})
    cfg.setdefault("ntfy", {"enabled": False})
    cfg.setdefault("discord", {"enabled": False})
    cfg.setdefault("macos_notify", False)
    cfg.setdefault("linux_notify", False)
    cfg.setdefault("webhook_url", "")
    cfg.setdefault("log_file", "")

    # surcharges par variables d'environnement — pratique pour GitHub Actions
    # (les secrets ne sont alors pas écrits dans le fichier de config)
    env_tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    env_tg_chat = os.environ.get("TELEGRAM_CHAT_ID")
    env_ntfy = os.environ.get("NTFY_TOPIC")
    if env_tg_token and env_tg_chat:
        cfg["telegram"].update(enabled=True, bot_token=env_tg_token, chat_id=env_tg_chat)
    if env_ntfy:
        cfg["ntfy"].update(enabled=True, topic=env_ntfy)

    # nom / normalisation des recherches
    # ventes rapides : suivre les annonces qui disparaissent des résultats
    cfg.setdefault("sold_tracking", {
        "enabled": True,
        "threshold_minutes": 120,
        "sweep_every_minutes": 30,
        "min_checks": 2,
        "max_checks_per_sweep": 30,
    })
    for w in cfg["searches"]:
        w.setdefault("name", w.get("query") or w.get("url") or "recherche")
        w.setdefault("params", {})
        w.setdefault("require_words", [])
        w.setdefault("ban_words", [])
        w.setdefault("price_max", None)          # filtre sur le prix affiché
        w.setdefault("price_max_total", None)    # filtre sur le prix frais inclus
        w.setdefault("deal_percent_below_median", 25)  # 0 = désactivé
    return cfg


def build_search_request(watch, default_domain):
    """Accepte soit 'url' (copiée du navigateur), soit 'query' + 'params'."""
    domain = default_domain
    params = {}

    if watch.get("url"):
        u = urllib.parse.urlparse(watch["url"])
        if u.netloc:
            domain = u.netloc
        qs = urllib.parse.parse_qs(u.query, keep_blank_values=False)
        params = {k: v[0] for k, v in qs.items()}

    query = watch.get("query") or params.pop("search_text", None)
    if not query:
        raise ValueError(f"recherche '{watch.get('name')}' : il faut 'query' ou 'url'")
    params["search_text"] = query

    # les paramètres du watch écrasent ceux de l'URL
    params.update({k: v for k, v in watch.get("params", {}).items()})
    params.setdefault("order", "newest_first")  # les plus récentes d'abord
    params.setdefault("page", "1")
    return domain, params


def search_url(domain, params):
    return f"https://{domain}/catalog?" + urllib.parse.urlencode(params)


# --------------------------------------------------------------------------- #
#  Récupération des pages Vinted (sans compte, avec politesse)
# --------------------------------------------------------------------------- #

class Fetcher:
    def __init__(self, cfg):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": cfg.get("user_agent", DEFAULT_UA),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "fr-FR,fr;q=0.9",
            "Upgrade-Insecure-Requests": "1",
        })
        self.warmed = set()
        self.pause = cfg["pause_between_requests"]
        self.deadline = None            # timestamp max d'un cycle (budget temps)
        self.rate_limited_streak = 0    # 429 consécutifs de Vinted

    def _timeout(self, default):
        """Timeout compatible avec le budget temps du cycle."""
        if not self.deadline:
            return default
        remaining = self.deadline - time.time()
        if remaining <= 1:
            return None
        return max(1, min(default, remaining - 1))

    def _sleep(self):
        lo, hi = self.pause
        delay = random.uniform(lo, hi)
        if self.deadline:
            delay = min(delay, max(0, self.deadline - time.time() - 1))
        if delay > 0:
            time.sleep(delay)

    def warm_up(self, domain):
        """Charge la page d'accueil pour obtenir les cookies anonymes (une fois par domaine)."""
        if domain in self.warmed:
            return
        tld = domain.split(".")[-1] if not domain.endswith("co.uk") else "co.uk"
        self.session.headers["Accept-Language"] = LANGS.get(tld, "en;q=0.9")
        timeout = self._timeout(25)
        if timeout is None:
            return
        try:
            self.session.get(f"https://{domain}/", timeout=timeout)
        except requests.RequestException:
            pass
        self.warmed.add(domain)

    def get_search_page(self, domain, params, retries=3):
        self.warm_up(domain)
        if self.deadline and time.time() >= self.deadline:
            raise RuntimeError("budget temps atteint — scan repris au prochain passage")
        url = search_url(domain, params)
        last_err = None
        for attempt in range(1, retries + 1):
            timeout = self._timeout(30)
            if timeout is None:
                raise RuntimeError("budget temps atteint — scan repris au prochain passage")
            try:
                r = self.session.get(url, timeout=timeout)
                if r.status_code == 200:
                    self.rate_limited_streak = 0
                    r.encoding = "utf-8"
                    return r.text
                if r.status_code == 429:
                    self.rate_limited_streak += 1
                    try:
                        wait = int(r.headers.get("Retry-After", 30))
                    except (TypeError, ValueError):
                        wait = 30
                    wait = max(5, min(wait, 30))   # jamais plus de 30 s d'attente
                    if self.deadline and (self.deadline - time.time()) < (wait + 5):
                        raise RuntimeError("Vinted demande de ralentir (429) — budget temps épuisé, on réessaiera au prochain scan")
                    log(col("yellow", f"⏳ Vinted demande de ralentir (429) — pause {wait}s"))
                    time.sleep(wait)
                    last_err = "HTTP 429 (rate limit)"
                    continue
                if r.status_code in (403, 401):
                    last_err = f"HTTP {r.status_code} — accès refusé (anti-bot ?)"
                else:
                    last_err = f"HTTP {r.status_code}"
            except requests.RequestException as exc:
                last_err = f"{type(exc).__name__}: {exc}"
            backoff = 5 * (2 ** (attempt - 1))
            if self.deadline and (self.deadline - time.time()) <= backoff + 1:
                raise RuntimeError("budget temps atteint — nouvelles tentatives au prochain passage")
            log(col("yellow", f"   essai {attempt}/{retries} échoué ({last_err}) — nouvelle tentative dans {backoff}s"))
            time.sleep(backoff)
        raise RuntimeError(last_err or "échec inconnu")

    def item_status(self, domain, item_id):
        """'available' | 'sold' | 'gone' | 'error' — lit la page publique de l'annonce."""
        self.warm_up(domain)
        timeout = self._timeout(30)
        if timeout is None:
            return "error"
        url = f"https://{domain}/items/{item_id}"
        try:
            r = self.session.get(url, timeout=timeout)
            if r.status_code == 404:
                return "gone"
            if r.status_code != 200:
                return "error"
            text = r.text
            if 'SoldOut' in text or '"availability":"OutOfStock"' in text:
                return "sold"
            if '"availability":"InStock"' in text:
                return "available"
            low = text.lower()
            if "vous avez rat" in low or "déjà vendu" in low or "article vendu" in low:
                return "sold"  # page d'annonce remplacée par une suggestion
            return "gone"
        except requests.RequestException:
            return "error"


# --------------------------------------------------------------------------- #
#  Parsing de la page de recherche
# --------------------------------------------------------------------------- #

def parse_alt(alt):
    """'AirPods Pro, marque: Apple, état: Très bon état, 90.00 €, 98.25 €'
    -> ('AirPods Pro', 'Apple', 'Très bon état')"""
    title_parts, brand, cond = [], None, None
    for part in alt.split(", "):
        low = norm(part)
        if low.startswith("marque"):
            brand = part.split(":", 1)[-1].strip()
        elif low.startswith("etat"):
            cond = part.split(":", 1)[-1].strip()
        elif low.startswith("modele"):
            continue  # champ technique, pas le titre
        elif re.search(r"\d\s*€", part):
            continue  # un prix
        elif re.fullmatch(r"[\d\s.,]+€?", part):
            continue  # un prix sans espace
        else:
            title_parts.append(part.strip())
    return " ".join(title_parts).strip(" ,"), brand, cond


def parse_search_html(text, domain):
    """Retourne la liste des annonces d'une page de recherche."""
    items, seen = [], set()
    matches = list(CARD_ID_RE.finditer(text))

    for idx, m in enumerate(matches):
        item_id = m.group(1)
        if item_id in seen:
            continue
        seen.add(item_id)
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        seg = text[m.start():end]

        item = {
            "id": item_id,
            "title": None, "brand": None, "condition": None,
            "price": None, "total": None,
            "url": f"https://{domain}/items/{item_id}",
            "image": None,
            "domain": domain,
        }

        # lien exact
        lm = re.search(r'href="(/items/%s[^"?]*)[^"]*"' % item_id, seg)
        if lm:
            item["url"] = f"https://{domain}{lm.group(1)}"

        # image + texte alternatif (contient titre / marque / état / prix)
        im = re.search(r'<img[^>]*data-testid="product-item-id-%s--image--img"[^>]*>' % item_id, seg)
        if im:
            src = re.search(r'src="([^"]+)"', im.group(0))
            alt = re.search(r'alt="([^"]*)"', im.group(0))
            if src:
                item["image"] = html_mod.unescape(src.group(1))
            if alt:
                title, brand, cond = parse_alt(html_mod.unescape(alt.group(1)))
                item["title"], item["brand"], item["condition"] = title, brand, cond

        # prix affiché
        pm = re.search(r'data-testid="product-item-id-%s--price-text"[^>]*>([^<]*)<' % item_id, seg)
        if pm:
            item["price"] = parse_price(pm.group(1))

        # prix total frais inclus
        tm = re.search(r'data-testid="product-item-id-%s--breakdown".{0,3000}?'
                       r'data-testid="total-combined-price"[^>]*>([^<]*)<' % item_id, seg, re.S)
        if tm:
            item["total"] = parse_price(tm.group(1))
        elif item["price"] is not None:
            item["total"] = item["price"]

        # état / marque (fallback testids dédiés)
        cm = re.search(r'data-testid="product-item-id-%s--description-subtitle"[^>]*>([^<]*)<' % item_id, seg)
        if cm and not item["condition"]:
            item["condition"] = html_mod.unescape(cm.group(1)).strip()
        bm = re.search(r'data-testid="product-item-id-%s--description-title"[^>]*>([^<]*)<' % item_id, seg)
        if bm:
            brand_val = html_mod.unescape(bm.group(1)).strip()
            # la marque ne doit pas répéter le titre ("sans marque" ou identique au titre)
            if (brand_val and norm(brand_val) != "sans marque"
                    and norm(brand_val) not in norm(item["title"] or "")):
                item["brand"] = brand_val

        if not item["title"]:
            item["title"] = item["brand"] or f"Annonce {item_id}"
        items.append(item)

    return items


# --------------------------------------------------------------------------- #
#  Filtres
# --------------------------------------------------------------------------- #

def word_hit(needle, haystack):
    """'boite|box' -> vrai si une des alternatives apparaît (accents ignorés)."""
    haystack = norm(haystack)
    return any(norm(alt.strip()) in haystack for alt in needle.split("|") if alt.strip())


def passes_filters(item, watch, median):
    haystack = norm(f"{item.get('title') or ''} {item.get('brand') or ''} {item.get('condition') or ''}")

    if watch["ban_words"] and any(word_hit(w, haystack) for w in watch["ban_words"]):
        return False
    if watch["require_words"] and not any(word_hit(w, haystack) for w in watch["require_words"]):
        return False
    if watch["price_max"] is not None and item["price"] is not None:
        if item["price"] > float(watch["price_max"]):
            return False
    if watch["price_max_total"] is not None and item["total"] is not None:
        if item["total"] > float(watch["price_max_total"]):
            return False
    return True


def deal_info(item, median, threshold_pct):
    """-> (is_deal, pourcentage sous le médian ou None)"""
    if not threshold_pct or not median or item["price"] is None:
        return False, None
    diff = (median - item["price"]) / median * 100
    if diff >= float(threshold_pct):
        return True, round(diff)
    return False, None


# --------------------------------------------------------------------------- #
#  Notifications
# --------------------------------------------------------------------------- #

def build_message(watch, item, median, pct_below, with_html=False):
    """Message commun (texte ou HTML Telegram)."""
    price = eur(item["price"])
    total = eur(item["total"]) if item["total"] and item["total"] != item["price"] else None
    bits = [item.get("condition"), item.get("brand")]
    bits = [b for b in bits if b]
    deal = f"🔥 {pct_below} % sous le prix médian ({eur(median)})" if pct_below else None

    title = item.get("title") or "Annonce"
    lines = []
    if with_html:
        lines.append(f"<b>{html_mod.escape(title)}</b>")
        lines.append(f"💰 <b>{price}</b>" + (f" <i>({total} frais inclus)</i>" if total else ""))
        if bits:
            lines.append("📦 " + html_mod.escape(" · ".join(bits)))
        if deal:
            lines.append("📊 " + html_mod.escape(deal))
        lines.append(f'🔗 <a href="{item["url"]}">Voir l\'annonce</a>')
    else:
        lines.append(title)
        lines.append(f"   💰 {price}" + (f" ({total} frais inclus)" if total else ""))
        if bits:
            lines.append("   📦 " + " · ".join(bits))
        if deal:
            lines.append("   📊 " + deal)
        lines.append(f"   🔗 {item['url']}")
    return "\n".join(lines)


class Notifier:
    def __init__(self, cfg, dry_run=False):
        self.cfg = cfg
        self.dry_run = dry_run
        self.session = requests.Session()
        self.reported_errors = set()

    # ----- console (toujours actif) -----
    def console(self, watch, item, median, pct):
        tag = col("magenta", "🔥 DEAL") if pct else col("green", "NOUVEAU")
        price = col("bold", eur(item["price"]))
        total = f" (total {eur(item['total'])})" if item.get("total") and item["total"] != item["price"] else ""
        bits = " · ".join(b for b in [item.get("condition"), item.get("brand")] if b)
        print(f"\n  {tag}  [{watch['name']}]  {item.get('title')}")
        print(f"    💰 {price}{total}" + (f"   {col('yellow', f'−{pct}% vs médian {eur(median)}')}" if pct else ""))
        if bits:
            print(f"    📦 {bits}")
        print(f"    🔗 {col('cyan', item['url'])}", flush=True)

    def _err(self, key, msg):
        if key not in self.reported_errors:
            self.reported_errors.add(key)
            log(col("red", f"⚠️  Notif {key} en échec : {msg}"))

    # ----- Telegram -----
    def telegram(self, watch, item, median, pct):
        tg = self.cfg["telegram"]
        if not tg.get("enabled") or self.dry_run:
            return None
        token, chat_id = tg.get("bot_token", ""), tg.get("chat_id", "")
        if not token or not chat_id:
            self._err("telegram", "bot_token ou chat_id manquant dans config.json")
            return False
        caption = build_message(watch, item, median, pct, with_html=True)
        if len(caption) > 1020:
            caption = caption[:1017] + "…"
        try:
            if tg.get("send_photos", True) and item.get("image"):
                r = self.session.post(
                    f"https://api.telegram.org/bot{token}/sendPhoto",
                    data={"chat_id": chat_id, "photo": item["image"],
                          "caption": caption, "parse_mode": "HTML"},
                    timeout=20)
                if r.status_code != 200:
                    r = self.session.post(
                        f"https://api.telegram.org/bot{token}/sendMessage",
                        data={"chat_id": chat_id, "text": caption, "parse_mode": "HTML",
                              "disable_web_page_preview": "false"},
                        timeout=20)
            else:
                r = self.session.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    data={"chat_id": chat_id, "text": caption, "parse_mode": "HTML",
                          "disable_web_page_preview": "false"},
                    timeout=20)
            if r.status_code != 200:
                self._err("telegram", f"HTTP {r.status_code} — {r.text[:150]}")
                return False
            return True
        except requests.RequestException as exc:
            self._err("telegram", str(exc))
            return False

    def telegram_text(self, text):
        tg = self.cfg["telegram"]
        if not tg.get("enabled") or self.dry_run:
            return False
        r = self.session.post(
            f"https://api.telegram.org/bot{tg.get('bot_token','')}/sendMessage",
            data={"chat_id": tg.get("chat_id", ""), "text": text}, timeout=20)
        return r.status_code == 200

    # ----- ntfy -----
    def ntfy(self, watch, item, median, pct):
        n = self.cfg["ntfy"]
        if not n.get("enabled") or self.dry_run:
            return None
        topic = n.get("topic", "")
        if not topic:
            self._err("ntfy", "topic manquant dans config.json")
            return False
        server = n.get("server", "https://ntfy.sh").rstrip("/")
        title = ("🔥 " if pct else "") + f"{watch['name']} — {eur(item['price'])}"
        body = build_message(watch, item, median, pct)
        try:
            r = self.session.post(
                f"{server}/{topic}", data=body.encode("utf-8"),
                headers={"Title": title.encode("utf-8"), "Click": item["url"],
                         "Tags": "vinted,moneybag" if not pct else "vinted,fire,moneybag"},
                timeout=15)
            if r.status_code >= 300:
                self._err("ntfy", f"HTTP {r.status_code} — {r.text[:150]}")
                return False
            return True
        except requests.RequestException as exc:
            self._err("ntfy", str(exc))
            return False

    # ----- Discord -----
    def discord(self, watch, item, median, pct):
        d = self.cfg["discord"]
        if not d.get("enabled") or self.dry_run:
            return None
        url = d.get("webhook_url", "")
        if not url.startswith("http"):
            self._err("discord", "webhook_url manquant")
            return False
        desc = [f"💰 **{eur(item['price'])}**" + (f" ({eur(item['total'])} frais inclus)" if item.get("total") and item["total"] != item["price"] else "")]
        bits = " · ".join(b for b in [item.get("condition"), item.get("brand")] if b)
        if bits:
            desc.append(f"📦 {bits}")
        if pct:
            desc.append(f"🔥 **−{pct} %** vs prix médian ({eur(median)})")
        payload = {"embeds": [{
            "title": item.get("title") or "Annonce",
            "url": item["url"],
            "description": "\n".join(desc),
            "color": 0xFF9800 if pct else 0x2ECC71,
            **({"image": {"url": item["image"]}} if item.get("image") else {}),
        }]}
        try:
            r = self.session.post(url, json=payload, timeout=15)
            if r.status_code >= 300:
                self._err("discord", f"HTTP {r.status_code}")
                return False
            return True
        except requests.RequestException as exc:
            self._err("discord", str(exc))
            return False

    # ----- ventes rapides (annonce partie en < X minutes) -----
    def fast_sale(self, watch, entry):
        minutes = entry.get("minutes")
        price, title, url = entry.get("price"), entry.get("title") or "Annonce", entry.get("url", "")
        price_s, minutes_s = eur(price), f"{minutes} min" if minutes is not None else "très vite"
        print(f"\n  {col('cyan', '⚡ VENTE RAPIDE')}  [{watch['name']}]  {title}")
        print(f"    💰 {price_s} — partie en {col('bold', minutes_s)}")
        print(f"    🔗 {col('cyan', url)}", flush=True)
        if self.dry_run:
            return
        text = f"⚡ Vente rapide — {watch['name']}\n{title}\n💰 {price_s} — partie en {minutes_s}\n🔗 {url}"
        tg = self.cfg["telegram"]
        if tg.get("enabled") and tg.get("bot_token") and tg.get("chat_id"):
            try:
                self.session.post(f"https://api.telegram.org/bot{tg['bot_token']}/sendMessage",
                                  data={"chat_id": tg["chat_id"], "text": text,
                                        "disable_web_page_preview": "false"}, timeout=15)
            except requests.RequestException as exc:
                self._err("telegram", str(exc))
        n = self.cfg["ntfy"]
        if n.get("enabled") and n.get("topic"):
            server = (n.get("server") or "https://ntfy.sh").rstrip("/")
            try:
                self.session.post(f"{server}/{n['topic']}", data=text.encode("utf-8"),
                                  headers={"Title": f"⚡ Vente rapide — {price_s}".encode("utf-8"),
                                           "Click": url, "Tags": "zap,vinted"}, timeout=15)
            except requests.RequestException as exc:
                self._err("ntfy", str(exc))
        d = self.cfg["discord"]
        if d.get("enabled") and str(d.get("webhook_url", "")).startswith("http"):
            try:
                self.session.post(d["webhook_url"], json={"embeds": [{
                    "title": f"⚡ Vente rapide — {title}", "url": url,
                    "description": f"💰 {price_s} — **partie en {minutes_s}**", "color": 0x00bcd4}]}, timeout=15)
            except requests.RequestException as exc:
                self._err("discord", str(exc))

    # ----- webhook générique -----
    def webhook(self, watch, item, median, pct):
        url = self.cfg.get("webhook_url", "")
        if not url or self.dry_run:
            return None
        payload = {"watch": watch["name"], "item": item, "median": median,
                   "percent_below_median": pct, "sent_at": today_iso()}
        try:
            r = self.session.post(url, json=payload, timeout=15)
            if r.status_code >= 300:
                self._err("webhook", f"HTTP {r.status_code}")
                return False
            return True
        except requests.RequestException as exc:
            self._err("webhook", str(exc))
            return False

    # ----- notifications système -----
    def system(self, watch, item, median, pct):
        if self.dry_run:
            return None
        text = f"{item.get('title')} — {eur(item['price'])}"
        results = []
        if self.cfg.get("macos_notify"):
            if not shutil.which("osascript"):
                self._err("macOS", "osascript introuvable")
                results.append(False)
            else:
                try:
                    subprocess.run(
                        ["osascript", "-e",
                         f'display notification {json.dumps(text)} with title "Vinted — {watch["name"]}" sound name "Ping"'],
                        check=True, timeout=10)
                    results.append(True)
                except (subprocess.SubprocessError, OSError) as exc:
                    self._err("macOS", str(exc))
                    results.append(False)
        if self.cfg.get("linux_notify"):
            if not shutil.which("notify-send"):
                self._err("linux", "notify-send introuvable")
                results.append(False)
            else:
                try:
                    subprocess.run(["notify-send", f"Vinted — {watch['name']}", text],
                                   check=True, timeout=10)
                    results.append(True)
                except (subprocess.SubprocessError, OSError) as exc:
                    self._err("linux", str(exc))
                    results.append(False)
        if not results:
            return None
        return any(results)

    def send(self, watch, item, median, pct):
        self.console(watch, item, median, pct)
        results = [
            self.telegram(watch, item, median, pct),
            self.ntfy(watch, item, median, pct),
            self.discord(watch, item, median, pct),
            self.webhook(watch, item, median, pct),
            self.system(watch, item, median, pct),
        ]
        # Au moins un canal distant réussi suffit. Si tous les canaux sont
        # désactivés, la console reste le canal normal en mode local.
        if any(result is True for result in results):
            return True
        if any(result is False for result in results):
            return False
        return True


# --------------------------------------------------------------------------- #
#  État (annonces déjà vues)
# --------------------------------------------------------------------------- #

def state_path_for(cfg_path, cfg):
    if cfg.get("state_file"):
        return cfg["state_file"]
    return os.path.join(os.path.dirname(os.path.abspath(cfg_path)), "seen.json")


def load_state(path):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
            state.setdefault("seen", {})
            state.setdefault("fast_sales", {})
            state.setdefault("fast_sale_watch", {})
            return state
        except (json.JSONDecodeError, OSError):
            log(col("yellow", "seen.json illisible — je repars de zéro."))
    return {"seen": {}, "fast_sales": {}, "fast_sale_watch": {}}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def purge_state(state, days):
    cutoff = (dt.datetime.now() - dt.timedelta(days=days)).isoformat()
    if "alert_sig" in state:
        keep = (dt.datetime.now() - dt.timedelta(days=3)).isoformat()
        state["alert_sig"] = {k: v for k, v in state["alert_sig"].items() if v >= keep}
    before = len(state["seen"])
    state["seen"] = {k: v for k, v in state["seen"].items() if v >= cutoff}
    removed = before - len(state["seen"])
    if removed:
        log(f"🧹 {removed} anciennes annonces retirées de la mémoire (plus de {days} jours).")


# --------------------------------------------------------------------------- #
#  Un cycle de surveillance
# --------------------------------------------------------------------------- #

def run_cycle(cfg, state, notifier, cfg_path, prime=False, dry_run=False, log_file=None):
    total_new = 0

    # Répare un amorçage interrompu : si aucune annonce n'a été mémorisée,
    # les recherches marquées « primed » ne doivent pas bloquer le premier scan.
    if not state.get("seen") and state.get("primed_searches"):
        state["primed_searches"] = []
        state["scan_cursor"] = 0
        # Conserver les alertes déjà en file : leur annonce sera revérifiée avant envoi.

    # budget temps : le cycle rend la main et SAUVEGARDE l'état avant la fin du job
    max_run = int(cfg.get("max_run_seconds", 0) or 0)
    deadline = time.time() + max_run if max_run else None
    notifier_fetcher.deadline = deadline
    notifier_fetcher.rate_limited_streak = 0
    if max_run:
        log(col("dim", f"⏱️ budget temps de ce scan : {max_run}s maximum"))

    # rotation : chaque scan reprend là où le précédent s'est arrêté
    # (si un scan est écourté, ce ne sont pas toujours les mêmes niches qui trinquent)
    searches = list(cfg["searches"])
    cursor = int(state.get("scan_cursor", 0)) % max(1, len(searches))
    ordered = searches[cursor:] + searches[:cursor]
    failed_niches = 0
    queue_status_checks = 0
    for idx, watch in enumerate(ordered):
        if deadline and time.time() >= deadline:
            log(col("yellow", f"⏱️ Budget temps atteint — « {watch['name']} » et les suivantes seront scannées au prochain passage."))
            break
        state["scan_cursor"] = (cursor + idx + 1) % max(1, len(searches))
        try:
            domain, params = build_search_request(watch, cfg["domain"])
        except ValueError as exc:
            log(col("red", f"❌ {exc}"))
            continue

        log(col("bold", f"🔍 [{watch['name']}] {domain} — « {params['search_text']} »"))

        if failed_niches >= 3:
            log(col("yellow", "⛔ 3 recherches d'affilée en échec (anti-bot/réseau) — j'arrête ce scan, reprise au prochain passage."))
            state["last_run"] = today_iso()
            if not dry_run:
                save_state(cfg_path, state)
            return total_new

        items = []
        load_failed = False
        for page in range(1, int(cfg["pages"]) + 1):
            p = dict(params, page=str(page))
            try:
                page_html = notifier_fetcher.get_search_page(domain, p)
            except RuntimeError as exc:
                log(col("red", f"   ❌ échec de chargement : {exc}"))
                failed_niches += 1
                load_failed = True
                break
            else:
                failed_niches = 0
            page_items = parse_search_html(page_html, domain)
            if not page_items and page == 1:
                lower = page_html.lower()
                if "datadome" in lower or "captcha" in lower or "verify you are human" in lower:
                    log(col("yellow", "   ⚠️  Vinted a affiché une page anti-bot. J'augmente la pause et je réessaierai plus tard."))
                else:
                    log(col("yellow", "   ⚠️  0 annonce lue — Vinted a peut-être changé sa page. Vérifie avec --dry-run et signale-le."))
            items.extend(page_items)
            if page < int(cfg["pages"]):
                notifier_fetcher._sleep()

        # Vinted limite les requêtes (429 à répétition) : on arrête proprement
        # ce scan, on sauvegarde, le prochain passage reprendra au début.
        if notifier_fetcher.rate_limited_streak >= 3:
            log(col("yellow", "⏳ Vinted limite les requêtes (429 à répétition) — j'arrête ce scan ici, reprise au prochain passage."))
            state["last_run"] = today_iso()
            if not dry_run:
                save_state(cfg_path, state)
            return total_new

        # Une recherche en échec ne doit ni être amorcée ni marquer des annonces.
        if load_failed:
            continue

        # annonces vues lors d'un scan précédent mais absentes de celui-ci :
        # candidates potentielles à la vente rapide (vérification de statut ensuite)
        current_ids = {i["id"] for i in items}
        fsw = state["fast_sale_watch"]
        st = cfg["sold_tracking"]
        if st["enabled"]:
            prev_ids = state.setdefault("_prev_ids", {}).get(watch["name"], [])
            prev_meta = state.setdefault("_prev_items", {}).get(watch["name"], {})
            watch_threshold = int(watch.get("fast_sale_threshold_minutes", st["threshold_minutes"]))
            for prev in prev_ids:
                if prev in current_ids or prev in fsw:
                    continue
                meta = prev_meta.get(prev)
                if not meta:
                    continue
                # uniquement les annonces récentes qui disparaissent vite
                first_seen = state["seen"].get(prev, today_iso())
                try:
                    age_min = (dt.datetime.now() - dt.datetime.fromisoformat(first_seen)).total_seconds() / 60
                except ValueError:
                    age_min = 999
                if age_min > watch_threshold:
                    continue
                fsw[prev] = {
                    "watch": watch["name"],
                    "threshold": watch_threshold,
                    "title": meta.get("title"),
                    "price": meta.get("price"),
                    "total": meta.get("total"),
                    "url": meta.get("url"),
                    "domain": domain,
                    "first_seen": first_seen,
                    "disappeared_at": today_iso(),
                    "checks": 0,
                    "status": "pending",
                }
            state["_prev_ids"][watch["name"]] = sorted(current_ids)
            state["_prev_items"][watch["name"]] = {
                i["id"]: {"title": (i.get("title") or "")[:80], "price": i.get("price"),
                          "total": i.get("total"), "url": i.get("url")} for i in items}

        # dédoublonne (une même annonce peut apparaître sur 2 pages)
        uniq = {}
        for it in items:
            uniq.setdefault(it["id"], it)
        items = list(uniq.values())

        # prix médian calculé uniquement sur les annonces qui passent tes filtres
        # (sinon les coques et accesoires à 5 € cassent la référence)
        relevant = [i for i in items if passes_filters(i, watch, None)]
        prices = [i["price"] for i in relevant if i["price"]]
        median = round(statistics.median(prices), 2) if len(prices) >= 5 else None

        new_items = [i for i in items if i["id"] not in state["seen"]]
        log(f"   {len(items)} annonce(s) lues · {len(new_items)} nouvelle(s)"
            + (f" · prix médian {eur(median)}" if median else ""))

        # amorçage PAR RECHERCHE : la première fois qu'une recherche apparaît
        # (ou après --prime), on mémorise ses annonces existantes SANS notifier.
        primed_searches = state.setdefault("primed_searches", [])
        first_run = prime or (cfg["prime_on_first_run"] and watch["name"] not in primed_searches)
        if first_run:
            for it in new_items:
                state["seen"][it["id"]] = today_iso()
            if watch["name"] not in primed_searches:
                primed_searches.append(watch["name"])
            if new_items:
                msg = (f"🟢 Démarrage : je mémorise {len(new_items)} annonce(s) déjà en ligne. "
                       f"Tu ne recevras que les nouvelles à partir de maintenant.")
                log(col("cyan", "   " + msg))
                if not dry_run:
                    notifier.telegram_text("Vinted watcher — " + msg)
            continue

        # 1) présélection : filtres + badge deal + anti-doublon de re-mise en ligne
        candidates = []
        sigs = state.setdefault("alert_sig", {})
        for it in new_items:
            state["seen"][it["id"]] = today_iso()
            if not passes_filters(it, watch, median):
                continue
            is_deal, pct = deal_info(it, median, watch["deal_percent_below_median"])
            if watch.get("require_deal", False) and not is_deal:
                continue
            sig = alert_signature(it)
            if sig in sigs:
                continue
            candidates.append((pct if pct else 0, it, pct, sig))
        # 2) tri : les meilleures affaires d'abord, mais en alternant les recherches
        #    (1re passe : la meilleure de chaque niche, puis les 2e, etc.)
        candidates.sort(key=lambda c: c[0], reverse=True)
        by_watch = {}
        for cand in candidates:
            by_watch.setdefault(watch["name"], []).append(cand)
        interleaved = []
        rank = 0
        while any(by_watch.values()):
            for name in list(by_watch):
                if by_watch[name]:
                    interleaved.append(by_watch[name].pop(0))
            rank += 1
            if rank > 100:
                break
        candidates = interleaved

        # 3) envoi avec plafonds + file d'attente des candidates bloquées
        queue = state.setdefault("alert_queue", {})
        # Une alerte en file doit rester fraîche : une candidate de plus de 5 minutes
        # est abandonnée plutôt que envoyée lorsque l'article est déjà vendu.
        # La configuration peut demander un délai plus court, jamais plus long.
        qfresh = int(cfg.get("queue_fresh_minutes", QUEUE_MAX_AGE_MINUTES))
        qfresh = max(1, min(qfresh, QUEUE_MAX_AGE_MINUTES))
        cutoff_fresh = (dt.datetime.now() - dt.timedelta(minutes=qfresh)).isoformat()
        queue = {k: v for k, v in queue.items() if v.get("queued_at", "") >= cutoff_fresh}
        state["alert_queue"] = queue

        # reconstruire la liste finale : file d'attente de CETTE niche d'abord (FIFO), puis candidates
        planned = []
        for qid, qinfo in sorted(queue.items(), key=lambda kv: kv[1].get("queued_at", "")):
            if qinfo.get("watch") != watch["name"]:
                continue  # cette annonce appartient à une autre niche
            if qinfo.get("sig") in sigs:
                queue.pop(qid, None)
                continue
            item = qinfo.get("item")
            if not item:
                queue.pop(qid, None)
                continue
            planned.append((qid, item, qinfo.get("pct"), qinfo.get("sig"), True))
        cand_ids = {c[1]["id"] for c in candidates}
        for score, it, pct, sig in candidates:
            if it["id"] in queue:
                continue
            planned.append((it["id"], it, pct, sig, False))

        sent = 0
        skipped_quota = skipped_quiet = skipped_status = skipped_delivery = skipped_deadline = 0
        for item_id, it, pct, sig, from_queue in planned:
            if deadline and time.time() >= deadline:
                if not from_queue:
                    queue[item_id] = {"item": it, "pct": pct, "sig": sig, "queued_at": today_iso(), "watch": watch["name"]}
                skipped_deadline += 1
                continue
            if sent >= int(cfg["max_alerts_per_cycle"]):
                if not from_queue:
                    queue[item_id] = {"item": it, "pct": pct, "sig": sig, "queued_at": today_iso(), "watch": watch["name"]}
                skipped_quota += 1
                continue
            cap_h = int(cfg.get("max_alerts_per_hour", 0))
            if cap_h and alerts_last_hour(state) + sent >= cap_h:
                if not from_queue:
                    queue[item_id] = {"item": it, "pct": pct, "sig": sig, "queued_at": today_iso(), "watch": watch["name"]}
                skipped_quota += 1
                continue
            cap_w = int(cfg.get("max_alerts_per_search_per_hour", 0))
            if cap_w and alerts_last_hour_for(state, watch["name"]) >= cap_w:
                if not from_queue:
                    queue[item_id] = {"item": it, "pct": pct, "sig": sig, "queued_at": today_iso(), "watch": watch["name"]}
                skipped_quota += 1
                continue
            if in_quiet_hours(cfg):
                if not from_queue:
                    queue[item_id] = {"item": it, "pct": pct, "sig": sig, "queued_at": today_iso(), "watch": watch["name"]}
                skipped_quiet += 1
                continue
            # Toute candidate issue de l'ancienne file est revérifiée immédiatement
            # avant l'envoi, même si elle réapparaît dans les résultats du scan.
            if from_queue:
                if queue_status_checks >= MAX_QUEUE_CHECKS_PER_CYCLE or notifier_fetcher is None:
                    skipped_status += 1
                    continue
                queue_status_checks += 1
                status = notifier_fetcher.item_status(
                    it.get("domain") or cfg["domain"], str(item_id))
                if status == "error":
                    # Vérification impossible : conserver seulement si encore fraîche.
                    skipped_status += 1
                    continue
                if status != "available":
                    # Annonce vendue ou supprimée : ne jamais alerter dessus.
                    queue.pop(item_id, None)
                    skipped_status += 1
                    continue
            if dry_run:
                notifier.console(watch, it, median, pct)
            else:
                try:
                    delivered = notifier.send(watch, it, median, pct)
                except Exception as exc:
                    # Une erreur de notification ne doit jamais faire perdre la candidate.
                    log(col("red", f"   ❌ notification impossible : {exc}"))
                    delivered = False
                if delivered is False:
                    # Ne pas enregistrer l'alerte : elle sera retentée depuis la file.
                    queue.setdefault(item_id, {
                        "item": it, "pct": pct, "sig": sig,
                        "queued_at": today_iso(), "watch": watch["name"],
                    })
                    skipped_delivery += 1
                    continue
                record_alert(state, sig, watch["name"])
            queue.pop(item_id, None)
            sent += 1
            total_new += 1

        state["alert_queue"] = queue
        if sent:
            log(f"   ✅ {sent} alerte(s) envoyée(s)")
        if skipped_quota:
            log(col("dim", f"   ({skipped_quota} candidate(s) en file d'attente — quota plein, réessai au prochain scan)"))
        if skipped_quiet:
            log(col("dim", f"   ({skipped_quiet} candidate(s) en attente — heures calmes)"))
        if skipped_status:
            log(col("dim", f"   ({skipped_status} alerte(s) en file non envoyée(s) — annonce indisponible ou vérification impossible)"))
        if skipped_delivery:
            log(col("dim", f"   ({skipped_delivery} alerte(s) conservée(s) — échec de notification, réessai au prochain scan)"))
        if skipped_deadline:
            log(col("dim", f"   ({skipped_deadline} candidate(s) reportée(s) — budget temps atteint)"))
        if not sent and not skipped_quota and not skipped_quiet and not skipped_delivery and not skipped_deadline and new_items and not first_run:
            log(col("dim", "   (nouvelles annonces filtrées — pas d'alerte)"))

    # ---- balayage des ventes rapides ----
    st = cfg["sold_tracking"]
    if st["enabled"]:
        now = dt.datetime.now()
        last_sweep = state.get("last_sweep")
        due = True
        if last_sweep:
            try:
                due = (now - dt.datetime.fromisoformat(last_sweep)).total_seconds() >= st["sweep_every_minutes"] * 60
            except ValueError:
                due = True
        if due:
            total_new += sweep_fast_sales(cfg, state, notifier, dry_run)
            state["last_sweep"] = today_iso()

    state["last_run"] = today_iso()
    if not dry_run:
        purge_state(state, cfg["purge_seen_days"])
        # purge des entrées de vente rapide trop anciennes
        cutoff = (dt.datetime.now() - dt.timedelta(days=7)).isoformat()
        state["fast_sales"] = {k: v for k, v in state["fast_sales"].items() if v.get("sold_at", v.get("disappeared_at", cutoff)) >= cutoff}
        for key in ("_prev_ids", "_prev_items"):
            for name in list(state.get(key, {})):
                if name not in {w["name"] for w in cfg["searches"]}:
                    del state[key][name]
        save_state(cfg_path, state)
    return total_new


def sweep_fast_sales(cfg, state, notifier, dry_run):
    """Vérifie les annonces disparues : vendues sous le seuil = alerte 'vente rapide'."""
    st = cfg["sold_tracking"]
    threshold = int(st["threshold_minutes"])
    fsw = state["fast_sale_watch"]
    pending = [i for i, e in fsw.items() if e.get("status") == "pending"]
    if not pending:
        return 0
    cap = int(st.get("max_checks_per_sweep", 30))
    pending.sort(key=lambda i: fsw[i].get("disappeared_at", ""))
    pending = pending[:cap]
    if len(fsw) > cap * 2:
        # on jette les plus anciennes candidates non vérifiées
        for old_id in [i for i, e in fsw.items() if e.get("status") == "pending"][cap:]:
            fsw.pop(old_id, None)

    log(col("bold", f"⚡ Vérification ventes rapides : {len(pending)} annonce(s) disparue(s) à contrôler"))

    sold_count = 0
    for item_id in pending:
        entry = fsw[item_id]
        status = notifier_fetcher.item_status(entry["domain"], item_id)
        notifier_fetcher._sleep()

        if status == "error":
            continue
        entry["checks"] += 1

        if status == "sold":
            entry["status"] = "sold"
            entry["sold_at"] = today_iso()
            try:
                t0 = dt.datetime.fromisoformat(entry["first_seen"])
                minutes = int((dt.datetime.now() - t0).total_seconds() // 60)
            except (ValueError, KeyError):
                minutes = None
            entry_threshold = int(entry.get("threshold", threshold))
            if minutes is not None and minutes > entry_threshold:
                fsw.pop(item_id, None)  # vendue, mais pas "rapidement" : rien à signaler
                continue
            sold_key = f"{entry.get('watch')}|{item_id}"
            if sold_key in state["fast_sales"]:
                continue
            state["fast_sales"][sold_key] = {
                "title": entry.get("title"), "price": entry.get("price"),
                "url": entry.get("url"), "minutes": minutes, "sold_at": today_iso(),
            }
            watch = next((w for w in cfg["searches"] if w["name"] == entry.get("watch")), {"name": entry.get("watch", "?")})
            in_quiet = in_quiet_hours(cfg) and not dry_run
            if in_quiet:
                state["fast_sales"][sold_key]["held"] = True  # envoyée plus tard, ou comptée sans push
            notifier.fast_sale(watch, state["fast_sales"][sold_key]) if not in_quiet else None
            if not in_quiet:
                sold_count += 1
            fsw.pop(item_id, None)
        elif status == "available":
            if entry["checks"] >= int(st["min_checks"]):
                fsw.pop(item_id, None)  # toujours en vente : simple sortie des résultats, pas une vente
        else:  # gone définitif
            fsw.pop(item_id, None)

    log(f"   ⚡ {sold_count} vente(s) rapide(s) détectée(s)")
    return sold_count


notifier_fetcher = None  # initialisé dans main()


# --------------------------------------------------------------------------- #
#  Boucle principale / CLI
# --------------------------------------------------------------------------- #

def print_banner(cfg):
    print(col("bold", "\n╭─────────────────────────────────────────────╮"))
    print(col("bold", "│   👗  Vinted watcher — alertes bonnes affaires │"))
    print(col("bold", "╰─────────────────────────────────────────────╯"))
    log(f"{len(cfg['searches'])} recherche(s) · scan toutes les {cfg['interval_seconds']}s · "
        f"{cfg['pages']} page(s) par recherche")
    tg = cfg["telegram"]
    log("Notifications : console"
        + (" + Telegram" if tg.get("enabled") else "")
        + (" + ntfy" if cfg["ntfy"].get("enabled") else "")
        + (" + Discord" if cfg["discord"].get("enabled") else "")
        + (" + macOS" if cfg.get("macos_notify") else "")
        + (" + webhook" if cfg.get("webhook_url") else ""))


def main():
    global NO_COLOR, notifier_fetcher
    parser = argparse.ArgumentParser(description="Veille bonnes affaires Vinted (lecture seule, sans compte).")
    parser.add_argument("--config", default="config.json", help="chemin du fichier de config (défaut : config.json)")
    parser.add_argument("--once", action="store_true", help="un seul scan puis sortie (cron / test)")
    parser.add_argument("--prime", action="store_true", help="mémorise les annonces actuelles SANS notifier")
    parser.add_argument("--dry-run", action="store_true", help="affiche seulement, n'envoie rien, ne sauvegarde rien")
    parser.add_argument("--telegram-test", action="store_true", help="envoie un message de test sur Telegram")
    parser.add_argument("--no-color", action="store_true", help="désactive les couleurs")
    parser.add_argument("--clear-seen", action="store_true", help="efface la mémoire des annonces déjà vues")
    args = parser.parse_args()

    NO_COLOR = args.no_color
    cfg_path = os.path.abspath(args.config)
    if not os.path.exists(cfg_path):
        sys.exit(f"Config introuvable : {cfg_path}\nCopie config.json à côté du script, ou utilise --config chemin/vers/config.json")
    cfg = load_config(cfg_path)

    if cfg["interval_seconds"] < MIN_INTERVAL:
        log(col("yellow", f"⚠️  interval_seconds={cfg['interval_seconds']} trop agressif — je passe à {MIN_INTERVAL}s minimum."))
        cfg["interval_seconds"] = MIN_INTERVAL

    state_file = state_path_for(cfg_path, cfg)
    state = load_state(state_file)

    if args.clear_seen:
        state["seen"].clear()
        state["primed_searches"] = []
        save_state(state_file, state)
        log("🧹 Mémoire vidée (les annonces en ligne seront re-mémorisées au prochain scan, comme au 1er lancement).")
        return

    notifier = Notifier(cfg, dry_run=args.dry_run)

    if args.telegram_test:
        if not cfg["telegram"].get("enabled"):
            sys.exit("Telegram n'est pas activé dans config.json (telegram.enabled = true).")
        ok = notifier.telegram_text("✅ Test vinted-watcher : tout fonctionne !")
        print("Message de test envoyé ✅" if ok else "Échec ❌ — vérifie bot_token et chat_id.")
        return

    print_banner(cfg)
    notifier_fetcher = Fetcher(cfg)

    if args.prime or args.once or args.dry_run:
        run_cycle(cfg, state, notifier, state_file, prime=args.prime, dry_run=args.dry_run)
        return

    # boucle continue
    try:
        while True:
            run_cycle(cfg, state, notifier, state_file)
            interval = int(cfg["interval_seconds"] * random.uniform(0.9, 1.15))
            log(col("dim", f"😴 prochain scan dans ~{interval}s — Ctrl+C pour arrêter\n"))
            time.sleep(interval)
    except KeyboardInterrupt:
        print()
        log("👋 Arrêt à la demande. À bientôt !")


if __name__ == "__main__":
    main()
