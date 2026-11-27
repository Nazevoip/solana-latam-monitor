"""LatAm Solana Decentralization Monitor.

Takes a snapshot of where Solana's stake lives (country and hosting provider) from public mainnet RPC data,
saves it under data/, and renders the static dashboard in docs/index.html.

Run:
    python monitor.py                 # production: geolocates with the DB-IP Lite .mmdb files in geo/
    python monitor.py --geo ipapi     # local testing only (ip-api.com free tier is non-commercial)
"""
import argparse
import csv
import datetime as dt
import html
import json
import os
from collections import Counter, defaultdict
from pathlib import Path

import httpx

ROOT = Path(__file__).parent
DATA = ROOT / "data"
DOCS = ROOT / "docs"
GEO = ROOT / "geo"
RPC = os.environ.get("SOLANA_RPC", "https://api.mainnet-beta.solana.com")
LAMPORTS = 1_000_000_000

LATAM = {
    "AR": "Argentina", "BO": "Bolivia", "BR": "Brazil", "CL": "Chile", "CO": "Colombia", "CR": "Costa Rica",
    "CU": "Cuba", "DO": "Dominican Republic", "EC": "Ecuador", "GT": "Guatemala", "HN": "Honduras", "MX": "Mexico",
    "NI": "Nicaragua", "PA": "Panama", "PE": "Peru", "PR": "Puerto Rico", "PY": "Paraguay", "SV": "El Salvador",
    "UY": "Uruguay", "VE": "Venezuela",
}


# ---------- data collection ----------

def rpc(client, method, params=None):
    r = client.post(RPC, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []})
    r.raise_for_status()
    body = r.json()
    if "error" in body:
        raise RuntimeError(f"{method}: {body['error']}")
    return body["result"]


def validator_names(client):
    """Self-published validator names (on-chain validator-info records), keyed by identity pubkey."""
    out = {}
    accounts = rpc(client, "getProgramAccounts",
                   ["Config1111111111111111111111111111111111111", {"encoding": "jsonParsed"}])
    for acc in accounts:
        data = acc["account"]["data"]
        if not isinstance(data, dict) or data.get("parsed", {}).get("type") != "validatorInfo":
            continue
        info = data["parsed"]["info"]
        keys = info.get("keys", [])
        if len(keys) > 1:
            cfg = info.get("configData", {})
            out[keys[1]["pubkey"]] = {"name": (cfg.get("name") or "").strip()[:60],
                                      "website": (cfg.get("website") or "").strip()[:120]}
    return out


class MmdbGeo:
    """DB-IP Lite (CC BY 4.0) country + ASN databases."""

    def __init__(self):
        import maxminddb
        self.country = maxminddb.open_database(str(next(GEO.glob("dbip-country-lite-*.mmdb"))))
        self.asn = maxminddb.open_database(str(next(GEO.glob("dbip-asn-lite-*.mmdb"))))

    def lookup(self, ips):
        out = {}
        for ip in ips:
            c = self.country.get(ip) or {}
            a = self.asn.get(ip) or {}
            cc = (c.get("country") or {}).get("iso_code")
            asn = a.get("autonomous_system_number")
            org = a.get("autonomous_system_organization") or ""
            out[ip] = {"cc": cc, "asn": f"AS{asn} {org}".strip() if asn else "Unknown"}
        return out


class IpApiGeo:
    """ip-api.com batch endpoint. Free tier is for non-commercial use only: local testing, not production."""

    def lookup(self, ips):
        out = {}
        with httpx.Client(timeout=60) as c:
            for i in range(0, len(ips), 100):
                rows = c.post("http://ip-api.com/batch?fields=query,countryCode,as", json=ips[i:i + 100]).json()
                for r in rows:
                    out[r["query"]] = {"cc": r.get("countryCode") or None, "asn": r.get("as") or "Unknown"}
        return out


def second_opinion(ips):
    """Country per IP from RIPEstat's public geolocation endpoint, used only to cross-check LatAm placements."""
    import asyncio

    async def one(client, sem, ip):
        async with sem:
            try:
                r = await client.get("https://stat.ripe.net/data/maxmind-geo-lite/data.json",
                                     params={"resource": ip, "sourceapp": "latam-solana-monitor"})
                locs = [l for x in r.json()["data"]["located_resources"] for l in x["locations"]]
                return ip, (locs[0].get("country") if locs else None)
            except Exception:
                return ip, None

    async def run():
        sem = asyncio.Semaphore(4)
        async with httpx.AsyncClient(timeout=30) as client:
            return dict(await asyncio.gather(*(one(client, sem, ip) for ip in ips)))

    return asyncio.run(run())


