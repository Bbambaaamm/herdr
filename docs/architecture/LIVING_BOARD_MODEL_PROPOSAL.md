# Živá architektonická nástěnka: obsahový model a revize integrace

> Návrh pro draft PR #280, 16. 12. 2026. Nejde o implementaci, potvrzení provozu ani novou autoritu. Řídicí plán zůstává [#53](https://github.com/Bbambaaamm/herdr/issues/53). Po dobu stabilizace HERDR 1.0 není vizuální rozšíření předpokladem S5–S8.

## Cíl a dvě oddělené otázky

1. **Co spolu souvisí?** Čitelný rodokmen platformy s několika hlavními větvemi, jednoznačnou legendou hran a rozbalitelnými detaily.
2. **Co je skutečně ověřené?** Ke každému konkrétnímu uzlu/spoji uvést zdroj, prostředí, úroveň důkazu, přesný commit/release, čas pozorování a stav čerstvosti. Deklarovaný kontrakt nikdy nevypadá jako živý provoz.

Výchozí pohled: maximálně sedm významových karet (Vstup, Hermes, Herdr, Vykonávání, Evidence, Integrace, Pozorování) uspořádaných jako strom shora dolů. Větve se rozbalují po kliknutí. Na prvním pohledu zobrazit nejbližší skutečnou blokaci a další povolený krok odvozený z #53, nikoli odhadované „procento autonomie“. Konkrétní S1–S8 a A–G patří do samostatných přepínatelných vrstev: S1–S8 jsou akceptační požadavky, A–G jsou plán a evidence scorecard; nesmí se zaměnit ani průměrovat.

## Taxonomie

| Druh | Příklady | Co znamená spoj |
| --- | --- | --- |
| `architecture` | Hermes, Herdr, Machine City | Dokumentovaný tok nebo hranice odpovědnosti; nevyjadřuje provozní PASS. |
| `authority` | root policy, admission, worker grant | Podřízenost a schvalovací hranice. Směr šipky neznamená automatický dispatch. |
| `dependency` | TaskGraph uzel → předpoklad | Jen existující a doložená plánovací závislost. Není totožná s `parent_id`. |
| `observation` | durable source → read-only projekce | Jednosměrný tok sanitizovaných dat; dashboard nemá zpětnou autoritu. |
| `acceptance` | konkrétní kontrola A1–G5, S1–S8 | Vztah k přesnému požadavku, včetně prostředí a úrovně důkazu. |

Primární strom ukazuje `architecture` a `authority`. Závislosti a pozorování jsou volitelné vrstvy; při jejich zapnutí se čáry odliší stylem a popisem, ne pouze barvou. `parent_id` je hierarchie/autorita a `dependencies` plánovací DAG podle [TaskGraph kontraktu](TASKGRAPH.md). Spoj je zelený pouze v konkrétní vrstvě a rozsahu evidence; jednotlivá zelená CI kontrola neozelení celý tok.

