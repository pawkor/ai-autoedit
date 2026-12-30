# Jak to działa / How it works

## PL

Pipeline zamienia surowy materiał z całego dnia w highlight reel bez ręcznego montażu. Uruchamiany przez przeglądarkę, wyniki dostępne w zakładce Results bez kopiowania plików.

### Kroki pipeline — Analyze (wspólne dla obu trybów)

| Krok | Opis |
|------|------|
| 1 | Znalezienie plików MP4 w katalogu roboczym |
| 2 | Detekcja cięć — PySceneDetect `detect-content` **lub** CLIP-first (skanowanie klatek co N s, peaki CLIP) |
| 3 | Podział — każda scena jako osobny plik w `_autoframe/autocut/` (stream copy) |
| 4 | Ekstrakcja 3 klatek per klip (_f0/_f1/_f2 = 25/50/75%) → `_autoframe/frames/` |
| 5 | Scoring CLIP na GPU — CLIP-first: model z `[clip_scan]` (domyślnie SigLIP2 SO400M); Traditional: model z `[clip_scoring]` → `scene_scores.csv` / `scene_scores_allcam.csv` |
| 5b | GPS annotation (opcjonalne) — exiftool extraktuje ścieżkę GPS z plików Insta360; prędkość i kąt obrotu per scena dodawane do CSV jako `gps_speed_max`, `gps_turn_max`; blendowane ze score CLIP gdy `gps_weight > 0` |
| 5c | Szuter (CLIP-first) — klatka co 10 s z pierwszej kamery porównana z opisami szutru i asfaltu (`gravel.py`); szutrowy podjazd na szczyt dostaje dodatkowe klipy do historii na końcu filmu → `gravel.json` |
| 5d | Wydarzenia dnia (CLIP-first) — ostatni krok: model wizyjny na tej maszynie opisuje ujęcie co ok. 2 minuty, program układa z tego listę najwyżej 8 wydarzeń, a brakujące klipy są docinane → `events.json` |

Wyniki kroków 1–5 są cache'owane — ponowne uruchomienie pomija już przetworzone etapy.

### Kroki pipeline — ♪ Music-driven (tryb domyślny)

| Krok | Opis |
|------|------|
| 6 | Analiza muzyki (Beat This! / librosa): beaty, takty, głośność → ujęcia 3-6 s z cięciami na beatach |
| 7 | Ocena klipów z klatek co 1,5 s (`frame_scores.json` z Analyze): CLIP, estetyka, ostrość; najlepsze okno w każdym klipie |
| 8 | Jeden plan całego filmu (`edit_plan.py`): jakość, kolejność dnia, kamery na zmianę, nastrój muzyki, miejsca dla zdjęć i telefonu |
| 9 | Trimming + enkodowanie każdego klipu (NVENC) → concat → miks muzyczny |
| 10 | Intro (klatka z najwyższym score CLIP, pełna rozdzielczość) + outro + fade |
| 11 | Wynik: `YYYY-MM-Miejsce-DD-md_v1.mp4` — kolejne rundy `md_v2`, `md_v3…` |

### Kroki pipeline — ▶ Render Highlight (Traditional mode)

| Krok | Opis |
|------|------|
| 6 | Selekcja scen — threshold CLIP, manualne overrides, balansowanie kamer, per-file cap |
| 7 | Przycinanie + enkodowanie wybranych scen → concat → `_autoframe/highlight.mp4` |
| 8 | Intro + outro + fade → `_autoframe/highlight_final.mp4` |
| 9 | Dobór muzyki wg BPM/energii, miks → `YYYY-MM-Miejsce-DD_v1.mp4` |

### Detekcja scen — CLIP-first (domyślna)

Domyślna metoda. Nie szuka cięć montażowych — szuka dobrego materiału. Skanuje klatki co N sekund (domyślnie 3s), oblicza score CLIP dla każdej klatki, wykrywa lokalne maxima (peaki) i wycina klip (domyślnie 8s) wokół każdego piku. Minimalna przerwa między klipami (domyślnie 30s) zapobiega nakładaniu. Szczyt to chwila lepsza od swojego otoczenia w tym samym nagraniu, bez progu wyniku, więc długie nagranie dostaje klipy co `min_gap` także wtedy, gdy prompty do niego nie pasują.

Wyniki: pliki `-clip-NNN` w `autocut/`. Wymagane dla music-driven multicam — `score_all_cams` scoruje wszystkie kamery → `scene_scores_allcam.csv`.

**3-fazowy cache** — Re-analyze sprawdza co się zmieniło i uruchamia tylko potrzebne etapy:

