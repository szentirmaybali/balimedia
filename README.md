# balimedia

A Prowlarrban beállított trackereid **legfrissebb kiadásait** listázza, és egy kattintással felveszi őket a Radarrba vagy a Sonarrba. A Seerr ötletéből indul, de itt nem a TMDB-ből keresgélsz, hanem azt látod, ami épp most került fel a trackerekre.

- **Felfedezés, Filmek, Sorozatok:** a friss kiadások poszterekkel, címekhez csoportosítva, felbontás és nyelv szerint szűrve.
- **Kérés:** a címet felveszi a Radarrba vagy a Sonarrba. Ha kiválasztasz egy trackert, a letöltés onnan indul.
- **Letöltés:** az adatlapon pontosan azt a kiadást tölti le, amelyiket kiválasztod.
- **Új részek:** azok a sorozatrészek, amelyek hiányoznak a könyvtáradból, és megjelentek a trackeren.
- **Saját média:** ami már megvan a lemezen.
- **NFO-címkék:** az adatlapon minden kiadásnál látszik a videó (felbontás, kodek, bitráta), a hangsávok és a feliratok, a kiadás NFO-jából kiolvasva (lásd lent).
- **Lejátszás a Jellyfinben:** a lemezen lévő filmek és sorozatok adatlapján egy gomb új lapon megnyitja a címet a Jellyfinben (ehhez a Beállításokban egy Jellyfin API-kulcs kell).
- **Új részek (03):** a menüben zárójelben látszik, hány új rész vár letöltésre.
- A felület magyar, és mobilon is használható.

## Mi kell hozzá

