# balimedia

A trackereid **friss kiadásait** mutatja poszterekkel, és egy gombnyomásra letölti, a helyére teszi és megnyitja a lejátszódban. Radarr és Sonarr nem kell hozzá.

- **Felfedezés, Filmek, Sorozatok:** ami most került fel a trackereidre, felbontás és nyelv szerint szűrve.
- **Keresés:** bármely film vagy sorozat, akkor is, ha nem friss.
- **Kérés és Letöltés:** a Kérés a legjobb megfelelő kiadást tölti le, a Letöltés pontosan azt, amelyiket kiválasztod.
- **Sorozatok:** egy rész, egy évad, vagy egy évadcsomagból csak a hiányzó részek.
- **Mappába rakás:** a kész letöltés a filmek vagy a sorozatok közé kerül, rendezett névvel. Nem foglal dupla helyet, és a megosztás is megy tovább.
- **Várólista:** ha egy filmből még nincs megfelelő kiadás, figyeli, és letölti, amint megjelenik.
- **Követés:** a követett sorozatok új részeit magától letölti, vagy csak jelzi.
- **Törlés:** film, rész, évad vagy egész sorozat, csak a médiatárból vagy a letöltőből is.
- **Saját média és Lejátszás:** a Jellyfin vagy a Plex alapján tudja, mi van már meg, és onnan nyitja meg.
- **NFO-címkék:** az adatlapon minden kiadásnál látszik a videó, a hang és a felirat.

A felület magyar, mobilon is használható.

## Mi kell hozzá

- Docker és Docker Compose (2.24 vagy újabb), amd64 vagy arm64 gépen.
- **Prowlarr**, benne a trackereiddel.
- **qBittorrent**, ez tölt le.
- **Jellyfin** vagy **Plex**. Nélküle is letölt, de nem tudja, mi van már meg a lemezen.
- Egy ingyenes [TMDB API-kulcs](https://www.themoviedb.org/settings/api): ebből ismeri fel a filmeket és a sorozatokat.

Ami ezekből még nincs meg, azt a balimedia compose fájlja telepíti.

## Mappák

Minden egy lemezen legyen, ebben az elrendezésben:

```
/mnt/media            ← ezt adod meg a MEDIA_DIR sorban
├── downloads         ← ide tölt a qBittorrent, külön almappába a filmeket és a sorozatokat
└── media
    ├── movies        ← ide kerülnek a kész filmek
    └── tv            ← ide a sorozatok
```

A balimedia nem másol: ugyanaz a fájl két helyen látszik (hardlink). Ez csak akkor működik, ha

1. a `downloads` és a `media` **ugyanazon a lemezen** van;
2. a qBittorrent és a balimedia is **egyben, `/data` néven** kapja meg a lemezt, nem külön a letöltéseket és külön a médiát;
3. a lejátszó is látja a `media` mappát (nála más is lehet a neve).

A mellékelt compose fájl mindhármat így állítja be.

## Telepítés

Üres gépre a legegyszerűbb a telepítő, lásd az *A)* részt. Kézi telepítéshez, és ha már futnak appjaid:

```bash
mkdir balimedia && cd balimedia
curl -fsSLO https://raw.githubusercontent.com/szentirmaybali/balimedia/main/compose.yaml
curl -fsSL https://raw.githubusercontent.com/szentirmaybali/balimedia/main/.env.example -o .env
```

### A) Még semmi nincs a gépen

**A telepítővel** (Ubuntun és Debianon a Dockert is felteszi, ha kéred):

```bash
curl -fsSLO https://raw.githubusercontent.com/szentirmaybali/balimedia/main/telepito.sh
bash telepito.sh
```

Megkérdezi a mappákat, a lejátszót, egy közös fiókot és a TMDB-kulcsot, majd megmutatja, mit fog csinálni, és csak igen után kezdi el. Létrehozza a mappákat, elindítja az appokat, és összeköti őket: a Prowlarr, a qBittorrent, a Jellyfin és a balimedia ugyanazt a fiókot kapja. Neked csak a trackereidet kell felvenned a Prowlarrban. Ha félbeszakad, indítsd el újra, onnan folytatja.

**Kézzel:**

1. Hozd létre a mappákat a médialemezen (a példában `/mnt/media`):

   ```bash
   sudo mkdir -p /mnt/media/downloads /mnt/media/media/movies /mnt/media/media/tv
   sudo chown "$(id -u):$(id -g)" /mnt/media/downloads /mnt/media/media /mnt/media/media/movies /mnt/media/media/tv
   ```