| Zmiana | Faza | Koszt |
|--------|------|-------|
| model / pretrained (`[clip_scan]`) | `all` — pełny rescan, inwalidacja raw scores i peaków | minuty (GPU) |
| `interval` | `all` — pełny rescan | minuty (GPU) |
| `min_gap` | `reselect` — nowy wybór peaków z zapisanych raw scores | minuty (GPU re-score) |
| `clip_dur` | `reextract` — tylko re-cut clipów | sekundy (ffmpeg, bez GPU) |
| brak zmian | skip | natychmiastowe |

Porównywane są liczby, a nie ich zapis: `4` i `4.0` to to samo ustawienie.

Pliki pośrednie w `_autoframe/`: `frame_raw_scores/{stem}.json`, `selected_peaks/{stem}.json` (klucz cache zawiera `interval`, `min_gap`, `clip_dur`), hashe `clip_interval.hash`, `clip_gap.hash`, `clip_scan_params.hash`, `clip_scan_model.hash`.

Recovery po przerwanym skanie (brak hashy) jest per-plik: faza `reextract`/`reselect` wybierana tylko gdy cache pokrywa **każdy** plik źródłowy skanowanych kamer; niepełny cache → faza `all` (pliki już zeskanowane i tak pomijają GPU dzięki cache per-plik w clip_scan).

### Detekcja scen — PySceneDetect (opcjonalna)

Dostępna gdy CLIP-first jest wyłączony w Advanced modal. Wykrywa cięcia przez różnice histogramów kolorów (`detect-content`). ffprobe wykrywa rzeczywisty fps i przekazuje przez `--frame-rate` — naprawia błędne timecody w plikach VFR (np. kamery tylne z niestandardowym `time_base`).

Parametry: `threshold` (domyślnie 20), `min_scene_len` (domyślnie 8s). Wyniki: pliki `-scene-NNN` w `autocut/`.

Wyniki detekcji są cache'owane per plik — zmiana parametrów i Re-analyze przetwarza tylko pliki bez CSV.

### Scoring CLIP

Każdy tryb ma swój backbone, konfigurowany w `config.ini`:

| Tryb | Sekcja | Domyślny model |
|------|--------|----------------|
| CLIP-first (`clip_scan.py`) | `[clip_scan]` | `ViT-SO400M-16-SigLIP2-384` / `webli` (fallback kodu: `ViT-H-14` / `dfn5b`) |
| Traditional (`clip_score.py`) | `[clip_scoring]` | wg `config.ini` (`ViT-L-14` / `openai`) |

Klatki przetwarzane w paczkach (domyślnie 64). Dla każdej klatki:

```
pos_score   = średnie podobieństwo cosinusowe do wszystkich promptów pozytywnych
neg_score   = średnie podobieństwo cosinusowe do wszystkich promptów negatywnych
final_score = pos_score - neg_score × neg_weight
```

Wyniki trafiają do `_autoframe/scene_scores.csv` (główna kamera) lub `scene_scores_allcam.csv` (wszystkie kamery).

**Spójność przestrzeni embeddingów.** Embeddingi klatek peaków zapisywane są do `_autoframe/scene_embeddings.npz` wraz z metadanymi `model`/`pretrained` — zapisywany jest model **faktycznie załadowany** (także po fallbacku). Konsumenci:

- `mood_score.py` — ładuje model tekstowy wg metadanych z npz; heurystyka po wymiarze (768→ViT-L-14, 1024→ViT-H-14, 1152→SigLIP2-SO400M…) tylko dla starych plików bez metadanych. Modele o tym samym wymiarze, ale innej przestrzeni (np. SigLIP2 B-16 vs ViT-L-14, oba 768-dim) nie zostaną pomylone.
- **LAION Aesthetic Predictor** — MLP trenowany na embeddingach ViT-L-14/openai (768-dim). Szybka ścieżka (embeddingi ze skanu wprost do MLP) tylko przy dokładnie tym backbone; każdy inny model (w tym SigLIP2) → dedykowany mały pass ViT-L-14 wyłącznie na klatkach peaków (setki obrazów, sekundy), model zwalniany z GPU po użyciu.

### Selekcja scen (Traditional mode)

Używana wyłącznie w trybie Traditional. Sceny filtrowane i wybierane osobno dla każdego pliku źródłowego:

- Tylko sceny powyżej `threshold` (ustawiany w Select scenes).
- Każdy plik ma limit `max_per_file_sec`.
- Każda scena przycinana do `max_scene_sec`, wyśrodkowana na środku klipu.
- Klipy krótsze niż `min_take_sec` po przycięciu odrzucane.
- Manualne overrides z Select scenes (force-include / force-exclude) mają pierwszeństwo.

