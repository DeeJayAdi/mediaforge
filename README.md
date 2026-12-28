# mediaforge

Konwerter wideo i audio w jednym kontenerze. Przesyłasz plik w przeglądarce, wybierasz format, pobierasz wynik.
Po 7 dniach pliki usuwają się same.

## Uruchomienie

```sh
cp .env.example .env        # opcjonalnie: zmień lokalizację danych i port
docker compose up -d --build
```

Panel: <http://localhost:8080>

**Aplikacja nie ma logowania.** Każdy, kto otworzy panel, widzi i może usunąć wszystkie pliki.
Trzymaj ją w sieci wewnętrznej albo za proxy z logowaniem.

## Ustawienia

| Zmienna | Domyślnie | Opis |
|---|---|---|
| `DATA_DIR` | `/mnt/data/mediaforge` | Wolumen na pliki i bazę. W compose to ta sama ścieżka na hoście i w kontenerze |
| `HTTP_PORT` | `8080` | Port na hoście (tylko compose) |
| `RETENTION_DAYS` | `7` | Po ilu dniach pliki znikają |
| `MAX_UPLOAD_GB` | `20` | Największy przyjmowany plik |
| `MIN_FREE_GB` | `1` | Zapas miejsca na dysku, którego aplikacja nie zajmie |
| `WORKERS` | `1` | Ile konwersji naraz |
| `GPU` | `auto` | `auto`, `nvidia`, `vaapi` (AMD i Intel) albo `off` |
| `MAX_ATTEMPTS` | `3` | Po ilu przerwanych próbach zadanie dostaje status błędu |
| `STALL_MINUTES` | `30` | Po ilu minutach bez postępu FFmpeg jest zatrzymywany |
| `PUID`, `PGID` | `1000` | Właściciel plików na wolumenie |

Bez compose: `docker run -d --restart unless-stopped -p 8080:8080 -v /mnt/data/mediaforge:/mnt/data/mediaforge ghcr.io/deejayadi/mediaforge`

## GPU

**NVIDIA** (host musi mieć sterownik i [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)):

```sh
docker compose -f docker-compose.yml -f docker-compose.nvidia.yml up -d
```

**AMD i Intel**:

```sh
echo "RENDER_GID=$(stat -c %g /dev/dri/renderD128)" >> .env
docker compose -f docker-compose.yml -f docker-compose.vaapi.yml up -d
```

Przy starcie aplikacja koduje na karcie kilka klatek próbnych. Panel pokazuje, czy używa karty, czy procesora.
Karta przyspiesza kodowanie H.264 i H.265. Pozostałe formaty zawsze liczy procesor.
Gdy karta zawiedzie w trakcie, to samo zadanie jest powtarzane na procesorze.
Powód odrzucenia karty jest w `docker compose logs`; najczęściej to zbyt stary sterownik.

## Co się dzieje po awarii

- **Kolejka i daty wygaśnięcia** są w SQLite na wolumenie, więc restart ich nie gubi.
- **Przerwana konwersja** po starcie rusza od początku. Po 3 przerwaniach z rzędu dostaje błąd, żeby jeden
  wadliwy plik nie wywracał serwera w kółko.
- **Przerwane przesyłanie** wznawia się samo. Po zamknięciu karty wybierz ten sam plik jeszcze raz.
- **Gotowy plik** pojawia się dopiero w całości, nigdy w połowie.

## Kiedy pliki znikają

Oryginał żyje 7 dni od przesłania, a każdy wynik 7 dni od zakończenia konwersji. Niedokończone przesyłanie znika po dobie.

## Ograniczenia

- Jeden wolumen obsługuje jedną instancję, druga odmówi startu. Na Kubernetes ustaw `replicas: 1` i `strategy: Recreate`.
- Konwertowana jest pierwsza ścieżka obrazu i pierwsza ścieżka dźwięku. Napisy są pomijane.

## Rozwój

```sh
pip install -r requirements-dev.txt     # potrzebny też ffmpeg w systemie
python -m pytest
DATA_DIR=./data python -m mediaforge
```
