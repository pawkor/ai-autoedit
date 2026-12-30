# Konfiguracja / Configuration

## PL

Konfiguracja dwupoziomowa: globalny `config.ini` w katalogu repo + opcjonalny `config.ini` w katalogu projektu (ma pierwszeństwo). Przez Web UI: zakładka **Settings** zapisuje zmiany do `config.ini` projektu automatycznie po opuszczeniu każdego pola.

### `[scene_detection]`

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `threshold` | `20` | Czułość detektora cięć (PySceneDetect). Wyższy = mniej cięć. Zakres typowy: 20–35. Dla leśnego materiału z prześwitami słońca zalecane 24–28. |
| `min_scene_len` | `8` | Minimalna długość wykrytej sceny w sekundach. |

> Zmiana tych parametrów wymaga **Re-analyze** — są stosowane przy detekcji, nie selekcji.

### `[clip_prompts]`

```ini
[clip_prompts]
positive =
    scenic motorcycle road trip through mountains
    winding mountain pass with beautiful surroundings

negative =
    boring flat highway with no scenery
    parking lot or gas station
```

Każdy prompt w osobnej linii (wcięcie = kontynuacja wartości INI). Im bardziej specyficzny prompt, tym lepiej model rozróżnia dobry materiał.

> **Prompty powinny opisywać to co faktycznie jest w materiale.** Nieistotne prompty rozmywają score — nie dodawaj lokalizacji których nie ma w nagraniach.

Prompty generowane automatycznie przez Claude — opisz dzień jazdy w formularzu **New project** lub w zakładce **Settings**, kliknij **Generate CLIP prompts**.

### `[clip_scoring]`

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `model` | `ViT-L-14` | Backbone OpenCLIP dla trybu Traditional (`clip_score.py`) i mood scoringu legacy. `ViT-L-14`/`openai` pasuje do predyktora aesthetic bez drugiego passa. |
| `pretrained` | `openai` | Tag wag OpenCLIP dla powyższego modelu. |
| `top_percent` | `25` | Procent najlepszych scen drukowanych w logu. Tylko wyświetlanie. |
| `neg_weight` | `0.5` | Waga negatywnych promptów: `final = pos - neg × neg_weight`. Dla ciemnego materiału obniż do `0.3`. |
| `batch_size` | `64` | Klatek przez GPU jednocześnie. Obniż do `32`/`16` przy błędach OOM. |
| `clip_workers` | `4` | Wątki ładowania klatek dla dataloadera CLIP. |

### `[clip_scan]`

Backbone trybu CLIP-first (`clip_scan.py`) — niezależny od `[clip_scoring]`.

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `model` | `ViT-SO400M-16-SigLIP2-384` | Model OpenCLIP do skanowania klatek. Przy niepowodzeniu ładowania kod cofa się do `ViT-H-14`/`dfn5b`. |
| `pretrained` | `webli` | Tag wag. Prefiks `hf-hub:` pozwala użyć modelu spoza rejestru OpenCLIP. |

Zmiana modelu (lub brak zapisanego hasha modelu) inwaliduje cały cache skanu — `frame_raw_scores/` i `selected_peaks/` — i wymusza pełny rescan GPU. Faktycznie załadowany model jest zapisywany w `scene_embeddings.npz` (metadane `model`/`pretrained`), skąd czyta go `mood_score.py`; predyktor aesthetic przy backbone innym niż `ViT-L-14`/`openai` wykonuje osobny mały pass ViT-L-14 tylko na klatkach peaków.

