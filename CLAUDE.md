# CLAUDE.md: my_house

Algemene regels: de CLAUDE.md van de werkmap (repo orchestrator).

## Wat dit is

Bestaande app, geen eigen dienst van het platform: lokaal smart-home zonder cloud of Home Assistant (Hue, Gree,
HomeWizard, Zigbee). Web-PWA en Android-app; klimaat, energie, exports, meldingen. De boiler wordt nooit geschakeld (README).
Python (FastAPI, asyncpg, Alembic, PostgreSQL), React/Vite, Kotlin. Heeft géén enrollment bij de Hub; de Hub praat via een
adapter met de bestaande routes.

## Mappen

- `apps/api/src/shc_api/` (`routers`, `worker`, `migrations`, `backup.py`, `herstel.py`, `migration_source.py`,
  `connector*.py`, `hub_keys.py`, `energy.py`, `climate.py`), `apps/web` (React/Vite, Playwright in `e2e`), `apps/android`.
- `integrations/` (apparaatadapters, eigen `pyproject.toml` en tests), `infra/` (`compose`, `e2e`, `scripts`, `tests`),
  `tools/`, `deploy/` (`allinone`, `manifest`, `truenas`), `.forgejo/ci/` (alle CI-scripts), `docs/` (`api.md`,
  `architectuur.md`, `installatie-truenas.md`, `platform-v2`, `adr`).

## Commando's (zoals de CI, `.forgejo/workflows/ci.yml`; er is geen Makefile)

- Backend: `bash .forgejo/ci/python.sh backend`, `ruff check apps/api/src apps/api/tests`,
  `ruff check --config apps/api/pyproject.toml infra/scripts infra/e2e infra/tests tools`, ruff op `integrations`,
  `python -m pytest -q integrations/tests`, `bash .forgejo/ci/backendproef.sh` (API, engine, migraties, versiewissels).
- Web (in `apps/web`): `npm ci && npm run typecheck && npm test && npm run build && npm audit --omit=dev --audit-level=high`;
  browsertests `bash .forgejo/ci/postgresproef.sh e2e`.
- Infra: `python3 -m unittest discover -s infra/tests -v`, `bash infra/scripts/validate_compose.sh`, shellcheck, `check_dockerfile_digests.py`.
- Bronnen: `bash .forgejo/ci/broncontrole.sh` (contract en Peil); manifest met `jl-manifest validate --strict`.
- Android: `./gradlew :core:test :app:verifyPaparazziDebug :app:assembleDebug :app:assembleRelease` (`android.yml`).

## Zwaar (stackslot)

`backendproef.sh` en `postgresproef.sh` (PostgreSQL), de browsertests (Chromium), de alles-in-één-image met containerproef
(rechten, Zigbee, HTTP, dump, versleuteld herstel A naar B), `containerproef.sh stack` met Trivy, en de Android-bouw
(Gradle). Via `.lokaal/stackslot nice -n 10 <cmd>`. Ruff en `integrations/tests` zijn licht.

## Interfaces (deel 2 van het projectoverzicht)

- **Hub-adapter** (`ai-server-manager/apps/api/src/hub/adapters/my_house.py`): koppelcode met rol viewer via
  `POST /api/v1/pairing/redeem`. De Hub-CI pint my_house (job `woning`); wijzig pairing en rollen niet onaangekondigd.
- **home-control-hub** leest energie via `/api/v1/pairing/identity`, `/api/v1/clients/self`, `/api/v1/homes`,
  `/api/v1/homes/{id}/…` en `/api/v1/energy/limits`. Wijziging daarin raakt HCH.
- **Pins en kopieën:** contractkopie 1.3 en Peil-kopie (`broncontrole.sh`), validatorpin `ASF_COMMIT` in `ci.yml`. De
  pin kwam later dan die van de andere repos (PR 29); nooit lokaal aanpassen, bijwerken is een orchestratiestap
  (skill `contractkopie-pins`).
- Poort 8080 naar 8088; README pint een image-digest.

## Valkuilen

- Herstel leegt tabellen met `TRUNCATE … RESTART IDENTITY` (`backup.py`); proefherstel gebruikt een tijdelijke database en
  `DROP DATABASE … WITH (FORCE)` (`cli.py`): de naam moet altijd de staging-database zijn.
- De migratiebron pauzeert schrijven met triggers (`migration_source.py`); een onderbreking mag niets blijvend blokkeren.
- Migraties alleen toevoegend, met voor/na-proef; historische versiewissels staan in `backendproef.sh`.
- De boiler nooit schakelen, ook niet in tests of simulators.
- Niets op een echte NAS of met echte apparaten gevalideerd.

## CI-belasting en `[skip ci]`

- `[skip ci]` in een commitmelding mag alleen bij commits zonder code- of configwijziging (bijvoorbeeld alleen notities
  of docs die geen test leest). Twijfel: niet gebruiken.
- Een push naar een taakbranch (`ccr-*`, `rol/*`) draait alleen de snelle jobs (backend, web, compose). De zware jobs
  (e2e, Custom App-rechten en migratiebewijs, images/rooktest/browsertests, Android) draaien bij een PR, een push naar
  `main` of `hotfix-*`, tags en `workflow_dispatch`.
- Afvinkroute: definitief afvinken op ccr vereist een groene `workflow_dispatch`-run met de volledige set, of de groene
  PR. Start: `.lokaal/forgejo/ci.sh start my_house ccr-c133d7a0-kuz1cv ci.yml` (en `android.yml` als de wijziging de
  app raakt), daarna `VOLLEDIG=1 .lokaal/forgejo/ci.sh wacht my_house <getoonde tip-sha>`. Nooit `release.yml`
  dispatchen. Een handmatige run wordt nooit door een latere push geannuleerd.
- `paths-ignore` in `.forgejo/workflows/ci.yml` noemt alleen bestanden die geen job leest; docs die tests controleren
  (`docs/platform-v2/**`, `docs/onderhoud.md`, README en dergelijke) starten de CI wel.
