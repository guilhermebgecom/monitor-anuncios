#!/usr/bin/env python3
"""Monitoramento diário de anúncios de lojas na Meta Ad Library.

Guarda cada coleta num SQLite (padrão: ./ads-monitor/monitor.db, ou $ADS_MONITOR_DIR)
para acompanhar produtos anunciados, anúncios por produto, tempo no ar e mudanças. Produtos são identificados só pelo link do anúncio.

Comandos:
  add      cadastra uma loja (por ID de página, URL da Ad Library e/ou site)
  resolve  descobre quais páginas anunciam um site/marca
  list     lista lojas cadastradas e última coleta
  remove   remove uma loja (e o histórico dela)
  run      coleta os anúncios ativos de todas (ou algumas) lojas e grava um snapshot
  report   relatório de mudanças: produtos, anúncios por produto, dias no ar, novos/pausados

Exemplos:
  python monitor.py add --name "Loja X" --site lojax.com.br --country BR
  python monitor.py add --name "Loja Y" --page-id 123456789 --page-id 987654321
  python monitor.py run
  python monitor.py report --out relatorio.md --csv-dir exports/
"""
import argparse
import json
import re
import os
import sqlite3
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scrape_ads  # noqa: E402
from build_url import build_url  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS stores (
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, page_ids TEXT DEFAULT '[]',
  urls TEXT DEFAULT '[]', domains TEXT DEFAULT '[]', country TEXT DEFAULT 'ALL', created_at TEXT);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, store_id INTEGER, run_at TEXT, n_ads INTEGER, total_reported INTEGER, status TEXT);
CREATE TABLE IF NOT EXISTS ads (
  ad_id TEXT, store_id INTEGER, page_id TEXT, page_name TEXT, first_seen TEXT, last_seen TEXT,
  start_date INTEGER, end_date INTEGER, is_active INTEGER, format TEXT, title TEXT, body TEXT, cta TEXT,
  link_url TEXT, platforms TEXT, media_url TEXT, collation_count INTEGER, data_json TEXT,
  PRIMARY KEY (ad_id, store_id));
CREATE TABLE IF NOT EXISTS sightings (
  run_id INTEGER, ad_id TEXT, collation_count INTEGER, PRIMARY KEY (run_id, ad_id));
CREATE TABLE IF NOT EXISTS ad_products (
  store_id INTEGER, ad_id TEXT, product_key TEXT, PRIMARY KEY (store_id, ad_id, product_key));
CREATE TABLE IF NOT EXISTS store_totals (
  host TEXT, date TEXT, country TEXT, total INTEGER, PRIMARY KEY (host, date));
CREATE TABLE IF NOT EXISTS segments (
  id TEXT PRIMARY KEY, name TEXT, countries TEXT DEFAULT '[]', ord INTEGER);
CREATE TABLE IF NOT EXISTS products (
  store_id INTEGER, product_key TEXT, name TEXT, url TEXT, image TEXT, first_seen TEXT, last_seen TEXT,
  PRIMARY KEY (store_id, product_key));
"""

KEEP_QUERY = {"id", "product_id", "productid", "pid", "sku", "p", "produto"}


# ---------------- utilidades ----------------

def db_open(path, name="monitor.db"):
    os.makedirs(path, exist_ok=True)
    con = sqlite3.connect(os.path.join(path, name))
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    try:  # bancos criados antes da coluna existir
        con.execute("ALTER TABLE runs ADD COLUMN capped INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:  # posição do anúncio no ranking de impressões da Biblioteca (1 = mais impressões)
        con.execute("ALTER TABLE sightings ADD COLUMN rank INTEGER")
    except sqlite3.OperationalError:
        pass
    for col in ("keywords TEXT DEFAULT '[]'", "exact INTEGER DEFAULT 0",  # buscas por palavra-chave
                "segment TEXT",                                           # segmento (Fixora, Europa...)
                "active INTEGER DEFAULT 1",                               # 0 = saiu do lojas.json (histórico fica)
                "market INTEGER DEFAULT 0", "niche TEXT",                 # mercado: busca de um nicho num país
                "mbase INTEGER DEFAULT 0", "mord INTEGER"):
        try:
            con.execute(f"ALTER TABLE stores ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass
    try:  # tamanho de amostra pedido na coleta (comparações usam o menor entre as coletas)
        con.execute("ALTER TABLE runs ADD COLUMN max_ads INTEGER")
    except sqlite3.OperationalError:
        pass
    con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    try:  # caminho da imagem de capa do anúncio (criativos/<loja>/<id>.jpg)
        con.execute("ALTER TABLE ads ADD COLUMN cover TEXT")
    except sqlite3.OperationalError:
        pass
    return con


def norm_domain(d):
    d = d.strip().lower()
    if "://" in d:
        d = urlparse(d).netloc
    return d.split("/")[0].removeprefix("www.")


STORE_PREFIXES = ("m.", "shop.", "store.", "loja.", "go.", "try.")


def store_domain(d):
    """m.loja.com / shop.loja.com -> loja.com (lojas usam vários subdomínios nos anúncios)."""
    d = norm_domain(d)
    for p in STORE_PREFIXES:
        if d.startswith(p) and d.count(".") >= 2:
            return d[len(p):]
    return d


def links_to(keys, dom):
    return any(k.split("/")[0] == dom or k.split("/")[0].endswith("." + dom) for k in keys)


def get_source(a):
    s = getattr(a, "source", None) or os.environ.get("ADS_SOURCE")
    if not s:
        s = "scrapecreators" if os.environ.get("SCRAPECREATORS_API_KEY") else "browser"
    return s


_SC = None


def sc():
    global _SC
    if _SC is None:
        from sc_client import ScrapeCreators
        _SC = ScrapeCreators()
    return _SC


def product_key(url):
    """Agrupa links que levam ao mesmo produto: ignora UTMs, variantes, coleções."""
    if not url or "{{" in url:
        return None
    u = urlparse(url if "://" in url else "https://" + url)
    host = u.netloc.lower().removeprefix("www.")
    if host.endswith("facebook.com") and u.path.startswith("/l.php"):
        target = parse_qs(u.query).get("u")
        return product_key(target[0]) if target else None
    if not host:
        return None
    host = store_domain(host)  # m.loja.com e shop.loja.com contam como a mesma loja
    path = unquote(u.path).lower().rstrip("/")
    for marker in ("/products/", "/product/", "/funnel/", "/pages/news-", "/lp/"):
        if marker in path:  # página de produto ou advertorial do produto -> mesmo produto
            path = "/products/" + clean_slug(path.split(marker, 1)[1].split("/")[0], host)
            break
    q = {k.lower(): v[0] for k, v in parse_qs(u.query).items() if k.lower() in KEEP_QUERY}
    key = host + (path or "/")
    if q:
        key += "?" + "&".join(f"{k}={v}" for k, v in sorted(q.items()))
    return key


LEAD_WORDS = {"news", "adv", "advertorial", "article", "listicle", "blog", "lp", "landing", "discover", "new", "hot", "sale",
              "buy", "shop", "get", "official", "the", "best", "top"}
ACRONYMS = {"ssd", "dvd", "tv", "pc", "gps", "rgb", "hd", "mp3", "mp4", "lcd", "usb", "led", "uv", "rv",
            "utv", "atv", "xl", "xxl", "3d", "4k", "8k", "5g", "dc", "ac", "bbq", "diy", "cpr", "ems"}


def clean_slug(slug, host=""):
    """Reduz o link ao "núcleo" do produto, sem abrir a página:
    discover-sakerplus-usb-heated-scarf-with-3-heat-levels-7 -> usb-heated-scarf-with-3-heat-levels
    news-solar-power-bank-cp-1778132558913 -> solar-power-bank"""
    slug = re.sub(r"-(cp|v|var|id)?-?\d{6,}$", "", slug)            # ids longos de campanha
    tokens = [t for t in re.split(r"-+", slug) if t]
    brand = host.split(".")[0] if host else ""
    changed = True
    while changed and len(tokens) > 2:                               # prefixos: palavras de funil e a marca da loja
        changed = False
        t = tokens[0]
        if t in LEAD_WORDS or (brand and len(t) >= 4 and brand.startswith(t)):
            tokens, changed = tokens[1:], True
    while len(tokens) > 2:                                           # sufixos de variante: -7, -51, -v2, -qzw, -xy
        t = tokens[-1]
        if tokens[-2] == "in":                                       # "2-in-1" faz parte do nome
            break
        if re.fullmatch(r"\d{1,3}|v\d+", t) or (len(t) <= 4 and not re.search(r"[aeiou]", t) and t not in ACRONYMS):
            tokens = tokens[:-1]
        else:
            break
    return "-".join(tokens)


REAL_SHORT = {"set", "kit", "box", "bag", "pen", "cup", "mat", "pad", "car", "toy", "fan", "hat", "cap", "saw",
              "red", "big", "pro", "max", "air", "bed", "tub", "jar", "pot", "pan", "lid", "rod", "net", "dog",
              "cat", "pet", "bar", "gun", "key", "oil", "gel", "spray", "one", "two", "for", "kid", "men", "art",
              "bus", "sun", "ice", "eye", "ear", "arm", "leg", "toe", "tie", "zip", "map", "mug", "tea", "bbq"}


def _is_code(t):
    """Token com cara de código de variante/campanha: yi, san, ye, 7, v2, cp... (não palavras curtas reais)."""
    if t in REAL_SHORT or t in ACRONYMS:
        return False
    return bool(re.fullmatch(r"\d{1,3}|v\d+", t)) or len(t) <= 3 or not re.search(r"[aeiou]", t)


def canonical_keys(keys, known):
    """Junta variações do mesmo produto dentro da loja, olhando os outros links que ela usa:
    - prefixo de marca: aless-heated-shawl-wraps -> heated-shawl-wraps (se a versão curta existir)
    - mesmo texto sem hífens: multi-function-x -> multifunction-x
    - sufixo curto: mini-chainsaw-yi, mini-chainsaw-san -> mini-chainsaw;
      feral-cat-house-cp-valley -> feral-cat-house; ...-led -> ...-led-lantern (link truncado)"""
    pool = set(keys) | set(known)
    alias = {}
    flat = {}
    for k in sorted(pool):
        flat.setdefault(k.replace("-", ""), k)
    for k in keys:
        if flat[k.replace("-", "")] != k:
            alias[k] = flat[k.replace("-", "")]
    for k in keys:
        host, _, path = k.partition("/products/")
        if k in alias or not path or "-" not in path:
            continue
        rest = path.split("-", 1)[1]
        if f"{host}/products/{rest}" in pool and len(rest) >= 8:
            alias[k] = f"{host}/products/{rest}"
    # sufixos: um link = outro link da mesma loja + 1-2 termos extras
    by_host = defaultdict(list)
    for k in pool:
        host, sep, path = k.partition("/products/")
        if sep and path:
            by_host[host].append(path.split("-"))
    for host, slugs in by_host.items():
        slugs.sort(key=len)                                   # o mais curto vira a base
        base_of = {}
        for i, short in enumerate(slugs):
            for long in slugs[i + 1:]:
                extra = long[len(short):]
                if long[:len(short)] != short or not 1 <= len(extra) <= 2:
                    continue
                if (len(short) >= 2 and all(_is_code(t) for t in extra)) or len(short) >= 4:
                    base_of.setdefault("-".join(long), "-".join(short))
        # variantes irmãs sem a versão base: x-san e x-yi -> x
        stems = defaultdict(list)
        for sl in slugs:
            if "-".join(sl) in base_of:
                continue
            st = sl[:]
            while len(st) > 3 and len(sl) - len(st) < 2 and _is_code(st[-1]):
                st = st[:-1]
            if st != sl:
                stems["-".join(st)].append("-".join(sl))
        for st, members in stems.items():
            if len(members) >= 2 or any(st == "-".join(x) for x in slugs):
                for m in members:
                    base_of.setdefault(m, st)
        for long, short in base_of.items():
            while short in base_of:                           # encadeia até a base final
                short = base_of[short]
            k = f"{host}/products/{long}"
            alias[k] = f"{host}/products/{short}"
    # resolve aliases encadeados
    for k in list(alias):
        seen = {k}
        while alias[k] in alias and alias[k] not in seen:
            seen.add(alias[k])
            alias[k] = alias[alias[k]]
    return {k: v for k, v in alias.items() if k in keys and k != v}


GENERIC_LAST = re.compile(r"^(adv|advertorial|adv\d*|lander|lp|landing|index|offer|page|pages|presell|pre|checkout|order|"
                          r"step\d*|v\d+|\d+|[a-c]|sale|promo|special|go|start|home|quiz|survey)([-_]?\d+)?$", re.I)


def label_from_key(key):
    host, _, path = key.partition("/")
    seg = [s for s in path.split("?")[0].split("/") if s]
    if not seg:
        return f"Página inicial ({host})"
    # último trecho genérico ("…/flexisoin/adv", "…/produto-x/lander"): o nome vem do trecho anterior
    while len(seg) > 1 and GENERIC_LAST.match(seg[-1].replace(".html", "")):
        seg = seg[:-1]
    words = seg[-1].replace(".html", "").replace("_", "-").split("-")
    words = [w.upper() if w in ACRONYMS else w for w in words if w]
    name = " ".join(words)
    return name[:1].upper() + name[1:] if name else key


def product_links(ad):
    """Links que definem DE QUAL produto é o anúncio.
    Carrossel/catálogo (DPA/DCO) com cards levando a produtos diferentes: o anúncio é atribuído ao
    produto do 1º card (o que abre o anúncio e costuma ser o título). Sem isso, um catálogo com 6
    produtos contaria 1 anúncio para cada um deles e inflaria as contagens."""
    s = ad.get("snapshot") or {}
    cards = [c.get("linkUrl") for c in s.get("cards") or [] if c.get("linkUrl")]
    if len({product_key(c) for c in cards if product_key(c)}) >= 2:
        return cards[:1]
    links = [s.get("linkUrl")] + cards
    links = [x for x in links if x]
    # link principal para a página inicial + cards de produto: vale o produto
    prod = [x for x in links if product_key(x) and "/products/" in product_key(x)]
    return prod or links


def ad_links(ad):
    s = ad.get("snapshot") or {}
    links = [s.get("linkUrl")] + [c.get("linkUrl") for c in s.get("cards") or []]
    return [x for x in links if x]


def ad_media(ad):
    s = ad.get("snapshot") or {}
    for v in (s.get("videos") or []) + (s.get("cards") or []):
        if v.get("videoHdUrl") or v.get("videoSdUrl"):
            return v.get("videoHdUrl") or v.get("videoSdUrl")
    for i in (s.get("images") or []) + (s.get("cards") or []):
        if i.get("originalImageUrl") or i.get("resizedImageUrl"):
            return i.get("originalImageUrl") or i.get("resizedImageUrl")
    return None


def cover_url(ad):
    """URL da imagem de capa: quadro do vídeo, imagem do anúncio ou do 1º card. Expira em poucos dias."""
    s = ad.get("snapshot") or {}
    for v in s.get("videos") or []:
        if v.get("videoPreviewImageUrl"):
            return v["videoPreviewImageUrl"]
    for i in s.get("images") or []:
        if i.get("resizedImageUrl") or i.get("originalImageUrl"):
            return i.get("resizedImageUrl") or i.get("originalImageUrl")
    for c in s.get("cards") or []:
        for f in ("videoPreviewImageUrl", "resizedImageUrl", "originalImageUrl"):
            if c.get(f):
                return c[f]
    return None


def slim_ad(ad):
    """Guarda só o que o monitor usa. Ficam de fora os links de mídia do Facebook (expiram em dias
    e trazem códigos longos de acesso). O criativo fica preservado pela capa salva e pelo link
    permanente da Biblioteca de Anúncios."""
    s = ad.get("snapshot") or {}
    card_fields = ("title", "body", "linkUrl", "linkDescription", "caption", "ctaText", "ctaType")
    texts = []
    for t in s.get("extraTexts") or []:
        t = t.get("text") if isinstance(t, dict) else t
        if isinstance(t, str) and t.strip():
            texts.append(t)
    snap = {k: s.get(k) for k in ("title", "caption", "ctaText", "ctaType", "displayFormat", "linkUrl",
                                 "linkDescription", "pageName", "pageLikeCount", "pageCategories")
            if s.get(k) is not None}
    snap["body"] = {"text": (s.get("body") or {}).get("text")}
    snap["cards"] = [{k: c.get(k) for k in card_fields if c.get(k) is not None} for c in s.get("cards") or []]
    if texts:
        snap["extraTexts"] = texts
    out = {k: ad.get(k) for k in ("adArchiveID", "pageID", "pageName", "isActive", "startDate", "endDate",
                                 "startDateFormatted", "endDateFormatted", "collationCount", "collationId",
                                 "publisherPlatform", "displayFormat") if ad.get(k) is not None}
    out["snapshot"] = snap
    return out


def slim_market_ad(ad):
    """Versão mínima para o mercado (milhares de anúncios por varredura): só links, botão, página e
    curtidas — o necessário para agrupar produtos e classificar as lojas."""
    s = ad.get("snapshot") or {}
    snap = {k: s.get(k) for k in ("linkUrl", "ctaType", "pageName", "pageLikeCount") if s.get(k) is not None}
    snap["cards"] = [{"linkUrl": c["linkUrl"]} for c in (s.get("cards") or [])[:10] if c.get("linkUrl")]
    out = {k: ad.get(k) for k in ("adArchiveID", "pageID", "pageName", "startDate", "collationCount")
           if ad.get(k) is not None}
    out["snapshot"] = snap
    return out


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-") or "loja"


def download_cover(url, path, max_px=320):
    """Baixa a capa e salva como miniatura JPEG (~10–30 KB). Usa Pillow se instalado."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read(8_000_000)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        from io import BytesIO
        from PIL import Image
        img = Image.open(BytesIO(data)).convert("RGB")
        img.thumbnail((max_px, max_px))
        img.save(path, "JPEG", quality=72, optimize=True)
    except ImportError:
        open(path, "wb").write(data)
    return path


