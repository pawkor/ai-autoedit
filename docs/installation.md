# Instalacja / Installation

## PL

### Wymagania

- Docker z NVIDIA Container Toolkit
- GPU NVIDIA z CUDA (testowane: RTX 3070 Ti, driver 550)
- ~5 GB VRAM (model ViT-L-14)
- `docker compose` (v2)

### 1. Klonowanie repo

```bash
git clone https://github.com/pawkor/ai-autoedit ~/ai-autoedit
cd ~/ai-autoedit
```

### 2. Zmienne środowiskowe

```bash
cp .env.example .env
```

Edytuj `.env`:

```env
DATA_DIR=/home/user/moto          # katalog z materiałem i muzyką — montowany jako /data w kontenerze
UID=1000                          # twój UID (id -u)
GID=1000                          # twój GID (id -g)
ANTHROPIC_API_KEY=sk-ant-...      # opcjonalnie — do generowania promptów CLIP
LAST_FM_API_KEY=...               # opcjonalnie — do enrichmentu gatunków muzycznych
```

### 3. Uruchomienie

```bash
docker compose up -d
```

Webapp dostępna pod: **http://0.0.0.0:8000**

### 4. Aktualizacja

`webapp/` i `src/` są montowane na żywo — zmiany w HTML/JS/Python działają bez rebuildu obrazu. Jedynie zmiany w `Dockerfile` lub `requirements.txt` wymagają rebuildu:

```bash
docker compose build && docker compose up -d
```

### 5. Model do wydarzeń dnia (opcjonalny)

Ostatni krok Analyze używa modelu Qwen3.5 9B (Apache 2.0). Program, który go uruchamia (llama.cpp, MIT), jest w obrazie, a wagi pobiera się raz, 6,6 GB:

```bash
mkdir -p ~/.cache/ai-autoedit/models
curl -L -o ~/.cache/ai-autoedit/models/qwen3.5-9b-q4_k_m.gguf https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/main/Qwen3.5-9B-Q4_K_M.gguf
curl -L -o ~/.cache/ai-autoedit/models/qwen3.5-9b-q4_k_m.mmproj.gguf https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/main/mmproj-F16.gguf
```

Potrzeba ok. 7 GB wolnej pamięci na karcie. Bez wag krok jest pomijany, a log to mówi. Katalog musi istnieć przed `docker compose up`, inaczej Docker założy go jako root. Nic nie wychodzi z maszyny. Lżejsza wersja (4,2 GB na karcie) to te same dwa pliki z `Qwen3.5-4B-GGUF` i `model` w `[events]`.

---

### Konfiguracja ffmpeg

Domyślnie kontener używa `jellyfin-ffmpeg` z NVENC. Ścieżka ustawiona w `config.ini`:

```ini
[paths]
ffmpeg  = /usr/lib/jellyfin-ffmpeg/ffmpeg
ffprobe = /usr/lib/jellyfin-ffmpeg/ffprobe
```

Weryfikacja NVENC wewnątrz kontenera:

```bash
docker exec scripts-autoframe-1 /usr/lib/jellyfin-ffmpeg/ffmpeg -encoders 2>/dev/null | grep nvenc
```

---

### AppArmor na Proxmox LXC

Docker wewnątrz Proxmox LXC może blokować operacje `docker build` i startowanie kontenerów z powodu AppArmor. Rozwiązanie: `security_opt: [apparmor:unconfined]` w `docker-compose.yml` (już ustawione).

---

## EN

### Requirements

- Docker with NVIDIA Container Toolkit
- NVIDIA GPU with CUDA (tested: RTX 3070 Ti, driver 550)
- ~5 GB VRAM (ViT-L-14 model)
- `docker compose` (v2)

### 1. Clone

```bash
git clone https://github.com/pawkor/ai-autoedit ~/ai-autoedit
cd ~/ai-autoedit
```

### 2. Environment variables

```bash
cp .env.example .env
```

Edit `.env`:

```env
DATA_DIR=/home/user/moto          # footage and music root — mounted as /data in the container
UID=1000                          # your UID (id -u)
GID=1000                          # your GID (id -g)
ANTHROPIC_API_KEY=sk-ant-...      # optional — for CLIP prompt generation
LAST_FM_API_KEY=...               # optional — for music genre enrichment via Last.fm
```

### 3. Start

```bash
docker compose up -d
```

Webapp available at: **http://0.0.0.0:8000**

### 4. Updates

`webapp/` and `src/` are live-mounted — HTML/JS/Python changes take effect without rebuilding the image. Only `Dockerfile` or `requirements.txt` changes need a rebuild:

```bash
docker compose build && docker compose up -d
```

### 5. Model for the events of the day (optional)

The last step of Analyze uses Qwen3.5 9B (Apache 2.0). The program that runs it (llama.cpp, MIT) is in the image, the weights are downloaded once, 6.6 GB:

```bash
mkdir -p ~/.cache/ai-autoedit/models
curl -L -o ~/.cache/ai-autoedit/models/qwen3.5-9b-q4_k_m.gguf https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/main/Qwen3.5-9B-Q4_K_M.gguf
curl -L -o ~/.cache/ai-autoedit/models/qwen3.5-9b-q4_k_m.mmproj.gguf https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/main/mmproj-F16.gguf
```

It needs about 7 GB of free memory on the card. Without the weights the step is skipped and the log says so. The directory has to exist before `docker compose up`, or Docker makes it as root. Nothing leaves the machine. A lighter version (4.2 GB on the card) is the same two files of `Qwen3.5-4B-GGUF` and `model` in `[events]`.

---

### ffmpeg configuration

The container uses `jellyfin-ffmpeg` with NVENC by default. Path set in `config.ini`:

```ini
[paths]
ffmpeg  = /usr/lib/jellyfin-ffmpeg/ffmpeg
ffprobe = /usr/lib/jellyfin-ffmpeg/ffprobe
```

Verify NVENC inside the container:

```bash
docker exec scripts-autoframe-1 /usr/lib/jellyfin-ffmpeg/ffmpeg -encoders 2>/dev/null | grep nvenc
```