## Návrh datové projekce v1 (pouze návrh)

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-16T00:00:00Z",
  "scope": {"environment": "staging", "profile": "example"},
  "source": {"kind": "operator_approved_projection", "url": null, "sha256": null},
  "nodes": [
    {
      "id": "herdr",
      "label": "Herdr",
      "kind": "architecture",
      "parent_id": "platform",
      "evidence": {
        "level": "L1",
        "status": "UNKNOWN",
        "reason": "runtime_not_verified",
        "source_url": null,
        "head_sha": null,
        "observed_at": null
      }
    }
  ],
  "edges": [
    {
      "from": "hermes",
      "to": "herdr",
      "kind": "architecture",
      "evidence": {
        "level": "L1",
        "status": "UNKNOWN",
        "reason": "runtime_not_verified",
        "source_url": null,
        "head_sha": null,
        "observed_at": null
      }
    }
  ]
}
```

Ukázka je **syntetická**, není snapshot produkce. `status` je jeden z `PASS/FAIL/BLOCKED/NOT_RUN/UNKNOWN`; `level` je L1 zdroj, L2 test, L3 nezávislé review přesného HEAD, L4 integrováno do main, L5 vydáno/nasazeno, L6 přijatý běh. Význam úrovně se nesmí odvodit z barvy, stavu PR ani libovolného textu. `reason` je omezený kód; absence evidence či stará/chybějící projekce znamená UNKNOWN. `source_url` musí být odkaz na povolený konkrétní důkaz, nikoli libovolný HTML záznam. Hash a HEAD mohou být null a musí být přítomny pouze při skutečném zdroji. Čas a prostředí patří ke každému tvrzení; globální release není důkazem nasazení konkrétního úkolu.

Produkční vstup musí projít současnou autorizací a sanitizací read modelu. Vymezit pevný seznam ID, typů a délek, maximální počet uzlů/hran a byte budget; validovat stejné scopingové hranice jako současný dashboard. Při chybě zdroje, rozsahu, času nebo přesného HEAD zobrazit UNKNOWN a důvod, nikdy poslední známou zelenou kartu jako aktuální. Bez promptů, logů, URL z neschválených dat, credentials a osobních údajů. View pouze GET/read-only; žádný dispatch, approval, merge nebo zápis do #53.

## Mapování existujících zdrojů

| Tvrzení na nástěnce | Zdroj | Omezení |
| --- | --- | --- |
| Statická struktura a role | [OVERVIEW](OVERVIEW.md), [HERMES_CONTROL_PLANE](HERMES_CONTROL_PLANE.md) | Kontrakt L1; nepřevádět na fyzické PASS. |
| Plánovací hrany | [TASKGRAPH](TASKGRAPH.md), pouze přijaté `parent_task_id` a `dependencies` z povoleného snapshotu | Chybějící hrany nezobrazovat jako nezávislost; `parent_id` ≠ dependency. |
| Živé procesy a výsledek | Existující `observability` a `swarm` read model | Šest oddělených lifecycle os; verified artifact/integrated change zůstávají UNKNOWN bez přijatého producenta. Viz [#77](MACHINE_CITY_OBSERVABILITY_77.md). |
| HERDR 1.0 A–G | Kanonický scorecard komentář #53 | Zobrazit 35 binárních kontrol a freshness jen přes existující chráněnou projekci z PR #284, až bude autorizovaná a nasazená; nepřepisovat skóre z UI. |
| S1–S8 | Přesné akceptační podmínky v #53 | Neplést s A–G a neodvozovat z počtu uzavřených issues. |
| PR/CI | GitHub, přesný HEAD | CI PASS je zdrojová/testová evidence, nikoli L5/L6. |

## Revize aktuálního repozitáře a volba technologie

Ověřeno na `main` tree `36d4a584cb6cc42fbeb1f6bd0308672f69824166` a draft PR #280 HEAD `e92dae2f0a33f44a8de3e2ff18a782d4fba6ccbe` (stav při této revizi):

- `agent_platform_dashboard/static/machine-city.html` již má 3D filmový pohled a pracovní přehled; `machine-scene.js` staví Three.js scénu v Canvas/WebGL. `package.json` má `three` a `esbuild`, bez Reactu, Konvy nebo Motion.
- `dashboard-ui.js` už čte sanitizovaný snapshot a rozlišuje `parent_task_id` od `dependencies`. `agent_platform_dashboard/README.md` popisuje oddělený read-only exporter, autentizaci, omezenou publikaci a textový fallback.
- PR #280 přidává verzovanou předlohu `LIVE_ARCHITECTURE_BOARD.md` a samostatný `live_board.py` s HTML/SVG výstupem z GitHubu. Je to existující domov fyzické/virtuální nástěnky; nevytvářet druhý dashboard ani scheduler.
- PR #284 připravuje read-only Control Center a A–G scorecard přes chráněnou projekci. Je to připravovaný vstup stavu, ne důkaz živého deploymentu. Jeho data se nemají zdvojovat v další autoritativní databázi.
- Současný `live_board.py` parsuje S1–S8 z formátu těla issue #53 a jeho čáry jsou staticky dokumentované. Neumí pravdivě potvrdit provozní hrany. Před publikací živého boardu revidovat parser proti aktuálnímu #53, zejména změnám formátu; při neúspěchu zachovat UNKNOWN. Předloha má inventuru z 7. 12., takže její tabulku nepovažovat za aktuální provozní stav.

**Rozhodnutí:** Pro první čitelný rodokmen v PR #280 stačí existující SVG/HTML a datový kontrakt výše. Konvu zavést jen pokud pozdější přijatý požadavek vyžaduje ruční rozmisťování, manipulaci s uzly a export v prohlížeči; předtím ověřit čitelnost textu, klávesnici, mobil, tisk a velikost snapshotu. Motion zavést jen pro krátké orientační přechody, pokud prosté CSS nestačí; respektovat `prefers-reduced-motion`. Nezapojovat Konvu do Three.js scény a nenahrazovat read model knihovnou animací. Tento závěr je návrh ze stavu zdrojů, nikoli benchmark kompatibility.

## Kritéria pozdější implementace

1. Vstup s pevnými metadaty a ověřeným scope produkuje čitelný strom v pracovním režimu; jeden zdroj dat pro všechny pohledy, žádný nový autoritativní store.
2. Struktura, parent a dependency jsou vizuálně odlišné; výchozí obraz nepřesahuje sedm karet. Uzel má stručný název, jednu větu o roli a po rozbalení přesný důkaz.
3. Neznámý, zastaralý, částečný a syntetický stav se zobrazí odlišně a se slovním důvodem. Aktivní demo nikdy nevypadá jako živá evidence.
4. Zdrojová CI, review, merge, deployment a runtime acceptance zůstávají samostatné. Žádné procento bez čitatele/jmenovatele a definice rozsahu.
5. Přístupnost a výkon ověřit na nynějších 12/30 agentech, v režimu omezeného pohybu, na mobilu a bez WebGL; současné regresní brány a release postup platí dál.
6. Implementaci a její vlastní PR zařadit v jediné schválené pracovní linii #53 až po kritických A–G/S1–S8 branách nebo explicitním přehodnocení priority. Tento dokument sám žádnou etapu neodblokuje.