- Docker és Docker Compose (2.24 vagy újabb).
- **Prowlarr**, benne a trackereiddel (indexerekkel).
- **Radarr** (filmek) és **Sonarr** (sorozatok).
- Nem kötelező: egy [TMDB API-kulcs](https://www.themoviedb.org/settings/api), ha magyar leírásokat szeretnél.
- Nem kötelező: **Jellyfin** és egy API-kulcs hozzá (Vezérlőpult → API-kulcsok), ha az adatlapról akarod indítani a lejátszást.

## Telepítés

Kész Docker image-ből fut (`ghcr.io/szentirmaybali/balimedia`, amd64 és arm64, tehát Raspberry Pi-n is). Elég a compose fájl:

```bash
mkdir balimedia && cd balimedia
curl -fsSLO https://raw.githubusercontent.com/szentirmaybali/balimedia/main/compose.yaml
curl -fsSL https://raw.githubusercontent.com/szentirmaybali/balimedia/main/.env.example -o .env   # nem kötelező, lásd lent
docker compose up -d
```

Utána nyisd meg a `http://<a-gép-címe>:8095` oldalt. Ha a 8095-ös port foglalt, a `compose.yaml` fájlban a `ports` sorban írd át.

### Az *arr appok konfigurációs mappái (ajánlott)

Ha a balimedia olvashatja a Prowlarr, a Radarr és a Sonarr konfigurációs mappáját, két dolgot tud:

- **kiolvassa az API-kulcsokat**, így nem kell bemásolnod őket;
- a Prowlarr mappájából **megjeleníti az NFO-címkéket**. Ehhez a trackerek belépését használja, amelyet a Prowlarr már tárol, ezért nem lép be külön a trackerekre.

A `.env` fájlba írd be a mappák helyét. Mindegyik az a mappa, amelyben az adott app `config.xml` fájlja van, és bárhol lehet:

```bash
PROWLARR_CONFIG=/opt/arr/prowlarr
RADARR_CONFIG=/opt/arr/radarr
SONARR_CONFIG=/opt/arr/sonarr
```

A balimedia csak olvassa ezeket a mappákat, írni nem tud beléjük. Ha egy app másik gépen fut, hagyd ki a sorát. Ilyenkor a kulcsát kézzel kell bemásolnod, és ha a Prowlarr az, akkor az NFO-címkék nem jelennek meg. Minden más ugyanúgy működik.

## Első indítás

1. **Fiók:** az első megnyitáskor választasz egy felhasználónevet és egy jelszót.
2. **Beállítások → Automatikus felismerés:** megkeresi a három appot a szokásos portokon (9696, 7878, 8989). Ha a konfigurációs mappák be vannak csatolva, a kulcsokat is kitölti. Ha nem, a kulcsot az adott appban a *Settings → General* oldalon találod.
3. **Trackerek:** jelöld be, melyik Prowlarr-indexereket figyelje. Mindegyikhez adhatsz rövid címkét és NFO-címet (lásd lent).
4. **Letöltési cél:** válaszd ki a Radarr és a Sonarr minőségprofilját és gyökérmappáját. Ehhez lásd a következő részt.
5. **Mentés.** Az első lekérés azonnal elindul, utána 15 percenként fut.

### Ha az appok Docker-hálózatban futnak

A balimedia alapból a gépen keresztül éri el a Prowlarrt, a Radarrt és a Sonarrt (`host.docker.internal`), ehhez az appoknak ki kell adniuk a portjukat a gépre. Ha nem adják ki, mert egy közös Docker-hálózatban futnak:

1. Nézd meg a hálózat nevét: `docker network ls`.
2. A `compose.yaml` végén vedd ki a `#` jelet a `networks:` soroknál (a szolgáltatásnál és a fájl végén), és írd be a hálózat nevét.
3. `docker compose up -d`, majd a Beállításokban újra *Automatikus felismerés*: a konténernevükön találja meg őket, például `http://sonarr:8989`.

## NFO-címkék

Az adatlap a kiadás NFO-jából olvassa ki a videó, a hang és a felirat adatait. Ehhez a Prowlarr konfigurációs mappája legyen becsatolva (`PROWLARR_CONFIG`): a balimedia a tracker belépését abból veszi, amelyet a Prowlarr már tárol, ezért nem lép be külön.

Az **NFO-címet** (a tracker azon oldalát, amely egy kiadás NFO-ját mutatja) a balimedia **magától megkeresi** a tracker egy kiadásoldalán, és kitölti a Beállításokban, amint figyeli a trackert. A Beállításokban a *Keresés* gombbal azonnal is kérheted. Ha nem találja, kézzel is megadhatod: `{id}` a kiadás száma a tracker-oldal címéből, például `https://tracker.example/nfo.php?id={id}`. A *Próba* gomb mentés előtt beolvas egy NFO-t a beírt címmel.

Az NFO-t kiadásonként egyszer tölti le, és elmenti: az adatlap megnyitásakor, illetve minden lekérés után a háttérben legfeljebb 20 újat, a legfrissebbekkel kezdve, hogy a listák is a pontos felbontással szűrjenek. A videó bitrátája az adatlap Minőség oszlopában látszik. Ha az NFO megadja a képméretet, a kiadás felbontását is abból veszi, mert az pontosabb a fájlnévnél.

## Csak magyar hangú letöltés: a minőségprofil

A balimedia a listákban a kiadás neve alapján szűr nyelvre. A **letöltést viszont a Radarr és a Sonarr profilja dönti el**. Ha csak magyar kiadást szeretnél, állíts be egy ilyen profilt mindkét appban:

1. *Settings → Custom Formats → +*: a neve legyen `Hungarian`. Adj hozzá egy *Language* feltételt `Hungarian` értékkel, és jelöld be rajta a *Required* opciót.
2. *Settings → Profiles*: nyiss meg vagy hozz létre egy profilt. A `Hungarian` formátumot pontozd **100**-ra, és a *Minimum Custom Format Score* mezőt is állítsd **100**-ra.
3. A balimedia Beállítások oldalán ezt a profilt válaszd ki.

Így a Radarr és a Sonarr elutasítja a nem magyar kiadásokat. Kivétel az adatlap **Letöltés** gombja: az mindig pontosan azt a kiadást tölti le, amelyikre rányomtál.

## Jó tudni

- A Prowlarr egy lekéréskor trackerenként csak a legfrissebb kb. 15–25 kiadást adja vissza; a balimedia a filmeket és a sorozatokat külön kéri le. Ha a lekérési gyakoriság sokkal ritkább 15 percnél, kiadások maradhatnak ki.
- Ha a trackered külön kategóriában tartja a magyar kiadásokat, a Beállításokban a tracker **kategóriák** listáiban válaszd ki csak azokat: így minden lekért kiadás magyar lesz, és több jut belőlük a listákba. Ha bepipálod, hogy *a kiválasztott kategóriák mind magyar nyelvűek*, az onnan jövő kiadások akkor is magyarnak számítanak, ha a nevükben nincs `HUN`.
- Minden beállítás a `data/balimedia.db` fájlban van, az API-kulcsokkal együtt. A `.env` csak az első indításkor tölti ki a Beállításokat, később már nincs hatása. **A `data/` mappát és a `.env` fájlt ne oszd meg senkivel.**
- Frissítés: `docker compose pull && docker compose up -d`. A beállítások és az adatok a `data/` mappában maradnak.

## Fejlesztés

A forráskód ebben a repóban van. Saját image építése és a tesztek:

```bash
git clone https://github.com/szentirmaybali/balimedia.git && cd balimedia
docker build -q -t balimedia . && docker run --rm balimedia python -m pytest -q
```

A forrásból épített image futtatásához a `compose.yaml`-ban az `image:` sort cseréld `build: .`-ra.