### Dual-camera (multicam)

Gdy skonfigurowane są dwie kamery (np. kask + tył motocykla):

- Kamera A (kask, AUDIO_CAM) jest scorowana przez CLIP i stanowi podstawę selekcji.
- Kamera B (tył) nie jest scorowana — sceny dobierane przez timestamp matching (±30s).
- Timestamps obliczane z `Start Time (seconds)` w CSV PySceneDetect + fps z ffprobe (naprawia błąd ~10x w plikach VFR).
- Wybrane pary przeplatane: `helmet[1] → back[1] → helmet[2] → back[2] → …`
- Kamera B jest wyciszana; audio pochodzi wyłącznie z kamery A.

Gdy `score_all_cams=true` (automatyczne przy CLIP-first): wszystkie kamery scorowane przez CLIP → `scene_scores_allcam.csv`. Music-driven używa allcam CSV gdy istnieje.

Szacowany czas w Select scenes uwzględnia `cam_ratio` (stosunek łącznych scen do scen z głównej kamery) — estymacja jest dokładna nawet przed renderem dzięki background dry-run API.

### Enkodowanie

Wybrane sceny przycinane i re-encodowane do wspólnego formatu (libx264, aac 48kHz stereo, CFR) przed finalnym concat. Re-encoding audio eliminuje desynce na przejściach między kamerami (VFR source → CFR output). Finalne enkodowanie: skalowanie do 4K (Lanczos), 60fps CFR, NVENC jeśli dostępny.

4K jest celowe — YouTube przydziela znacznie więcej bitrate do uploadów 4K niż 1080p.

### Intro i outro

Tło intro: klatka z najwyższym score CLIP. Nad nią dwie linie fontem Caveat Bold: rok + nazwa trasy (auto z nazwy katalogu roboczego). Outro: czarna plansza z konfigurowalnym tekstem. Fade in/out. Montaż przez stream copy do `_autoframe/highlight_final.mp4`.

### Music-driven render

Tryb domyślny. Muzyka decyduje, gdzie są cięcia, a jeden plan całego filmu decyduje, co w nich gra.

The default render mode. The music decides where the cuts are, one plan for the whole film decides what plays there.

```
src/gps_index.py     recording_times()  → when every recording really began
src/music_driven.py  analyze_music()    → beats, bars, loudness
                     assemble()         → clips, places, schedule, plan, log
                     render()           → ffmpeg, exact cuts
src/picture.py       camera_looks()     → one correction per camera
                     shot_vf()          → filters of a shot
src/edit_plan.py     choose_opening()   → first 4 shots
                     pick_phone_clips() → one per stop
                     place_events()     → photos and phone clips
                     build_schedule()   → shots between them
                     rate_frames(), best_window() → quality
                     plan_film()        → a clip for every slot
```

**Czas nagrań**: ręczny `cam_offsets` → początek z GPS → błąd zegara tej samej kamery. Kamera bez GPS jest poprawiana tylko wtedy, gdy jej nagrania wyraźnie zaczynały się razem z nagraniami kamery z GPS; inaczej zostaje jej zegar i jest o tym linia w logu.

**Recording times**: manual `cam_offsets` → start from GPS → clock error of the same camera. A camera without GPS is corrected only when its recordings clearly started together with those of a camera with GPS; otherwise its clock is used and the log says so.

**Długość ujęć**: nic nie trwa krócej niż `min_shot_sec` (3 s). Głośno 3-3,5 s, zwrotki 4-5 s, spokojnie 5-6 s, cięcia na beatach, najlepiej na początku taktu.

**Shot length**: nothing is shorter than `min_shot_sec` (3 s). Loud 3-3.5 s, verses 4-5 s, calm 5-6 s, cuts on beats, preferably on the first beat of a bar.

**Jakość**: CLIP i estetyka każdej klatki, skalowane osobno dla każdej kamery, a w kamerze 360 osobno dla każdego widoku (razem z gustem), z karą za nieostrość. Okno ujęcia dostaje średnią obniżoną przez najsłabszą klatkę. Projekt bez `frame_scores.json` używa jednej oceny na klip, a log radzi uruchomić Analyze.

**Quality**: CLIP and aesthetics of every frame, scaled per camera, and for the 360 camera per view (taste included), less for blur. A window gets the average lowered by its worst frame. A project without `frame_scores.json` uses one score per clip and the log suggests running Analyze.