### `[scene_selection]`

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `threshold` | `0.148` | Minimalny score CLIP. Ustawiany automatycznie przez wyszukiwanie binarne (Target dur.) w zakładce Select scenes. |
| `max_scene_sec` | `10` | Maks. sekund z jednego klipu. Wycięty do środka. |
| `max_per_file_sec` | `45` | Maks. łącznych sekund z jednego pliku źródłowego. Sceny przekraczające ten limit widoczne w Select scenes z oznaczeniem „limit". |
| `min_take_sec` | `0.5` | Klipy krótsze od tej wartości po przycięciu są odrzucane. |
| `gps_weight` | `0.0` | Waga GPS boost (0–1). Gdy > 0, score CLIP mnożony przez `(1 + gps_weight × (speed_norm×0.7 + turn_norm×0.3))`. Wymaga danych GPS w plikach MP4 (Insta360). |

### `[music_driven]`

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `min_shot_sec` | `3.0` | Najkrótsze ujęcie, zdjęcie i film z telefonu. Głośna muzyka: min. do +0,5 s, zwrotki +1 do +2 s, spokojne fragmenty +2 do +3 s. |
| `max_consecutive_cam` | `2` | Najwięcej ujęć z jednej kamery pod rząd, o ile jest z czego wybierać. |
| `phone_cameras` | `phone` | Katalogi kamer z własnymi miejscami w filmie (ok. jedno na 35 s, jedno z postoju). Kolory telefonu nie są wyrównywane. Gdy to jedyna kamera, działa jak zwykła. |
| `brightness_ban` | `25` | Klipy ciemniejsze niż ta średnia jasność klatki (0–255) nie grają. Działa też w trybie traditional. |
| `w_loud`, `w_finale` | `1.5`, `2.0` | Ile razy więcej liczy się jakość w najgłośniejszych fragmentach i w ostatnich ujęciach. |
| `w_mood` | `0.35` | Widoki do spokojnej muzyki, jazda i zakręty do energicznej. |
| `chron_weight`, `w_order` | `0.20`, `3.0` | Trzymanie się godziny dnia; kara za cofnięcie się w czasie. |
| `w_similar`, `w_neighbour_gap`, `repeat_penalty` | `0.4`, `0.15`, `0.08` | Kary: podobne sąsiednie ujęcia, sąsiednie z tej samej chwili, kolejne z tego samego nagrania. |
| `aesthetic_share`, `worst_frame_share` | `0.5`, `0.4` | Udział estetyki w jakości klatki; udział najsłabszej klatki w jakości ujęcia. |
| `taste_share` | `0.5` | Udział modelu gustu (okno Gust w Studio) w jakości klatki i w wyborze otwarcia. `0` = nigdy. Działa tylko, gdy model okazał się wyraźnie lepszy od obecnej oceny. |
| `min_clip_score` | *(puste)* | Stały próg wyniku CLIP: klipy poniżej nie grają (telefon i gwiazdki tak). Puste = bez progu, odpadają tylko klipy wyraźnie najsłabsze w swojej kamerze tego dnia. |
| `min_motion_score` | `5.0` | Klipy z mniejszym ruchem grają tylko, gdy nie ma nic innego. `0` = wyłączone. |
| `cam_pattern` | *(puste)* | Kolejność kamer, np. `ababab`: `a` = kamera do przodu (helmet), `b` = kamera w bok i w tył (back razem z 360). Obowiązuje w każdym zwykłym ujęciu i w otwarciu; zdjęcia i telefon nie zużywają litery. Ważniejsze niż `max_consecutive_cam`. Odstępstwa z powodem są w logu Build Timeline. Puste = automatycznie. |
| `chronology` | `false` | `true`: film idzie według godzin nagrania, zdjęcia i telefon o swojej porze dnia. `false`: godzina nie ma znaczenia, każde ujęcie wybierane jest z całego dnia pod muzykę. W Studio: Project > Render > Chronology. |
| `climb_story` | `true` | Szutrowy podjazd na szczyt zamyka film jako historia: 4-6 ujęć w kolejności jazdy (początek szutru, podjazd, szczyt), także przy wyłączonej chronologii. Ostatnie ujęcie to wideo ze szczytu, a tuż przed nim jest jedno zdjęcie ze szczytu, jeśli jakieś wybrano. Nagrania z tego odcinka nie pojawiają się w innym miejscu filmu poza otwarciem (gwiazdka wygrywa). Odcinek znajduje Analyze w obrazie z pierwszej kamery i docina brakujące klipy z obu kamer (numery od 501). Podjazd to 1,5 min szutru, postój co najmniej 3 min i znowu 1,5 min szutru. Gdy szutru jest w dniu ponad godzina, gdy nie ma postoju albo klipów jest za mało, film powstaje bez historii, a log podaje powód. |