def nakamoto(stakes, total):
    """How many entities (largest first) it takes to pass one third of total stake."""
    acc = 0
    for i, s in enumerate(sorted(stakes, reverse=True), 1):
        acc += s
        if acc > total / 3:
            return i
    return len(stakes)


def snapshot(geo_mode):
    with httpx.Client(timeout=120, headers={"User-Agent": "latam-solana-decentralization-monitor"}) as client:
        votes = rpc(client, "getVoteAccounts")
        nodes = rpc(client, "getClusterNodes")
        names = validator_names(client)
        epoch = rpc(client, "getEpochInfo")["epoch"]

    gossip_ip = {n["pubkey"]: (n.get("gossip") or "").rsplit(":", 1)[0] for n in nodes}
    validators = []
    for status, rows in (("active", votes["current"]), ("delinquent", votes["delinquent"])):
        for v in rows:
            if v["activatedStake"] <= 0:
                continue
            validators.append({
                "identity": v["nodePubkey"], "vote": v["votePubkey"], "status": status,
                "stake": v["activatedStake"] / LAMPORTS, "commission": v["commission"],
                "ip": gossip_ip.get(v["nodePubkey"]) or None,
                **names.get(v["nodePubkey"], {"name": "", "website": ""}),
            })

    ips = sorted({v["ip"] for v in validators if v["ip"]})
    geo = (IpApiGeo() if geo_mode == "ipapi" else MmdbGeo()).lookup(ips)
    second = second_opinion(ips)
    disputed = []
    for v in validators:
        g = geo.get(v["ip"], {}) if v["ip"] else {}
        v["country"] = g.get("cc") or "??"
        v["asn"] = g.get("asn") or "Unknown"
        other = second.get(v["ip"])
        # A validator only counts as Latin American when both geolocation sources agree.
        if other and other != v["country"] and (v["country"] in LATAM or other in LATAM):
            disputed.append({"name": v["name"], "identity": v["identity"], "stake": v["stake"],
                             "primary": v["country"], "second": other})
            v["country"] = "??"
        v.pop("ip")  # IPs are public in gossip, but the dashboard does not need to republish them

    total = sum(v["stake"] for v in validators)
    active = [v for v in validators if v["status"] == "active"]
    by_country, n_country = Counter(), Counter()
    by_asn = Counter()
    for v in validators:
        by_country[v["country"]] += v["stake"]
        n_country[v["country"]] += 1
        by_asn[v["asn"]] += v["stake"]

    latam = sorted((v for v in validators if v["country"] in LATAM), key=lambda v: -v["stake"])
    rank = {v["identity"]: i for i, v in enumerate(sorted(validators, key=lambda v: -v["stake"]), 1)}
    for v in latam:
        v["rank"] = rank[v["identity"]]
        v["share"] = v["stake"] / total

    latam_by_country = defaultdict(lambda: {"validators": 0, "stake": 0.0})
    for v in latam:
        latam_by_country[v["country"]]["validators"] += 1
        latam_by_country[v["country"]]["stake"] += v["stake"]

    return {
        "date": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"),
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "epoch": epoch,
        "geo_source": "ip-api.com (test)" if geo_mode == "ipapi" else "DB-IP Lite",
        "geo_disputed": {"validators": len(disputed), "stake": round(sum(d["stake"] for d in disputed)),
                         "list": disputed},
        "validators_total": len(validators),
        "validators_active": len(active),
        "validators_delinquent": len(validators) - len(active),
        "stake_total": round(total),
        "nakamoto_validators": nakamoto([v["stake"] for v in active], sum(v["stake"] for v in active)),
        "nakamoto_countries": nakamoto(list(by_country.values()), total),
        "nakamoto_providers": nakamoto(list(by_asn.values()), total),
        "countries": [{"cc": cc, "stake": round(s), "share": s / total, "validators": n_country[cc],
                       "latam": cc in LATAM} for cc, s in by_country.most_common()],
        "providers": [{"asn": a, "stake": round(s), "share": s / total} for a, s in by_asn.most_common(15)],
        "latam": {
            "validators": len(latam),
            "stake": round(sum(v["stake"] for v in latam)),
            "share": sum(v["stake"] for v in latam) / total,
            "in_top100": sum(1 for v in latam if v["rank"] <= 100),
            "by_country": [{"cc": cc, "name": LATAM[cc], **d, "share": d["stake"] / total}
                           for cc, d in sorted(latam_by_country.items(), key=lambda x: -x[1]["stake"])],
            "list": [{k: v[k] for k in ("rank", "name", "website", "identity", "vote", "country", "asn",
                                        "stake", "share", "commission", "status")} for v in latam],
        },
    }