**Otwarcie**: 4 najładniejsze ujęcia dnia ze wszystkich źródeł, porównane samą estetyką we wspólnej skali. Każde z innego miejsca (co najmniej 30 min od siebie, przy krótkim dniu mniej), co najmniej jeden szeroki widok, najwyżej jedno zdjęcie i najwyżej jedno ujęcie z kamery, której kadry są do siebie bardzo podobne. Bez pionowych. Zdjęcia dostają ocenę w Analyze; dodane później nie trafiają do otwarcia.

**Opening**: the 4 most beautiful shots of the day from all sources, compared by aesthetics alone on one scale. Each from another place (at least 30 min apart, less on a short day), at least one wide view, at most one photo and one shot from a camera whose pictures are all much alike. Nothing upright. Photos are rated by Analyze; those added later do not open the film.

**Plan**: po otwarciu kolejność dnia (drobne przestawienia do ok. 20 min), najlepsze ujęcia w najgłośniejszych fragmentach i w 3 ostatnich slotach, najwyżej 2 ujęcia z jednej kamery pod rząd, żadna chwila dwa razy. Te same dane dają ten sam film.

**Plan**: after the opening the order of the day (small swaps up to about 20 min), the best shots in the loudest parts and in the last 3 slots, at most 2 shots in a row from one camera, no moment twice. The same data give the same film.

**Telefon i zdjęcia**: mają własne miejsca tam, gdzie wypadają w ciągu dnia, zdjęcia w najspokojniejszym fragmencie w pobliżu. Zdjęcie bez czasu ze strefą w EXIF dostaje miejsce w swojej równej części filmu. Między nimi jest co najmniej 10 s; przy braku miejsca odstęp maleje do 4 s, potem odpada najsłabszy film z telefonu. Z jednego postoju (do 10 min) wchodzi jeden film, drugi tylko wtedy, gdy pokazuje coś wyraźnie innego.

**Places**: one place or view is shown at most twice, at least 60 s apart, counting every camera, the photos and the opening. A place is known by GPS (250 m), by likeness of the picture up to 5 km away, or by time without GPS. Photos were picked by hand, so they go first. A camera whose shots all look alike gets at most 25% of the film, with another background every time.

**Chronologia i kamery**: przy `chronology = false` (domyślnie) godzina nagrania nie ma znaczenia, a zdjęcia i filmy z telefonu są rozłożone po filmie tam, gdzie muzyka jest spokojna. `cam_pattern` ustala rolę każdego ujęcia, także w otwarciu: `a` patrzy do przodu, `b` to back razem z 360 (`src/cameras.py`). Gdy żadna kamera nie ma GPS, punktem odniesienia jest zegar pierwszej kamery projektu; inna jest poprawiana tylko wtedy, gdy co najmniej 3 nagrania i 60% mniejszej strony wyraźnie ruszyły razem: z różnicą zgodną co do 20 s albo, gdy zegar różni się o pełne godziny (strefa czasowa), co do 60 s.

**Chronology and cameras**: with `chronology = false` (the default) the hour of recording has no say, and photos and phone clips are spread over the film where the music is calm. `cam_pattern` sets the role of every shot, the opening included: `a` looks ahead, `b` is back and 360 together (`src/cameras.py`). Without GPS in any camera the clock of the first camera of the project is the reference; another camera is corrected only when at least three recordings, and 60% of the smaller side, clearly started together: with a difference that agrees within 20 s or, when the clock is off by whole hours (a time zone), within 60 s.

**HDR**: phone clips in HLG or PQ are converted to ordinary BT.709 in one place (`picture.sdr_vf()`), for films, previews, shorts and the frames that are rated.

**Taste** (`src/taste.py`, `src/taste_model.py`): the Taste window shows pairs of clips cut from many projects; every 20th pair is an earlier one the other way round. Learning fits a regularised linear model on SigLIP2 embeddings, CLIP, aesthetics, sharpness and movement, and checks it on pairs whose clips and neighbours it has not seen. It is used only when it clearly beats the present quality, with the share `taste_share`. Everything is kept in `webapp/taste/`; projects are only read. `ratings.jsonl` is the file worth backing up.

**Phone clips and photos** have places of their own where they belong in the day, photos in the calmest part nearby. Of two from one moment that show nearly the same only the prettier one plays; two that show something else both play, close together. A photo without an EXIF time and zone gets a place in its equal part of the film. They are at least 10 s apart; without room the spacing shrinks to 4 s, then the lowest-rated phone clip goes. One stop (up to 10 min) gives one clip, a second only when it shows something clearly different.

