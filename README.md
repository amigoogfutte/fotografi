# 📷 Fotografi

Billeder og videoer fra NAS'en i en app til telefon og PC, kørt over Home Assistant. Den er lavet som en søster til [Biograf](https://github.com/amigoogfutte/Biograf).

## Sådan kan billederne sorteres

- **📅 Tidslinje** med tre niveauer: **År**, **Måneder** og **Alle** (alle billeder grupperet efter dag og med stednavn). Hvis en måned kun har få billeder om dagen, vises måneden samlet.
- **🕰️ På denne dag** viser billeder fra samme dato i tidligere år.
- **📍 Steder**: by og land ud fra billedernes GPS-position, grupperet efter land.
- **🗺️ Kort**: alle billeder på et kort i klynger med miniaturer. Tryk på en klynge for at se billederne.
- **📁 Mapper**: NAS'ens egen mappestruktur med undermapper.
- **❤️ Favoritter** er personlige, så hver bruger har sine egne.
- **📚 Albums** er fælles for hele familien.
- **📷 Kameraer og telefoner** (iPhone 16 Pro Max, Canon …).
- **🎞️ Videoer**, **🌄 Panoramaer** og **📱 Skærmbilleder** har hver deres afdeling.
- **Sortering**: nyeste først, ældste først, filnavn eller største først.
- **🔍 Søg** på sted, år, måned (»juli 2021«), mappe, filnavn eller kamera.

## I øvrigt

- Billedfremviser med swipe, dobbelttryk for zoom, oplysninger (dato, sted, kamera, opløsning), hent original og del.
- **▶ Diasshow** på telefonen/PC'en, med blanding hvis man vil.
- **📺 Vis på TV**: ét billede eller et diasshow på en Chromecast. Diasshowet kører videre, selvom telefonen bliver låst.
- **Vælg flere**: tryk længe på et billede, eller tryk »Vælg«. Valgte billeder kan blive favoritter, lægges i et album eller vises på TV.
- iPhone-billeder (HEIC) understøttes. Den nødvendige pakke (pillow-heif) installeres automatisk første gang.
- Billederne på NAS'en bliver aldrig ændret eller slettet.

## 👤 Personer og dyr

Tilføjelsen **Fotografi AI** finder ansigter og dyr (hund, kat, hest, fugl, får, ko) i billederne. Den kører kun lokalt på Home Assistant, så billederne forlader aldrig huset.

- Ens ansigter og ens dyr bliver samlet i grupper. Giv en gruppe et navn, så kan du søge på navnet.
- **🎓 Lær at kende** viser op til 200 ukendte ansigter eller dyr ét ad gangen. Du svarer med et navn, »Kender ikke« eller »Ikke et dyr«, og bagefter placerer appen selv resten.
- Er et navn forkert på ét billede, så åbn billedet, tryk 👤, tryk på rammen og vælg »✕ Det er ikke … – fjern navnet«.
- Er flere billeder forkerte, så åbn personen, vælg billederne og tryk »Ikke …«. Hele navnet fjernes under »✏️ Ret navn«.

Installation: Indstillinger → Tilføjelser → Butik → ⋮ → Repositories → tilføj `https://github.com/amigoogfutte/fotografi` → installer **Fotografi AI** og start den. Første gennemgang tager tid på en lille maskine, men den kører i baggrunden.

Modeller: InsightFace buffalo_s (ansigter, kun til ikke-kommerciel brug) og YOLOX-S (dyr, Apache-2.0). De hentes, når tilføjelsen bygges.

## ✏️ Rediger

Er [Foto Rediger](https://github.com/amigoogfutte/fotorediger) installeret, kommer der en ✏️-knap under hvert billede. Originalen hentes fra NAS'en og åbnes i Foto Rediger oven på billedet. ✏️ øverst åbner Foto Redigers egen forside med dine kladder.

**Gem på NAS'en** lægger det færdige billede som en ny fil ved siden af originalen, fx `IMG_1001-redigeret.jpg`. Originalen og andre filer bliver aldrig overskrevet, og dato og sted følger med. Det kræver, at Home Assistants netværkslager må skrive i mappen.

## Installation

1. NAS'en skal være tilføjet i Home Assistant: **Indstillinger → System → Lager → Tilføj netværkslager** (Medier, Samba/CIFS). Er den allerede tilføjet til Biograf som `film`, kan den samme bruges. Billederne ligger så fx i `/media/film/Billeder`.
2. Markedsplads → ⋮ → **Brugerdefinerede repositories** → tilføj `https://github.com/amigoogfutte/Fotografi` som type **Integration**.
3. Installer **Fotografi** og genstart Home Assistant.
4. Indstillinger → Enheder og tjenester → **Tilføj integration** → *Fotografi*.
5. Åbn Fotografi. Den leder selv efter en mappe med navnet Billeder, Fotos eller Photos. Ellers kan mappen vælges under ⚙️.

Appen findes i sidemenuen under **Fotografi** og på `https://<din-home-assistant>/fotografi-start`.
På iPhone: åbn adressen i Safari → Del → **Føj til hjemmeskærm**.

## Hvad sker der i baggrunden

- NAS'en gennemgås ved opstart og hver 6. time. Kun nye og ændrede filer bliver læst igen.
- Dato, GPS og kamera læses fra billedernes EXIF-data. Mangler de, bruges datoen i filnavnet (`IMG_20230514_…`) og ellers filens dato.
- Stednavne hentes fra OpenStreetMap (Nominatim), højst ét opslag i sekundet. Kun positionen sendes, rundet til ca. 2 km. Det kan slås fra under ⚙️.
- Miniaturer gemmes i `/media/.fotografi-cache`, så de ikke kommer med i Home Assistants backup.
- Albums, favoritter og indstillinger ligger i `/config/fotografi/`.