# ---------- storage ----------

HISTORY_FIELDS = ["date", "epoch", "validators_total", "stake_total", "nakamoto_validators", "nakamoto_countries",
                  "nakamoto_providers", "latam_validators", "latam_share", "brazil_validators", "brazil_share",
                  "top_country", "top_country_share", "top_provider", "top_provider_share"]


def save(snap):
    (DATA / "snapshots").mkdir(parents=True, exist_ok=True)
    (DATA / "latest.json").write_text(json.dumps(snap, indent=1), encoding="utf-8")
    (DATA / "snapshots" / f"{snap['date']}.json").write_text(json.dumps(snap), encoding="utf-8")

    br = next((c for c in snap["latam"]["by_country"] if c["cc"] == "BR"), {"validators": 0, "share": 0})
    row = {"date": snap["date"], "epoch": snap["epoch"], "validators_total": snap["validators_total"],
           "stake_total": snap["stake_total"], "nakamoto_validators": snap["nakamoto_validators"],
           "nakamoto_countries": snap["nakamoto_countries"], "nakamoto_providers": snap["nakamoto_providers"],
           "latam_validators": snap["latam"]["validators"], "latam_share": round(snap["latam"]["share"], 6),
           "brazil_validators": br["validators"], "brazil_share": round(br["share"], 6),
           "top_country": snap["countries"][0]["cc"], "top_country_share": round(snap["countries"][0]["share"], 6),
           "top_provider": snap["providers"][0]["asn"], "top_provider_share": round(snap["providers"][0]["share"], 6)}
    path = DATA / "history.csv"
    rows = list(csv.DictReader(path.open(encoding="utf-8"))) if path.exists() else []
    rows = [r for r in rows if r["date"] != row["date"]] + [row]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        w.writeheader()
        w.writerows(rows)
    return rows


# ---------- dashboard ----------

def pct(x, digits=1):
    return f"{100 * x:.{digits}f}%"


def sol(x):
    return f"{x / 1e6:.1f}M" if x >= 1e6 else f"{x / 1e3:.0f}k" if x >= 1e3 else f"{x:.0f}"


def cc(code):
    return f'<span class="cc" data-cc="{code}">{code}</span>'


def t(en, pt):
    return f'<span lang="en">{en}</span><span lang="pt">{pt}</span>'


def bars(rows, label, value, highlight=lambda r: False, top=None):
    top = top or max(value(r) for r in rows)
    out = []
    for r in rows:
        w = 100 * value(r) / top
        cls = "bar hl" if highlight(r) else "bar"
        out.append(f'<div class="row"><div class="lbl">{label(r)}</div>'
                   f'<div class="track"><div class="{cls}" style="width:{max(w, 0.4):.2f}%"></div></div>'
                   f'<div class="val">{pct(value(r))}</div></div>')
    return "\n".join(out)


def trend_svg(history, key, w=640, h=120):
    pts = [(r["date"], float(r[key])) for r in history]
    if len(pts) < 2:
        return f'<p class="muted">{t("The trend line appears after a few daily snapshots.", "A linha de tendência aparece depois de alguns dias de coleta.")}</p>'
    lo, hi = min(p[1] for p in pts), max(p[1] for p in pts)
    span = (hi - lo) or 1
    xy = [(20 + i * (w - 40) / (len(pts) - 1), h - 20 - (v - lo) * (h - 40) / span) for i, (_, v) in enumerate(pts)]
    path = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(xy))
    return (f'<svg viewBox="0 0 {w} {h}" class="trend" role="img"><path d="{path}" fill="none" '
            f'stroke="var(--accent)" stroke-width="2"/><text x="20" y="{h - 4}" class="axis">{pts[0][0]}</text>'
            f'<text x="{w - 20}" y="{h - 4}" class="axis" text-anchor="end">{pts[-1][0]}</text></svg>')