def save_covers(con, store, fresh, a, max_px=320, subdir=""):
    """Baixa a capa de cada anúncio desta coleta que ainda não tem capa (na prática: os anúncios novos)."""
    if a.no_covers:
        return 0, 0
    todo = []
    for ad_id, ad in fresh.items():
        row = con.execute("SELECT cover FROM ads WHERE ad_id=? AND store_id=?", (ad_id, store["id"])).fetchone()
        url = cover_url(ad)
        if url and not (row and row["cover"] and os.path.exists(row["cover"])):
            todo.append((ad_id, url, os.path.join(a.covers_dir, subdir, slug(store["name"]), f"{ad_id}.jpg")))

    def work(item):
        ad_id, url, path = item
        try:
            return ad_id, download_cover(url, path, max_px)
        except Exception:
            return ad_id, None

    ok = 0
    with ThreadPoolExecutor(8) as ex:
        for ad_id, path in ex.map(work, todo):
            if path:
                ok += 1
                con.execute("UPDATE ads SET cover=? WHERE ad_id=? AND store_id=?", (path, ad_id, store["id"]))
    return ok, len(todo) - ok


def slim_stored(con):
    """Enxuga anúncios já guardados (bancos criados antes do formato enxuto)."""
    rows = con.execute("SELECT ad_id, store_id, data_json FROM ads WHERE data_json LIKE '%fbcdn%' "
                       "OR media_url IS NOT NULL").fetchall()
    for r in rows:
        con.execute("UPDATE ads SET data_json=?, media_url=NULL WHERE ad_id=? AND store_id=?",
                    (json.dumps(slim_ad(json.loads(r["data_json"] or "{}")), ensure_ascii=False),
                     r["ad_id"], r["store_id"]))
    return len(rows)


def first_real(*vals):
    for v in vals:
        if isinstance(v, str) and v.strip() and "{{" not in v:
            return v.strip()
    return None


