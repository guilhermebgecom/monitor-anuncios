"""Resumo de um teste de termos (workflow "Teste de termos"): para cada busca, total de anúncios
ativos na Biblioteca, % de anúncios de lojas 🛒 dropshipping na amostra, lojas dropshipping
diferentes e quantas delas ainda não aparecem em nenhuma busca/coleta do monitor.
Uso: python scripts/teste_termos.py <pasta do teste> [dados]"""
import os, sqlite3, sys
from collections import defaultdict
sys.argv, args = sys.argv[:1], sys.argv[1:]
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import monitor as m

tdir, ddir = args[0], (args[1] if len(args) > 1 else "dados")
def open_db(p):
    c = sqlite3.connect(p); c.row_factory = sqlite3.Row; return c
main = [open_db(os.path.join(ddir, f)) for f in ("monitor.db", "mercado.db") if os.path.exists(os.path.join(ddir, f))]
test = open_db(os.path.join(tdir, "mercado.db"))
prof = m.host_profiles(main + [test], set())

def host_of(row):
    import json
    links = m.ad_links(json.loads(row["data_json"] or "{}"))
    keys = [m.product_key(l) for l in links if m.product_key(l)]
    return keys[0].split("/")[0] if keys else None

known = set()
for c in main:
    for r in c.execute("SELECT data_json FROM ads"):
        h = host_of(r)
        if h: known.add(h)
is_drop = lambda h: (prof.get(h) or {}).get("profile") == "dropshipping" and not m.is_platform_host(h)

rows = []
for s in test.execute("SELECT id, name, niche, keywords, country FROM stores WHERE market=1 ORDER BY id"):
    run = test.execute("SELECT total_reported, status FROM runs WHERE store_id=? ORDER BY id DESC LIMIT 1", (s["id"],)).fetchone()
    per = defaultdict(int)
    for a in test.execute("SELECT data_json FROM ads WHERE store_id=?", (s["id"],)):
        h = host_of(a)
        if h and not m.is_platform_host(h): per[h] += 1
    n = sum(per.values())
    dh = [h for h in per if is_drop(h)]
    rows.append(dict(niche=s["niche"], term=__import__("json").loads(s["keywords"])[0], cc=s["country"],
                     total=run["total_reported"] if run else None, status=run["status"] if run else "—",
                     ads=n, hosts=len(per), drop_pct=round(100 * sum(per[h] for h in dh) / n) if n else 0,
                     drop_hosts=len(dh), new_drop=len([h for h in dh if h not in known]),
                     top=", ".join(f"{h} ({per[h]})" for h in sorted(dh, key=lambda h: -per[h])[:4])))

out = ["| Nicho | Busca | Ativos na Biblioteca | Amostra | Lojas | % drop | Lojas drop | Novas drop | Principais lojas drop |",
       "|---|---|---|---|---|---|---|---|---|"]
for r in rows:
    out.append(f"| {r['niche']} | {r['term']} ({r['cc']}) | {r['total'] if r['total'] is not None else '—'} | {r['ads']} ({r['status']}) | "
               f"{r['hosts']} | {r['drop_pct']}% | {r['drop_hosts']} | {r['new_drop']} | {r['top']} |")
txt = "\n".join(out)
print(txt)
if os.environ.get("GITHUB_STEP_SUMMARY"):
    open(os.environ["GITHUB_STEP_SUMMARY"], "a").write("## Teste de termos\n\n" + txt + "\n")
import json
json.dump(rows, open(os.path.join(tdir, "resultado.json"), "w"), ensure_ascii=False, indent=1)