### `[events]`

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `enabled` | `true` | Lista wydarzeń dnia na końcu Analyze i ich ujęcia w filmie. `false` = bez kroku, a film pomija istniejącą listę. |
| `server` | `/opt/llama/llama-server` | Serwer llama.cpp, jest w obrazie. |
| `model` | `~/.cache/ai-autoedit/models/qwen3.5-9b-q4_k_m.gguf` | Wagi; obok leży `<nazwa>.mmproj.gguf`. Pobranie: [Instalacja](installation.md). Zmiana modelu = opisy od nowa. |
| `clip_sec` | `10` | Długość klipu docinanego dla wydarzenia, którego nie pokazuje żaden inny. |

### `[insta360]`

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `jobs` | `3` | Ile nagrań 360 sklejać naraz. Każde zajmuje ok. 1,5 GB na karcie, więc 3 to bezpieczna liczba dla 8 GB. |
| `accel` | `auto` | `auto` = sklejanie na karcie NVIDII, gdy działa, inaczej na CPU. `cpu` = tylko CPU. Zmiana nie rusza gotowych klipów. |
| `clips` | `rear 4, left 2, right 2` | Ile klipów z nagrania z każdego widoku: w tył, w lewo, w prawo. Krótkie nagranie dostaje mniej, w podobnych proporcjach. Po zmianie chwile są wybierane od nowa, ale klipy chwil, które zostają, nie są robione ponownie. W tej samej proporcji film dobiera ujęcia 360. |
| `stitch_size` | `5760x2880` | Rozmiar sklejonej panoramy (2:1). Zmiana = wszystkie klipy 360 od nowa przy następnym skanie. |
| `clip_size` | `2560x1440` | Rozmiar gotowych klipów 360 (16:9). Zmiana jak wyżej. |
| `forward_yaw_deg` | `auto` | Gdzie kamera 360 widzi drogę przed motocyklem. `auto` = mierzone w każdym nagraniu; liczba = stały kąt. W Studio: Project, przy kamerze 360. |
| `auto_scan` | `true` | Skan nagrań 360 w czasie Analyze. |

### `[color_correct]`

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `match_cameras` | `true` | Wyrównanie kamer projektu: jasność, kontrast, nasycenie i balans bieli, jedna korekta na kamerę. Suwaki Picture działają na wierzchu. |

### `[video]`

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `resolution` | `3840:2160` | Rozdzielczość wyjściowa. 4K = więcej bitrate na YouTube. |
| `framerate` | `60` | Klatkaż wyjściowy. |
| `audio_bitrate` | `192k` | Bitrate audio. |
| `nvenc_cq` | `18` | Stała jakość NVENC (niższy = lepsza jakość). |
| `nvenc_preset` | `p5` | Preset NVENC. `p1`=najszybszy, `p7`=najlepsza jakość. |
| `x264_crf` | `15` | Jakość CRF libx264 (fallback bez GPU). |
| `x264_preset` | `fast` | Preset libx264. |

### `[intro_outro]`

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `duration` | `3` | Czas trwania plansz intro i outro (sekundy). |
| `fade_duration` | `1` | Czas fade in/out. |
| `outro_text` | `Editing powered by AI` | Tekst planszy outro. |
| `font` | `~/fonts/Caveat-Bold.ttf` | Plik TTF/OTF dla drawtext. |
| `font_size_title` | `120` | Rozmiar fontu — pierwsza linia intro. |
| `font_size_subtitle` | `96` | Rozmiar fontu — druga linia intro. |
| `font_size_outro` | `60` | Rozmiar fontu — outro. |