**Wydarzenia dnia** (`src/events_scan.py`, `src/day_events.py`): model mówi tylko, co widać na pojedynczym ujęciu (4 klatki po 960 px). Oprócz ujęć co 2 minuty ogląda po kilka miejsc, które embeddingi z oceny klatek (`event_texts.npz`) uznają za podobne do mostu, promu, zwierząt itp., bo krótkie rzeczy wypadają między próbkami. O tym, co jest wydarzeniem, decyduje program:

- Waga: przełęcz, szczyt, punkt widokowy, serpentyny; potem prom, most, tunel na przełęczy; potem szuter, przejazd przez wodę, zwierzęta, burza, śnieg, zachód słońca, zabytek i charakterystyczne miasteczko, ludzie, jedzenie, nocleg. Waga jest mnożona przez rzadkość tego dnia. Czas trwania się nie liczy.
- Myjnie, stacje paliw, zwykłe miasteczka, zwykłe tunele oraz wiadukty nad autostradą nie są wydarzeniami.
- Z GPS o przełęczach, szczytach i serpentynach decyduje ślad: najwyższy punkt co najmniej 150 m ponad obiema stronami, nazwa z pliku `src/places.tsv.gz`. Bez GPS przełęcz albo szczyt muszą pokazać co najmniej 3 ujęcia, a serpentyny, szuter i zachód słońca co najmniej 2, w odstępach do 10 minut.
- Zachód słońca liczy się tylko, gdy słońce jest nisko (z daty i pozycji, bez GPS z szerokiego przybliżenia). Ujęcie w pełnym świetle o godzinie, w której jest noc, ma złą godzinę i nie tworzy wydarzenia.
- Ludzie liczą się tylko na postoju, śnieg tylko przy drodze (nie na szczytach w oddali), a serpentyny i przełęcz z jednego podjazdu to jedno wydarzenie.
- Szuter potwierdza pomiar z `gravel.py`, bo jasny asfalt myli model. Podjazd na szczyt jest jednym wydarzeniem.
- Potem model ogląda po kilka klipów i zdjęć z czasu każdego wydarzenia i mówi, czy naprawdę je widać. Wydarzenie, którego nikt by na nich nie rozpoznał, odpada, chyba że wiadomo o nim z GPS. Gdy żaden klip go nie pokazuje, a nagranie tak, klip jest docinany (numery od 801).

Każde wydarzenie dostaje w filmie jedno ujęcie, dwa najważniejsze mogą dostać po dwa, razem najwyżej jedną trzecią filmu; zdjęcie i ujęcie otwarcia też się liczą. Zostają bez zmian bany i gwiazdki, `cam_pattern`, reguła o miejscach i podjazd zamykający film. Klip wydarzenia nie odpada jako najsłabszy ani podobny, ale zbanowany lub za ciemny nie wchodzi. Log Build Timeline podaje przy każdym wydarzeniu sekundę filmu albo powód, dlaczego go nie ma. Listę pokazuje Studio (◈ Wydarzenia); usunięte wydarzenie nie wraca po kolejnym Analyze. Bez `events.json` film jest taki sam jak wcześniej.

**Events of the day** (`src/events_scan.py`, `src/day_events.py`): the model only says what a single shot shows (4 frames, 960 px). Besides the shots every 2 minutes it looks at a few places that the embeddings of the frame scores (`event_texts.npz`) find similar to a bridge, a ferry, animals and so on, because short things fall between the samples. What counts as an event is up to the program:

- Weight: pass, summit, viewpoint, hairpins; then ferry, bridge, tunnel on a pass; then gravel, water crossing, animals, storm, snow, sunset, landmark and a town with character, people, food, lodging. It is multiplied by how rare that was this day. Length does not count.
- Car washes, petrol stations, ordinary towns, ordinary tunnels and bridges over a motorway are no events.
- With GPS the track decides about passes, summits and hairpins: a high point at least 150 m above both sides, with a name from `src/places.tsv.gz`. Without GPS a pass or a summit needs 3 shots that say so, hairpins, gravel and a sunset 2, at most 10 minutes apart.
- A sunset counts only with a low sun (from the date and position, without GPS from a wide guess). A shot in daylight at an hour that is night has a wrong clock and makes no event.
- People count only at a stop, snow only beside the road (not on distant peaks), and the hairpins and the pass of one climb are one event.
- Gravel needs the measure of `gravel.py`, pale asphalt fools the model. The climb to a summit is one event.
- Then the model looks at a few clips and photos from the time of each event and says whether they really show it. An event nobody would recognise on them is dropped, unless GPS knows of it. When no clip shows it but the recording does, a clip is cut (numbers from 801).