2. A `.env` fájlban írd be a mappát, és hogy mit telepítsen. A Jellyfin helyett vagy mellett lehet `plex` is:

   ```bash
   MEDIA_DIR=/mnt/media
   COMPOSE_PROFILES=prowlarr,qbittorrent,jellyfin
   ```

   Ha az `id -u` vagy az `id -g` nem 1000-et ír ki, a `PUID` és a `PGID` sort is töltsd ki.

3. Indítás: `docker compose up -d`

4. Állítsd be az appokat (a `gép` helyére a szerver címe kerül):

   - **Prowlarr**, `http://gép:9696`: adj meg egy belépést, majd az *Indexers* oldalon vedd fel a trackereidet.
   - **qBittorrent**, `http://gép:8080`: a felhasználónév `admin`, az első, ideiglenes jelszót a `docker logs qbittorrent` írja ki. A *Tools → Options → Web UI* oldalon adj meg sajátot, mert az ideiglenes minden indításkor változik.
   - **Jellyfin**, `http://gép:8096`: hozd létre a fiókod, majd vegyél fel egy *Filmek* könyvtárat a `/data/media/movies`, és egy *Sorozatok* könyvtárat a `/data/media/tv` mappával. Kulcsot a *Vezérlőpult → API-kulcsok* oldalon hozhatsz létre.
   - **Plex**, `http://gép:32400/web`: ugyanez a két könyvtár kell. Az új szervert a fiókodhoz kell kötni: az első indítás előtt tedd a `.env` fájl `PLEX_CLAIM` sorába a [plex.tv/claim](https://www.plex.tv/claim) oldalon kapott kódot.

### B) Már fut nálad Prowlarr, qBittorrent vagy lejátszó

A meglévő konténereidhez a balimedia nem nyúl. A `.env` fájlban:

- `MEDIA_DIR`: az a mappa, amelyet a qBittorrented `/data` néven lát.
- `COMPOSE_PROFILES`: csak az, ami még hiányzik. Ha minden megvan, maradjon üres.
- `PROWLARR_CONFIG`: a Prowlarr konfigurációs mappája.

Az ellenőrző megnézi a futó appjaidat és a mappáik bekötését, és kiírja, mi kerüljön a `.env` fájlba. Nem módosít semmit:

```bash
curl -fsSLO https://raw.githubusercontent.com/szentirmaybali/balimedia/main/telepito.sh
bash telepito.sh --check
```

Ha a letöltések és a média egy közös mappában, `/data` néven szerepelnek, jó. Ha a mappáid neve más (például `/data/letoltesek`), azt a Beállításokban adhatod meg. Ha viszont a qBittorrent más útvonalon látja a lemezt, például csak `/downloads` néven, a mappába rakás nem fog működni: előbb a qBittorrent csatolását kell átírnod.

Végül `docker compose up -d`.

**Ha az appjaid nem adnak ki portot a gépre,** mert közös Docker-hálózatban futnak, tegyél a compose fájl mellé egy `compose.override.yaml` fájlt a hálózat nevével (`docker network ls`), és a Beállításokban a konténerek nevét add meg címnek, például `http://prowlarr:9696`:

```yaml
services:
  balimedia:
    networks: [default, arr]
networks:
  arr:
    external: true
    name: a-hálózat-neve
```

## Első indítás

Nyisd meg a `http://gép:8095` oldalt.

1. **Fiók:** válassz felhasználónevet és jelszót.
2. **Prowlarr:** az *Automatikus felismerés* megtalálja, és a kulcsát is kitölti, ha látja a konfigurációs mappáját. Mentsd el.
3. **Trackerek:** pipáld ki, melyiket figyelje. A *kategóriák* között szűkítheted, honnan jöjjenek a kiadások.
4. **qBittorrent:** cím, felhasználónév, jelszó és a mappák. A mappák alatt zölden látszik, ha minden rendben.
5. **TMDB-kulcs**, nyelv és legkisebb felbontás.
6. **Lejátszók:** a Jellyfinhez cím és kulcs kell, a Plexhez elég a *Belépés a Plexszel* gomb.
7. **Mentés.** Az első lekérés azonnal elindul, utána 15 percenként fut.

## Ha valami nem működik

Először futtasd le: `bash telepito.sh --check`. A Dockert, az appokat, a mappákat és a balimedia kapcsolatait is végignézi.

| Amit látsz | Ok és megoldás |
|---|---|
| a `docker compose` a `MEDIA_DIR` hiányára panaszkodik | A `.env` fájl nincs a `compose.yaml` mellett, vagy nincs benne a sor. |
| „a balimedia nem látja: …” | A mappa nem létezik a lemezen, vagy a `MEDIA_DIR` nem a megfelelő mappára mutat. |
| „a két mappa nem egy lemezen van” | A letöltések és a média külön lemezen vagy külön csatoláson van. Lásd a *Mappák* részt. |
| a qBittorrent jó jelszóra is elutasít | A kívülről látható portja nem egyezik a saját Web UI portjával (`WEBUI_PORT`), vagy a sok hibás próba miatt egy időre kitiltotta a balimediát: indítsd újra. |
| a kész film nem jelenik meg a lejátszóban | A lejátszó könyvtára nem azt a mappát nézi, ahová a balimedia tesz (`media/movies`, `media/tv`). |
| nincsenek NFO-címkék | A `PROWLARR_CONFIG` nem a Prowlarr konfigurációs mappájára mutat, vagy a Prowlarr másik gépen fut. |
| nem találja a gépen futó appot | Az app nem ad ki portot a gépre (lásd *B*), vagy a gép tűzfala nem engedi be a Docker-hálózatot. |

A napló: `docker logs balimedia`.

## Frissítés

```bash
docker compose pull && docker compose up -d
```

A beállítások a `data/` mappában maradnak. Benne vannak a kulcsaid is, ezért **a `data/` mappát és a `.env` fájlt ne oszd meg senkivel**. Mentéshez állítsd le a balimediát, és másold el a `data/` mappát.

### Ha eddig Radarral és Sonarral használtad

Az 1.0.0 utáni verziók csak önállóan működnek: a balimedia a Radarrt és a Sonarrt már nem használja. A filmjeidhez és a sorozataidhoz nem nyúl, a listáid és a többi beállításod megmarad.

1. Állítsd le, és másold el a `data/` mappát. Visszaút csak ebből a mentésből van, a régi verzióval (`BALIMEDIA_IMAGE=ghcr.io/szentirmaybali/balimedia:1.0.0`).
2. Töltsd le az új `compose.yaml` fájlt, és a `.env` fájlba írd be a `MEDIA_DIR` sort. Az új fájl ugyanazt a `data/` mappát használja.
3. Indítsd el, és a Beállításokban töltsd ki a TMDB és a qBittorrent adatait.
4. A Radarrban és a Sonarrban kapcsold ki a figyelést, különben ugyanazt ők is letöltik.

## Jó tudni

- A Prowlarr trackerenként csak a legfrissebb kb. 15–25 kiadást adja vissza egy lekérésre, filmből és sorozatból külön. 15 percnél sokkal ritkább frissítésnél kiadások maradhatnak ki.
- A nyelvet a kiadás nevéből ismeri fel (például `HUN`). Ha a trackered külön kategóriában tartja a magyar kiadásokat, válaszd ki azokat a *kategóriák* között, és pipáld be, hogy mind magyar nyelvű.
- Az NFO-címet, vagyis a tracker NFO-t mutató oldalát magától megkeresi. Ha nem találja, kézzel is megadhatod: `{id}` a kiadás száma, például `https://tracker.example/nfo.php?id={id}`. A *Próba* gomb mentés előtt kipróbálja.
- A trackerekre nem lép be külön: a Prowlarrban tárolt belépést használja, és a Prowlarr mappáját csak olvassa.
- A balimedia magától csak a saját letöltéseit kezeli (`balimedia-film` és `balimedia-sorozat` kategória). Fájlt nem ír felül, és magától nem töröl.
- Törölni csak te tudsz, a *Törlés* gombbal. Előtte látod a pontos fájlokat, és hogy mióta osztod őket. A *Mindenhonnan* a letöltőből is kiveszi, a régi, nem a balimediával indított letöltést is; ez végleges, nincs lomtár.
- Ha egy évadcsomagból csak néhány részt törölsz, azok a médiatárból tűnnek el, a csomag épen marad a letöltőben. Hely akkor szabadul fel, ha a csomag minden részét törlöd.

## Fejlesztés

```bash
git clone https://github.com/szentirmaybali/balimedia.git && cd balimedia
docker build -q -t balimedia . && docker run --rm balimedia python -m pytest -q
```

A forrásból épített image futtatásához tegyél a compose fájl mellé egy `compose.override.yaml` fájlt: `services: { balimedia: { build: ., image: balimedia:dev } }`.