### `[music]`

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `dir` | `/data/music` | Katalog z plikami MP3/M4A (ścieżka w kontenerze). |
| `music_volume` | `0.7` | Głośność muzyki w finalnym miksie (0–1). |
| `original_volume` | `0.3` | Głośność oryginalnego audio. `0` = całkowite wyciszenie. |
| `fade_out_duration` | `3` | Czas wygaszania muzyki na końcu (sekundy). |

### `[paths]`

| Klucz | Domyślnie | Opis |
|-------|-----------|------|
| `work_subdir` | `_autoframe` | Podkatalog roboczy tworzony w katalogu każdego projektu. |
| `ffmpeg` | `/usr/lib/jellyfin-ffmpeg/ffmpeg` | Ścieżka do ffmpeg w kontenerze. |
| `ffprobe` | `/usr/lib/jellyfin-ffmpeg/ffprobe` | Ścieżka do ffprobe w kontenerze. |

### Przykład per-project config.ini

```ini
[scene_detection]
threshold = 26
min_scene_len = 10

[clip_prompts]
positive =
    motorcycle riding through narrow gorge canyon limestone rock walls
    road at bottom of deep canyon vertical cliffs both sides

negative =
    boring flat highway with no scenery
    parking lot or gas station

[clip_scoring]
neg_weight = 0.3

[scene_selection]
threshold = 0.138
max_per_file_sec = 30
max_scene_sec = 5
```

---

## EN

Two-level configuration: global `config.ini` in the repo root + optional per-project `config.ini` (takes precedence). Via Web UI: **Settings** tab writes changes to the project's `config.ini` automatically on field blur.

### `[scene_detection]`

| Key | Default | Description |
|-----|---------|-------------|
| `threshold` | `20` | Scene cut detector sensitivity. Higher = fewer cuts. Typical range 20–35. For forest/lighting-heavy footage try 24–28. |
| `min_scene_len` | `8` | Minimum detected scene duration in seconds. |

> Changing these requires **Re-analyze** — applied during detection, not selection.

### `[clip_prompts]`

Each prompt on its own line (indentation = INI value continuation). More specific prompts = better discrimination.

> **Prompts should describe what is actually in the footage.** Irrelevant prompts dilute the score.

Auto-generated by Claude — describe the ride in the **New project** form or **Settings** tab, click **Generate CLIP prompts**.

### `[clip_scoring]`

| Key | Default | Description |
|-----|---------|-------------|
| `model` | `ViT-L-14` | OpenCLIP backbone for Traditional mode (`clip_score.py`) and legacy mood scoring. `ViT-L-14`/`openai` matches the aesthetic predictor without a second pass. |
| `pretrained` | `openai` | OpenCLIP weights tag for the model above. |
| `top_percent` | `25` | Top scenes printed in summary log. Display only. |
| `neg_weight` | `0.5` | `final = pos - neg × neg_weight`. Lower to `0.3` for dark footage. |
| `batch_size` | `64` | Frames per GPU batch. Lower to `32`/`16` if OOM. |
| `clip_workers` | `4` | Dataloader worker threads for CLIP frame loading. |

### `[clip_scan]`

CLIP-first mode backbone (`clip_scan.py`) — independent from `[clip_scoring]`.

| Key | Default | Description |
|-----|---------|-------------|
| `model` | `ViT-SO400M-16-SigLIP2-384` | OpenCLIP model for frame scanning. Falls back to `ViT-H-14`/`dfn5b` if loading fails. |
| `pretrained` | `webli` | Weights tag. `hf-hub:` prefix allows models outside the OpenCLIP registry. |

Changing the model (or a missing model hash) invalidates the whole scan cache — `frame_raw_scores/` and `selected_peaks/` — and forces a full GPU rescan. The actually-loaded model is recorded in `scene_embeddings.npz` (`model`/`pretrained` metadata) and read back by `mood_score.py`; with any backbone other than `ViT-L-14`/`openai` the aesthetic predictor runs a small dedicated ViT-L-14 pass on peak frames only.