Every event gets one shot of the film, the two most important may get two, all together at most a third of the film; a photo and a shot of the opening count. Bans and stars, `cam_pattern`, the rule about places and the climb that closes the film stay as they are. The clip of an event is not dropped as one of the weakest or as a twin, but a banned or dark one stays out. The Build Timeline log tells for each event its second of the film or why it is not there. Studio shows the list (◈ Events); a removed event stays out after another Analyze. Without `events.json` the film is the same as before.

**Obraz** (`src/picture.py`): każda kamera dostaje jedną stałą korektę na projekt, liczoną z klatek dziennych nagranych w tej samej chwili (asfalt i zieleń; tunele i noc pominięte), z ograniczoną siłą. Wartości są w logu i w `camera_looks.json`. Zdjęcia i telefon zostają bez zmian, tak samo projekt z jedną kamerą. Co nie wypełnia 16:9, dostaje w tle własną kopię, powiększoną, rozmytą i przyciemnioną. Film, podglądy i shorty używają tych samych filtrów.

**Picture** (`src/picture.py`): every camera gets one fixed correction per project, measured on daylight frames taken at the same moments (asphalt and greenery; no tunnels, no night), with limited strength. The values are in the log and in `camera_looks.json`. Photos and the phone stay as they are, and so does a project with one camera. Whatever does not fill 16:9 gets an enlarged, blurred and darker copy of itself behind it. The film, the previews and the shorts use the same filters.

Wykluczenia w music-driven: `manual_overrides.json` z galerii Select scenes jest wczytywany — sceny oznaczone jako `ban` są pomijane niezależnie od wyniku CLIP. Odpadają też klipy wyraźnie najsłabsze w swojej kamerze (w 360: w swoim widoku) tego dnia: o jakości niższej od dolnego kwartyla o więcej niż 1,5 rozstępu między kwartylami. To zawsze mniej niż ćwierć klipów, a przy małej puli tylko tyle, żeby starczyło na film. Wynik CLIP poniżej zera sam niczego nie wyklucza: przy promptach o konkretnych miejscach ma go każda zwykła jazda. Stały próg CLIP działa tylko po wpisaniu `min_clip_score`. Nie dotyczy to filmów z telefonu ani klipów z gwiazdką. Liczby są w logu.

Music-driven exclusions: `manual_overrides.json` from the Select scenes gallery is read — scenes marked `ban` are skipped regardless of CLIP score. Clips far below the rest of their camera (360: of their view) that day are left out too: those whose quality is under the lower quartile by more than 1.5 times the distance between the quartiles. That is always less than a quarter of them, and with a small pool only as many as the film can spare. A CLIP score below zero excludes nothing by itself: with prompts about particular places every ordinary stretch of road has one. A fixed CLIP floor applies only when `min_clip_score` is set. Phone clips and starred ones are exempt. The counts are logged.

### Dobór i miks muzyki (Traditional mode)

Biblioteka muzyczna analizowana raz i cache'owana w `index.json` (BPM, energia, gatunek). Średni score CLIP mapowany na docelową energię muzyki:

```
energy_target = (avg_score - 0.14) × 10   (obcięte do 0.2–0.9)
```

Materiał wysoko oceniany → energetyczna muzyka. Filtrowanie po czasie trwania (utwór ≈ długość highlight ±5s). Finalny wybór losowany z top 5 kandydatów. Kolejne rundy tworzą nowe pliki `v2.mp4`, `v3.mp4` — poprzednie nie są nadpisywane.

### Prompty CLIP i auto-generowanie

Prompty edytowalne w zakładce **Settings** lub w `config.ini`. Przycisk **Generate CLIP prompts** wywołuje Claude API i generuje prompty POSITIVE/NEGATIVE na podstawie opisu wyjazdu.

### Pliki wyjściowe

