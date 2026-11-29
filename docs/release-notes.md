Smart Home Control: één lokale app voor Hue, Gree-airco, HomeWizard en Zigbee, als TrueNAS Custom App, met web-app en Android-app.

**Let op:** nog niet getest met echte apparaten. Elke adapter is getest tegen nep-apparaten die het echte protocol spreken, op basis van de officiële documentatie; in de app staan apparaten op "nog niet getest" tot ze werken. Zie `docs/testlog.md`.

## Installeren en bijwerken

- **Server op TrueNAS SCALE.** Installeer `ghcr.io/lvos04/my_house:0.3.1@sha256:b8185d8c5fb4af4ab2a69d692e44a70d5ce81e77766e6aeca7fb6f8681512258` via het standaard Custom App-formulier. [Installeren](installatie-truenas.md)
- **Bijwerken:** maak eerst een back-up. Bij het starten maakt de API zelf een database-dump in `backups/pre-migrate-….sql.gz` voordat hij de database bijwerkt. Bereid bij terugdraaien eerst de afzonderlijke kopie voor. [Offline terugvalkopie voorbereiden](onderhoud.md#offline-terugvalkopie-voorbereiden)
- **Eerst de server, dan de app.** De nieuwe Android-app herkent een oudere server niet op het thuisadres (de tunnel blijft werken).
- **GitHub-release vanaf 0.3.0.** Gebruik de releasebijlage `digests.json` voor de vaste tag en digest van de alles-in-één-image. De bijbehorende pakketlijst staat in `sbom.spdx.json`. [Custom App-formulier](../deploy/truenas/CUSTOM_APP.md)
- **Android bij een release met APK.** Download de bijgevoegde APK en installeer die (toestaan: *installeren uit onbekende bron*). Koppel via **Account › Telefoons** in de web-app. Had je de testversie 0.1.0 met de tijdelijke sleutel? Verwijder die eerst en koppel opnieuw.

## Wat is er nieuw in 0.3.2

- **Dataset met preset Apps:** de start accepteert nu een dataset met de datasetpreset Apps (NFSv4-ACL). Met Custom User uit brengt de app de ACL van haar eigen opslag terug tot de Unix-modus en zet de sleutels op 0600; bestaande sleutels blijven behouden. Bijwerken vanaf 0.3.1: zet bij **Update** de Tag op de nieuwe versie; datasets en instellingen blijven gelijk.

## Wat is er nieuw in 0.3.1

- **Start onder TrueNAS zichtbaar:** de eerste start met `shc_allinone.startpad` blijft draaien, zodat de modulenaam in **Workloads → View Logs** leesbaar is. Een mislukte start blijft 60 seconden staan met de oorzaak in het log. Bijwerken vanaf 0.3.0: zet bij **Update** de Tag op de nieuwe versie; datasets en instellingen blijven gelijk.

## Wat is er nieuw in 0.2.0

- **Installatie:** installatiewizard (`/installatie`) met controles vooraf, een helppagina per fabrikant (`/help`), en een formulier *Woning aanmaken* als er nog geen woning is. Thuis inloggen en live-updates werken ook met de tunnel aan.
- **Klimaat:** weekschema's met modus per blok (een blok zonder modus zet nooit een uitgeschakelde unit aan), comfortprofielen, een waakhond per zone, en experimenten die zelf van profiel wisselen. Commando's zijn pas "bevestigd" na uitlezing van de unit; een mislukt commando wordt opnieuw geprobeerd en zet nooit de verwarming uit.
- **Energie:** uurtotalen (snelle pagina's, ook na jaren), plausibiliteitscontrole van meterstanden, correcte zomer- en wintertijd, tarieven met T1/T2 en gas, kwaliteitslabels, vorige/volgende periode en een gestreamde export (uur, dag of ruw).
- **Back-ups:** automatische back-ups instellen in de app (wachtwoordzin, tijdstip, aantal, optioneel dagelijks een database-dump), inhalen na uitval, melding bij mislukken, herstellen en verhuizen via de app, en een herstelproef in een tijdelijke database. [Herstel oefenen in de webapp](onderhoud.md#herstel-oefenen-aanbevolen-elk-kwartaal)
- **Meldingen:** melding als de achtergronddienst niet reageert, en optioneel een push-bericht buiten de app (ntfy) als de worker of de back-ups stilvallen.
- **Beveiliging:** gebruikersbeheer en logboek (**Account**), telefoonrollen (bedienen, alleen kijken, beheren), telefoon-sleutels die na 180 dagen verlopen, beheer van gebruikers/telefoons/back-ups alleen in de web-app met wachtwoord, serverherkenning met controlevraag in de Android-app, certificaatcontrole vóór het versturen van een sleutel, strengere inlogrem, drie gescheiden containernetwerken.
- **Hue:** knoppen koppelen aan licht- en klimaatacties (met simuleren), een robuustere eventstream, en verwijderde lampen en scènes worden opgeruimd.
- **Software:** Python-pakketten uit een lock-bestand met hashes, wekelijkse audit, images ondertekend met cosign, en een release komt pas uit als alle tests (ook Android) slagen.

## Database-updates

- **0004:** telefoons die vóór versie 0002 zijn gekoppeld en nooit een vervaldatum kregen, vervallen nu 180 dagen na hun laatste gebruik (minstens 30 dagen na de update) en krijgen rol *Bedienen*. In het logboek staat per telefoon een regel. Wil je dat zo'n telefoon weer beheert, koppel hem dan opnieuw met rol *Beheren*.

De APK is ondertekend met de eigen release-sleutel uit de GitHub-geheimen, geschikt om zelf te installeren (niet via de Play Store). Zonder ingestelde sleutel bevat de release geen APK; zie `docs/installatie-truenas.md`.