### `[scene_selection]`

| Key | Default | Description |
|-----|---------|-------------|
| `threshold` | `0.148` | Minimum CLIP score. Set automatically by the binary search (Target dur.) in the Select scenes tab. |
| `max_scene_sec` | `10` | Max seconds per scene. Trimmed to midpoint. |
| `max_per_file_sec` | `45` | Max total seconds from one source file. Scenes exceeding this cap shown in Select scenes with "limit" badge. |
| `min_take_sec` | `0.5` | Clips shorter than this after trimming are discarded. |
| `gps_weight` | `0.0` | GPS boost weight (0–1). When > 0, CLIP score multiplied by `(1 + gps_weight × (speed_norm×0.7 + turn_norm×0.3))`. Requires GPS data in MP4 files (Insta360). |

### `[music_driven]`

| Key | Default | Description |
|-----|---------|-------------|
| `min_shot_sec` | `3.0` | Shortest shot, photo and phone clip. Loud music: min to +0.5 s, verses +1 to +2 s, calm parts +2 to +3 s. |
| `max_consecutive_cam` | `2` | Most shots in a row from one camera, as long as there is a choice. |
| `phone_cameras` | `phone` | Camera folders with places of their own in the film (about one per 35 s, one from each stop). Their colours are not matched. As the only camera it works like any other. |
| `brightness_ban` | `25` | Clips darker than this mean brightness of the frame (0–255) never play. Traditional mode uses it as well. |
| `w_loud`, `w_finale` | `1.5`, `2.0` | How many times more quality counts in the loudest parts and the last shots. |
| `w_mood` | `0.35` | Views for calm music, riding and corners for energetic music. |
| `chron_weight`, `w_order` | `0.20`, `3.0` | Keeping to the time of day; penalty for going back in time. |
| `w_similar`, `w_neighbour_gap`, `repeat_penalty` | `0.4`, `0.15`, `0.08` | Penalties: neighbours that look alike, neighbours from one moment, more shots from one recording. |
| `aesthetic_share`, `worst_frame_share` | `0.5`, `0.4` | Aesthetics in the quality of a frame; the worst frame in the quality of a shot. |
| `taste_share` | `0.5` | Share of the taste model (Taste window in Studio) in the quality of a frame and in the choice of the opening. `0` = never. Only counts when the model proved clearly better than the present quality. |
| `min_clip_score` | *(empty)* | Fixed CLIP score floor: clips below it do not play (phone clips and starred ones do). Empty = no floor, only clips far below the rest of their camera that day are left out. |
| `min_motion_score` | `5.0` | Clips with less motion only play when nothing else is left. `0` = off. |
| `cam_pattern` | *(empty)* | Order of the cameras, e.g. `ababab`: `a` = the camera looking ahead (helmet), `b` = the one looking sideways and back (back together with 360). Holds for every ordinary shot and the opening; photos and phone clips use no letter. Stronger than `max_consecutive_cam`. A shot is never longer than most clips of the camera whose turn it is. Departures and their reasons are in the Build Timeline log. Empty = automatic. |
| `chronology` | `false` | `true`: the film follows the hours of recording, photos and phone clips at their time of day. `false`: the hour has no say, every shot is picked from the whole day to suit the music. In Studio: Project > Render > Chronology. |
| `climb_story` | `true` | A gravel road up to a summit closes the film as a story: 4-6 shots in the order of the ride (start of the gravel, climb, summit), also without chronology. The last shot is a video of the summit, right before it plays one photo taken there, if any is selected. Footage of that road plays nowhere else but in the opening (a star wins). Analyze finds the road in the pictures of the first camera and cuts the clips both cameras lack (numbers from 501). A climb is 1.5 min of gravel, a stop of 3 min or more and 1.5 min of gravel again. With more than an hour of gravel in the day, no such stop or too few clips the film goes without the story, and the log says why. |

