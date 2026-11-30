# Smart Home Control installeren als standaard Custom App

Open in TrueNAS **Apps › Discover Apps › Custom App**. Eén image bevat de webinterface, API, worker, database en broker. Voor de eerste installatie heb je een lege, eigen dataset, een vrije hostpoort en de vaste tag en digest van de gepubliceerde alles-in-één-image nodig.

De alles-in-één-image voor release `v0.3.2` staat op het openbare GHCR. Download `digests.json` bij de release. Controleer dat `app_id` gelijk is aan `smart-home` en dat `image`, `tag` en `digest` overeenkomen met het manifest. [Release v0.3.2](https://github.com/lvos04/my_house/releases/tag/v0.3.2) · [Manifest van my_house](../manifest/my_house.manifest.yaml)

> **Bijwerken vanaf 0.3.0, 0.3.1 of 0.3.2: wissel eenmalig het startargument.** Vervang bij de update naar 0.3.3 in hetzelfde **Edit** het laatste argument `shc_allinone.start_…` door `shc_allinone.start`. Doe je dat niet, dan stopt de container direct met `No module named shc_allinone.start_…` en start TrueNAS hem steeds opnieuw (herstartlus). [Updaten en terugdraaien](#updaten-en-terugdraaien)

## Naam, image en container

| Veld in het formulier | Wat je invult |
|---|---|
| Application Name | `smart-home`. |
| Image › Repository | `ghcr.io/lvos04/my_house`. |
| Image › Tag | Vul `0.3.2@sha256:f29eb9ebce6266aa88781622ea2c94d40013a65258407cef3832c5a3e596d7d7` in. Accepteert het formulier alleen een losse tag, vul dan `0.3.2` in. Controleer de opgehaalde digest vóór ingebruikname volgens **Opslaan en controleren**. |
| Image › Pull Policy | Kies *Pull the image if it is not already present on host*. |
| Timezone | Kies de tijdzone van je woning. |
| Entrypoint en Command | Gebruik als Entrypoint `/opt/venv/bin/python`. Voeg als drie afzonderlijke argumenten `-IBu`, `-m` en `shc_allinone.start` toe. Dit startpad is vanaf 0.3.3 in elke versie gelijk, dus bij een update blijft het staan. Een image tot en met 0.3.2 kent het niet en start er niet mee. De app weigert een oudere build op opslag waarop al nieuwere software draaide; terugdraaien gaat via de terugvalprocedure hieronder. |
| Environment Variables | Laat leeg bij de basisinstallatie. De app maakt zelf haar sleutels op de eigen dataset. Vul desgewenst `HUB_URL` in als webadres voor de link ‘Terug naar de Hub’. Laat `HUB_ENROLLMENT_TOKEN` en `HUB_KEY_FINGERPRINT` weg. Deze versie ondersteunt geen automatische Hub-koppeling via het formulier. |
| Restart Policy | Kies **Unless Stopped**. |
| Disable Builtin Healthcheck, TTY en Stdin | Laat alle drie uit. |

### Zigbee-stick (alleen als je er een hebt)

Zonder stick sla je **Devices** over. Zigbee blijft dan uit en de kerndiensten kunnen normaal starten.

1. Kies in de apparatenlijst van het TrueNAS-formulier de seriële coördinator van jouw stick. Neem het getoonde **Host Device** over. De vorm is `/dev/serial/by-id/<NAAM-VAN-JE-STICK>`. Vul bij **Container Device** `/dev/zigbee` in.
2. De standaardadapter is `ember`. Vereist de stick een andere adapter, zet bij **Environment Variables** vóór het eerste gebruik `SHC_ZIGBEE_ADAPTER` op het type van de stick. Andere ondersteunde waarden zijn `zstack`, `deconz`, `zigate` en `zboss`. Bestaande Zigbee-configuratie blijft bewaard.
3. De diensten draaien als gebruiker 568. Voor Zigbee moet deze gebruiker de stick kunnen lezen en schrijven en moet de kernel de Zigbee-procesrechten kunnen begrenzen. Ontbreekt de stick in het formulier of blijft de donglecheck uit, laat Zigbee uit en controleer de apparaatkeuze, rechten en diagnose. De gewone healthcheck meet de kerndiensten.

Het manifest laat de apparatenlijst leeg omdat de standaard alleen vaste hostapparaten kan vastleggen (Z-17, Z-21). Apparaatdoorgifte op jouw TrueNAS-versie (D01) is **NIET GEVALIDEERD (echte NAS)**. Toegang tot de stick en de werking van een echte sensor (D13) zijn **NIET GEVALIDEERD (hardware)**.

## Beveiliging, netwerk en opslag

| Veld in het formulier | Wat je invult |
|---|---|
| Privileged en Capabilities | Laat Privileged uit en de lijst met extra capabilities leeg. |
| Custom User | Laat uit voor de standaardstart van de image. De bewaker bereidt de eigen opslag voor, zet de sleutels op modus 0600 en laat de diensten als gebruiker en groep 568 draaien. |
| Host Network en Ports | Laat Host Network uit. Voeg één TCP-poort toe met **Container Port** `8080` en **Host Port** `8088` als die vrij is (D03). Kies bij een conflict een vrije hostpoort. PostgreSQL en MQTT blijven intern. |
| Networks en Custom DNS | Laat de standaardinstellingen staan. |
| Portals | Naam `Smart Home Control`, schema `http`, gekozen hostpoort en pad `/`. |
| Storage › Add › Host Path | Kies in de datasetkiezer je eigen, voor de eerste installatie lege dataset, bijvoorbeeld `/mnt/<POOL>/<DATASET>` (D02). Vul bij **Mount Path** `/appdata` in en laat **Read Only** uit. Hier staan onder andere de database, sleutels en back-ups. Zie hieronder voor de rechten van de dataset. |
| Resources › CPUs / Memory | Laat de CPU- en geheugenlimieten uit, zoals in het manifest. |
| Labels en GPU | Laat eigen labels leeg en de GPU uit. |

### Rechten van de dataset

Maak de dataset met de **Dataset Preset** Apps. Kies daarna in TrueNAS bij die dataset **Edit Permissions → Strip ACL**, recursief, met eigenaar en groep `apps` (568). Dit is de voorgeschreven weg.

De app accepteert ook een NFSv4-ACL waarin alleen owner@, de gebruiker apps (568), root en builtin_administrators (544) meer dan metadata krijgen. Geeft de ACL ook group@, everyone@, builtin_users (545) of een andere partij toegang, dan start de app niet. Het log toont dan **Wacht op rechtenherstel** met het pad, de eigenaar, de modus, de regels die weg moeten, de foutcode en de herstelstap "Strip ACL (recursief) op de dataset <naam> in TrueNAS". De container stopt niet. De healthcheck blijft unhealthy en de app controleert elke 30 seconden opnieuw. Zodra de rechten kloppen, start ze vanzelf. Herstart de app na **Strip ACL** toch eenmalig (**Stop**, daarna **Start**), zodat de hele start, inclusief de voorbereiding van de opslag, opnieuw begint.

## Opslaan en controleren

1. Sla het formulier op. De app start direct. Leg de tag en digest vast.
2. Vergelijk de opgehaalde digest voor deze repository met het releasebewijs (teruglezing via `app.image.query`, veld `repo_digests`). Wacht bij een ontbrekende of afwijkende digest met ingebruikname. Controleer de ingebouwde healthcheck en open de portal. De HTTP-monitor verwacht op `/readyz` status 200, met een time-out van 8 seconden en een interval van 60 seconden. Bij een fout open je het opstartlog in **Workloads → View Logs**. Een rechten- of opslagfout noemt de stap, het pad en de foutcode; de app wacht dan en probeert het elke 30 seconden opnieuw. Mislukt de start om een andere reden, dan staat de oorzaak in het log en blijft de container nog 60 seconden draaien.
3. Maak op het vertrouwde netwerk de eerste beheerder en woning aan. Maak direct een tweede beheerder via **Account › Gebruikers › Gebruiker toevoegen**. Kies de rol **Beheerder** en controleer de tweede aanmelding in een apart browservenster.
4. Open **Systeem › Installatiewizard** en stel onder **Systeem › Back-ups en bewaren** de volledige versleutelde back-up in. Leg vast hoeveel gegevensverlies (RPO) en hersteltijd (RTO) aanvaardbaar zijn (D16). Bewaar de wachtwoordzin apart van de back-up. [Toegang herstellen bij een vergeten wachtwoord](../../docs/onderhoud.md#wachtwoord-vergeten)

## Updaten en terugdraaien

Bewaar de huidige tag en digest. Controleer de volledige back-up, stop de app en maak in TrueNAS een snapshot van de hele dataset. Kies bij **Edit** de nieuwe vaste versie met digest en sla op met **Update**. Entrypoint en argumenten blijven staan; je hoeft geen startmodule meer op te vragen. Controleer de digest, gezondheid en aanmelding voordat je verdergaat.

**Bestaande installatie met een `shc_allinone.start_…`-argument (0.3.0 tot en met 0.3.2).** Die naam bestaat alleen in de image waar hij bij hoort. Vervang bij de update naar 0.3.3 in hetzelfde **Edit** het laatste argument eenmalig door `shc_allinone.start`. Dat is één formulierronde. Laat je het oude argument staan, dan stopt de 0.3.3-container direct met `No module named shc_allinone.start_…` en start TrueNAS hem met **Unless Stopped** steeds opnieuw (herstartlus). Zet dan alsnog in **Edit** het argument `shc_allinone.start` en sla op met **Update**. Er gaan geen gegevens verloren, want de start stopt vóór de opslag wordt aangeraakt.

Zet je alleen de Tag terug op een oudere versie vanaf 0.3.3, dan weigert de app de start op opslag waarop al nieuwere software draaide. Het log noemt dan de versie die op de opslag draaide; na 60 seconden stopt de container en start TrueNAS hem opnieuw. Zet de Tag dan terug op die versie, of volg de terugvalprocedure hieronder. Een image tot en met 0.3.2 kent `shc_allinone.start` niet en stopt direct met `No module named shc_allinone.start`, vóór de opslag wordt aangeraakt. Terug naar 0.3.2 of ouder gaat alleen met het eigen `shc_allinone.start_…`-argument van die versie (de naam uit **Workloads → View Logs** van die versie, opgevraagd met `shc_allinone.startpad`), of via de terugvalprocedure hieronder.

Voor terugdraaien hoort bij de vorige versie een **schrijfbare kloon van de snapshot van vóór de update**. Houd beide workers gestopt. Bereid de kloon met de huidige image offline voor. Pas na de bevestigde eindmelding en exitcode 0 start je de bijpassende vorige versie via het formulier van de afzonderlijke terugvalapp, met het vrijgegeven terugval-ID en het alleen-lezen startbestand. De oorspronkelijke dataset blijft beschikbaar. [Offline terugvalkopie voorbereiden](../../docs/onderhoud.md#offline-terugvalkopie-voorbereiden)