def render(snap, history):
    L = snap["latam"]
    e = html.escape
    countries = snap["countries"][:15]
    latam_rows = "\n".join(
        f'<tr><td>{v["rank"]}</td><td>{e(v["name"]) or "<span class=muted>—</span>"}</td>'
        f'<td><a href="https://www.validators.app/validators/{v["identity"]}?locale=en&network=mainnet" '
        f'rel="noopener">{v["identity"][:6]}…{v["identity"][-4:]}</a></td><td>{cc(v["country"])}</td>'
        f'<td>{e(v["asn"][:34])}</td><td class="num">{v["stake"]:,.0f}</td><td class="num">{pct(v["share"], 3)}</td>'
        f'<td class="num">{v["commission"]}%</td></tr>' for v in L["list"])
    latam_countries = " · ".join(f'{cc(c["cc"])}: {c["validators"]} ({pct(c["share"], 2)})' for c in L["by_country"])
    attribution = ('<a href="https://db-ip.com">IP Geolocation by DB-IP</a> (CC BY 4.0)'
                   if snap["geo_source"] == "DB-IP Lite" else "ip-api.com (test run)")
    top = countries[0]

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>LatAm Solana Decentralization Monitor</title>
<meta name="description" content="Where Solana's stake lives, by country and hosting provider, with a focus on Latin America. Updated daily from public RPC data.">
<style>
:root{{--bg:#0b0d12;--card:#141821;--text:#e8ebf1;--muted:#8a93a6;--line:#232938;--bar:#4b5568;--accent:#14f195;--accent2:#9945ff}}
@media (prefers-color-scheme:light){{:root{{--bg:#f6f7fb;--card:#fff;--text:#141821;--muted:#5d6678;--line:#e3e6ee;--bar:#b9c0cf;--accent:#0a9f63;--accent2:#7a35d6}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
main{{max-width:980px;margin:0 auto;padding:28px 18px 60px}}h1{{font-size:26px;margin:0 0 4px}}h2{{font-size:18px;margin:0 0 12px}}
.muted{{color:var(--muted)}}a{{color:var(--accent2)}}.top{{display:flex;justify-content:space-between;gap:12px;align-items:flex-start;flex-wrap:wrap}}
button.lang{{background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:6px 10px;cursor:pointer}}
.lead{{font-size:17px;margin:18px 0 22px}}.lead b{{color:var(--accent)}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin-bottom:18px}}
.kpi,.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}}.card{{margin-bottom:16px}}
.kpi .v{{font-size:24px;font-weight:650}}.kpi .k{{color:var(--muted);font-size:13px}}
.row{{display:grid;grid-template-columns:190px 1fr 64px;gap:10px;align-items:center;margin:5px 0;font-size:14px}}
.lbl{{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}.track{{background:transparent;height:14px}}
.bar{{height:14px;border-radius:3px;background:var(--bar)}}.bar.hl{{background:var(--accent)}}.val{{text-align:right;font-variant-numeric:tabular-nums}}
table{{width:100%;border-collapse:collapse;font-size:13px}}th,td{{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left}}
th{{color:var(--muted);font-weight:500}}.num{{text-align:right;font-variant-numeric:tabular-nums}}.scroll{{overflow-x:auto}}
.trend{{width:100%;height:auto}}.axis{{fill:var(--muted);font-size:11px}}footer{{font-size:13px;color:var(--muted);margin-top:26px}}
html:not(.pt) [lang=pt],html.pt [lang=en]{{display:none}}
</style></head><body><main>
<div class="top"><div><h1>LatAm Solana Decentralization Monitor</h1>
<div class="muted">{t("Snapshot", "Retrato de")} {snap["date"]} · epoch {snap["epoch"]} · {t("updated daily", "atualizado todo dia")}</div></div>
<button class="lang" onclick="document.documentElement.classList.toggle('pt');names()">EN / PT</button></div>

<p class="lead">{t(f'Latin America runs <b>{L["validators"]} of {snap["validators_total"]}</b> staked Solana validators and holds <b>{pct(L["share"], 2)}</b> of the stake. {cc(top["cc"])} alone holds <b>{pct(top["share"])}</b>.',
                     f'A América Latina tem <b>{L["validators"]} de {snap["validators_total"]}</b> validadores Solana com stake e <b>{pct(L["share"], 2)}</b> do stake. O país com mais stake, {cc(top["cc"])}, tem <b>{pct(top["share"])}</b> sozinho.')}</p>

<div class="kpis">
<div class="kpi"><div class="v">{snap["nakamoto_validators"]}</div><div class="k">{t("validators control over 1/3 of stake (Nakamoto coefficient)", "validadores controlam mais de 1/3 do stake (coeficiente de Nakamoto)")}</div></div>
<div class="kpi"><div class="v">{snap["nakamoto_countries"]}</div><div class="k">{t("countries hold over 1/3 of stake", "países têm mais de 1/3 do stake")}</div></div>
<div class="kpi"><div class="v">{snap["nakamoto_providers"]}</div><div class="k">{t("hosting providers hold over 1/3 of stake", "provedores de servidor têm mais de 1/3 do stake")}</div></div>
<div class="kpi"><div class="v">{pct(L["share"], 2)}</div><div class="k">{t("of stake in Latin America", "do stake na América Latina")} · {L["in_top100"]} {t("in the top 100", "no top 100")}</div></div>
</div>

<div class="card"><h2>{t("Stake by country (top 15)", "Stake por país (top 15)")}</h2>
{bars(countries, lambda r: f'{cc(r["cc"])} <span class="muted">· {r["validators"]}</span>', lambda r: r["share"], lambda r: r["latam"])}
<p class="muted">{t("Number after the country = validators. Latin American countries are highlighted.", "Número depois do país = validadores. Países da América Latina em destaque.")}</p></div>

<div class="card"><h2>{t("Latin America", "América Latina")}</h2>
<p>{latam_countries or t("No staked validators found in Latin America.", "Nenhum validador com stake na América Latina.")}</p>
<div class="scroll"><table><thead><tr><th>{t("Rank", "Posição")}</th><th>{t("Name", "Nome")}</th><th>Identity</th><th>{t("Country", "País")}</th><th>{t("Provider", "Provedor")}</th><th class="num">SOL</th><th class="num">{t("Share", "Fatia")}</th><th class="num">{t("Fee", "Taxa")}</th></tr></thead>
<tbody>{latam_rows}</tbody></table></div></div>

<div class="card"><h2>{t("Stake by hosting provider (top 10)", "Stake por provedor de servidor (top 10)")}</h2>
{bars(snap["providers"][:10], lambda r: e(r["asn"][:40]), lambda r: r["share"])}</div>

<div class="card"><h2>{t("Latin America's share over time", "Fatia da América Latina ao longo do tempo")}</h2>
{trend_svg(history, "latam_share")}</div>

<div class="card"><h2>{t("Method", "Método")}</h2>
<p>{t("Stake and validators come from the public Solana mainnet RPC (getVoteAccounts, getClusterNodes). Each validator is placed by the IP address it announces in gossip. Validators behind proxies or relays may be placed where the relay is. Names are the validators' own on-chain validator-info records.",
       "Stake e validadores vêm do RPC público da Solana (getVoteAccounts, getClusterNodes). Cada validador é localizado pelo IP que ele anuncia na rede. Quem usa proxy ou relay pode aparecer no país do relay. Os nomes são os que os próprios validadores publicam on-chain.")}</p>
<p>{t(f'Every location is cross-checked with a second source (RIPEstat). A validator counts as Latin American only when both sources agree. Today {snap["geo_disputed"]["validators"]} validator(s) with {sol(snap["geo_disputed"]["stake"])} SOL were disputed and are shown as unknown.',
       f'Cada localização é conferida numa segunda fonte (RIPEstat). Um validador só conta como latino-americano quando as duas fontes concordam. Hoje {snap["geo_disputed"]["validators"]} validador(es) com {sol(snap["geo_disputed"]["stake"])} SOL ficaram em dúvida e aparecem como desconhecidos.')}</p>
<p><a href="data/latest.json">latest.json</a> · <a href="data/history.csv">history.csv</a> · {t("open data, free to reuse", "dados abertos, livres para reutilizar")}</p></div>

<footer>{t("Educational data only, not investment advice.", "Apenas dados educativos, não é recomendação de investimento.")} · {t("Geolocation", "Geolocalização")}: {attribution} · {t("Generated", "Gerado em")} {snap["generated_at"]}</footer>
</main>
<script>
if((navigator.language||'').toLowerCase().startsWith('pt'))document.documentElement.classList.add('pt');
function names(){{try{{const d=new Intl.DisplayNames([document.documentElement.classList.contains('pt')?'pt-BR':'en'],{{type:'region'}});
document.querySelectorAll('.cc').forEach(e=>{{const c=e.dataset.cc;e.textContent=c==='??'?'?':(d.of(c)||c);e.title=c}})}}catch(_){{}}}}
names();
</script>
</body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--geo", choices=["mmdb", "ipapi"], default="mmdb")
    args = ap.parse_args()
    snap = snapshot(args.geo)
    history = save(snap)
    DOCS.mkdir(exist_ok=True)
    (DOCS / "data").mkdir(exist_ok=True)
    (DOCS / "index.html").write_text(render(snap, history), encoding="utf-8")
    for f in ("latest.json", "history.csv"):
        (DOCS / "data" / f).write_bytes((DATA / f).read_bytes())
    L = snap["latam"]
    print(f"{snap['date']}: {snap['validators_total']} validators, Nakamoto {snap['nakamoto_validators']}, "
          f"top country {snap['countries'][0]['cc']} {pct(snap['countries'][0]['share'])}, "
          f"LatAm {L['validators']} validators {pct(L['share'], 2)}, geo={snap['geo_source']}")


if __name__ == "__main__":
    main()