### `[events]`

| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `true` | The list of events at the end of Analyze and their shots in the film. `false` = no step, and the film ignores a list that exists. |
| `server` | `/opt/llama/llama-server` | The llama.cpp server, part of the image. |
| `model` | `~/.cache/ai-autoedit/models/qwen3.5-9b-q4_k_m.gguf` | The weights, with `<name>.mmproj.gguf` beside them. Download: [Installation](installation.md). Another model = all descriptions again. |
| `clip_sec` | `10` | Length of a clip cut for an event that no other clip shows. |

### `[insta360]`

| Key | Default | Description |
|-----|---------|-------------|
| `jobs` | `3` | 360 recordings stitched at once. Each takes about 1.5 GB on the card, so 3 is safe with 8 GB. |
| `accel` | `auto` | `auto` = stitch on the NVIDIA card when that works, on the CPU otherwise. `cpu` = CPU only. A change leaves finished clips alone. |
| `clips` | `rear 4, left 2, right 2` | Clips of a recording by view. A short recording gets fewer in the same proportion. After a change the moments are chosen again; clips of a moment that stays are not made again. The film picks its 360 shots in the same proportion. |
| `stitch_size` | `5760x2880` | Size of the stitched panorama (2:1). A change makes all 360 clips again at the next scan. |
| `clip_size` | `2560x1440` | Size of the finished 360 clips (16:9). A change works the same way. |
| `forward_yaw_deg` | `auto` | Where the 360 camera has the road ahead. `auto` = measured in every recording; a number = fixed angle. In Studio: Project, next to the 360 camera. |
| `auto_scan` | `true` | Scan the 360 recordings during Analyze. |

### `[color_correct]`

| Key | Default | Description |
|-----|---------|-------------|
| `match_cameras` | `true` | Match the cameras of a project: brightness, contrast, saturation and white balance, one correction per camera. The Picture sliders go on top. |

### `[video]`

| Key | Default | Description |
|-----|---------|-------------|
| `resolution` | `3840:2160` | Output resolution. 4K = more YouTube bitrate. |
| `framerate` | `60` | Output framerate. |
| `audio_bitrate` | `192k` | Audio bitrate. |
| `nvenc_cq` | `18` | NVENC constant quality (lower = better). |
| `nvenc_preset` | `p5` | NVENC preset. `p1`=fastest, `p7`=best quality. |
| `x264_crf` | `15` | libx264 CRF (GPU fallback). |
| `x264_preset` | `fast` | libx264 speed preset. |

### `[intro_outro]`

| Key | Default | Description |
|-----|---------|-------------|
| `duration` | `3` | Intro/outro card duration (seconds). |
| `fade_duration` | `1` | Fade in/out duration. |
| `outro_text` | `Editing powered by AI` | Outro card text. |
| `font` | `~/fonts/Caveat-Bold.ttf` | TTF/OTF font for drawtext. |
| `font_size_title` | `120` | Font size — intro first line. |
| `font_size_subtitle` | `96` | Font size — intro second line. |
| `font_size_outro` | `60` | Font size — outro. |

### `[music]`

| Key | Default | Description |
|-----|---------|-------------|
| `dir` | `/data/music` | MP3/M4A directory (container path). |
| `music_volume` | `0.7` | Music volume in final mix (0–1). |
| `original_volume` | `0.3` | Original audio volume. `0` = silence. |
| `fade_out_duration` | `3` | Music fade-out duration (seconds). |

### `[paths]`

| Key | Default | Description |
|-----|---------|-------------|
| `work_subdir` | `_autoframe` | Working subdirectory created inside each project folder. |
| `ffmpeg` | `/usr/lib/jellyfin-ffmpeg/ffmpeg` | Path to ffmpeg inside the container. |
| `ffprobe` | `/usr/lib/jellyfin-ffmpeg/ffprobe` | Path to ffprobe inside the container. |