```
projekt/
├── 2025-04-Grecja-04.26-md_v1.mp4         ← music-driven wynik
├── 2025-04-Grecja-04.26-md_v2.mp4         ← kolejna muzyka / kolejny render
├── 2025-04-Grecja-04.26_v1.mp4            ← traditional render (gdy używany)
└── _autoframe/
    ├── highlight.mp4                       ← surowy highlight bez intro
    ├── highlight_final.mp4                 ← z intro/outro, bez muzyki
    ├── autocut/                            ← pocięte sceny (-scene-NNN lub -clip-NNN)
    ├── frames/                             ← klatki (_f0/_f1/_f2 = 25/50/75%, JPEG 640px)
    ├── scene_scores.csv                    ← wyniki CLIP (główna kamera)
    ├── scene_scores_allcam.csv             ← wyniki CLIP (wszystkie kamery, gdy score_all_cams)
    ├── selected_scenes.txt                 ← lista do ffmpeg concat
    ├── manual_overrides.json               ← ręczne oznaczenia z Select scenes
    ├── analyze_result.json                 ← cache wyników analizy (threshold, cam_ratio…)
    ├── scene_embeddings.npz                ← embeddingi peaków + metadane model/pretrained (dla mood_score)
    ├── frame_scores.json                   ← CLIP, estetyka i ostrość co 1,5 s każdego klipu
    ├── events.json                         ← wydarzenia dnia, także te usunięte w Studio
    ├── event_texts.npz                     ← teksty, po których szukane są krótkie wydarzenia
    ├── event_notes.json                    ← odpowiedzi modelu (cache na nagranie)
    ├── event_clips.json                    ← klipy docięte dla wydarzeń (numery od 801)
    ├── event_pictures/                     ← miniatury do listy w Studio
    └── gps_index.json                      ← cache GPS (speed/turn per scena, gdy gps_weight > 0)
```

---

## EN

The pipeline turns a full day of raw footage into a highlight reel without manual editing. Launched from the browser; results available in the Results tab without copying files.

### Pipeline steps — Analyze (shared by both modes)

| Step | Description |
|------|-------------|
| 1 | Find MP4 files in the working directory |
| 2 | Scene cut detection — PySceneDetect `detect-content` **or** CLIP-first (frame scan every N s, CLIP peaks) |
| 3 | Split — each scene as a separate file in `_autoframe/autocut/` (stream copy) |
| 4 | Key frame extraction — 3 frames per clip (_f0/_f1/_f2 = 25/50/75%) → `_autoframe/frames/` |
| 5 | CLIP scoring on GPU — CLIP-first: `[clip_scan]` model (default SigLIP2 SO400M); Traditional: `[clip_scoring]` model → `scene_scores.csv` / `scene_scores_allcam.csv` |
| 5b | GPS annotation (optional) — exiftool extracts GPS track from Insta360 MP4s; per-scene speed + turn rate added to CSV; blended into CLIP score when `gps_weight > 0` |
| 5c | Gravel (CLIP-first) — a frame every 10 s of the first camera compared with texts about gravel and asphalt (`gravel.py`); a gravel road up to a summit gets more clips for the story that closes the film → `gravel.json` |
| 5d | Events of the day (CLIP-first) — the last step: a vision model on this machine describes a shot about every 2 minutes, the program makes a list of up to 8 events out of that, and missing clips are cut → `events.json` |

Steps 1–5 results are cached — rerunning skips already-processed stages.

### Pipeline steps — ♪ Music-driven (default mode)

| Step | Description |
|------|-------------|
| 6 | Music analysis (Beat This! / librosa): beats, bars, loudness → shots of 3-6 s cut on the beats |
| 7 | Clips rated on a frame every 1.5 s (`frame_scores.json` from Analyze): CLIP, aesthetics, sharpness; the best window of each clip |
| 8 | One plan for the whole film (`edit_plan.py`): quality, order of the day, cameras taking turns, mood of the music, places for photos and phone clips |
| 9 | Trim + encode each clip (NVENC) → concat → music mix |
| 10 | Intro (top CLIP-scored frame, full resolution) + outro + fade |
| 11 | Output: `YYYY-MM-Place-DD-md_v1.mp4` — subsequent runs `md_v2`, `md_v3…` |

### Pipeline steps — ▶ Render Highlight (Traditional mode)

| Step | Description |
|------|-------------|
| 6 | Scene selection — CLIP threshold, manual overrides, camera balancing, per-file cap |
| 7 | Trim + encode selected scenes → concat → `_autoframe/highlight.mp4` |
| 8 | Intro + outro + fade → `_autoframe/highlight_final.mp4` |
| 9 | Music selection by BPM/energy, mix → `YYYY-MM-Place-DD_v1.mp4` |

### Scene detection — CLIP-first (default)

The default method. Does not look for edit cuts — looks for good content. Scans frames every N seconds (default 3s), scores each with CLIP, detects local maxima (peaks), and extracts a clip (default 8s) around each peak. Minimum gap between clips (default 30s) prevents overlap. A peak is a moment better than what is around it in the same recording, with no score floor, so a long recording gets clips every `min_gap` even when the prompts do not fit it.

Output: `-clip-NNN` files in `autocut/`. Required for music-driven multicam — `score_all_cams` scores all cameras → `scene_scores_allcam.csv`.

### Scene detection — PySceneDetect (optional)

