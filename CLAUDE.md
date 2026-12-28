# efaktura-radar — instruks for Claude Code-økter

Peppol/EHF-mottaksradar (Python CLI + SQLite): sjekker hvilke norske virksomheter som kan
motta EHF-faktura mot Peppol SML (DNS) og SMP (HTTPS), med tidsserie og endringsvarsling.
Teknisk spike for e-fakturaplikten i bokføringsloven § 10 annet ledd (i kraft 2027-01-01).
Les `README.md`.

## Særegenheter — avviker fra resten av porteføljen
- **HTTPS-remote** (`https://github.com/ValiantEvers/efaktura-radar.git`) — eneste repo som
  ikke står på SSH. `repos.tsv` bruker SSH-form, så friske kloner via sync-all blir SSH.
- **Radar-cronen committer selv:** `radar.yml` (GitHub Actions) kjører radaren og committer
  resultater i `data/` rett til `main` (`[skip ci]`). Derfor: **alltid `git pull --rebase`
  før push** — lokale commits må rebases over cron-commits.

## Semantikk (ikke svekk disse garantiene)
- `verified`-flagget er sant **kun** når et SMP-svar faktisk er lest, eller DNS svarte
  NXDOMAIN — aldri fra antatt mottaksstatus.
- Rene DNS-runder overskriver ikke tidligere SMP-funn (dokumenttype-felter beholdes).
- HTTP-feil er ERROR, ikke en observasjon. Hastevarsler markeres sendt straks etter
  sending, så en digest-feil ikke re-sender dem.
- `data/foer-og-etter/` er før-bildet fra 2026-12-24 og kan ikke tas på nytt. Filene endres
  eller slettes aldri. Unntaket er `frafall.json`: den er regnet ut, ikke målt (se steg 2).

## Før og etter: det som gjenstår
Kjøres fra repo-rota, i Git Bash eller PowerShell. Kjør `git pull --rebase` først, så
`data/status.csv` (kontrollene) er fra siste radarrunde. Stopper en kommando (kode 3), er
ingenting lagret med mindre meldingen sier noe annet. Rett feilen og kjør den på nytt samme dag.
Blir en kommando avbrutt midt i lagringen, er svarene hele, men noen filer kan mangle det riktige
navnet. Neste kommando sier da hvilke `.tmp`-filer som skal hete hva. `git status` viser dem ikke.

1. **30. eller 31. desember 2026, kontrollmåling.** Kan ikke tas senere: plikten gjelder fra
   2027-01-01.
   ```
   cp -r data/foer-og-etter data/foer-og-etter-kontroll
   .venv/Scripts/efaktura-radar foer-etter maal etter --mappe data/foer-og-etter-kontroll
   ```
   Kjør `cp` bare én gang. «etter» betyr her kontrollen. Glemmer du `--mappe`, havner svaret der
   januar-målingen skal ligge: flytt da `etter.csv`, `etter.json` og `sammenligning.json` til
   kontrollmappa. Commit mappa, og bytt «planlagt» i README med resultatet.
2. **Slutten av januar 2027, etter-måling. Alt samme dag.** Registerfila er på rundt 155 MB, og
   adressen gir alltid dagens utgave. Den sier ikke når et selskap gikk ut av
   Merverdiavgiftsregisteret, så den kan ikke hentes senere.
   ```
   .venv/Scripts/efaktura-radar foer-etter maal etter
   curl.exe -f -D - -o enheter-januar.csv.gz https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv
   ```
   Datoen til `--registerdato` står i filnavnet i svaret fra `curl` (`content-disposition`).
   Sett den inn for ÅÅÅÅ-MM-DD:
   ```
   .venv/Scripts/efaktura-radar foer-etter frafall --register enheter-januar.csv.gz --registerdato ÅÅÅÅ-MM-DD
   .venv/Scripts/efaktura-radar foer-etter stabilitet etter
   ```
   `frafall` stopper hvis datoen er en annen enn måledagen. Er fila virkelig fra en annen dag,
   legg til `--annen-dag`. Ble `frafall.json` regnet ut med feil dato eller fil, kan den slettes
   og regnes ut på nytt så lenge registerfila finnes. `stabilitet` nekter til det er gått ti
   minutter siden målingen. Registerfila er i `.gitignore`; slett den når alt er pushet.
3. **Skriv resultatet i README:** hovedtallet er `all_drawn` i `frafall.json`, og tallet ved
   siden av er `still_qualify`, etter regelen «Selskaper som forsvinner». Regelen og rekkefølgen
   på grunnene ble bestemt før svaret var kjent og endres ikke etterpå.
4. Kjør testene (de regner også over de nye filene), og commit `data/`.
5. Arkiver repoet først når dette er pushet. Et arkivert repo kan bare leses.

## Bygg / verifisering
- Python 3.13; `dnspython` + `httpx`. `python -m venv .venv` → `pip install -e .`
- `pytest -m "not live"` er standard (183 tester per 2026-12-25, ingen nettverk);
  `pytest -m live` krever ekte DNS og kjøres bevisst/lokalt. HTTP-klientene mot Brreg/SMP
  er mock-testet i suiten og verifisert i driften (Actions-rundene, se README «Status»).
- `ruff check .` og `mypy --strict` skal være rene. CI: `ci.yml`.
