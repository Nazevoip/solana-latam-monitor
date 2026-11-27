# LatAm Solana Decentralization Monitor

A daily, open tracker of where Solana's stake lives, by country and by hosting provider, with a focus on Latin America.

**Dashboard:** https://nazevoip.github.io/solana-latam-monitor/

## What it measures
- Stake by country and by hosting provider (ASN).
- Nakamoto coefficients: how many validators, countries or providers it takes to pass one third of the stake.
- Every staked validator located in Latin America: name, stake, share, commission and provider.
- A daily history (`data/history.csv`), so the trend is visible over time.

## Data and method
- Validators and stake come from the public Solana mainnet RPC (`getVoteAccounts`, `getClusterNodes`). Names come from the validators' own on-chain validator-info records.
- Each validator is placed by the gossip IP it announces. Validators behind proxies or relays may show up where the relay is.
- Geolocation: [IP Geolocation by DB-IP](https://db-ip.com), DB-IP Lite, CC BY 4.0.
- Every location is cross-checked with RIPEstat's public geolocation data. A validator counts as Latin American only when both sources agree; disputed ones are shown as unknown and listed in `latest.json`.
- The dashboard does not republish IP addresses.
- A GitHub Action runs `monitor.py` every day at 09:17 UTC. It commits `data/latest.json`, `data/history.csv` and a dated snapshot, then rebuilds `docs/index.html`.

## Run it yourself
```bash
pip install -r requirements.txt
# put dbip-country-lite-*.mmdb and dbip-asn-lite-*.mmdb in geo/ (see .github/workflows/daily.yml)
python monitor.py
```

## Português
Painel aberto, atualizado todo dia, mostrando onde fica o stake da Solana: por país e por provedor de servidor, com foco na América Latina. Os dados são públicos e livres para reutilizar.

Apenas dados educativos, não é recomendação de investimento. Licença MIT.