def ts_of(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def days_between(a_ts, b_ts):
    if not a_ts or not b_ts:
        return None
    return max(0, int((b_ts - a_ts) // 86400))


def get_store(con, name):
    row = con.execute("SELECT * FROM stores WHERE lower(name)=lower(?)", (name,)).fetchone()
    if not row:
        sys.exit(f"Loja '{name}' não cadastrada. Use: monitor.py list")
    return row


SORT_API = {"impressions": "total_impressions", "recent": "relevancy_monthly_grouped"}


def fetch_target(kind, value, country, a, max_ads=None, exact=False):
    """kind: 'page' (ID da página), 'keyword' (termo/domínio) ou 'url' (link da Ad Library).
    Retorna (anúncios normalizados, total informado, capped)."""
    max_ads = a.max_ads if max_ads is None else max_ads
    if get_source(a) == "scrapecreators":
        if kind == "url":
            q = parse_qs(urlparse(value).query)
            c = (q.get("country") or [country])[0]
            if q.get("view_all_page_id"):
                return fetch_target("page", q["view_all_page_id"][0], c, a, max_ads)
            if q.get("q"):
                return fetch_target("keyword", q["q"][0], c, a, max_ads)
            raise RuntimeError(f"URL sem view_all_page_id nem q (não dá para usar na API): {value}")
        print(f"  [api] {kind}: {value} ({country})", file=sys.stderr)
        if kind == "page":
            raw, total, capped = sc().company_ads(value, country=country, sort_by=SORT_API.get(a.sort), max_ads=max_ads)
        else:
            raw, total, capped = sc().search_ads(value, country=country, sort_by=SORT_API.get(a.sort),
                                                 exact=exact, max_ads=max_ads)
        label = f"scrapecreators:{kind}:{value}:{country}"
    else:
        url = value if kind == "url" else build_url(
            page_id=value if kind == "page" else None, keyword=value if kind == "keyword" else None,
            country=country, status="active", sort=a.sort, exact=exact)
        raw, total = scrape_ads.scrape(url, max_ads, False, a.headful, a.max_idle, a.chromium_path)
        capped = bool(max_ads) and len(raw) >= max_ads
        label = url
    seen, out = set(), []
    for r in raw:
        if r.get("ad_archive_id") and r["ad_archive_id"] not in seen:
            seen.add(r["ad_archive_id"])
            out.append(scrape_ads.normalize(r, label))
    return out, total, capped


# ---------------- resolve / add / list / remove ----------------

def resolve(query, country, a):
    """Busca a marca/site por palavra-chave e ranqueia as páginas que anunciam para o domínio."""
    domain = store_domain(query) if "." in query else None
    pages = {}
    ads, _, _ = fetch_target("keyword", domain or query, country, a, max_ads=a.resolve_ads)
    for ad in ads:
        pid = ad.get("pageID")
        p = pages.setdefault(pid, {"page_id": pid, "page_name": ad.get("pageName"), "ads": 0, "ads_to_domain": 0})
        p["ads"] += 1
        if domain and links_to([product_key(u) or "" for u in ad_links(ad)], domain):
            p["ads_to_domain"] += 1
    return sorted(pages.values(), key=lambda p: (p["ads_to_domain"], p["ads"]), reverse=True), domain


def cmd_resolve(con, a):
    cands, domain = resolve(a.query, a.country, a)
    if not cands:
        print("Nenhuma página encontrada.")
    for c in cands[:15]:
        extra = f" | {c['ads_to_domain']} levam para {domain}" if domain else ""
        print(f"{c['page_id']}  {c['page_name']}  ({c['ads']} anúncios{extra})")


def cmd_add(con, a):
    page_ids, urls, domains = list(a.page_id), list(a.url), [store_domain(d) for d in a.site]
    if not (page_ids or urls or domains):
        sys.exit("Informe --page-id, --url ou --site")
    if domains and a.find_pages:
        for d in domains:
            print(f"Procurando páginas que anunciam {d}...", file=sys.stderr)
            cands, _ = resolve(d, a.country, a)
            hits = [c for c in cands if c["ads_to_domain"] > 0]
            for c in hits:
                print(f"  + {c['page_name']} ({c['page_id']}): {c['ads_to_domain']} anúncios para {d}", file=sys.stderr)
            page_ids += [c["page_id"] for c in hits]
    old = con.execute("SELECT * FROM stores WHERE lower(name)=lower(?)", (a.name,)).fetchone()
    if old:  # mescla
        page_ids = list(dict.fromkeys(json.loads(old["page_ids"]) + page_ids))
        urls = list(dict.fromkeys(json.loads(old["urls"]) + urls))
        domains = list(dict.fromkeys(json.loads(old["domains"]) + domains))
        con.execute("UPDATE stores SET page_ids=?, urls=?, domains=?, country=? WHERE id=?",
                    (json.dumps(page_ids), json.dumps(urls), json.dumps(domains), a.country, old["id"]))
    else:
        con.execute("INSERT INTO stores(name,page_ids,urls,domains,country,created_at) VALUES(?,?,?,?,?,?)",
                    (a.name, json.dumps(page_ids), json.dumps(urls), json.dumps(domains), a.country,
                     datetime.now(timezone.utc).isoformat()))
    con.commit()
    print(f"Loja '{a.name}' salva: páginas={page_ids} urls={len(urls)} sites={domains} país={a.country}")


DEFAULT_SEGMENT = {"id": "geral", "nome": "Geral", "paises": []}


def segments(con):
    """Segmentos na ordem do lojas.json. Lojas sem segmento caem no primeiro."""
    segs = [{"id": r["id"], "nome": r["name"], "paises": json.loads(r["countries"] or "[]")}
            for r in con.execute("SELECT * FROM segments ORDER BY ord")]
    return segs or [DEFAULT_SEGMENT]


def store_segment(st, segs):
    ids = [x["id"] for x in segs]
    return st["segment"] if st["segment"] in ids else ids[0]


def stores_of(con, seg_id, segs=None):
    segs = segs or segments(con)
    return [st for st in con.execute("SELECT * FROM stores WHERE coalesce(active,1)=1 ORDER BY name").fetchall()
            if store_segment(st, segs) == seg_id]


def read_lojas(path):
    """lojas.json em dois formatos: lista simples de lojas (um segmento só) ou
    {"segmentos": [{"id", "nome", "paises", "lojas": [...]}, ...]}."""
    raw = json.load(open(path, encoding="utf-8"))
    if isinstance(raw, list):
        return [dict(DEFAULT_SEGMENT, lojas=raw)]
    segs = raw.get("segmentos") or raw.get("segments") or []
    for i, sg in enumerate(segs):
        sg.setdefault("id", slug(sg.get("nome") or f"segmento-{i + 1}"))
        sg.setdefault("nome", sg["id"])
        sg["paises"] = [c.upper() for c in sg.get("paises") or []]
        sg["lojas"] = sg.get("lojas") or []
    return segs


def cmd_sync(con, a):
    """Cadastra/atualiza as lojas de um arquivo JSON (útil em automações, ex.: GitHub Actions).
    Formato: [{"nome": "Loja X", "site": "m.lojax.com", "pais": "US"}, ...]
    Também aceita "page_ids": [...] e "urls": [...]. Lojas fora do arquivo não são apagadas.
    Com segmentos: {"segmentos": [{"id": "europa", "nome": "Europa 🇪🇺", "paises": [...], "lojas": [...]}]}"""
    segs = read_lojas(a.file)
    names = [(l.get("nome") or l.get("name") or "").strip().lower() for sg in segs for l in sg["lojas"]]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        sys.exit(f"Nomes repetidos no {a.file}: {dup}. Cada loja/palavra-chave precisa de um nome único, "
                 "mesmo em segmentos diferentes (ex.: \"Free shipping EUA\" e \"Free shipping Brasil\").")
    con.execute("DELETE FROM segments")
    for i, sg in enumerate(segs):
        con.execute("INSERT INTO segments VALUES(?,?,?,?)", (sg["id"], sg["nome"], json.dumps(sg["paises"]), i))
    lojas = [dict(l, _seg=sg["id"], _paises=sg["paises"]) for sg in segs for l in sg["lojas"]]
    for l in lojas:
        name = l.get("nome") or l.get("name")
        sites = l.get("site") or l.get("sites") or []
        sites = [sites] if isinstance(sites, str) else sites
        domains = [store_domain(d) for d in sites]
        page_ids = [str(x) for x in l.get("page_ids") or []]
        urls = l.get("urls") or []
        kws = l.get("palavra_chave") or l.get("palavras_chave") or l.get("keyword") or l.get("keywords") or []
        kws = [kws] if isinstance(kws, str) else kws
        exact = int(bool(l.get("frase_exata") or l.get("exact")))
        country = (l.get("pais") or l.get("country") or (l["_paises"][0] if len(l["_paises"]) == 1 else "US")).upper()
        old = con.execute("SELECT * FROM stores WHERE lower(name)=lower(?)", (name,)).fetchone()
        if old:
            con.execute("UPDATE stores SET page_ids=?, urls=?, domains=?, country=?, keywords=?, exact=?, segment=?, "
                        "active=1 WHERE id=?", (json.dumps(page_ids), json.dumps(urls), json.dumps(domains), country,
                                       json.dumps(kws), exact, l["_seg"], old["id"]))
        else:
            con.execute("INSERT INTO stores(name,page_ids,urls,domains,country,created_at,keywords,exact,segment) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (name, json.dumps(page_ids), json.dumps(urls), json.dumps(domains), country,
                         datetime.now(timezone.utc).isoformat(), json.dumps(kws), exact, l["_seg"]))
        what = f"palavras-chave={kws}{' (frase exata)' if exact else ''}" if kws else f"sites={domains} páginas={page_ids}"
        print(f"  [{l['_seg']}] {name}: {what} país={country}", file=sys.stderr)
    con.commit()
    known = {(l.get("nome") or l.get("name")).lower() for l in lojas}
    gone = [r for r in con.execute("SELECT id, name FROM stores WHERE coalesce(active,1)=1") if r["name"].lower() not in known]
    for r in gone:     # saiu do arquivo: para de coletar e some da planilha, mas o histórico continua no banco
        con.execute("UPDATE stores SET active=0 WHERE id=?", (r["id"],))
    con.commit()
    if gone:
        print(f"  Fora do {a.file} (coleta pausada, histórico mantido): {[r['name'] for r in gone]}", file=sys.stderr)


def rekey_store(con, store_id):
    """Recalcula anúncio→produto de todo o histórico com as regras atuais de agrupamento,
    a partir dos links originais guardados em ads.data_json. Seguro rodar sempre."""
    ad_links_of = {}
    for r in con.execute("SELECT ad_id, data_json FROM ads WHERE store_id=?", (store_id,)):
        ad_links_of[r["ad_id"]] = product_links(json.loads(r["data_json"] or "{}"))
    keys = {k for links in ad_links_of.values() for k in map(product_key, links) if k}
    alias = canonical_keys(keys, [])
    old_first = {r["product_key"]: (r["first_seen"], r["last_seen"], r["url"]) for r in
                 con.execute("SELECT * FROM products WHERE store_id=?", (store_id,))}
    seen = {}
    for r in con.execute("""SELECT ap.ad_id, min(a.first_seen) f, max(a.last_seen) l FROM ad_products ap
                            JOIN ads a ON a.ad_id=ap.ad_id AND a.store_id=ap.store_id
                            WHERE ap.store_id=? GROUP BY ap.ad_id""", (store_id,)):
        seen[r["ad_id"]] = (r["f"], r["l"])
    con.execute("DELETE FROM ad_products WHERE store_id=?", (store_id,))
    con.execute("DELETE FROM products WHERE store_id=?", (store_id,))
    for ad_id, links in ad_links_of.items():
        f, l = seen.get(ad_id) or (None, None)
        for link in links:
            k = product_key(link)
            if not k:
                continue
            k = alias.get(k, k)
            con.execute("INSERT OR IGNORE INTO ad_products VALUES(?,?,?)", (store_id, ad_id, k))
            con.execute("INSERT OR IGNORE INTO products(store_id, product_key, name, url, first_seen, last_seen) "
                        "VALUES(?,?,?,?,?,?)", (store_id, k, None, link, f, l))
            con.execute("""UPDATE products SET first_seen=min(coalesce(first_seen, ?), coalesce(?, first_seen)),
                           last_seen=max(coalesce(last_seen, ?), coalesce(?, last_seen))
                           WHERE store_id=? AND product_key=?""", (f, f, l, l, store_id, k))
    return len(keys), len({alias.get(k, k) for k in keys})


def cmd_rekey(con, a):
    stores = [get_store(con, n) for n in a.store] if a.store else con.execute("SELECT * FROM stores").fetchall()
    for st in stores:
        n_links, n_prod = rekey_store(con, st["id"])
        print(f"  {st['name']}: {n_links} links -> {n_prod} produtos", file=sys.stderr)
    con.commit()


def cmd_list(con, a):
    rows = con.execute("""SELECT s.*, (SELECT max(run_at) FROM runs r WHERE r.store_id=s.id) last_run,
                          (SELECT n_ads FROM runs r WHERE r.store_id=s.id ORDER BY id DESC LIMIT 1) last_n
                          FROM stores s ORDER BY name""").fetchall()
    if not rows:
        print("Nenhuma loja cadastrada.")
    for r in rows:
        kws = json.loads(r["keywords"] or "[]")
        print(f"- {r['name']} | " + (f"palavras-chave {kws} | " if kws else "") +
              f"páginas {json.loads(r['page_ids'])} | sites {json.loads(r['domains'])} | "
              f"urls {len(json.loads(r['urls']))} | {r['country']} | última coleta: {r['last_run'] or '—'} "
              f"({r['last_n'] if r['last_n'] is not None else '—'} anúncios)")


def cmd_remove(con, a):
    s = get_store(con, a.name)
    for t in ("ads", "ad_products", "products"):
        con.execute(f"DELETE FROM {t} WHERE store_id=?", (s["id"],))
    con.execute("DELETE FROM sightings WHERE run_id IN (SELECT id FROM runs WHERE store_id=?)", (s["id"],))
    con.execute("DELETE FROM runs WHERE store_id=?", (s["id"],))
    con.execute("DELETE FROM stores WHERE id=?", (s["id"],))
    con.commit()
    print(f"Loja '{a.name}' removida.")


# ---------------- run ----------------

def collect(store, a, max_ads=None):
    page_ids, urls, domains = (json.loads(store[k]) for k in ("page_ids", "urls", "domains"))
    # Domínio: busca o domínio na Ad Library e fica só com anúncios que levam para ele
    # (pega todas as páginas que anunciam a loja). Páginas/URLs: todos os anúncios delas.
    keywords = json.loads(store["keywords"] or "[]")
    exact = bool(store["exact"])
    targets = [("keyword", d, d, False) for d in domains]
    targets += [("keyword", k, None, exact) for k in keywords]          # palavra-chave: qualquer anunciante
    targets += [("page", p, None, False) for p in page_ids] + [("url", u, None, False) for u in urls]
    ads, total, ok, capped = {}, 0, True, False
    for kind, value, dom, ex in targets:
        try:
            found, t, cap = fetch_target(kind, value, store["country"], a, max_ads=max_ads, exact=ex)
        except Exception as e:  # um alvo com erro não derruba a loja inteira
            print(f"  ERRO em {value}: {e}", file=sys.stderr)
            ok = False
            continue
        total += t or 0
        capped = capped or cap
        for ad in found:
            every = [k for k in map(product_key, ad_links(ad)) if k]        # filtro: qualquer link do anúncio
            if dom and not links_to(every, dom):
                continue
            keys = list(dict.fromkeys(k for k in map(product_key, product_links(ad)) if k))
            if dom:   # loja monitorada: o produto tem de ser dela
                keys = [k for k in keys if links_to([k], dom)] or [k for k in every if links_to([k], dom)][:1]
            if ad.get("isActive") is False:
                continue
            ads[ad["adArchiveID"]] = (ad, keys)
    return ads, total, ok, capped


MARKET_COVERS = None      # mercado: capa de todos os produtos (anúncio mais bem colocado de cada um); um número limita
MARKET_COVERS_DIR = os.path.join("criativos", "mercado")   # no GitHub fica no ramo capas-mercado (sem histórico)


def run_store(con, st, a, now, max_ads=None, market=False):
    """Coleta uma loja/palavra-chave/busca de mercado e grava anúncios, ranking e produtos."""
    print(f"== {st['name']} ==", file=sys.stderr)
    max_ads = a.max_ads if max_ads is None else max_ads
    ads, total, ok, capped = collect(st, a, max_ads)
    prev = con.execute("SELECT * FROM runs WHERE store_id=? AND status='ok' ORDER BY id DESC LIMIT 1",
                       (st["id"],)).fetchone()
    # 0 anúncios sem erro: suspeito se antes havia anúncios ou (no mercado) se é a 1ª vez da busca
    suspicious = not ads and ((prev and prev["n_ads"] > 0) or (market and not prev))
    # erro da API sem nenhum anúncio: 'error' (não conta como coleta; o disparo reserva tenta de novo)
    status = "error" if not ok and not ads else ("ok" if ok and not suspicious else ("empty" if suspicious else "partial"))
    cur = con.execute("INSERT INTO runs(store_id, run_at, n_ads, total_reported, status, capped, max_ads) "
                      "VALUES(?,?,?,?,?,?,?)", (st["id"], now, len(ads), total, status, int(capped), max_ads or None))
    if capped:
        print(f"  limite de {max_ads} anúncios por busca atingido (a Ad Library indica ~{total}). "
              "Anúncios fora do limite não serão marcados como pausados.", file=sys.stderr)
    run_id = cur.lastrowid
    if status == "error":
        print("  ERRO: nenhum anúncio coletado (falha da API); coleta marcada como 'error' e será tentada de novo.",
              file=sys.stderr)
        con.commit()
        return
    if suspicious:
        print("  AVISO: 0 anúncios, mas a coleta anterior tinha anúncios. Provável bloqueio; "
              "coleta marcada como 'empty' e ignorada nos relatórios.", file=sys.stderr)
        con.commit()
        return

    seen_products = set()
    known = [r["product_key"] for r in
             con.execute("SELECT product_key FROM products WHERE store_id=?", (st["id"],))]
    alias = canonical_keys({k for _, ks in ads.values() for k in ks}, known)
    for pos, (ad_id, (ad, keys)) in enumerate(ads.items(), 1):  # ordem da API = ranking de impressões
        s = ad.get("snapshot") or {}
        cards = s.get("cards") or [{}]
        title = first_real(s.get("title"), cards[0].get("title"))
        body = first_real((s.get("body") or {}).get("text"), cards[0].get("body"))
        if market:      # mercado: texto curto e JSON mínimo (milhares de anúncios por varredura)
            title, body = (title or "")[:140] or None, (body or "")[:300] or None
        row = (ad.get("pageID"), ad.get("pageName"), ad.get("startDate"), ad.get("endDate"),
               s.get("displayFormat"), title, body,
               s.get("ctaText") or cards[0].get("ctaText"),
               next(iter(ad_links(ad)), None), ",".join(ad.get("publisherPlatform") or []),
               None, ad.get("collationCount"),
               json.dumps(slim_market_ad(ad) if market else slim_ad(ad), ensure_ascii=False))
        exists = con.execute("SELECT 1 FROM ads WHERE ad_id=? AND store_id=?", (ad_id, st["id"])).fetchone()
        if exists:
            con.execute("""UPDATE ads SET page_id=?, page_name=?, start_date=?, end_date=?, format=?, title=?,
                           body=?, cta=?, link_url=?, platforms=?, media_url=?, collation_count=?, data_json=?,
                           last_seen=?, is_active=1 WHERE ad_id=? AND store_id=?""",
                        row + (now, ad_id, st["id"]))
        else:
            con.execute("""INSERT INTO ads(page_id, page_name, start_date, end_date, format, title, body, cta,
                           link_url, platforms, media_url, collation_count, data_json, ad_id, store_id,
                           first_seen, last_seen, is_active) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
                        row + (ad_id, st["id"], now, now))
        con.execute("INSERT OR REPLACE INTO sightings(run_id, ad_id, collation_count, rank) VALUES(?,?,?,?)",
                    (run_id, ad_id, ad.get("collationCount"), pos))
        for link in product_links(ad):
            k = product_key(link)
            if not k:
                continue
            k = alias.get(k, k)
            con.execute("INSERT OR IGNORE INTO ad_products VALUES(?,?,?)", (st["id"], ad_id, k))
            con.execute("INSERT OR IGNORE INTO products(store_id, product_key, name, url, first_seen, last_seen) "
                        "VALUES(?,?,?,?,?,?)", (st["id"], k, None, link, now, now))
            con.execute("UPDATE products SET last_seen=? WHERE store_id=? AND product_key=?", (now, st["id"], k))
            seen_products.add(k)
    # anúncios que estavam ativos e sumiram nesta coleta = pausados
    if status == "ok" and ads and not capped:
        con.execute(f"""UPDATE ads SET is_active=0 WHERE store_id=? AND is_active=1
                        AND ad_id NOT IN ({','.join('?' * len(ads))})""", (st["id"], *ads.keys()))
    if market:      # mercado: uma capa por produto (anúncio mais bem colocado de cada um)
        per = defaultdict(list)
        for i, (ad, keys) in ads.items():
            if keys:
                per[keys[0]].append(i)
        top = sorted(per.values(), key=len, reverse=True)[:MARKET_COVERS]
        fresh = {ids[0]: ads[ids[0]][0] for ids in top}
        got, failed = save_covers(con, st, fresh, a, max_px=200, subdir="mercado")
    else:
        got, failed = save_covers(con, st, {i: ad for i, (ad, _) in ads.items()}, a)
    if got or failed:
        print(f"  capas salvas: {got}" + (f" (falharam: {failed})" if failed else ""), file=sys.stderr)
    con.commit()
    print(f"  {len(ads)} anúncios ativos, {len(seen_products)} produtos/páginas de destino "
          f"(total informado pela Ad Library: {total}) [{status}]", file=sys.stderr)


def cmd_run(con, a):
    stores = [get_store(con, n) for n in a.store] if a.store else \
        con.execute("SELECT * FROM stores WHERE coalesce(active,1)=1").fetchall()
    if a.segment:
        segs = segments(con)
        stores = [st for st in stores if store_segment(st, segs) in a.segment]
    if not stores:
        sys.exit("Nenhuma loja cadastrada. Use: monitor.py add ...")
    now = a.as_of or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if a.skip_today:   # disparo reserva: não coleta de novo o que já foi coletado hoje (não gasta créditos)
        def done_today(st):
            if con.execute("SELECT 1 FROM runs WHERE store_id=? AND substr(run_at,1,10)=? AND status IN ('ok','partial')",
                           (st["id"], now[:10])).fetchone():
                return True
            # loja vazia desde um dia anterior (anúncios derrubados): 1 tentativa por dia basta
            es = empty_since(con, st["id"])
            return bool(es and es < now[:10] and con.execute(
                "SELECT 1 FROM runs WHERE store_id=? AND substr(run_at,1,10)=? AND status='empty'", (st["id"], now[:10])).fetchone())
        done = [st for st in stores if done_today(st)]
        if done:
            print(f"Já coletadas hoje (puladas): {[st['name'] for st in done]}", file=sys.stderr)
        stores = [st for st in stores if st not in done]
        if not stores:
            print("Tudo já foi coletado hoje; nada a fazer.", file=sys.stderr)
            return
    for st in stores:
        run_store(con, st, a, now)
    n = slim_stored(con)
    if n:
        print(f"Formato enxuto aplicado a {n} anúncios já guardados.", file=sys.stderr)
    con.commit()
    if _SC is not None:
        print(f"Créditos ScrapeCreators usados nesta coleta: {_SC.credits_used} · restantes: "
              f"{_SC.credits_remaining}", file=sys.stderr)


# ---------------- mercado (varredura de nichos por segmento) ----------------

def market_searches(cfg, segs):
    """Buscas do mercado.json: (segmento × nicho × país). A base comum vale para os segmentos com
    "usar_base": true; cada segmento soma seus nichos próprios."""
    base = cfg.get("base") or []
    out, missing = [], []
    for sg in segs:
        sc = (cfg.get("segmentos") or {}).get(sg["id"])
        if not sc:
            continue
        niches = [(n, True) for n in (base if sc.get("usar_base", True) else [])] + \
                 [(n, False) for n in sc.get("nichos") or []]
        no_base = set(sc.get("paises_sem_base") or [])   # países com lista própria: a base não vale para eles
        for i, (n, is_base) in enumerate(niches):
            for cc in sg["paises"] or []:
                if is_base and cc in no_base:
                    continue
                if not is_base and cc not in (n.get("termos") or {}):
                    continue      # nicho próprio sem termo para este país: não é busca dele
                term = (n.get("termos") or {}).get(cc)
                if not term:
                    missing.append(f"{sg['id']}/{n['nome']}/{cc}")
                    continue
                out.append({"seg": sg["id"], "niche": n["nome"], "cc": cc, "term": term.strip(), "base": is_base,
                            "ord": i, "name": f"{sg['id']}|{slug(n['nome'])}|{cc}|{slug(term)}"})
    if missing:
        print(f"  Sem termo para o país (busca pulada): {missing}", file=sys.stderr)
    return out


def market_last_sweep(mcon, seg_id):
    # conta também buscas que saíram da lista: trocar os termos de um segmento não antecipa a varredura
    r = mcon.execute("""SELECT max(r.run_at) d FROM runs r JOIN stores s ON s.id=r.store_id
                        WHERE s.segment=? AND s.market=1 AND r.status IN ('ok','partial')""", (seg_id,)).fetchone()
    return r["d"] if r else None


def empty_since(con, store_id):
    """Data (AAAA-MM-DD) desde quando a loja só volta vazia (provável anúncios/páginas derrubados), ou None."""
    last = con.execute("SELECT status FROM runs WHERE store_id=? ORDER BY id DESC LIMIT 1", (store_id,)).fetchone()
    if not last or last["status"] != "empty":
        return None
    ok = con.execute("SELECT max(id) FROM runs WHERE store_id=? AND status IN ('ok','partial')", (store_id,)).fetchone()[0]
    r = con.execute("SELECT min(run_at) FROM runs WHERE store_id=? AND status='empty' AND id>?", (store_id, ok or 0)).fetchone()[0]
    return r[:10] if r else None


def market_failed(mcon, seg_id, since):
    """Buscas ativas do segmento cuja última tentativa desde `since` falhou ('error') ou voltou
    vazia de forma suspeita ('empty'), sem nenhuma coleta boa depois disso."""
    out = []
    for st in mcon.execute("SELECT * FROM stores WHERE segment=? AND market=1 AND coalesce(active,1)=1 "
                           "ORDER BY mord, country", (seg_id,)).fetchall():
        r = mcon.execute("SELECT status FROM runs WHERE store_id=? AND run_at>=? ORDER BY id DESC LIMIT 1",
                         (st["id"], since)).fetchone()
        if r and r["status"] in ("error", "empty"):
            out.append(st)
    return out


def prune_market(mcon, keep_days):
    """Mantém só as varreduras dos últimos `keep_days` dias (o banco do mercado cresce rápido)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old = [r["id"] for r in mcon.execute("SELECT id FROM runs WHERE run_at < ?", (cutoff,))]
    if not old:
        return 0
    q = ",".join("?" * len(old))
    mcon.execute(f"DELETE FROM sightings WHERE run_id IN ({q})", old)
    mcon.execute(f"DELETE FROM runs WHERE id IN ({q})", old)
    gone = mcon.execute("""SELECT ad_id, store_id, cover FROM ads a WHERE NOT EXISTS (
                             SELECT 1 FROM sightings s JOIN runs r ON r.id=s.run_id
                             WHERE s.ad_id=a.ad_id AND r.store_id=a.store_id)""").fetchall()
    for g in gone:
        if g["cover"] and os.path.exists(g["cover"]):
            os.remove(g["cover"])
        mcon.execute("DELETE FROM ads WHERE ad_id=? AND store_id=?", (g["ad_id"], g["store_id"]))
    mcon.execute("""DELETE FROM ad_products WHERE NOT EXISTS (
                      SELECT 1 FROM ads a WHERE a.ad_id=ad_products.ad_id AND a.store_id=ad_products.store_id)""")
    mcon.execute("""DELETE FROM products WHERE NOT EXISTS (
                      SELECT 1 FROM ad_products ap WHERE ap.store_id=products.store_id
                      AND ap.product_key=products.product_key)""")
    mcon.commit()
    return len(old)


DIAS_SEMANA = ["segunda", "terca", "quarta", "quinta", "sexta", "sabado", "domingo"]
NOME_DIA = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"]


def sweep_weekday(cfg_value):
    """'segunda'/'segunda-feira'/'terça'... → 0..6 (segunda = 0)."""
    t = re.sub(r"[^a-z]", "", (cfg_value or "segunda").lower().replace("ç", "c").replace("á", "a").split("-")[0])
    if t not in DIAS_SEMANA:
        sys.exit(f"dia_semana inválido no mercado.json: {cfg_value!r}. Use: {', '.join(DIAS_SEMANA)}")
    return DIAS_SEMANA.index(t)


def next_sweep(today, wd, swept_today):
    """Próxima data de varredura automática (dia fixo da semana)."""
    d = (wd - today.weekday()) % 7
    if d == 0 and swept_today:
        d = 7
    return today + timedelta(days=d)


def cmd_mercado(con, a):
    """Varredura de mercado: cada nicho do mercado.json é buscado como palavra-chave em cada país do
    segmento. Roda toda semana no `dia_semana` (padrão: segunda), todos os nichos juntos.
    Nicho sem nenhuma coleta usa `amostra_primeira_vez` (150); os demais usam `amostra` (100).
    Guarda tudo em dados/mercado.db (separado do monitor diário)."""
    cfg = json.load(open(a.file, encoding="utf-8"))
    first, normal = int(cfg.get("amostra_primeira_vez", 150)), int(cfg.get("amostra", 100))
    wd = sweep_weekday(cfg.get("dia_semana"))
    segs = segments(con)
    mcon = db_open(a.data_dir, "mercado.db")
    searches = market_searches(cfg, segs)
    names = set()
    for x in searches:
        names.add(x["name"])
        old = mcon.execute("SELECT id FROM stores WHERE name=?", (x["name"],)).fetchone()
        vals = (json.dumps([x["term"]]), x["cc"], x["seg"], x["niche"], int(x["base"]), x["ord"])
        if old:
            mcon.execute("UPDATE stores SET keywords=?, country=?, segment=?, niche=?, mbase=?, mord=?, active=1, "
                         "market=1 WHERE id=?", vals + (old["id"],))
        else:
            mcon.execute("INSERT INTO stores(name, keywords, country, segment, niche, mbase, mord, market, active, "
                         "created_at, domains, page_ids, urls, exact) VALUES(?,?,?,?,?,?,?,1,1,?,'[]','[]','[]',0)",
                         (x["name"],) + vals + (datetime.now(timezone.utc).isoformat(),))
    for r in mcon.execute("SELECT id, name FROM stores WHERE coalesce(active,1)=1").fetchall():
        if r["name"] not in names:          # nicho/termo removido: para de varrer (histórico fica até expirar)
            mcon.execute("UPDATE stores SET active=0 WHERE id=?", (r["id"],))
    for k, v in (("amostra_primeira_vez", first), ("amostra", normal), ("dia_semana", wd),
                 ("manter_dias", a.keep_days)):
        mcon.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, str(v)))
    mcon.commit()
    seg_ids = list(dict.fromkeys(x["seg"] for x in searches))
    print(f"Mercado: {len(searches)} buscas em {len(seg_ids)} segmentos ({', '.join(seg_ids)})", file=sys.stderr)
    if a.sync_only:
        return
    today = datetime.fromisoformat(a.as_of[:10]).date() if a.as_of else datetime.now(timezone.utc).date()
    only = None        # "--now fixora:woodworking tools" → só as buscas daquele segmento cujo termo contém o texto
    if a.now and ":" in a.now:
        a.now, only = (x.strip() for x in a.now.split(":", 1))
        if "|" not in only:    # nome completo da busca (botão da planilha) ou só o termo
            only = re.sub(r"[^a-z0-9]+", "-", only.lower()).strip("-")
    if a.now:
        targets = seg_ids if a.now == "todos" else [a.now]
        bad = [t for t in targets if t not in seg_ids]
        if bad:
            sys.exit(f"Segmento sem nichos no {a.file}: {bad}. Segmentos com nichos: {seg_ids}")
    retry = {}         # segmento → buscas da última varredura (até ontem) que falharam: os disparos reserva repetem só elas
    if not a.now:
        targets = []
        print(f"  Varredura automática: toda {NOME_DIA[wd]} · hoje é {NOME_DIA[today.weekday()]}", file=sys.stderr)
        for sid in seg_ids:
            last = market_last_sweep(mcon, sid)
            done_today = bool(last) and last[:10] == today.isoformat()
            due = today.weekday() == wd and not done_today
            print(f"  {sid}: última varredura {last[:10] if last else '—'} → "
                  f"{'VARRER' if due else 'próxima em ' + next_sweep(today, wd, done_today).isoformat()}", file=sys.stderr)
            if due:
                targets.append(sid)
            elif last and (today - datetime.fromisoformat(last[:10]).date()).days <= 1:
                failed = market_failed(mcon, sid, last[:10])
                if failed:
                    retry[sid] = failed
                    targets.append(sid)
                    print(f"    {len(failed)} busca(s) da última varredura falharam: repetir só elas "
                          f"({', '.join(json.loads(st['keywords'])[0] for st in failed)})", file=sys.stderr)
    if a.check:        # só informa (para o workflow decidir se roda a etapa de varredura)
        print(f"Varredura pendente: {targets or 'nenhuma'}", file=sys.stderr)
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write(f"due={'true' if targets else 'false'}\n")
                # só repetição de buscas que falharam: o workflow não reconsulta o total das lojas candidatas
                f.write(f"retry_only={'true' if targets and all(s in retry for s in targets) else 'false'}\n")
        return
    if not targets:
        print("Nenhum segmento com varredura de mercado pendente.", file=sys.stderr)
        return
    now = a.as_of or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    done_plans = []
    for sid in targets:
        sts = mcon.execute("SELECT * FROM stores WHERE segment=? AND market=1 AND coalesce(active,1)=1 "
                           "ORDER BY mord, country", (sid,)).fetchall()
        if sid in retry:
            sts = retry[sid]
        elif only:
            if "|" in only:    # um ou mais nomes completos, separados por ";"
                names = {x.strip() for x in only.split(";") if x.strip()}
                sts = [st for st in sts if st["name"] in names]
            else:
                exact = [st for st in sts if st["name"].split("|")[-1] == only]
                sts = exact or [st for st in sts if only in st["name"].split("|")[-1]]
            if not sts:
                sys.exit(f"Nenhuma busca de {sid} com o termo '{only}'.")
        plan = [(st, normal if mcon.execute("SELECT 1 FROM runs WHERE store_id=? AND status IN ('ok','partial') AND n_ads > 0",
                                            (st["id"],)).fetchone() else first) for st in sts]
        est = sum(13 if m >= 150 else (8 if m >= 100 else max(1, 1 + (m - 30 + 9) // 10)) for _, m in plan)
        print(f"== Varredura de mercado: {sid} · {len(plan)} buscas "
              f"({sum(m == first for _, m in plan)} com {first}, {sum(m != first for _, m in plan)} com {normal}) "
              f"· ~{est} créditos ==", file=sys.stderr)
        for st, m in plan:
            run_store(mcon, st, a, now, max_ads=m, market=True)
        for st, _ in plan:
            rekey_store(mcon, st["id"])
        mcon.commit()
        done_plans.append((sid, plan))
    # falha momentânea da API (sobrecarga): espera e repete uma vez só as buscas que falharam nesta execução
    def failed_now(plan):
        out = []
        for st, m in plan:
            r = mcon.execute("SELECT status FROM runs WHERE store_id=? ORDER BY id DESC LIMIT 1", (st["id"],)).fetchone()
            if r and r["status"] in ("error", "empty"):
                out.append((st, m))
        return out
    again = [(sid, st, m) for sid, plan in done_plans for st, m in failed_now(plan)]
    if again and not a.no_retry:
        print(f"== {len(again)} busca(s) falharam; nova tentativa em 2 minutos ==", file=sys.stderr)
        time.sleep(120)
        now2 = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for sid, st, m in again:
            run_store(mcon, st, a, now2, max_ads=m, market=True)
            rekey_store(mcon, st["id"])
        mcon.commit()
    left = [(sid, st) for sid, plan in done_plans for st, _ in failed_now(plan)]
    if left:
        msg = (f"Buscas sem dados nesta varredura ({len(left)}), os disparos reserva de hoje tentam de novo: " +
               ", ".join(f"{sid} {st['country']} '{json.loads(st['keywords'])[0]}'" for sid, st in left))
        print(msg, file=sys.stderr)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
                f.write(f"\n**⚠️ {msg}**\n")
    n = prune_market(mcon, a.keep_days)
    if n:
        print(f"Histórico do mercado: {n} coletas com mais de {a.keep_days} dias removidas.", file=sys.stderr)
    mcon.commit()
    mcon.execute("VACUUM")
    if _SC is not None:
        print(f"Créditos ScrapeCreators usados na varredura: {_SC.credits_used} · restantes: "
              f"{_SC.credits_remaining}", file=sys.stderr)


# ---------------- report ----------------

def product_sets(con, store_id, run_id, rep=lambda k: k, cap=None):
    """IDs dos anúncios de cada produto numa coleta; rep() junta chaves do mesmo produto.
    cap: só os `cap` primeiros do ranking (para comparar coletas com amostras de tamanhos diferentes)."""
    groups = defaultdict(set)
    for r in con.execute("""SELECT ap.product_key, s.ad_id FROM sightings s
                            JOIN ad_products ap ON ap.ad_id=s.ad_id AND ap.store_id=?
                            WHERE s.run_id=? AND (? IS NULL OR s.rank IS NULL OR s.rank <= ?)""",
                         (store_id, run_id, cap, cap)):
        groups[rep(r["product_key"])].add(r["ad_id"])
    return dict(groups)


def product_counts(con, store_id, run_id, rep=lambda k: k):
    """Anúncios distintos por produto numa coleta."""
    return {k: len(v) for k, v in product_sets(con, store_id, run_id, rep).items()}


def scale_signal(series, window=3):
    """Possível início de escala: o produto ganhou anúncios rápido nas últimas coletas.
    series = contagens por coleta (a última é a atual). Regra: nas últimas `window` coletas
    ganhou pelo menos 2 anúncios e +50% (ou surgiu do zero com 3+), tem 3+ anúncios agora
    e não caiu na última coleta. Retorna (ganho, base) ou None."""
    if len(series) < 2:
        return None
    cur, last = series[-1], series[-2]
    base = series[max(0, len(series) - 1 - window)]
    gain = cur - base
    if cur < 3 or cur < last or gain < 2:
        return None
    if base and cur < 1.5 * base:
        return None
    return gain, base


def store_state(con, st):
    """Retrato da loja: coletas, produtos (agrupados), anúncios e histórico por produto."""
    runs = con.execute("SELECT * FROM runs WHERE store_id=? AND status IN ('ok','partial') ORDER BY id",
                       (st["id"],)).fetchall()
    if not runs:
        return None
    # comparações são sempre entre dias: vale a última coleta de cada dia
    daily = list({r["run_at"][:10]: r for r in runs}.values())
    cur, prev = daily[-1], (daily[-2] if len(daily) > 1 else None)
    names = {r["product_key"]: r["name"] for r in
             con.execute("SELECT product_key, name FROM products WHERE store_id=?", (st["id"],))}
    by_name, reps = {}, {}
    merged = canonical_keys(set(names), [])                   # variações de link vistas em qualquer dia
    for k in sorted(names):
        if k in merged:
            continue
        norm = re.sub(r"[®™©]|\s+", " ", (names[k] or label_from_key(k))).strip().lower()
        # mesmo nome só junta dentro do MESMO site: numa busca por palavra-chave, lojas diferentes
        # com o mesmo produto ficam separadas aqui (e são agrupadas depois como "N lojas")
        reps[k] = by_name.setdefault((k.split("/")[0], re.sub(r"\s+", " ", norm)), k)
    rep0 = lambda k: reps.get(merged.get(k, k), merged.get(k, k))  # noqa: E731
    # palavras quebradas de propósito no mesmo site ("ph one hol der" = "phone holder")
    fz = {}

    def fz_find(k):
        while fz.get(k, k) != k:
            k = fz[k]
        return k
    by_host = defaultdict(list)
    for k in sorted({rep0(k) for k in names}):
        c = name_core(names.get(k) or label_from_key(k), k)
        if c:
            by_host[k.split("/")[0]].append((k, c))
    for items in by_host.values():
        for i, (ka, ca) in enumerate(items):
            for kb, cb in items[i + 1:]:
                if fz_find(ka) != fz_find(kb) and core_similar(ca, cb):
                    fz[fz_find(kb)] = fz_find(ka)
    # páginas de funil (/pages/…-lis-3, advertorial) do mesmo site com o MESMO texto de anúncio que um produto:
    # é o mesmo produto anunciado com landing pages diferentes. Texto que liga 2+ produtos (/products/) não junta nada.
    sig_keys = defaultdict(set)
    for r in con.execute("""SELECT ap.product_key, a.title, a.body FROM ad_products ap JOIN ads a ON a.ad_id=ap.ad_id
                            WHERE ap.store_id=?""", (st["id"],)):
        txt = re.sub(r"\s+", " ", f"{r['title'] or ''} {r['body'] or ''}").strip().lower()
        if len(txt) >= 60:
            sig_keys[(r["product_key"].split("/")[0], txt)].add(fz_find(rep0(r["product_key"])))
    for (_, _), ks in sig_keys.items():
        prods = {k for k in ks if "/products/" in k}
        if len(ks) < 2 or len(prods) > 1 or not any(FUNNEL_PATH.search("/" + k.split("/", 1)[-1]) for k in ks):
            continue
        root = fz_find(next(iter(prods)) if prods else sorted(ks)[0])
        for k in ks:
            if fz_find(k) != root:
                if "/products/" in fz_find(k) and "/products/" in root:
                    continue
                fz[fz_find(k)] = root
    rep = lambda k: fz_find(rep0(k))  # noqa: E731
    # amostras diferentes entre coletas (ex.: 150 na 1ª varredura, 100 depois): compara só o top comum
    caps = [r["max_ads"] for r in daily if "max_ads" in r.keys()]
    cap = min(caps) if len(daily) > 1 and caps and all(caps) else None
    sets = {r["id"]: product_sets(con, st["id"], r["id"], rep, cap) for r in runs}
    counts = {rid: {k: len(v) for k, v in g.items()} for rid, g in sets.items()}
    ads_by_id = {r["ad_id"]: r for r in con.execute("SELECT * FROM ads WHERE store_id=?", (st["id"],))}
    ad_keys = defaultdict(list)
    for r in con.execute("SELECT ad_id, product_key FROM ad_products WHERE store_id=?", (st["id"],)):
        if rep(r["product_key"]) not in ad_keys[r["ad_id"]]:
            ad_keys[r["ad_id"]].append(rep(r["product_key"]))
    first_run_of = {}
    for rid in sorted(counts):
        for k in counts[rid]:
            first_run_of.setdefault(k, rid)
    lim = " AND (? IS NULL OR rank IS NULL OR rank <= ?)"
    sight = {r["ad_id"]: r for r in con.execute("SELECT * FROM sightings WHERE run_id=?" + lim, (cur["id"], cap, cap))}
    prev_ads = {r["ad_id"] for r in con.execute("SELECT ad_id FROM sightings WHERE run_id=?" + lim,
                                                (prev["id"], cap, cap))} if prev else set()
    return {"runs": runs, "daily": daily, "sets": sets, "cur": cur, "prev": prev, "counts": counts, "ads": ads_by_id, "ad_keys": ad_keys,
            "first_run_of": first_run_of, "sight": sight, "prev_ads": prev_ads,
            "name": lambda k: names.get(k) or label_from_key(k), "now_ts": ts_of(cur["run_at"]),
            "run_date": {r["id"]: r["run_at"] for r in runs}}


SHORT_OK = {"in", "of", "for", "and", "the", "with", "to", "on", "car", "pro", "set", "kit", "box", "bag", "pen", "cup",
            "mat", "pad", "toy", "fan", "hat", "cap", "saw", "max", "air", "bed", "pet", "dog", "cat", "oil", "gel",
            "men", "kid", "red", "big", "mini", "rv", "atv", "utv", "x"} | ACRONYMS
GENERIC_PAGES = {"article", "listicle", "index", "home", "page", "lp", "landing", "offer", "sale", "shop", "products"}


def descriptive_slug(key):
    """O link descreve o produto? (não é código, página genérica ou uma palavra só)"""
    slug = key.split("/products/")[-1] if "/products/" in key else key.split("/", 1)[-1]
    tokens = [t for t in re.split(r"[-_/.]+", slug.lower()) if t]
    if any(len(t) >= 10 and re.search(r"\d", t) for t in tokens):          # cmq7inspk0004s561...
        return False
    words = [t for t in tokens if re.fullmatch(r"[a-z]{3,}", t) and t not in GENERIC_PAGES]
    return len(words) >= 2


def name_from_ads(ads):
    """Nome a partir do título mais comum dos anúncios (para links que não descrevem o produto)."""
    titles = [re.sub(r"\s+", " ", re.sub(r"[^\w\s&'’.,!?%$+-]", " ", (x.get("title") or ""))).strip(" .,-")
              for x in ads]
    titles = [t for t in titles if len(t) >= 6]
    if not titles:
        return None
    best = max(set(titles), key=lambda t: (titles.count(t), -len(t)))
    return best if len(best) <= 70 else best[:67].rsplit(" ", 1)[0] + "…"


def broken_words(name):
    """Quantos pedaços de palavra estranhos o nome tem ('circu it re lay' -> 3)."""
    return sum(1 for t in re.findall(r"[a-z]+", (name or "").lower()) if len(t) <= 3 and t not in SHORT_OK)


# sinais de escala além do crescimento (dados já coletados, sem custo)
DUP_MIN = 10          # 🔁 duplicações somadas dos anúncios do produto
PAGES_MIN = 3         # 📄 páginas diferentes anunciando o produto
OLD_DAYS, OLD_ADS_MIN = 30, 3   # ⏳ anúncios com 30+ dias ainda no top de impressões


def add_stats(row):
    """Calcula duplicações, páginas e anúncios antigos no top a partir dos anúncios do produto."""
    ads = row["ads"]
    pages = sorted({a["page"] for a in ads if a.get("page")})
    row["dup_total"] = sum(a["dup"] or 1 for a in ads)
    row["pages"] = pages
    row["old_ads"] = sum(1 for a in ads if (a["days"] or 0) >= OLD_DAYS)
    row["flags"] = {"dup": row["dup_total"] >= DUP_MIN, "pages": len(pages) >= PAGES_MIN,
                    "old": row["old_ads"] >= OLD_ADS_MIN}
    return row


def products_of(S):
    """Linhas da planilha 'Produtos anunciados' para uma loja."""
    cur, prev, now_ts = S["cur"], S["prev"], S["now_ts"]
    pc = S["counts"][cur["id"]]
    pp = S["counts"][prev["id"]] if prev else {}
    rows = []
    for k, n in pc.items():
        mine = [S["ads"][i] for i in S["sight"] if k in S["ad_keys"][i]]
        starts = [r["start_date"] for r in mine if r["start_date"]]
        daily = S["daily"]
        series = [S["counts"][r["id"]].get(k, 0) for r in daily]
        sig = scale_signal(series)
        ads = []
        for r in mine:
            sg = S["sight"][r["ad_id"]]
            ads.append({"id": r["ad_id"], "rank": sg["rank"], "dup": r["collation_count"] or 1,
                        "days": days_between(r["start_date"], now_ts), "page": r["page_name"],
                        "page_id": r["page_id"], "link": r["link_url"],
                        "title": (r["title"] or r["body"] or "")[:140], "format": r["format"],
                        "cover": r["cover"] if r["cover"] and os.path.exists(r["cover"]) else None,
                        "new": r["ad_id"] not in S["prev_ads"] if prev else False})
        ads.sort(key=lambda x: (x["rank"] if x["rank"] is not None else 10**6, -x["dup"]))
        with_cover = sorted((r for r in mine if r["cover"] and os.path.exists(r["cover"])),
                            key=lambda r: r["start_date"] or now_ts)
        first = S["first_run_of"].get(k)
        name = S["name"](k)
        if not descriptive_slug(k):
            name = name_from_ads(ads) or name
        rows.append({
            "key": k, "name": name, "active": n, "named_by_ad": not descriptive_slug(k),
            "delta": (n - pp.get(k, 0)) if prev else None,
            "oldest": days_between(min(starts), now_ts) if starts else None,
            "since": S["run_date"].get(first, "")[:10],
            "is_new": bool(prev) and first == cur["id"],
            "cover": with_cover[0]["cover"] if with_cover else None,
            "link": next((r["link_url"] for r in mine if r["link_url"]), None),
            "history": [{"date": r["run_at"][:10], "n": c} for r, c in zip(daily, series)],
            "hist_ids": {r["run_at"][:10]: set(S["sets"][r["id"]].get(k, ())) for r in daily},
            "scale": {"gain": sig[0], "base": sig[1]} if sig else None,
            "ads": ads})
    rows.sort(key=lambda r: -r["active"])
    return [add_stats(r) for r in rows]


# ---------- mesmo produto em lojas diferentes (buscas por palavra-chave) ----------

NAME_STOP = {"for", "with", "and", "the", "of", "a", "an", "to", "in", "on", "new", "set", "pro", "kit",
             "1", "2", "3", "4", "5", "upgraded", "premium", "original"}
_HASH = {}


def cover_hash(path):
    """Assinatura da capa: dHash de 64 bits (forma) + cores médias numa grade 4x4 (cor).
    Criativos iguais, mesmo com compressão/corte leve, batem nas duas."""
    if path in _HASH:
        return _HASH[path]
    h = None
    try:
        from PIL import Image
        img = Image.open(path).convert("RGB")
        px = list(img.convert("L").resize((9, 8)).getdata())
        v = 0
        for r in range(8):
            for c in range(8):
                v = (v << 1) | (px[r * 9 + c] > px[r * 9 + c + 1])
        if 8 <= bin(v).count("1") <= 56:        # ignora imagens "vazias" (preto, uma cor só)
            h = (v, tuple(x for rgb in img.resize((4, 4)).getdata() for x in rgb))
    except Exception:
        pass
    _HASH[path] = h
    return h


def _same_creative(x, y):
    shape = bin(x[0] ^ y[0]).count("1") <= 4
    color = sum(abs(a - b) for a, b in zip(x[1], y[1])) / len(x[1]) <= 18
    return shape and color


CORE_DROP = r"\b(saker|sakerplus|aless|new|upgraded|professional|premium|portable|the|for|with|and)\b"


def name_core(name, key):
    """Nome reduzido às letras, para reconhecer palavras quebradas de propósito
    ("Magnetic ph one hol der" = "Magnetic phone holder"). Ignora "2 in 1"/"3-in-1" e palavras de marca.
    Só vale para nomes vindos do link (nomes tirados do título do anúncio, como "FLASH SALE 67% OFF",
    ficam de fora: são ofertas, não produtos)."""
    if not name or not descriptive_slug(key):
        return None
    n = re.sub(r"\b\d+\s*-?\s*in\s*-?\s*\d+\b", " ", name.lower())
    n = re.sub(CORE_DROP, " ", n)
    n = re.sub(r"[^a-z]", "", n)
    return n if len(n) >= 10 else None


def core_similar(ca, cb):
    if not ca or not cb:
        return False
    import difflib
    m = difflib.SequenceMatcher(None, ca, cb)
    return m.real_quick_ratio() >= 0.85 and m.quick_ratio() >= 0.85 and m.ratio() >= 0.85


def core_match(a, b):
    if a.get("named_by_ad") or b.get("named_by_ad"):
        return False
    return core_similar(name_core(a["name"], a["key"]), name_core(b["name"], b["key"]))


def same_product(a, b):
    """Dois produtos de lojas diferentes são o mesmo? Criativo quase idêntico, ou nomes com 60%+ das
    palavras em comum (e pelo menos 3). Validado em dados reais: junta shawl × scarf (mesmo vídeo),
    não junta 'floor drain filter' × 'funnel with filter'."""
    ha = {h for h in (cover_hash(x["cover"]) for x in a["ads"] if x["cover"]) if h is not None}
    hb = {h for h in (cover_hash(x["cover"]) for x in b["ads"] if x["cover"]) if h is not None}
    if any(_same_creative(x, y) for x in ha for y in hb):
        return True
    ta = {t for t in a["key"].split("/products/")[-1].split("-") if t and t not in NAME_STOP}
    tb = {t for t in b["key"].split("/products/")[-1].split("-") if t and t not in NAME_STOP}
    inter = ta & tb
    if len(inter) >= 3 and len(inter) / len(ta | tb) >= 0.6:
        return True
    return core_match(a, b)


TRACKING = re.compile(r"^(utm_.*|fbclid|gclid|ttclid|msclkid|campaign_id|adset_id|ad_id|placement|site_source_name)$", re.I)


def clean_url(u):
    """Tira parâmetros de rastreamento (utm_*, fbclid...) e mantém o resto (ex.: variant)."""
    from urllib.parse import urlencode, urlunparse
    p = urlparse(u)
    q = [(k, v) for k, v in parse_qs(p.query, keep_blank_values=True).items() if not TRACKING.match(k)]
    return urlunparse(p._replace(query=urlencode([(k, v[0]) for k, v in q]), fragment=""))


def page_type(url):
    path = urlparse(url).path.lower()
    if "/products/" in path or "/product/" in path:
        return "página de produto"
    if re.search(r"/funnel/|/pages/|news-|listicle|advertorial|/lp/|/article", path):
        return "advertorial"
    if path.strip("/") == "":
        return "página inicial"
    return "outra página"


def loja_links(ads):
    """Links do produto em cada loja, do mais usado pelos anúncios para o menos usado (o 1º é o
    principal). Ex.: {"alessntials.com": [{"url": ".../products/x", "n": 27, "type": "página de produto"},
    {"url": ".../funnel/news-x", "n": 9, "type": "advertorial"}]}"""
    by_host = defaultdict(lambda: defaultdict(int))
    for ad in ads:
        if ad.get("link"):
            k = product_key(ad["link"])
            if k:
                by_host[k.split("/")[0]][clean_url(ad["link"])] += 1
    out = {}
    for host, links in by_host.items():
        ordered = sorted(links.items(), key=lambda x: (-x[1], "/products/" not in urlparse(x[0]).path, len(x[0])))
        out[host] = [{"url": u, "n": n, "type": page_type(u)} for u, n in ordered]
    return out


def merge_across_stores(rows):
    """Agrupa linhas de produto de sites diferentes que são o mesmo produto."""
    n = len(rows)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    hosts = [r["key"].split("/")[0] for r in rows]
    for i in range(n):
        for j in range(i + 1, n):
            if hosts[i] != hosts[j] and find(i) != find(j) and same_product(rows[i], rows[j]):
                parent[find(i)] = find(j)
    groups = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)
    out = []
    for idx in groups.values():
        mem = sorted((rows[i] for i in idx), key=lambda r: -r["active"])
        top = dict(mem[0])
        if len(mem) > 1:   # nome mais "limpo": link descritivo, sem palavras quebradas
            best = min(mem, key=lambda r: (r.get("named_by_ad", False), broken_words(r["name"]), -r["active"]))
            top["name"] = best["name"]
        lojas = defaultdict(int)
        for r in mem:
            lojas[r["key"].split("/")[0]] += r["active"]
        top["lojas"] = [{"host": h, "active": c} for h, c in sorted(lojas.items(), key=lambda x: -x[1])]
        if len(mem) > 1:
            ads, seen = [], set()
            for r in mem:
                for ad in r["ads"]:
                    if ad["id"] not in seen:
                        seen.add(ad["id"])
                        ads.append(dict(ad, loja=r["key"].split("/")[0]))
            ads.sort(key=lambda x: (x["rank"] if x["rank"] is not None else 10**6, -x["dup"]))
            hist_ids = union_hist(mem)
            hist = {d: len(v) for d, v in hist_ids.items()}
            series = [hist[d] for d in sorted(hist)]
            sig = scale_signal(series)
            deltas = [r["delta"] for r in mem if r["delta"] is not None]
            olds = [r["oldest"] for r in mem if r["oldest"] is not None]
            top.update({"active": len(ads), "ads": ads, "delta": sum(deltas) if deltas else None,
                        "oldest": max(olds) if olds else None,
                        "since": min(r["since"] for r in mem if r["since"]) if any(r["since"] for r in mem) else "",
                        "is_new": all(r["is_new"] for r in mem),
                        "history": [{"date": d, "n": hist[d]} for d in sorted(hist)],
                        "hist_ids": hist_ids,
                        "scale": {"gain": sig[0], "base": sig[1]} if sig else None,
                        "keys": [r["key"] for r in mem]})
        else:
            top["ads"] = [dict(ad, loja=top["key"].split("/")[0]) for ad in top["ads"]]
        out.append(add_stats(top))
    out.sort(key=lambda r: -r["active"])
    return out


def union_hist(rows):
    """Une os anúncios de cada dia de várias linhas (um anúncio visto em duas buscas conta uma vez)."""
    out = defaultdict(set)
    for r in rows:
        for d, ids in (r.get("hist_ids") or {}).items():
            out[d] |= ids
    return dict(out)


def merge_all(rows):
    """Visão "Todas": junta o mesmo produto vindo de entradas diferentes (lojas monitoradas e
    palavras-chave) numa linha só, contando cada anúncio uma vez. Junta quando há link ou anúncio
    em comum ou same_product (criativo quase idêntico, nome com 60%+ das palavras ou palavras
    quebradas de propósito)."""
    rows = [dict(r, ads=[a if a.get("loja") else dict(a, loja=r["key"].split("/")[0]) for a in r["ads"]])
            for r in rows]
    n = len(rows)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    keysets = keysets_of(rows)
    adsets = [{a["id"] for a in r["ads"]} for r in rows]
    for i in range(n):
        for j in range(i + 1, n):
            if rows[i]["store"] == rows[j]["store"] or find(i) == find(j):
                continue
            if keysets[i] & keysets[j] or adsets[i] & adsets[j] or same_product(rows[i], rows[j]):
                parent[find(i)] = find(j)
    groups = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)
    out = []
    for idx in groups.values():
        mem = sorted((rows[i] for i in idx), key=lambda r: -r["active"])
        top = dict(mem[0])
        keywords = sorted({r["store"] for r in mem if r["kind"] == "keyword"})
        stores = sorted({r["store"] for r in mem if r["kind"] != "keyword"})
        if len(mem) > 1:
            best = min(mem, key=lambda r: (r.get("named_by_ad", False), broken_words(r["name"]), -r["active"]))
            top["name"] = best["name"]
            ads = {}
            for r in mem:
                for ad in r["ads"]:
                    ads.setdefault(ad["id"], ad)
            ads = sorted(ads.values(), key=lambda x: (x["rank"] if x["rank"] is not None else 10**6, -x["dup"]))
            lojas = defaultdict(int)
            for ad in ads:
                lojas[ad["loja"]] += 1
            hist_ids = union_hist(mem)
            dates = sorted(hist_ids)
            series = [len(hist_ids[d]) for d in dates]
            sig = scale_signal(series)
            olds = [r["oldest"] for r in mem if r["oldest"] is not None]
            top.update({"active": len(ads), "ads": ads,
                        "lojas": [{"host": h, "active": c} for h, c in sorted(lojas.items(), key=lambda x: -x[1])],
                        "delta": (series[-1] - series[-2]) if len(series) > 1 else None,
                        "oldest": max(olds) if olds else None,
                        "since": min((r["since"] for r in mem if r["since"]), default=""),
                        "is_new": all(r["is_new"] for r in mem),
                        "history": [{"date": d, "n": c} for d, c in zip(dates, series)],
                        "hist_ids": hist_ids,
                        "scale": {"gain": sig[0], "base": sig[1]} if sig else None,
                        "keys": sorted(set().union(*keysets_of(mem)))})
            with_cover = [r for r in mem if r.get("cover")]
            top["cover"] = with_cover[0]["cover"] if with_cover else None
        lj = top.get("lojas") or [{"host": top["key"].split("/")[0], "active": top["active"]}]
        top["lojas"] = lj
        top["keywords"], top["sources"] = keywords, stores + keywords
        top["loja"] = f"{len(lj)} lojas" if len(lj) > 1 else (stores[0] if stores else lj[0]["host"])
        top["kind"] = "store" if not keywords and len(lj) == 1 else "keyword"
        out.append(add_stats(top))
    out.sort(key=lambda r: -r["active"])
    return out


def keysets_of(rows):
    return [set(r.get("keys") or [r["key"]]) for r in rows]


def is_keyword_source(st):
    return bool(json.loads(st["keywords"] or "[]")) and not json.loads(st["domains"] or "[]") \
        and not json.loads(st["page_ids"] or "[]")


def rows_for(st, S):
    rows = products_of(S)
    return merge_across_stores(rows) if is_keyword_source(st) else rows


def report_store(con, st, a, csv_rows):
    """Resumo curto em Markdown (o detalhe fica na planilha interativa)."""
    S = store_state(con, st)
    kws = json.loads(st["keywords"] or "[]")
    out = [f"## {'🔎 ' if kws else ''}{st['name']}" + (f" (palavra-chave: {', '.join(kws)})" if kws else ""), ""]
    if not S:
        return out + ["Ainda sem coletas.", ""]
    cur, prev = S["cur"], S["prev"]
    rows = rows_for(st, S)
    n_prev = len(S["counts"][prev["id"]]) if prev else None
    out += [f"Coleta: **{cur['run_at'][:10]}**" + (f" · comparada com {prev['run_at'][:10]}" if prev else ""), "",
            f"- **Anúncios na amostra:** {cur['n_ads']} (a Biblioteca indica ~{cur['total_reported']} ativos)",
            f"- **Produtos anunciados:** {len(rows)}" + (f" ({len(rows) - n_prev:+d})" if prev else ""), ""]
    hot = sorted((r for r in rows if r["scale"]), key=lambda r: -r["scale"]["gain"])
    if hot:
        out += ["**🚀 Possível início de escala:**", ""]
        out += [f"- {r['name']}: {r['scale']['base']} → {r['active']} anúncios" for r in hot] + [""]
    cons = sorted((r for r in rows if r["flags"]["old"]), key=lambda r: (-r["old_ads"], -r["active"]))[:5]
    if cons:
        out += ["**⏳ Vencedores consolidados** (3+ anúncios com 30+ dias ainda no top):", ""]
        out += [f"- {r['name']}: {r['old_ads']} de {r['active']} anúncios com 30+ dias · {len(r['pages'])} página(s) · "
                f"{r['dup_total']} duplicações" for r in cons] + [""]
    for r in rows:
        csv_rows["produtos"].append({"loja": st["name"], "data": cur["run_at"][:10], "produto": r["name"],
                                     "chave": r["key"], "anuncios_ativos": r["active"],
                                     "variacao": r["delta"] if r["delta"] is not None else "",
                                     "dias_anuncio_mais_antigo": r["oldest"], "monitorando_desde": r["since"],
                                     "possivel_escala": "sim" if r["scale"] else "",
                                     "duplicacoes": r["dup_total"], "paginas": len(r["pages"]),
                                     "anuncios_30d_no_top": r["old_ads"],
                                     "sites": ", ".join(f"{l['host']} ({l['active']})" for l in r.get("lojas", []))})
        for ad in r["ads"]:
            csv_rows["anuncios"].append({"loja": st["name"], "produto": r["name"], "ad_id": ad["id"],
                                         "posicao_impressoes": ad["rank"], "duplicacoes": ad["dup"],
                                         "dias_no_ar": ad["days"], "pagina": ad["page"], "formato": ad["format"],
                                         "titulo": ad["title"],
                                         "link_ad_library": f"https://www.facebook.com/ads/library/?id={ad['id']}",
                                         "capa": ad["cover"] or ""})
    for run in S["daily"]:
        for k, n in S["counts"][run["id"]].items():
            csv_rows["historico"].append({"loja": st["name"], "data": run["run_at"][:10], "produto": S["name"](k),
                                          "chave": k, "anuncios_ativos": n})
    return out


# ---------------- sugestões de lojas (a partir das palavras-chave) ----------------

NOT_STORES = ("amazon.", "link.amazon", "amzn.to", "walmart.", "temu.", "aliexpress.", "alibaba.", "ebay.", "etsy.", "target.com", "bestbuy.",
              "facebook.", "fb.me", "fb.com", "instagram.", "messenger.", "whatsapp.", "wa.me", "threads.", "youtube.",
              "youtu.be", "tiktok.", "google.", "apple.com", "apps.apple", "play.google", "linktr.ee", "bit.ly",
              "shein.", "wish.com", "costco.", "homedepot.", "lowes.", "kickstarter.", "indiegogo.", "gofundme.",
              "urlgeni.us", "tinyurl.", "rebrand.ly", "cutt.ly", "shorturl.", "lnk.to", "linkin.bio", "beacons.ai",
              "goo.gl", "bl.ink", "short.io",
              # rastreadores e redirecionamentos (não são loja)
              "doubleclick.net", "googleadservices.", "googlesyndication.", "adobe.com", "lambda-url.",
              "clickbank.net", "go2cloud.org", "linksynergy.", "awin1.com", "impact.com", "sjv.io")


def is_platform_row(r):
    """Produto anunciado só por marketplaces, redes sociais, apps ou encurtadores (Temu, Shein, WhatsApp,
    fb.me...): não é loja, então sai da planilha das palavras-chave e do mercado (o banco guarda tudo)."""
    hosts = [l["host"] for l in (r.get("lojas") or [])] or [r["key"].split("/")[0]]
    return all(is_platform_host(h) for h in hosts)


def is_platform_host(h):
    """Marketplace, grande varejo, rede social, loja de apps ou encurtador (não é uma loja independente)."""
    return any(x in h for x in NOT_STORES) or bool(BIG_RETAIL.search(h)) or bool(APP_HOSTS.search(h))


def suggestion_name(host):
    base = re.sub(r"^(www|m|shop|store|us|try|get|go|buy)\.", "", host).split(".")[0]
    return base[:1].upper() + base[1:]


# ---------------- perfil da loja (dropshipping x marca x outros) ----------------

PROFILES = {
    "dropshipping": ("🛒", "Dropshipping (sinais fortes)"),
    "provavel": ("🛍️", "Provável dropshipping (sem sinais fortes)"),
    "marca": ("🏷️", "Marca / e-commerce próprio"),
    "marketplace": ("🏬", "Marketplace / grande varejo"),
    "app": ("📱", "App"),
    "leads": ("📋", "Leads / serviços"),
    "infoproduto": ("🎓", "Infoproduto"),
    "conteudo": ("📰", "Conteúdo / mídia"),
}
BIG_RETAIL = re.compile(r"(^|\.)(amazon|amzn|amzlink|walmart|temu|aliexpress|alibaba|ebay|etsy|target|bestbuy|otto|"
                        r"kaufland|mediamarkt|saturn|ikea|lidl|aldi|zalando|shein|wish|cdiscount|fnac|carrefour|"
                        r"leroymerlin|bol|coolblue|elcorteingles|unieuro|mercadolivre|magazineluiza|americanas|"
                        r"shopee|tchibo|hornbach|obi|bauhaus|decathlon|costco|homedepot|lowes|wayfair|whatnot|vinted|depop|poshmark|"
                        r"mercari|markable|shopltk|liketoknow|kohls|macys|samsclub|tiktokshop|allegro|bol\.com|"
                        r"walmart\.com|aliexpress\.us|"
                        r"meta|oculus|microsoft|samsung|sony|dell|hp|lenovo|nike|adidas)\.", re.I)   # big tech e marcas globais
APP_HOSTS = re.compile(r"apps\.apple\.com|play\.google\.com|itunes\.apple\.com|onelink\.me|app\.link|adj\.st|"
                       r"app\.adjust\.com|appstack\.link|apps\.microsoft\.com", re.I)
INFO_HOSTS = re.compile(r"hotmart|kiwify|eduzz|monetizze|clickbank|teachable|kajabi|thinkific|udemy|digistore24|"
                        r"systeme\.io|clickfunnels|samcart|thrivecart", re.I)
FUNNEL_PATH = re.compile(r"/funnel/|/pages/|news-|listicle|advertorial|/lp/|/vsl|-cp-\d|/article", re.I)
OFFER_TXT = re.compile(r"\d+\s?%|\bfree shipping\b|\bbuy \d get \d\b|\bsale\b|\boff\b|rabatt|gratis|kostenlos|"
                       r"livraison gratuite|promo|soldes|sconto|spedizione gratuita|descuento|env[ií]o gratis|"
                       r"korting|frete gr[aá]tis|desconto|oferta|nur heute|today only|limited", re.I)
PERSON = re.compile(r"^[A-Z][a-zà-ÿ]{2,}\s[A-Z][a-zà-ÿ]{2,}$")
PRODUCT_PATH = re.compile(r"/(products|produtos|produto|product|prodotto|produkt|producto|produit)/", re.I)
SHOP_CTA = {"SHOP_NOW", "BUY_NOW", "ORDER_NOW"}
APP_CTA = {"INSTALL_MOBILE_APP", "INSTALL_APP", "USE_APP", "PLAY_GAME", "DOWNLOAD"}
LEAD_CTA = {"SIGN_UP", "GET_QUOTE", "APPLY_NOW", "BOOK_TRAVEL", "BOOK_NOW", "CONTACT_US", "SUBSCRIBE",
            "GET_OFFER", "REQUEST_TIME", "MESSAGE_PAGE", "WHATSAPP_MESSAGE", "SEND_MESSAGE", "CALL_NOW"}
CONTENT_HOST = re.compile(r"^(info|information|news|blog|read|article|articles|stories|magazine|daily|media)\.", re.I)


def host_profiles(con, shared_hosts=()):
    """con: um banco ou uma lista (monitor + mercado) — os anúncios de todos contam juntos."""
    cons = con if isinstance(con, (list, tuple)) else [con]
    """Classifica cada site anunciante por indícios nos anúncios (sem abrir o site). Retorna
    {host: {"profile", "icon", "label", "reasons": [...]}}. É uma classificação por pontos:
    os motivos ficam visíveis para o usuário julgar."""
    H = defaultdict(lambda: {"ads": 0, "funnel": 0, "offer": 0, "prodpage": 0, "pages": set(), "app": 0,
                             "lead": 0, "info": 0, "likes": 0, "shop": 0})
    for r in (x for c in cons for x in c.execute("SELECT data_json, title, body FROM ads")):
        d = json.loads(r["data_json"] or "{}")
        s = d.get("snapshot") or {}
        links = ad_links(d)
        keys = [k for k in map(product_key, links) if k]
        if not keys:
            continue
        host = keys[0].split("/")[0]
        h = H[host]
        h["ads"] += 1
        h["funnel"] += any(FUNNEL_PATH.search(urlparse(l).path) for l in links)
        h["prodpage"] += any(PRODUCT_PATH.search(urlparse(l).path) for l in links)
        txt = " ".join(filter(None, [r["title"], r["body"]]))
        h["offer"] += bool(OFFER_TXT.search(txt))
        if d.get("pageName") or s.get("pageName"):
            h["pages"].add(d.get("pageName") or s.get("pageName"))
        cta = (s.get("ctaType") or "").upper()
        h["shop"] += cta in SHOP_CTA
        h["app"] += cta in APP_CTA or bool(APP_HOSTS.search(" ".join(links)))
        h["lead"] += cta in LEAD_CTA
        h["info"] += bool(INFO_HOSTS.search(" ".join(links))) or bool(
            re.search(r"\b(curso online|online course|masterclass|webinar|e-?book|mentoria)\b", txt, re.I))
        h["likes"] = max(h["likes"], s.get("pageLikeCount") or 0)
    out = {}
    for host, h in H.items():
        n = h["ads"]
        label = host.split(".")[-2] if host.count(".") >= 1 else host
        brand_word = re.sub(r"[^a-z]", "", suggestion_name(host).lower())
        pages = sorted(h["pages"])
        persons = [p for p in pages if PERSON.match(p)]
        matching_pages = [p for p in pages if brand_word[:5] and brand_word[:5] in re.sub(r"[^a-z]", "", p.lower())]
        reasons = []
        if BIG_RETAIL.search(host):
            prof, reasons = "marketplace", ["site de marketplace ou grande varejo conhecido"]
        elif h["app"] / n >= 0.5:
            prof, reasons = "app", ["anúncios levam à loja de apps ou têm botão de instalar"]
        elif h["info"] / n >= 0.5:
            prof, reasons = "infoproduto", ["plataforma de infoproduto ou copy de curso/webinar"]
        elif h["lead"] / n >= 0.6 and not h["prodpage"]:
            prof, reasons = "leads", ["botões de cadastro/orçamento/contato, sem página de produto"]
        elif CONTENT_HOST.match(host) and not h["prodpage"]:
            prof, reasons = "conteudo", ["subdomínio de conteúdo, sem página de produto"]
        else:
            dr, br = 0, 0
            if h["funnel"] / n >= 0.3:
                dr += 3; reasons.append(f"funil com advertorial ({h['funnel']} de {n} anúncios)")
            if host in shared_hosts:
                dr += 3; reasons.append("vende os mesmos produtos que outras lojas")
            if len(pages) >= 3:
                dr += 2; reasons.append(f"anuncia por {len(pages)} páginas")
            if len(persons) >= 2:
                dr += 1; reasons.append(f"{len(persons)} páginas com nome de pessoa")
            if pages and not matching_pages and len(pages) >= 2:
                dr += 1; reasons.append("nomes das páginas diferentes do nome da loja")
            if h["offer"] / n >= 0.4:
                dr += 1; reasons.append(f"copy de oferta ({h['offer']} de {n})")
            if re.match(r"(m|try|go|get|shop)\.", host):
                dr += 1; reasons.append("subdomínio de funil (m., try., go.…)")
            # marca: exige evidência real (página grande); página com o nome da loja é sinal fraco
            if h["likes"] >= 500000:
                br += 4; reasons.append(f"página com {h['likes']:,} curtidas".replace(",", "."))
            elif h["likes"] >= 50000:
                br += 3; reasons.append(f"página com {h['likes']:,} curtidas".replace(",", "."))
            if matching_pages and len(pages) <= 2:
                br += 1; reasons.append(f"página com o nome da loja ({matching_pages[0]})")
            if len(pages) == 1 and host not in shared_hosts and not h["funnel"]:
                br += 1; reasons.append("uma única página, sem funil e sem produtos em comum com outras lojas")
            # marca só com evidência forte
            if br >= 3 and br > dr:
                prof = "marca"
            else:
                # força do dropshipping: além dos sinais acima, página de produto de loja virtual
                # (Shopify /products/, Nuvemshop/Yampi /produtos/) e botão de compra. Validado na 1ª varredura
                # de mercado: só ~8% das lojas "dropshipping por padrão" tinham sinais reais.
                ds = dr
                if h["prodpage"] / n >= 0.5:
                    ds += 2; reasons.append(f"página de produto de loja virtual ({h['prodpage']} de {n})")
                if h["shop"] / n >= 0.5:
                    ds += 1; reasons.append(f"botão de compra ({h['shop']} de {n})")
                if h["likes"] >= 200000:
                    ds -= 1
                if ds >= 4:
                    prof = "dropshipping"
                else:
                    prof = "provavel"
                    reasons.insert(0, "sem sinais fortes de dropshipping, marca, marketplace ou outro segmento")
        icon, name = PROFILES[prof]
        out[host] = {"profile": prof, "icon": icon, "label": name, "reasons": reasons}
    # perfis definidos à mão no painel (perfis.json): valem por cima da classificação automática
    for host, prof in profile_overrides().items():
        if prof not in PROFILES:
            continue
        auto = out.get(host)
        icon, name = PROFILES[prof]
        out[host] = {"profile": prof, "icon": icon, "label": name, "manual": True,
                     "auto": auto["profile"] if auto else None,
                     "reasons": ["definido manualmente no painel" +
                                 (f" (automático: {PROFILES[auto['profile']][1]})" if auto and auto["profile"] != prof else "")]}
    return out


def profile_overrides():
    """{host: perfil} do perfis.json (na raiz do repositório), escrito pelo botão "Mudar perfil" do painel."""
    for path in ("perfis.json", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "perfis.json")):
        if os.path.exists(path):
            try:
                d = json.load(open(path, encoding="utf-8"))
                return {k.lower().removeprefix("www."): v for k, v in (d.get("perfis") or {}).items()}
            except (ValueError, OSError) as e:
                print(f"AVISO: perfis.json inválido ({e}); usando só a classificação automática.", file=sys.stderr)
                return {}
    return {}


def compute_suggestions(con, top=10, seg=None, profiles=None):
    """Lojas candidatas da coleta diária: aparecem nas buscas por palavra-chave e não são monitoradas,
    ranqueadas por sinais de escala. Com `profiles`, só lojas 🛒 dropshipping (sinais fortes) e sem
    plataformas. Não gasta créditos: usa só os dados já coletados."""
    monitored = set()
    for st in con.execute("SELECT * FROM stores WHERE coalesce(active,1)=1").fetchall():
        monitored.update(json.loads(st["domains"] or "[]"))
    H = defaultdict(lambda: {"keywords": set(), "countries": [], "hist": defaultdict(set), "ads": {},
                             "products": [], "oldest": None})
    segs = segments(con)
    for st in con.execute("SELECT * FROM stores WHERE coalesce(active,1)=1 ORDER BY name").fetchall():
        if not is_keyword_source(st) or (seg and store_segment(st, segs) != seg):
            continue
        S = store_state(con, st)
        if not S:
            continue
        # anúncios por site em cada dia (última coleta do dia)
        for run in S["daily"]:
            for r in con.execute("""SELECT s.ad_id, ap.product_key FROM sightings s
                                    JOIN ad_products ap ON ap.ad_id=s.ad_id AND ap.store_id=?
                                    WHERE s.run_id=?""", (st["id"], run["id"])):
                H[r["product_key"].split("/")[0]]["hist"][run["run_at"][:10]].add(r["ad_id"])
        for row in products_of(S):
            host = row["key"].split("/")[0]
            h = H[host]
            h["keywords"].add(st["name"])
            if st["country"] not in h["countries"]:
                h["countries"].append(st["country"])
            h["products"].append(dict(row, store=st["name"]))
            for ad in row["ads"]:
                h["ads"][ad["id"]] = dict(ad, loja=host)
            if row["oldest"] is not None:
                h["oldest"] = max(h["oldest"] or 0, row["oldest"])
    out = []
    for host, h in H.items():
        if not h["ads"] or any(host == d or host.endswith("." + d) for d in monitored) \
                or any(x in host for x in NOT_STORES):
            continue
        if profiles is not None and (is_platform_host(host) or (profiles.get(host) or {}).get("profile") != "dropshipping"):
            continue
        # mesmo produto visto em palavras-chave diferentes ou com links diferentes: um só
        h["products"] = merge_candidate_products(h["products"], host)
        dates = sorted(h["hist"])
        series = [len(h["hist"][d]) for d in dates]
        cur = len(h["ads"])
        k = min(3, len(series) - 1)
        base = series[-1 - k] if k > 0 else None
        growth = (cur - base) if base is not None else 0
        scaling = [p for p in h["products"] if p["scale"]]
        # penaliza só sites que não levam a nenhuma página além da inicial, ou subdomínios de conteúdo
        content = re.match(r"(info|information|news|blog|read|article|articles|stories|magazine)\.", host)
        has_products = not content and any(p["key"].split("/", 1)[1].strip("/") for p in h["products"])
        if cur < 2:
            continue
        host_pages = sorted({a["page"] for a in h["ads"].values() if a.get("page")})
        host_dup = sum(a["dup"] or 1 for a in h["ads"].values())
        n_dup = sum(1 for p in h["products"] if p["flags"]["dup"])
        n_pg = sum(1 for p in h["products"] if p["flags"]["pages"])
        n_old = sum(1 for p in h["products"] if p["flags"]["old"])
        score = 10 * len(scaling) + 2 * max(growth, 0) + 5 * (len(h["keywords"]) - 1) + cur + (3 if has_products else -5) \
            + 3 * n_dup + 3 * n_pg + 4 * n_old + (3 if len(host_pages) >= PAGES_MIN else 0)
        reasons = []
        if scaling:
            reasons.append(f"{len(scaling)} produto{'s' if len(scaling) > 1 else ''} escalando")
        if base is not None and growth > 0:
            reasons.append(f"anúncios {base} → {cur} em {k} coleta{'s' if k > 1 else ''}")
        if n_old:
            reasons.append(f"⏳ {n_old} produto{'s' if n_old > 1 else ''} consolidado{'s' if n_old > 1 else ''}")
        if len(host_pages) >= PAGES_MIN:
            reasons.append(f"📄 anuncia por {len(host_pages)} páginas")
        if host_dup >= DUP_MIN:
            reasons.append(f"🔁 criativos duplicados {host_dup}×")
        if len(h["keywords"]) > 1:
            reasons.append(f"aparece em {len(h['keywords'])} palavras-chave")
        reasons.append(f"{cur} anúncios na amostra")
        if h["oldest"]:
            reasons.append(f"anúncio mais antigo: {h['oldest']} dia{'s' if h['oldest'] != 1 else ''}")
        prods = sorted(h["products"], key=lambda p: (-(p["scale"] is not None), -p["active"]))
        ads = sorted(h["ads"].values(), key=lambda x: (x["rank"] if x["rank"] is not None else 10**6, -x["dup"]))
        out.append({"host": host, "name": suggestion_name(host), "keywords": sorted(h["keywords"]),
                    "country": h["countries"][0], "score": score, "reasons": reasons, "active": cur,
                    "growth": growth if base is not None else None, "scaling": len(scaling),
                    "n_products": len(h["products"]), "oldest": h["oldest"], "has_products": has_products,
                    "history": [{"date": d, "n": n} for d, n in zip(dates, series)],
                    "products": [{"name": p["name"], "active": p["active"], "cover": p["cover"], "oldest": p.get("oldest"),
                                  "scale": bool(p["scale"]), "store": p["store"], "key": p["key"]} for p in prods[:4]],
                    "ads": ads})
    out.sort(key=lambda x: (-x["score"], -x["active"]))
    out = out[:top]
    for x in out:   # total de anúncios ativos na Biblioteca (último verificado; aparece em destaque no cartão)
        x["total"], x["total_date"] = store_total(con, x["host"])
    return out


def suggestion_profiles(con, data_dir):
    """Perfis dos sites para filtrar as lojas candidatas fora do painel (relatório e `suggest`)."""
    mpath = os.path.join(data_dir, "mercado.db")
    cons = [con] + ([db_open(data_dir, "mercado.db")] if os.path.exists(mpath) else [])
    return host_profiles(cons, set())


def verify_store_totals(con, items):
    """Consulta na Biblioteca o total de anúncios ativos de cada (host, país): 1 crédito por loja, só o
    total da 1ª página da busca pelo domínio. Loja já verificada hoje não é consultada de novo."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for host, cc in dict.fromkeys(items):
        if con.execute("SELECT 1 FROM store_totals WHERE host=? AND date=?", (host, today)).fetchone():
            continue
        try:
            d = sc()._call("search/ads", {"query": host, "country": cc or "ALL", "status": "ACTIVE"})
            con.execute("INSERT OR REPLACE INTO store_totals VALUES(?,?,?,?)",
                        (host, today, cc, d.get("searchResultsCount")))
            con.commit()
        except Exception as e:
            print(f"  não consegui verificar {host}: {e}", file=sys.stderr)


def store_total(con, host):
    t = con.execute("SELECT date, total FROM store_totals WHERE host=? ORDER BY date DESC LIMIT 1", (host,)).fetchone()
    return (t["total"], t["date"]) if t else (None, None)


def cmd_suggest(con, a):
    """Calcula as sugestões e, com --verify, consulta o total de anúncios ativos de cada loja sugerida
    na Biblioteca (1 crédito por loja, só o campo de total da 1ª página)."""
    seg_ids = [x["id"] for x in segments(con)]
    prof = suggestion_profiles(con, a.data_dir)
    sug = [x for sid in seg_ids for x in compute_suggestions(con, a.top, sid, prof)]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if a.verify and sug:
        if get_source(a) != "scrapecreators":
            print("Verificação do total exige a fonte scrapecreators; pulando.", file=sys.stderr)
        else:
            verify_store_totals(con, [(x["host"], x["country"]) for x in sug])
            sug = [x for sid in seg_ids for x in compute_suggestions(con, a.top, sid, prof)]
            print(f"Créditos ScrapeCreators usados na verificação: {_SC.credits_used if _SC else 0}", file=sys.stderr)
    for i, x in enumerate(sug, 1):
        print(f"{i:>2}. {x['host']} · pontos {x['score']} · {' · '.join(x['reasons'])}", file=sys.stderr)


def cmd_report(con, a):
    import csv
    stores = [get_store(con, n) for n in a.store] if a.store else \
        con.execute("SELECT * FROM stores WHERE coalesce(active,1)=1 ORDER BY name").fetchall()
    csv_rows = {"produtos": [], "historico": [], "anuncios": []}
    lines = [f"# Monitoramento de anúncios — {datetime.now().strftime('%d/%m/%Y')}", ""]
    if os.environ.get("PAINEL_URL"):
        lines += [f"📊 **Planilha interativa:** {os.environ['PAINEL_URL']}", ""]
    segs = segments(con)
    prof = None
    for sg in segs:
        mine = [st for st in stores if store_segment(st, segs) == sg["id"]]
        if not mine:
            continue
        if len(segs) > 1:
            lines += [f"# {sg['nome']}", ""]
        for st in mine:
            before = {k: len(v) for k, v in csv_rows.items()}
            lines += report_store(con, st, a, csv_rows)
            for k, v in csv_rows.items():        # coluna "segmento" no começo de cada linha do CSV
                v[before[k]:] = [{"segmento": sg["nome"], **r} for r in v[before[k]:]]
        if not a.store and prof is None:
            prof = suggestion_profiles(con, a.data_dir)
        sug = [] if a.store else compute_suggestions(con, 10, sg["id"], prof)
        if sug:
            lines += ["## 🎯 Lojas candidatas ao monitor", "",
                      "_Lojas 🛒 dropshipping encontradas nas buscas por palavra-chave que ainda não são monitoradas._", ""]
            lines += [f"{i}. **{x['host']}**" + (f" (~{x['total']:,} ativos na Biblioteca)".replace(",", ".") if x["total"] else "")
                      + f" — {' · '.join(x['reasons'])}" for i, x in enumerate(sug, 1)] + [""]
    md = "\n".join(lines)
    if a.out:
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        open(a.out, "w", encoding="utf-8").write(md)
        print(f"Relatório: {a.out}", file=sys.stderr)
    else:
        print(md)
    if a.csv_dir:
        os.makedirs(a.csv_dir, exist_ok=True)
        for name, rows in csv_rows.items():
            if rows:
                path = os.path.join(a.csv_dir, f"{name}.csv")
                with open(path, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                    w.writeheader()
                    w.writerows(rows)
                print(f"CSV: {path}", file=sys.stderr)


def market_state(mcon, sg):
    """Produtos de cada busca de mercado do segmento + metadados da varredura."""
    meta = {r["key"]: r["value"] for r in mcon.execute("SELECT * FROM meta")}
    sts = mcon.execute("SELECT * FROM stores WHERE segment=? AND market=1 AND coalesce(active,1)=1 "
                       "ORDER BY mord, country", (sg["id"],)).fetchall()
    if not sts:
        return None, []
    wd = int(meta.get("dia_semana", 0))
    last = market_last_sweep(mcon, sg["id"])
    today = datetime.now(timezone.utc).date()
    if last:
        today = max(today, datetime.fromisoformat(last[:10]).date())
    M = {"weekday": NOME_DIA[wd], "sample_first": int(meta.get("amostra_primeira_vez", 150)),
         "sample": int(meta.get("amostra", 100)), "countries": sg["paises"], "last": last[:10] if last else None,
         "next": next_sweep(today, wd, bool(last) and last[:10] == today.isoformat()).isoformat(),
         "file": f"mercado-{sg['id']}.json", "niches": []}
    rows_all = []
    for st in sts:
        term = (json.loads(st["keywords"] or "[]") or [""])[0]
        N = {"store": st["name"], "niche": st["niche"], "cc": st["country"], "term": term,
             "base": bool(st["mbase"]), "ord": st["mord"]}
        S = store_state(mcon, st)
        if not S:
            N["pending"] = True
            M["niches"].append(N)
            continue
        rows = [r for r in rows_for(st, S) if not is_platform_row(r)]
        for r in rows:          # capa que não está no disco (ex.: removida na limpeza) não vai para a planilha
            if r.get("cover") and not os.path.exists(r["cover"]):
                r["cover"] = None
            for ad in r["ads"]:
                if ad.get("cover") and not os.path.exists(ad["cover"]):
                    ad["cover"] = None
            if not r.get("cover"):
                r["cover"] = next((ad["cover"] for ad in r["ads"] if ad.get("cover")), None)
        for r in rows:
            r["store"] = st["name"]
            r["kind"] = "market"
            lj = r.get("lojas") or [{"host": r["key"].split("/")[0], "active": r["active"]}]
            r["loja"] = lj[0]["host"] if len(lj) == 1 else f"{len(lj)} lojas"
            links = loja_links(r["ads"])
            r["lojas"] = [dict(l, links=links.get(l["host"], []),
                               link=(links.get(l["host"]) or [{"url": None}])[0]["url"]) for l in lj]
            allx = [x for l in r["lojas"] for x in (l.get("links") or [])]
            if allx:
                r["link"] = max(allx, key=lambda x: (x["n"], x["type"] == "página de produto", -len(x["url"])))["url"]
            r.pop("hist_ids", None)
        hist = [{"date": r["run_at"][:10], "total": r["total_reported"]} for r in S["daily"]]
        N.update({"date": S["cur"]["run_at"][:10], "sweeps": len(S["daily"]), "sample": S["cur"]["n_ads"],
                  "total": S["cur"]["total_reported"],
                  "total_prev": S["prev"]["total_reported"] if S["prev"] else None,
                  "history": hist, "products": len(rows), "scaling": sum(1 for r in rows if r["scale"]),
                  "_rows": rows})
        M["niches"].append(N)
        rows_all += rows
    link_market(rows_all, {n["store"]: n for n in M["niches"]})
    return M, rows_all


def link_market(rows, niches):
    """Marca, em cada produto do mercado, as outras buscas do mesmo segmento (outro nicho ou outro país)
    em que o mesmo produto aparece. Liga só pares diretos (sem encadear): link ou anúncio em comum, ou
    same_product entre produtos da mesma loja (ex.: a mesma loja na Alemanha e na França com links
    traduzidos). Marketplaces, redes sociais e encurtadores ficam de fora (link genérico para tudo)."""
    is_store = lambda h: not is_platform_host(h)
    ok = [i for i, r in enumerate(rows)
          if any(is_store(l["host"]) for l in (r.get("lojas") or [{"host": r["key"].split("/")[0]}]))]
    pairs = set()
    by_token = defaultdict(list)
    for i in ok:
        r = rows[i]
        for k in (r.get("keys") or [r["key"]]):
            by_token["k:" + k].append(i)
        for ad in r["ads"]:
            by_token["a:" + ad["id"]].append(i)
    by_host = defaultdict(list)
    for i in ok:
        for l in rows[i].get("lojas") or []:
            if is_store(l["host"]):
                by_host[l["host"]].append(i)
    for idx in list(by_token.values()) + list(by_host.values()):
        if len(idx) > 80:         # loja enorme (muitos produtos): só link/anúncio em comum
            continue
        for x in range(len(idx)):
            for y in range(x + 1, len(idx)):
                i, j = sorted((idx[x], idx[y]))
                if rows[i]["store"] != rows[j]["store"]:
                    pairs.add((i, j))
    tok = [set(rows[i].get("keys") or [rows[i]["key"]]) | {a["id"] for a in rows[i]["ads"]} for i in range(len(rows))]
    links = defaultdict(list)
    for i, j in pairs:
        if tok[i] & tok[j] or same_product(rows[i], rows[j]):
            links[i].append(j)
            links[j].append(i)
    for i, js in links.items():
        best = {}
        for j in js:                 # uma entrada por busca (a de mais anúncios)
            st = rows[j]["store"]
            if st not in best or rows[j]["active"] > rows[best[st]]["active"]:
                best[st] = j
        also = []
        for st, j in sorted(best.items(), key=lambda x: -rows[x[1]]["active"]):
            N = niches.get(st, {})
            also.append({"store": st, "key": rows[j]["key"], "niche": N.get("niche"), "cc": N.get("cc"),
                         "term": N.get("term"), "active": rows[j]["active"]})
        rows[i]["also"] = also


def market_candidates(M, rows, profiles, monitored, top=24):
    """Lojas candidatas a entrar no monitor diário, achadas nas buscas do mercado: dropshipping com sinais
    fortes que aparecem em várias buscas (loja generalista testando produtos) ou com produto escalado
    (3+ anúncios na amostra, rodando há 30+ dias). Lojas já monitoradas no segmento ficam de fora."""
    niches = {n["store"]: n for n in M["niches"]}
    H = defaultdict(lambda: {"ads": set(), "searches": {}, "products": []})
    for r in rows:
        for l in r.get("lojas") or []:
            h = l["host"]
            if is_platform_host(h) or (profiles.get(h) or {}).get("profile") != "dropshipping":
                continue
            if any(h == d or h.endswith("." + d) or d.endswith("." + h) for d in monitored):
                continue
            x = H[h]
            x["ads"] |= {a["id"] for a in r["ads"] if a.get("loja", h) == h} or {a["id"] for a in r["ads"]}
            N = niches.get(r["store"], {})
            x["searches"][r["store"]] = {"niche": N.get("niche"), "cc": N.get("cc")}
            x["products"].append(r)
    out = []
    for h, x in H.items():
        x["products"] = merge_candidate_products(x["products"], h)
        scaled = [p for p in x["products"] if p["active"] >= 3 and (p.get("oldest") or 0) >= 30]
        ns = len(x["searches"])
        if ns < 3 and not scaled:
            continue
        reasons = []
        if ns >= 3 and len(x["products"]) >= 2:
            reasons.append(f"aparece em {ns} buscas com {len(x['products'])} produtos (testa vários produtos)")
        elif ns >= 3:
            reasons.append(f"o mesmo produto aparece em {ns} buscas")
        if scaled:
            reasons.append(f"{len(scaled)} produto{'s' if len(scaled) > 1 else ''} com 3+ anúncios rodando há 30+ dias")
        dups = sum(a.get("dup") or 1 for p in x["products"] for a in p["ads"])
        if dups >= 2 * len(x["ads"]) and len(x["ads"]) >= 3:
            reasons.append(f"criativos duplicados {dups}×")
        prods = sorted(x["products"], key=lambda p: (-(p in scaled), -p["active"]))[:4]
        ccs = defaultdict(int)
        for v in x["searches"].values():
            ccs[v["cc"]] += 1
        out.append({"host": h, "ads": len(x["ads"]), "n_searches": ns, "n_scaled": len(scaled), "reasons": reasons,
                    "cc": max(ccs, key=ccs.get) if ccs else None,
                    "searches": sorted(x["searches"].values(), key=lambda v: (v["niche"] or "", v["cc"] or "")),
                    "products": [{"name": p["name"], "active": p["active"], "oldest": p.get("oldest"), "cover": p.get("cover"),
                                  "store": p["store"], "key": p["key"]} for p in prods],
                    "score": 3 * len(scaled) + 2 * ns + len(x["ads"]) / 3})
    out.sort(key=lambda c: -c["score"])
    return out[:top]


def merge_candidate_products(prods, host):
    """Junta o mesmo produto de uma loja visto em buscas diferentes (mesmo link, "também em" ou
    same_product), contando cada anúncio da loja uma vez. O clique abre a busca com mais anúncios."""
    prods = list({(p["store"], p["key"]): p for p in prods}.values())
    n = len(prods)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    ids = {(p["store"], p["key"]): i for i, p in enumerate(prods)}
    for i, p in enumerate(prods):
        for x in p.get("also") or []:
            j = ids.get((x["store"], x["key"]))
            if j is not None:
                parent[find(i)] = find(j)
    for i in range(n):
        for j in range(i + 1, n):
            same_title = (prods[i].get("name") or "").strip().lower() == (prods[j].get("name") or "").strip().lower()
            if find(i) != find(j) and (prods[i]["key"] == prods[j]["key"] or same_title or same_product(prods[i], prods[j])):
                parent[find(i)] = find(j)
    groups = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(prods[i])
    out = []
    for mem in groups.values():
        best = max(mem, key=lambda p: p["active"])
        ads = {a["id"]: a for p in mem for a in p["ads"] if a.get("loja", host) == host} or \
              {a["id"]: a for p in mem for a in p["ads"]}
        olds = [p.get("oldest") for p in mem if p.get("oldest") is not None]
        m = dict(best, ads=list(ads.values()), active=len(ads), oldest=max(olds) if olds else None,
                 cover=best.get("cover") or next((p["cover"] for p in mem if p.get("cover")), None))
        out.append(m)
    return out


# ---------------- palavras-chave candidatas (termos recorrentes nos anúncios dropshipping) ----------------

KW_STOP = set("""a an the and or but if of to in on at by for with from as is are was were be been being it its it's this that these those i me my we our you your he she her his they them their there here what which who how why when
so not no yes do does did done have has had can could will would should may might just than then too very more most also only all any each some such own same up down out over under again about into
through during before after above below once both few other nor now get got go one two
o os as um uma uns umas e ou mas se de do da dos das no na nos nas em por para com sem sob sobre que quem qual como quando onde é são foi ser ter tem isso isto esse essa este esta seu sua seus suas meu minha você vocês ele ela eles elas eu nós já não sim mais muito muita também só até ao aos à às pelo pela pelos pelas
der die das den dem des ein eine einer einen einem eines und oder aber wenn von zu im in am an auf für mit aus bei nach vor über unter um durch ist sind war waren sein hat haben wird werden kann können ich du er sie es wir ihr mein meine dein deine seine ihre unser dass nicht kein keine auch nur noch schon so wie was wer wo als da dieser diese dieses diesem diesen jetzt hier sich man habe hatte
le la les un une des du de et ou mais si à au aux en dans sur sous par pour avec sans que qui quoi comment quand où est sont était être avoir ont je tu il elle nous vous ils elles mon ma mes ton ta tes son sa ses notre votre leur ce cet cette ces ne pas plus aussi très tout tous toute toutes ça y j'ai n'est suis
il lo la i gli le un uno una e o ma se di da del della dei delle degli al alla ai alle in nel nella sulla con per su tra fra che chi come quando dove è sono era essere avere ha hanno io tu lui lei noi voi loro mio mia tuo tua suo sua non più anche molto tutto tutti questo questa quello quella ci si ne
el la los las un una unos unas y o pero si de del al en con por para sin sobre que quien como cuando donde es son era ser estar tener tiene yo tú él ella nosotros vosotros ellos mi mis tu tus su sus no más también muy todo toda todos todas este esta ese esa lo le les se ya hace
de het een en of maar als van te in op aan met voor door bij uit naar om over onder is zijn was waren hebben heeft kan kunnen wordt worden ik jij je hij zij ze wij we jullie mijn jouw haar ons onze dat dit die deze niet geen ook nog al zo hoe wat wie waar er dan s""".split())
KW_TOK = re.compile(r"\d+(?:[.,]\d{3})*(?:\+\d+)?%?|[a-zà-ÿß]+(?:['’][a-zà-ÿ]+)?|[%$€£]", re.I)
# categorias de "oferta e persuasão" (em todos os idiomas dos segmentos)
KW_CATS = [
    ("💳 Pagamento", r"\b(pague|pagamento|na entrega|cash on delivery|contrassegno|contra ?reembolso|contrareembolso|nachnahme|"
                    r"auf rechnung|paiement|pago|betaal|achteraf|klarna|paypal|parcel|sem juros)"),
    ("🚚 Frete", r"\b(shipping|delivery|frete|entrega|versand|lieferung|livraison|spedizione|consegna|env[ií]o|verzending|bezorg)|\b\d+ ?h\b|\bX h\b|horas\b"),
    ("🎁 Brinde / leve mais", r"\b(free|gratis|gr[áa]tis|gratuit\w*|kostenlos|gifts?|brinde|regalo|cadeau|geschenk|omaggio|leve|compre)\b|\bbuy\b.*\bget\b|X\+X"),
    ("💸 Desconto", r"%|\b(off|sale|discount|desconto|rabatt|r[ée]duction|promo\w*|sconto|descuento|korting|deal|outlet|soldes|cupom|"
                   r"coupon|code|codice|c[óo]digo|gutschein|aktion|sparen|save|saving|black friday|cyber monday)\b"),
    ("🛡️ Garantia", r"\b(warranty|guarantee|money back|refund|returns?|garantia|garantie|garanzia|garant[íi]a|rimbors\w*|"
                    r"devoluci[óo]n|rembours\w*|geld terug|zur[üu]ck|niet goed)\b|\bX (day|days|dias|tage|jours|giorni|d[íi]as|dagen)\b"),
    ("⏳ Urgência", r"\b(limited|today|ends|last|lasts|hurry|hoje|[úu]ltim\w*|heute|nur noch|letzte\w*|aujourd'hui|derni\w*|oggi|hoy|"
                    r"vandaag|laatste|stock|estoque|lager|scorte|esgot\w*|ausverkauft|while supplies)\b|"
                    r"\b(don'?t miss|n[ãa]o perca|nicht verpassen|ne manquez|non perdere|no te pierdas|mis (het )?niet)\b"),
    ("⭐ Prova social", r"\b(customers?|reviews?|rated|bestsellers?|best ?seller|clientes|avalia\w*|kunden|bewertung\w*|clients|avis|"
                       r"clienti|recension\w*|klanten|tevreden|beoordel\w*)\b"),
]


KW_UPTO = {"hasta", "tot", "fino", "jusqu'à", "bis", "até", "upto", "contra"}   # "até 50%" sozinho não diz nada
KW_EDGE = {"off", "korting", "rabatt", "sconto", "descuento", "guarantee", "warranty", "garantie"}
KW_FREE = {"free", "gratis", "grátis", "gratuit", "gratuite", "gratuita", "kostenlos"}


def _kw_norm(tok):
    if re.fullmatch(r"\d+(?:[.,]\d{3})*(?:\+\d+)?%?", tok):
        if "+" in tok:
            return "X+X"
        return "X%" if tok.endswith("%") else ("X.000" if re.search(r"[.,]\d{3}", tok) else "X")
    return tok


def _kw_content(t):
    # precisa de uma palavra de verdade: "X%", "X+X" ou "X.000" sozinhos não contam
    return t not in KW_STOP and any(c.isalpha() and c != "X" for c in t) and len(t) >= 2


def market_keywords(mcon, sg, profiles, top=30):
    """Termos que se repetem nos textos dos anúncios de lojas 🛒 dropshipping (sinais fortes) das buscas do
    segmento — por país quando o segmento tem vários. Conta expressões de 1 a 4 palavras (números viram X:
    "50% off" e "40% off" = "X% off") que aparecem em 3+ lojas e 3+ nichos (genéricas, não do produto),
    pelo menos 2× mais comuns que nos anúncios das outras lojas, e que não são o termo da própria busca."""
    rows = mcon.execute("""SELECT s.country cc, s.niche, s.keywords, a.ad_id, a.title, a.body, a.data_json
        FROM runs r JOIN stores s ON s.id=r.store_id JOIN sightings si ON si.run_id=r.id
        JOIN ads a ON a.ad_id=si.ad_id AND a.store_id=s.id
        WHERE s.segment=? AND s.market=1 AND coalesce(s.active,1)=1
          AND r.id IN (SELECT max(id) FROM runs WHERE status IN ('ok','partial') GROUP BY store_id)""", (sg["id"],)).fetchall()
    multi = len({r["cc"] for r in rows}) > 1
    G = defaultdict(lambda: {"hosts": defaultdict(set), "niches": defaultdict(set), "n": Counter(), "other": Counter(),
                             "raw": defaultdict(Counter), "nd": 0, "no": 0, "kw": set(), "dh": set()})
    seen = set()
    for r in rows:
        cc = r["cc"] if multi else "*"
        if (cc, r["ad_id"]) in seen:
            continue
        seen.add((cc, r["ad_id"]))
        links = product_links(json.loads(r["data_json"] or "{}"))
        host = (urlparse(links[0]).hostname or "").removeprefix("www.") if links else ""
        if not host or is_platform_host(host):
            continue
        g = G[cc]
        g["kw"] |= {" ".join(_kw_norm(t.lower()) for t in KW_TOK.findall(json.loads(r["keywords"] or '[""]')[0]))}
        toks = [t.lower() for t in KW_TOK.findall(f"{r['title'] or ''} \n {r['body'] or ''}")]
        norm = [_kw_norm(t) for t in toks]
        for j in range(len(norm) - 1, 0, -1):                   # "50 %" = "50%"
            if norm[j] == "%" and norm[j - 1] == "X":
                norm[j - 1:j + 1] = ["X%"]; toks[j - 1:j + 1] = [toks[j - 1] + toks[j]]
        grams = {}
        for n in (1, 2, 3, 4):
            for i in range(len(norm) - n + 1):
                w = norm[i:i + n]
                if not any(_kw_content(x) for x in w) or w[0] in KW_STOP or w[-1] in KW_STOP or w[-1] in KW_UPTO:
                    continue
                # direcionado: 2+ palavras com sentido ("envío gratis", "geld terug") ou 1 palavra junto de um número
                # de oferta ("X% korting", "X+X gratis", "$ X off"); palavra solta ("entrega", "pago") ou número com
                # unidade ("X day", "X sekunden") é genérico demais para uma busca na Biblioteca
                nc = sum(1 for x in w if _kw_content(x))
                if nc < 2 and not (nc == 1 and any(x in ("X%", "X+X", "%", "$", "€", "£") for x in w)
                                   and not any(x in KW_UPTO for x in w)):
                    continue
                # pedaço entre duas frases ("50% OFF + FREE SHIPPING" → "off free"): descarta
                if n > 1 and (w[0] in KW_EDGE or (w[-1] in KW_FREE and (w[-2] in KW_EDGE or w[-2].endswith("%")))):
                    continue
                grams[" ".join(w)] = " ".join(toks[i:i + n])
        if (profiles.get(host) or {}).get("profile") == "dropshipping":
            g["nd"] += 1
            g["dh"].add(host)
            for x, raw in grams.items():
                g["n"][x] += 1; g["hosts"][x].add(host); g["niches"][x].add(r["niche"]); g["raw"][x][raw] += 1
        else:
            g["no"] += 1
            for x in grams:
                g["other"][x] += 1
    out = {}
    for cc, g in G.items():
        res = {}
        for x, c in g["n"].items():
            nh, nn = len(g["hosts"][x]), len(g["niches"][x])
            if nh < 3 or nn < 3 or x in g["kw"] or any(f" {x} " in f" {k} " for k in g["kw"]):
                continue
            lift = (c / max(g["nd"], 1)) / ((g["other"][x] + 1) / (g["no"] + 1))
            cat = next((name for name, rx in KW_CATS if re.search(rx, x)), None)
            # só oferta e persuasão: frases sem categoria ("every time", "elke dag") são texto solto ou do produto
            if lift < 2 or not cat:
                continue
            res[x] = {"nh": nh, "nn": nn, "lift": round(lift, 1), "ads": c, "cat": cat}
        for x in list(res):        # trecho coberto por expressão maior usada por quase as mesmas lojas
            for y in res:
                if y != x and f" {x} " in f" {y} " and res[y]["nh"] >= 0.7 * res[x]["nh"]:
                    res.pop(x, None)
                    break
        bi = lambda t: {" ".join(t.split()[i:i + 2]) for i in range(len(t.split()) - 1)}
        for x in sorted(res, key=lambda t: (len(t.split()), res[t]["nh"])):     # "X day money back" × "day money back guarantee"
            for y in res:
                if y != x and bi(x) & bi(y):
                    hx, hy = g["hosts"][x], g["hosts"][y]
                    if len(hx & hy) >= 0.8 * len(hx) and len(y.split()) >= len(x.split()):
                        res.pop(x, None)
                        break
        items = []
        for x, v in res.items():
            example = g["raw"][x].most_common(1)[0][0]
            items.append({"term": x.replace("X+X", "X+X"), "example": example, "cat": v["cat"], "hosts": v["nh"],
                          "niches": v["nn"], "lift": v["lift"], "ads": v["ads"],
                          "stores": sorted(g["hosts"][x], key=lambda h: h)[:6],
                          "score": v["nh"] * min(v["lift"], 8) * (1 + 0.3 * (len(x.split()) - 1)) * (1.5 if v["cat"] else 1)})
        items.sort(key=lambda i: -i["score"])
        out[cc] = {"drop_ads": g["nd"], "drop_hosts": len(g["dh"]), "other_ads": g["no"], "terms": items[:top]}
    return out


def market_summary(M, rows_all, profiles):
    """Por nicho×país: lojas, % de anúncios de lojas dropshipping, principais lojas e produtos."""
    for N in M["niches"]:
        rows = N.pop("_rows", None)
        if rows is None:
            continue
        per_host = defaultdict(int)
        for r in rows:
            for l in r["lojas"]:
                per_host[l["host"]] += l["active"]
        n_ads = sum(per_host.values()) or 1
        is_drop = lambda h: ((profiles.get(h) or {}).get("profile") == "dropshipping"
                             and not is_platform_host(h))   # links curtos/redes sociais não são loja
        drop = sum(n for h, n in per_host.items() if is_drop(h))
        N["hosts"] = len(per_host)
        N["drop_hosts"] = sum(1 for h in per_host if is_drop(h))
        N["drop_pct"] = round(100 * drop / n_ads)
        N["top_hosts"] = [{"host": h, "ads": n} for h, n in sorted(per_host.items(), key=lambda x: -x[1])
                          if is_drop(h)][:5]
        N["top_products"] = [{"name": r["name"], "active": r["active"], "cover": r["cover"], "key": r["key"],
                              "scale": bool(r["scale"])}
                             for r in sorted(rows, key=lambda r: (-(r["scale"] is not None), -r["active"]))[:3]]


def cmd_painel(con, a):
    """Gera a planilha interativa (site estático: index.html + capas) para o GitHub Pages.
    Cada segmento (Fixora, Europa...) tem suas próprias lojas, produtos, evolução e sugestões."""
    import shutil
    segs = segments(con)
    data = {"generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "segments": []}
    covers = set()
    mpath = os.path.join(a.data_dir, "mercado.db")
    mcon = db_open(a.data_dir, "mercado.db") if os.path.exists(mpath) else None
    market_rows = {}         # segmento → produtos das buscas de mercado (arquivo separado, carregado sob demanda)
    for sg in segs:
        D = {"id": sg["id"], "nome": sg["nome"], "paises": sg["paises"], "stores": [], "products": []}
        for st in stores_of(con, sg["id"], segs):
            S = store_state(con, st)
            kws = json.loads(st["keywords"] or "[]")
            is_kw = is_keyword_source(st)
            if not S:     # cadastrada, mas ainda sem coleta
                D["stores"].append({"name": st["name"], "kind": "keyword" if is_kw else "store",
                                    "query": ", ".join(kws), "country": st["country"], "pending": True})
                continue
            rows = rows_for(st, S)
            if is_kw:
                rows = [r for r in rows if not is_platform_row(r)]
            D["stores"].append({"name": st["name"], "kind": "keyword" if is_kw else "store", "query": ", ".join(kws),
                                "country": st["country"], "date": S["cur"]["run_at"][:10],
                                "prev": S["prev"]["run_at"][:10] if S["prev"] else None,
                                "sample": S["cur"]["n_ads"], "total": S["cur"]["total_reported"],
                                "products": len(rows), "runs": len(S["daily"]), "empty_since": empty_since(con, st["id"])})
            for r in rows:
                r["store"] = st["name"]
                r["kind"] = "keyword" if is_kw else "store"
                # coluna "Loja": numa busca por palavra-chave mostra o site de quem anuncia
                if is_kw:
                    lj = r.get("lojas") or [{"host": r["key"].split("/")[0], "active": r["active"]}]
                    r["loja"] = lj[0]["host"] if len(lj) == 1 else f"{len(lj)} lojas"
                else:
                    r["loja"] = st["name"]
                covers.update(x for x in [r["cover"]] + [ad["cover"] for ad in r["ads"]] if x)
                D["products"].append(r)
        D["stores"].sort(key=lambda x: (x["kind"] == "keyword", x["name"].lower()))   # lojas primeiro
        D["all"] = merge_all(D["products"])
        for r in D["products"] + D["all"]:      # link do produto em cada loja (lista "N lojas")
            links = loja_links(r["ads"])
            base = r.get("lojas") or [{"host": r["key"].split("/")[0], "active": r["active"]}]
            r["lojas"] = [dict(l, links=links.get(l["host"], []),
                               link=(links.get(l["host"]) or [{"url": None}])[0]["url"]) for l in base]
            # link embaixo do nome do produto = destino usado pelo maior número de anúncios, somando todas
            # as lojas (empate: prefere a página de produto)
            allx = [x for l in r["lojas"] for x in (l.get("links") or [])]
            if allx:
                r["link"] = max(allx, key=lambda x: (x["n"], x["type"] == "página de produto", -len(x["url"])))["url"]
        for r in D["all"]:
            r["store"] = "__all__"             # identifica a visão "Todas" (sources = entradas de origem)
        for r in D["products"] + D["all"]:
            r.pop("hist_ids", None)
        D["suggestions"] = []           # calculadas depois dos perfis (só lojas dropshipping)
        if mcon:
            D["market"], market_rows[sg["id"]] = market_state(mcon, sg)
            for r in market_rows[sg["id"]]:
                covers.update(x for x in [r["cover"]] + [ad["cover"] for ad in r["ads"]] if x)
        data["segments"].append(D)
    # perfil de cada site (🛒 dropshipping, 🏷️ marca, 🏬 marketplace...) com os motivos
    mrows = [r for rows in market_rows.values() for r in rows]
    shared = {l["host"] for D in data["segments"] for r in D["all"] if len(r["lojas"]) > 1 for l in r["lojas"]}
    shared |= {l["host"] for rows in market_rows.values() for r in rows if len(r.get("lojas") or []) > 1
               for l in r["lojas"]}      # mesmo produto vendido por outras lojas nas buscas do mercado
    shared |= {l["host"] for r in mrows if len(r["lojas"]) > 1 for l in r["lojas"]}
    profiles = host_profiles([con] + ([mcon] if mcon else []), shared)
    for D in data["segments"]:            # lojas candidatas da coleta diária (10 por segmento)
        D["suggestions"] = compute_suggestions(con, 10, D["id"], profiles)
    if getattr(a, "verify_suggestions", False) and any(D["suggestions"] for D in data["segments"]):
        if get_source(a) != "scrapecreators":
            print("Verificação do total das candidatas exige a fonte scrapecreators; pulando.", file=sys.stderr)
        else:
            verify_store_totals(con, [(x["host"], x["country"]) for D in data["segments"] for x in D["suggestions"]])
            for D in data["segments"]:
                for x in D["suggestions"]:
                    x["total"], x["total_date"] = store_total(con, x["host"])
            print(f"Créditos ScrapeCreators usados nas candidatas da coleta: {_SC.credits_used if _SC else 0}", file=sys.stderr)
    for D in data["segments"]:
        for x in D["suggestions"]:
            covers.update(c for c in [p["cover"] for p in x["products"]] + [ad["cover"] for ad in x["ads"]] if c)
    hosts_used = {l["host"] for D in data["segments"] for r in D["products"] + D["all"] for l in r["lojas"]}
    hosts_used |= {x["host"] for D in data["segments"] for x in D["suggestions"]}
    hosts_used |= {l["host"] for r in mrows for l in r["lojas"]}
    data["profiles"] = {h: profiles[h] for h in hosts_used if h in profiles}
    for D in data["segments"]:            # resumo de cada nicho (precisa dos perfis das lojas)
        if D.get("market"):
            market_summary(D["market"], market_rows[D["id"]], profiles)
            monitored = {d.removeprefix("m.").removeprefix("www.")          # monitoradas em qualquer segmento
                         for st in con.execute("SELECT domains FROM stores WHERE coalesce(active,1)=1 AND coalesce(market,0)=0")
                         for d in json.loads(st["domains"] or "[]")}
            D["market"]["candidates"] = market_candidates(D["market"], market_rows[D["id"]], profiles, monitored)
            D["market"]["keywords"] = market_keywords(mcon, {"id": D["id"]}, profiles)
    cands = [x for D in data["segments"] for x in ((D.get("market") or {}).get("candidates") or [])]
    if getattr(a, "verify_candidates", False) and cands:
        if get_source(a) != "scrapecreators":
            print("Verificação do total das candidatas exige a fonte scrapecreators; pulando.", file=sys.stderr)
        else:
            verify_store_totals(con, [(x["host"], x["cc"]) for x in cands])
            print(f"Créditos ScrapeCreators usados nas candidatas: {_SC.credits_used if _SC else 0}", file=sys.stderr)
    for x in cands:        # total de anúncios ativos na Biblioteca (último verificado; não gasta créditos)
        x["total"], x["total_date"] = store_total(con, x["host"])
    data["profile_names"] = {k: {"icon": v[0], "label": v[1]} for k, v in PROFILES.items()}
    data["repo"] = os.environ.get("GITHUB_REPOSITORY", "")
    os.makedirs(a.out, exist_ok=True)
    covers = {c for c in covers if os.path.exists(c)}
    if a.prune_market_covers and os.path.isdir(MARKET_COVERS_DIR):
        # capas do mercado de produtos que saíram da planilha: apaga (o ramo capas-mercado é recriado sem histórico)
        used = {os.path.normpath(c) for c in covers}
        gone = 0
        for root, _, files in os.walk(MARKET_COVERS_DIR):
            if os.sep + ".git" in root + os.sep or root.endswith(".git"):
                continue
            for f in files:
                pth = os.path.normpath(os.path.join(root, f))
                if f.endswith(".jpg") and pth not in used:
                    os.remove(pth)
                    gone += 1
        print(f"Capas do mercado: {len([c for c in used if c.startswith(MARKET_COVERS_DIR)])} em uso, "
              f"{gone} de produtos que saíram apagadas.", file=sys.stderr)
    for c in covers:                                          # só as capas usadas na planilha
        dst = os.path.join(a.out, c)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(c, dst)
    tpl = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "painel_template.html"),
               encoding="utf-8").read()
    for sid, rows in market_rows.items():     # produtos do mercado: um arquivo por segmento
        if rows:
            json.dump({"products": rows}, open(os.path.join(a.out, f"mercado-{sid}.json"), "w", encoding="utf-8"),
                      ensure_ascii=False, separators=(",", ":"))
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    open(os.path.join(a.out, "index.html"), "w", encoding="utf-8").write(tpl.replace("/*__DATA__*/null", payload))
    open(os.path.join(a.out, ".nojekyll"), "w").close()
    print(f"Planilha: {a.out}/index.html (" + ", ".join(f"{D['nome']}: {len(D['products'])} produtos"
          for D in data["segments"]) + f"; {len(covers)} capas)", file=sys.stderr)


# ---------------- CLI ----------------

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data-dir", default=os.environ.get("ADS_MONITOR_DIR", "ads-monitor"))
    sub = p.add_subparsers(dest="cmd", required=True)

    def scraping_opts(sp):
        sp.add_argument("--source", choices=["scrapecreators", "browser"],
                        help="fonte dos dados (padrão: scrapecreators se SCRAPECREATORS_API_KEY existir, "
                             "senão browser; ou $ADS_SOURCE)")
        sp.add_argument("--max-ads", type=int, default=150,
                        help="máx. de anúncios por busca (0 = todos). Na API: 30 anúncios = 1 crédito")
        sp.add_argument("--sort", choices=["impressions", "recent"], default="impressions",
                        help="com limite, mantém os de maior impressão (padrão) ou os mais recentes")
        sp.add_argument("--resolve-ads", type=int, default=60, help="anúncios lidos ao procurar páginas")
        sp.add_argument("--max-idle", type=int, default=4)
        sp.add_argument("--headful", action="store_true")
        sp.add_argument("--chromium-path", default=os.environ.get("CHROMIUM_PATH"))

    sp = sub.add_parser("add")
    sp.add_argument("--name", required=True)
    sp.add_argument("--page-id", action="append", default=[])
    sp.add_argument("--url", action="append", default=[], help="URL da Ad Library (com filtros)")
    sp.add_argument("--site", action="append", default=[], help="domínio da loja, ex.: lojax.com.br")
    sp.add_argument("--country", default="BR")
    sp.add_argument("--find-pages", action="store_true",
                    help="além do domínio, cadastrar as páginas que anunciam o site (traz também anúncios "
                         "dessas páginas que levam para outros sites)")
    scraping_opts(sp)

    sp = sub.add_parser("resolve")
    sp.add_argument("query", help="domínio ou nome da marca")
    sp.add_argument("--country", default="BR")
    scraping_opts(sp)

    sub.add_parser("list")
    sp = sub.add_parser("suggest", help="sugere lojas vistas nas palavras-chave (--verify: total na Biblioteca)")
    sp.add_argument("--top", type=int, default=10)
    sp.add_argument("--verify", action="store_true", help="1 crédito por loja: total de anúncios ativos")
    sp.add_argument("--source", choices=["scrapecreators", "browser"])
    sp = sub.add_parser("painel", help="gera a planilha interativa (site para o GitHub Pages)")
    sp.add_argument("--out", default="site")
    sp.add_argument("--prune-market-covers", action="store_true",
                    help="apaga de criativos/mercado as capas que não estão mais na planilha")
    sp.add_argument("--verify-suggestions", action="store_true",
                    help="consulta o total de anúncios ativos das lojas candidatas da coleta diária (1 crédito por loja)")
    sp.add_argument("--verify-candidates", action="store_true",
                    help="consulta o total de anúncios ativos das lojas candidatas na Biblioteca (1 crédito por loja)")
    sp = sub.add_parser("rekey", help="reagrupa produtos de todo o histórico com as regras atuais")
    sp.add_argument("--store", action="append", default=[])
    sp = sub.add_parser("sync")
    sp.add_argument("--file", default="lojas.json")
    sp = sub.add_parser("remove")
    sp.add_argument("--name", required=True)

    sp = sub.add_parser("run")
    sp.add_argument("--store", action="append", default=[], help="só estas lojas (padrão: todas)")
    sp.add_argument("--segment", action="append", default=[], help="só lojas destes segmentos (id)")
    sp.add_argument("--skip-today", action="store_true", help="pula lojas que já têm coleta hoje (disparo reserva)")
    sp.add_argument("--as-of", help=argparse.SUPPRESS)  # data simulada, para testes
    sp.add_argument("--covers-dir", default=os.environ.get("ADS_COVERS_DIR", "criativos"),
                    help="pasta das imagens de capa (padrão: criativos)")
    sp.add_argument("--no-covers", action="store_true", help="não baixar imagens de capa")
    scraping_opts(sp)

    sp = sub.add_parser("mercado", help="varredura de mercado por segmento (mercado.json)")
    sp.add_argument("--file", default="mercado.json")
    sp.add_argument("--sync-only", action="store_true", help="só registra os nichos (não gasta créditos)")
    sp.add_argument("--no-retry", action="store_true", help="não repete na hora as buscas que falharem")
    sp.add_argument("--now", help="varre agora este segmento (id) ou 'todos', sem esperar o intervalo; 'seg:termo' varre só as buscas daquele termo")
    sp.add_argument("--check", action="store_true", help="só diz se há varredura pendente (due=true/false)")
    sp.add_argument("--keep-days", type=int, default=120, help="dias de histórico do mercado (padrão 120)")
    sp.add_argument("--as-of", help=argparse.SUPPRESS)
    sp.add_argument("--covers-dir", default=os.environ.get("ADS_COVERS_DIR", "criativos"))
    sp.add_argument("--no-covers", action="store_true")
    scraping_opts(sp)

    sp = sub.add_parser("report")
    sp.add_argument("--store", action="append", default=[])
    sp.add_argument("--out", help="arquivo .md (padrão: imprime na tela)")
    sp.add_argument("--csv-dir", help="pasta para produtos.csv, historico.csv e anuncios.csv")
    sp.add_argument("--top", type=int, default=10)
    sp.add_argument("--history", type=int, default=7, help="nº de coletas na tabela de evolução")

    a = p.parse_args()
    con = db_open(a.data_dir)
    {"add": cmd_add, "resolve": cmd_resolve, "list": cmd_list, "sync": cmd_sync, "rekey": cmd_rekey, "painel": cmd_painel, "mercado": cmd_mercado, "suggest": cmd_suggest, "remove": cmd_remove,
     "run": cmd_run, "report": cmd_report}[a.cmd](con, a)


if __name__ == "__main__":
    main()
