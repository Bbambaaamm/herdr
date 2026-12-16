# 📌 HERDR — živá architektonická nástěnka

> Read-only vizualizace, nikoli nový scheduler, backlog nebo autorizační zdroj. Autorita: [#53](https://github.com/Bbambaaamm/herdr/issues/53), [architektura](OVERVIEW.md), [#84](https://github.com/Bbambaaamm/herdr/issues/84).
> Výchozí inventura: 7. 12. 2026, main `28726e6f0b8b0c52a6e3d01911c64939bdca6f8e`. Fyzický runtime nebyl tímto auditem ověřen.

## 1. Architektura — předloha pro provázky

```mermaid
flowchart TD
 I["GitHub / schválený vstup"] --> H["Hermes · plánování"]
 H --> T["Herdr · durable TaskGraph"]
 T --> S["Scheduler · závislosti"]
 S --> A["Admission · grants / budget / fencing"]
 A --> W["Izolovaný worker · sandbox"]
 W --> R["Router v5 · modely / nástroje"]
 R --> E["Evidence / recovery"]
 E --> V["Validátory / nezávislé review"]
 V --> C["Projektové CI / draft PR"]
 T --> M["Machine City · read-only"]
 E --> M
 A -.-> P["Host policy / Worker01 / staging"]
 C -.-> N["Autonomní následník · S6"]
 classDef source fill:#dcebf9,stroke:#42678c,color:#172b40
 classDef pending fill:#fff0ce,stroke:#b18122,color:#44320f
 class I,H,T,S,A,W,R,E,V,C,M source
 class P,N pending
```

Modrá = dokumentovaný architektonický kontrakt, nikoli ověřený provozní spoj. Plná čára = zamýšlená vazba dle OVERVIEW; přerušovaná = doplňující/akceptační vazba. **Zelený fyzický provázek přidej až po doloženém PASS konkrétní integrace v odpovídajícím prostředí.** Žádný end-to-end provozní spoj zde zatím není certifikován.

## 2. HERDR 1.0 — postup podle řídicího rootu

| Karta | Stav dle #53 | Kritérium / odkaz |
|---|---|---|
| S1 Kandidáti | 🟢 PASS (kandidátní úroveň) | [#253](https://github.com/Bbambaaamm/herdr/pull/253), [#274](https://github.com/Bbambaaamm/herdr/pull/274), [#275](https://github.com/Bbambaaamm/herdr/pull/275) |
| S2 Fyzická akceptace | 🔴 BLOCKED | [#132](https://github.com/Bbambaaamm/herdr/issues/132), [#268](https://github.com/Bbambaaamm/herdr/issues/268), [#271](https://github.com/Bbambaaamm/herdr/issues/271) |
| S3 Incident / UNKNOWN | 🔴 BLOCKED | #53; doložené vypořádání původního pokusu |
| S4 Native readiness | 🔴 BLOCKED | [#126](https://github.com/Bbambaaamm/herdr/issues/126), [#269](https://github.com/Bbambaaamm/herdr/issues/269) |
| S5 Canary | ⚪ NOT_RUN | [#184](https://github.com/Bbambaaamm/herdr/issues/184) |
| S6 Automatický následník | ⚪ NOT_RUN | #53 |
| S7 Recovery | ⚪ NOT_RUN | #53 |
| S8 Akceptace 1.0 | ⚪ NOT_RUN | [#9](https://github.com/Bbambaaamm/herdr/issues/9), [#1](https://github.com/Bbambaaamm/herdr/issues/1), >=24h soak |

S2 a S3 mohou postupovat nezávisle v povoleném rozsahu. S4–S8 nepřeskakují prerequisites. Počet etap není procento připravenosti systému.

## 3. Rozpracované integrace

- [#279](https://github.com/Bbambaaamm/herdr/pull/279): draft kompozice #230 → #231 → #245 → #278, nikoli merge/deploy.
- [#278](https://github.com/Bbambaaamm/herdr/pull/278): distributed host inventory a dry-run placement.
- [#276](https://github.com/Bbambaaamm/herdr/pull/276): Worker01 deterministická fixture, nikoli živá akceptace.
- [#277](https://github.com/Bbambaaamm/herdr/issues/277): host-authorized GitHub publication pro Worker projekty; otevřený požadavek.

## 4. Fyzické rozmístění

Horní dvě třetiny: architektura; vpravo akceptované výsledky s datem a SHA. Dolní třetina: S1–S8, aktuální blokace a nejbližší povolený krok. Odložené rozšíření (#68, #95–#105) mimo kritickou cestu. Spotřebitelé QuantLab, Maják, Heating a další projekty samostatně pod hranicí platformy; skutečná aktivace každého vyžaduje vlastní evidence.

Bílá karta = komponenta; zelený špendlík = doložená konkrétní úroveň PASS; žlutý = rozpracováno; červený = blokace; šedý = NOT_RUN / neověřeno. Modrý špendlík = dokumentovaný kontrakt. Na zadní stranu každé karty: issue, PR, SHA, prostředí, datum, druh důkazu.

## 5. Aktuálnost

[Živý přehled otevřených PR](https://github.com/Bbambaaamm/herdr/pulls) · [živý backlog](https://github.com/Bbambaaamm/herdr/issues) · [řídicí plán #53](https://github.com/Bbambaaamm/herdr/issues/53).

Soubor je verzovaná předloha; automatický read-only přehled stavu etap je popsán v doprovodném skriptu. Uzavřené issue, zelené CI ani merge samy neprokazují fyzický provoz. Při chybě zdroje, nejednoznačnosti nebo zastaralém důkazu nepřidávat zelený provázek.