Available when CLIP-first is disabled in the Advanced modal. Detects cuts via frame-to-frame colour histogram differences (`detect-content`). ffprobe detects real fps and passes it via `--frame-rate` — fixes ~10x timecode errors in VFR files (common in back-cam footage with non-standard `time_base`).

Parameters: `threshold` (default 20), `min_scene_len` (default 8s). Output: `-scene-NNN` files in `autocut/`.

Detection results cached per file — changing parameters and Re-analyzing only reprocesses files without a cached CSV.

### CLIP scoring

OpenCLIP `ViT-L-14` (OpenAI weights) on GPU, processing frames in batches (default 64).

```
final_score = pos_score - neg_score × neg_weight
```

Results written to `scene_scores.csv` (main camera) or `scene_scores_allcam.csv` (all cameras).

### Scene selection (Traditional mode only)

Scenes filtered and selected per source file:

- Only scenes above `threshold` (set in Select scenes).
- Each file has a `max_per_file_sec` cap.
- Each scene trimmed to `max_scene_sec`, centred on the midpoint.
- Clips shorter than `min_take_sec` after trimming are discarded.
- Manual overrides from Select scenes (force-include / force-exclude) take precedence.

### Dual-camera (multicam)

When two cameras are configured (e.g. helmet + rear):

- Camera A (helmet, AUDIO_CAM) is CLIP-scored and drives selection.
- Camera B (rear) is not scored — scenes matched by timestamp proximity (±30s).
- Timestamps computed from PySceneDetect CSV `Start Time (seconds)` + ffprobe fps (fixes ~10x VFR error).
- Selected pairs interleaved: `helmet[1] → back[1] → helmet[2] → back[2] → …`
- Camera B is muted; audio comes from Camera A only.

When `score_all_cams=true` (auto-enabled with CLIP-first): all cameras are CLIP-scored → `scene_scores_allcam.csv`. Music-driven uses the allcam CSV when present.

Select scenes duration estimate accounts for `cam_ratio` (total scenes / main-cam scenes) — accurate even before render via background dry-run API.

### Encoding

Selected scenes are trimmed and re-encoded to a common format (libx264, aac 48kHz stereo, CFR) before the final concat. Audio re-encoding eliminates A/V sync glitches at camera transitions (VFR source → CFR output). Final encoding: 4K upscale (Lanczos), 60fps CFR, NVENC if available.

4K is intentional — YouTube allocates significantly more bitrate to 4K uploads than 1080p.

### Intro/outro

Best-scoring frame as background, two-line Caveat Bold title (year + trip name from directory), configurable outro card, fade in/out, assembled via stream copy.

### Music-driven render (default mode)

See "Music-driven render" in the Polish part above, where every paragraph has an English version.

### Music selection (Traditional mode)

Library analysed once and cached in `index.json` (BPM, energy, genre). Average CLIP score mapped to energy target:

```
energy_target = (avg_score - 0.14) × 10   (clamped 0.2–0.9)
```

High-scoring footage → energetic music. Filtered by duration (track ≈ highlight length ±5s). Final pick chosen randomly from top 5 — ensures variety across runs. Each music rerun creates a new versioned file.

### Output files

```
project/
├── 2025-04-Grecja-04.26-md_v1.mp4        ← music-driven output
├── 2025-04-Grecja-04.26-md_v2.mp4        ← next music-driven run
├── 2025-04-Grecja-04.26_v1.mp4           ← traditional render (when used)
└── _autoframe/
    ├── highlight.mp4                      ← raw highlight without intro
    ├── highlight_final.mp4                ← with intro/outro, no music
    ├── autocut/                           ← split scenes (-scene-NNN or -clip-NNN)
    ├── frames/                            ← key frames (_f0/_f1/_f2 = 25/50/75%, JPEG)
    ├── scene_scores.csv                   ← CLIP scores (main camera)
    ├── scene_scores_allcam.csv            ← CLIP scores (all cameras, when score_all_cams)
    ├── selected_scenes.txt                ← ffmpeg concat list
    ├── manual_overrides.json              ← Select scenes overrides
    ├── analyze_result.json               ← analysis cache (threshold, cam_ratio…)
    ├── events.json                       ← events of the day, with those removed in Studio
    ├── event_texts.npz                   ← texts used to look for short events
    ├── event_notes.json                  ← answers of the model (cache by recording)
    ├── event_clips.json                  ← clips cut for events (numbers from 801)
    ├── event_pictures/                   ← thumbnails for the list in Studio
    └── gps_index.json                    ← GPS cache (speed/turn per scene, when gps_weight > 0)
```
